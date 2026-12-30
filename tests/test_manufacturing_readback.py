"""Fabrication and PCB inspection fixtures. No Fusion connection."""
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from fusion_mcp import server
from fusion_offline import gerbers as G
import test_offline


class ManufacturingTest(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.cam = self.folder / "cam"
        self.cam.mkdir()
        self.fixture = test_offline.GerberCheckTest()
        self.root = test_offline.load("mini.brd")
        self.board = self.root.find(".//board")
        self.enterContext(patch.object(server.session.bridge, "call", side_effect=AssertionError("offline only")))

    def native(self):
        path = self.folder / "saved.fbrd"
        with ZipFile(path, "w") as archive:
            archive.writestr("manifest.dat", "synthetic")
            archive.writestr("Board/electron.BlobParts/ExtFile.synthetic.brd", ET.tostring(self.root))
        return dict(board_path=str(path), board_sha256=sha256(path.read_bytes()).hexdigest())

    def test_partial_or_ambiguous_machining_and_stencil_programs_fail(self):
        self.fixture._cam(self.root, self.cam)
        for filename, changes in (
                ("drill_1_16.xln", [("M30", tail) for tail in ("", "R2I3\nM30", "M30\nX4Y4", "M00")]
                 + [("M48", ""), ("METRIC", ""), ("%", "T1C0.2\n%")]),
                ("solderpaste_top.gbr", [("M02*", ""), ("D10*", "D11*"), ("D10*", "G91*D10*")]),
                ("soldermask_top.gbr", [("M02*", "M02*X4Y4D03*M02*")])):
            path = self.cam / filename
            original = path.read_text()
            for old, new in changes:
                with self.subTest(filename=filename, change=new):
                    self.assertIn(old, original)
                    path.write_text(original.replace(old, new))
                    self.assertFalse(G.check(self.cam, self.root, 2)["ok"])
            path.write_text(original)

    def test_offset_apertures_overlap_dnp_land_even_with_automatic_paste_disabled(self):
        self.fixture._cam(self.root, self.cam)
        self.root.find(".//element[@name='R2']").set("populate", "no")
        path = self.cam / "solderpaste_bottom.gbr"
        self.fixture._write_gerber(path, self.fixture._coord(10.35, 4.5, 3))
        text = path.read_text()
        for shape in ("C,1.2", "R,1.2X0.6", "O,1.2X0.6"):
            path.write_text(text.replace("C,0.1", shape))
            self.assertIn("DNP", str(G.check(self.cam, self.root, 2)["problems"]))
        for pad in self.root.findall(".//smd"):
            pad.set("cream", "no")
        self.assertIn("DNP", str(G.check(self.cam, self.root, 2)["problems"]))

    def test_native_polygon_windows_follow_mirrored_dnp_and_require_matching_closed_outlines(self):
        package = ET.SubElement(self.board.find(".//packages"), "package", name="SUPPORT")
        for i in range(4):
            shape = ET.SubElement(package, "polygonshape", layer="31")
            corners = [(i, 0), (i+.4, 0), (i+.4, .2), (i, .2)]
            for group, points in (("polygonoutlineobjects", corners), ("polygonoutlinesegments", corners + corners[:1])):
                outline = ET.SubElement(shape, group)
                for x, y in points:
                    ET.SubElement(outline, "vertex", x=str(x), y=str(y))
        support = ET.SubElement(self.board.find("elements"), "element", name="H1", library="TESTLIB",
                                package="SUPPORT", x="3", y="3", rot="MR90", populate="no")
        self.fixture._cam(self.root, self.cam)
        report = G.check(self.cam, self.root, 2)
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(G.smd_pads(self.root, False, excluded=True)), 4)
        paste = self.cam / "solderpaste_bottom.gbr"
        original = paste.read_text()
        flashes = [self.fixture._coord(3.1, 3.2+i, 3) for i in range(4)]
        paste.write_text(original.replace("M02*", flashes[-1]+"M02*"))
        self.assertIn("H1.window4", str(G.check(self.cam, self.root, 2)["problems"]))
        support.set("populate", "yes")
        self.assertFalse(G.check(self.cam, self.root, 2)["ok"])
        paste.write_text(original.replace("M02*", "".join(flashes)+"M02*"))
        self.assertTrue(G.check(self.cam, self.root, 2)["ok"])
        saved = ET.tostring(shape)
        for mutate in ("open", "different", "curve", "hole", "crossing", "nonfinite", "missing"):
            with self.subTest(mutate=mutate):
                package.remove(shape)
                shape = ET.fromstring(saved)
                package.append(shape)
                objects, segments = shape
                if mutate == "open":
                    segments.remove(segments[-1])
                elif mutate == "different":
                    segments[2].set("x", "3.123")
                elif mutate == "hole":
                    ET.SubElement(shape, "polygonholesegments")
                else:
                    for group in (objects, segments):
                        if mutate == "curve":
                            group[1].set("curve", "90")
                        elif mutate == "crossing":
                            group[1], group[2] = group[2], group[1]
                        elif mutate == "missing":
                            del group[1].attrib["x"]
                        else:
                            group[1].set("x", "inf")
                self.assertEqual(G.check(self.cam, self.root, 2)["status"], "unverified")

    def test_eight_placed_windows_include_rotation_mirror_and_arc_handedness(self):
        package = ET.SubElement(self.board.find(".//packages"), "package", name="WINDOW")
        # D-shaped cut, semicircle on the local positive X side.
        for a, b, curve in [((0, -.5), (1, -.5), 0), ((1, -.5), (1, .5), 180),
                            ((1, .5), (0, .5), 0), ((0, .5), (0, -.5), 0)]:
            ET.SubElement(package, "wire", x1=str(a[0]), y1=str(a[1]), x2=str(b[0]), y2=str(b[1]),
                          curve=str(curve), layer="46", width="0")
        body = "G75*\n"
        coord = self.fixture._coord
        for i in range(8):
            x, y = 2 + 2*i, 7
            mirror = i % 2
            ET.SubElement(self.board.find("elements"), "element", name=f"LED{i}", library="TESTLIB",
                          package="WINDOW", rot="MR90" if mirror else "R90", x=str(x), y=str(y))
            offset = -.5 if mirror else .5
            body += "G01*" + coord(x+offset, y, 2) + coord(x+offset, y+1, 1)
            body += ("G02" if mirror else "G03") + coord(x-offset, y+1, 1).replace(
                "D01", f"I{int(-offset*1e6)}J0D01")
            body += "G01*" + coord(x-offset, y, 1) + coord(x+offset, y, 1)
        self.fixture._cam(self.root, self.cam)
        self.assertFalse(G.check(self.cam, self.root, 2)["ok"])
        route = self.cam / "Milling_NP.gbr"
        for layer in ("20", "46"):
            for wire in package:
                wire.set("layer", layer)
            self.fixture._write_gerber(route, body)
            report = G.check(self.cam, self.root, 2)
            self.assertTrue(report["ok"], report)
            self.assertEqual((report["design_contours"], report["cam_contours"]), (9, 9))
        for bad in (body.replace("G02", "G03", 1), body.replace("G75", "G74"),
                    body.replace("I-500000", "I-450000", 1)):
            self.fixture._write_gerber(route, bad)
            self.assertFalse(G.check(self.cam, self.root, 2)["ok"])
        self.fixture._write_gerber(route, body)
        self.fixture._write_gerber(self.cam / "Profile_2.gbr", body)
        self.assertIn("Repeated profile machining", str(G.check(self.cam, self.root, 2)["problems"]))

    def test_nominal_npth_circle_is_not_a_second_cut_but_machining_it_twice_fails(self):
        plain = self.board.find("plain")
        ET.SubElement(plain, "hole", x="3", y="3", drill="1")
        circle = ET.SubElement(plain, "circle", x="3", y="3", radius=".5", layer="46")
        self.fixture._cam(self.root, self.cam)
        report = G.check(self.cam, self.root, 2)
        self.assertEqual(report["source_npth_circles"], 1)
        self.assertTrue(report["ok"], report)
        route = self.cam / "Routing.rou"
        self.fixture._write_gerber(route, "G75*X3500000Y3000000D02*G02X3500000Y3000000I-500000J0D01*")
        self.assertIn("Repeated machining", str(G.check(self.cam, self.root, 2)["problems"]))
        circle.set("x", "4")
        self.fixture._write_gerber(route, "G75*X4500000Y3000000D02*G02X4500000Y3000000I-500000J0D01*")
        self.assertTrue(G.check(self.cam, self.root, 2)["ok"])
        (self.cam / "NPTH.drl").write_text("M48\nMETRIC\nT1C1\n%\nT1\nX3Y3\nM30\n")
        self.assertIn("Repeated drill machining", str(G.check(self.cam, self.root, 2)["problems"]))

    def test_incomplete_window_and_crossed_edges_never_verify(self):
        self.fixture._cam(self.root, self.cam)
        package = self.board.find(".//package")
        ET.SubElement(package, "wire", layer="46", x1="0", y1="0", x2="1", y2="0")
        self.assertEqual(G.check(self.cam, self.root, 2)["status"], "unverified")
        self.assertFalse(G._same_contour([(0,0), (0,1), (1,1), (1,0)], [(0,0), (1,1), (0,1), (1,0)], .01))

    def combined(self):
        ET.SubElement(self.board.find("plain"), "hole", x="2.0004", y="8", drill="1")
        ET.SubElement(self.board.find(".//package"), "pad", name="SH", x="0", y="0", drill=".6",
                      diameter="1", shape="slot", slotLength="1.7", rot="R90")
        self.fixture._cam(self.root, self.cam)
        drill = self.cam / "drill_1_16.xln"
        cuts = ["G00X5Y4.45", "M15", "G01X5Y5.55", "M16", "X5Y5", "G05",
                "X9.45Y5G85X10.55Y5", "X15Y4.45G85X15Y5.55"]
        drill.write_text(drill.read_text().replace("%", "T3C0.6\n%").replace(
            "M30", "\n".join(["T3", *cuts, "M30"])))
        coord = self.fixture._coord
        body = "".join(coord(x, 4.45, 2) + coord(x, 5.55, 1) for x in (5, 15))
        body += coord(9.45, 5, 2) + coord(10.55, 5, 1)
        for side in ("top_l1", "bottom_l2"):
            (self.cam / f"copper_{side}.gbr").write_text(
                self.fixture._header.replace("C,0.1", "C,1.0") + body + "M02*\n")
        self.assertTrue(G.check(self.cam, self.root, 2)["ok"])
        return drill

    def test_split_job_repeats_plated_slots_in_npth(self):
        drill = self.combined()
        original = drill.read_text()
        drill.rename(self.cam / "PTH.drl").write_text(original.replace("X2.000Y8.000", ""))
        (self.cam / "NPTH.drl").write_text(original.replace("X11.300Y2.400", ""))
        result = G.check(self.cam, self.root, 2)
        self.assertFalse(result["ok"])
        duplicates = [p for p in result["problems"] if "Repeated slot machining" in p]
        self.assertEqual(len(duplicates), 3)
        self.assertTrue(all("NPTH.drl" in p and "PTH.drl" in p for p in duplicates))
        self.assertIn("non-plated", str(result["problems"]))

    def zip_cam(self):
        source = self.folder / "combined.zip"
        with ZipFile(source, "w") as z:
            for file in self.cam.iterdir():
                z.write(file, f"job/{file.name}")
        return dict(cam_path=str(source), cam_sha256=sha256(source.read_bytes()).hexdigest())

    def test_separation_preserves_combined_hits_and_all_artwork(self):
        self.combined()
        target = self.folder / "separate.zip"
        args = dict(**self.native(), **self.zip_cam(), output_path=str(target))
        result = server.split_cam_drills(**args)
        self.assertTrue(result["verification"]["ok"])
        self.assertEqual(sha256(Path(args["cam_path"]).read_bytes()).hexdigest(), args["cam_sha256"])
        with ZipFile(target) as z, ZipFile(args["cam_path"]) as original:
            for name in original.namelist():
                if name.endswith(".xln"):
                    self.assertNotIn(name, z.namelist())
                else:
                    self.assertEqual(z.read(name), original.read(name))
            def read(kind):
                name = f"job/drill_{kind}.drl"
                return G.read_excellon(StringIO(z.read(name).decode()), name)
            pth, npth = read("PTH"), read("NPTH")
            self.assertEqual(npth.holes, [(1, 2, 8)])  # retain the measured X, not nominal 2.0004
            self.assertEqual(npth.slots, [])
            self.assertEqual(pth.holes, [(.3, 11.3, 2.4)])
            self.assertEqual(len(pth.slots), 3)
            self.assertTrue(all(slot.plated for slot in pth.slots))
        with self.assertRaisesRegex(ValueError, "new .zip"):
            server.split_cam_drills.__wrapped__(**args)

    def test_fusion_fmat2_header_split_and_normalized_metric_outputs(self):
        from fusion_offline.drill_split import separate
        drill = self.combined()
        header = "M48\n; source program\nFMAT,2\nICI,OFF\nMETRIC,TZ,000.000"
        text = drill.read_text().replace("M48\nMETRIC", header).replace("%\n", "%\nG90\nM71\n")
        text = re.sub(r"([XY])(\d+(?:\.\d+)?)", lambda m: m[1] + str(round(float(m[2])*1000)), text)
        drill.write_text(text)
        payload, report = separate(Path(self.zip_cam()["cam_path"]).read_bytes(), self.root)
        self.assertTrue(report["ok"], report)
        with ZipFile(BytesIO(payload)) as archive:
            for kind, count in (("PTH", 3), ("NPTH", 0)):
                name = "job/drill_" + kind + ".drl"
                program = archive.read(name).decode()
                self.assertIn("FMAT,2\nICI,OFF\nMETRIC,TZ,000.000", program)
                self.assertIn("%\nG90\nM71\n", program)
                self.assertEqual(len(G.read_excellon(StringIO(program), name).slots), count)
        normalized = "M48\n;TYPE=PTH\nMETRIC\nT01C0.600\n%\nG90\nT01\nX1.250Y2.500\nM30"
        self.assertEqual(G.read_excellon(StringIO(normalized), "PTH.drl").holes, [(.6, 1.25, 2.5)])
        for old, new in (("FMAT,2", "FMAT,1"), ("FMAT,2", "FMAT,2\nFMAT,2"), ("ICI,OFF", "ICI,ON"),
                         ("M71", "M72"), ("M71", "FMAT,2"), ("METRIC,TZ,000.000", "")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                G.read_excellon(StringIO(text.replace(old, new)), "combined.xln")

    def test_split_fails_closed_on_nonunique_unverified_or_moved_drills(self):
        drill = self.combined()
        target = self.folder / "separate.zip"
        nominal = self.native()
        original = drill.read_text()
        for invalid in (original.replace("X2.000", "X2.020"), original.replace("M30", "R3I2\nM30"),
                        original.replace("M30", ""), original.replace("M48", "M48\n;TYPE=NPTH")):
            drill.write_text(invalid)
            with self.assertRaises(ValueError):
                server.split_cam_drills.__wrapped__(**nominal, **self.zip_cam(), output_path=str(target))
            self.assertFalse(target.exists())
        drill.write_text(original)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            server.split_cam_drills.__wrapped__(**nominal, **(self.zip_cam() | {"cam_sha256": "0"*64}),
                                               output_path=str(target))
        (self.cam / "copy.drl").write_bytes(drill.read_bytes())
        with self.assertRaisesRegex(ValueError, "one combined"):
            server.split_cam_drills.__wrapped__(**nominal, **self.zip_cam(), output_path=str(target))
        self.assertFalse(target.exists())

    def test_split_never_resolves_an_ambiguous_nominal_match_by_order(self):
        self.combined()
        ET.SubElement(self.board.find("plain"), "hole", x="2.0002", y="8", drill="1")
        drill = self.cam / "drill_1_16.xln"
        drill.write_text(drill.read_text().replace("X2.000Y8.000", "X2.000Y8.000\nX2.0002Y8.000"))
        target = self.folder / "unsafe.zip"
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            server.split_cam_drills.__wrapped__(**self.native(), **self.zip_cam(), output_path=str(target))
        self.assertFalse(target.exists())

    def inspection(self):
        def pose(ref, x, y, bottom=False):
            a, b, z = (0, 1, -1) if bottom else (1, 0, 1)
            return dict(ref=ref, matrix=[a, b, 0, x, b, a, 0, y, 0, 0, z, 0, 0, 0, 0, 1])
        def cylinder(x, y, diameter):
            return dict(x_mm=x, y_mm=y, diameter_mm=diameter)
        poses = [pose("R1", 5, 5), pose("R2", 10, 5, True), pose("R10", 15, 5)]
        cylinders = [cylinder(11.3, 2.4, .3)]
        package = ET.SubElement(self.board.find(".//packages"), "package", name="SW")
        ET.SubElement(package, "hole", x="0", y="1.2344", drill=".8")
        ET.SubElement(package, "pad", name="S", x="0", y="0", drill="1.4", diameter="2",
                      shape="slot", slotLength="2.8")
        for i in range(112):
            x, y = 1+2.4*(i % 8), 8 if i < 8 else i/20
            ET.SubElement(self.board.find("elements"), "element", name=f"S{i}", library="TESTLIB",
                          package="SW" if i < 8 else "R0402", x=str(x), y=str(y))
            poses.append(pose(f"S{i}", x, y))
            if i < 8:
                cylinders.extend([cylinder(x, y+1.2344, .8), cylinder(x+.7, y, 1.4), cylinder(x-.7, y, 1.4)])
        return dict(**self.native(), occurrences=poses, cylinders=cylinders)

    def test_nominal_diameter_precision_and_missing_coordinates_never_imply_exact_agreement(self):
        args = self.inspection()
        hole = self.board.find(".//package[@name='SW']/hole")
        hole.set("drill", ".80004")
        args.update(self.native())
        self.assertEqual(server.compare_pcb3d_geometry(**args)["status"], "rounded")
        del hole.attrib["x"]
        args.update(self.native())
        with self.assertRaisesRegex(ValueError, "coordinates"):
            server.compare_pcb3d_geometry.__wrapped__(**args)

    def test_readonly_3d_exact_rounding_and_stale_switch_locators(self):
        args = self.inspection()
        result = server.compare_pcb3d_geometry(**args)
        self.assertEqual(result["status"], "exact", result)
        self.assertEqual(result["counts"], {"occurrences": {"exact": 115}, "slots": {"exact": 8},
                                             "round_holes": {"exact": 9}})
        for hole in args["cylinders"][1::3]:
            hole["y_mm"] = 9.234
        result = server.compare_pcb3d_geometry(**args)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "rounded")
        self.assertEqual(result["counts"]["round_holes"]["rounded"], 8)
        for hole in args["cylinders"][1::3]:
            hole["y_mm"] = 9.2544
        result = server.compare_pcb3d_geometry(**args)
        self.assertFalse(result["ok"])
        self.assertEqual(result["counts"]["round_holes"]["offset"], 8)
        self.assertEqual(result["counts"]["slots"], {"exact": 8})
        self.assertEqual([row["source"] for row in result["differences"]], [f"S{i}.hole1" for i in range(8)])
        self.assertEqual({row["cylinders"][0]["dy_mm"] for row in result["differences"]}, {.020})
        self.assertFalse(result["extra_cylinders_mm"])

    def test_inspection_never_infers_missing_geometry_or_reuses_cylinders(self):
        args = self.inspection()
        args["occurrences"][0]["matrix"][3] += .0004
        self.assertFalse(server.compare_pcb3d_geometry(**args)["ok"])
        args["occurrences"][0]["matrix"][3] += .02
        args["occurrences"][1]["matrix"][10] = 1
        args["occurrences"].pop()
        args["cylinders"].pop()
        args["cylinders"].append(args["cylinders"][1])
        args["cylinders"][0]["x_mm"] = 30
        result = server.compare_pcb3d_geometry(**args)
        self.assertFalse(result["ok"])
        self.assertEqual(result["counts"]["slots"]["missing"], 1)
        self.assertEqual(result["counts"]["round_holes"], {"missing": 1, "ambiguous": 1, "exact": 7})
        self.assertEqual(result["counts"]["occurrences"], {"exact": 112, "orientation": 1, "offset": 1, "missing": 1})
        self.assertEqual(len(result["extra_cylinders_mm"]), 1)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            server.compare_pcb3d_geometry.__wrapped__(**(args | {"board_sha256": "1"*64}))
        args["occurrences"].append(args["occurrences"][0])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            server.compare_pcb3d_geometry.__wrapped__(**args)
        args["occurrences"].pop()
        args["cylinders"][0]["x_mm"] = float("nan")
        with self.assertRaisesRegex(ValueError, "finite"):
            server.compare_pcb3d_geometry.__wrapped__(**args)
