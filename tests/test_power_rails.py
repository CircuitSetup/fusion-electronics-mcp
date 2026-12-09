import unittest
import xml.etree.ElementTree as ET
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory


def board(copper, *, bottom=False):
    return ET.fromstring(f"""<eagle><drawing>
    <layers><layer number="1" name="Top"/><layer number="16" name="Bottom"/></layers>
    <board><plain/><libraries><library name="P"><packages>
    <package name="PAD"><smd name="1" x="0" y="0" dx="1" dy="1" layer="1"/></package>
    </packages></library></libraries>
    <elements><element name="J1" library="P" package="PAD" x="0.5" y="0.5"/>
    <element name="J2" library="P" package="PAD" x="9.5" y="0.5" rot="{'MR0' if bottom else 'R0'}"/>
    </elements>
    <designrules><param name="layerSetup" value="(1*16)"/>
    <layerstackup><layerdef type="Signal" layer="1"><material thickness="0.035mm"/></layerdef>
    <layerdef type="Core"><material thickness="1.5mm"/></layerdef>
    <layerdef type="Signal" layer="16"><material thickness="0.035mm"/></layerdef></layerstackup>
    </designrules><signals><signal name="VCC"><contactref element="J1" pad="1"/>
    <contactref element="J2" pad="1"/>{copper}</signal></signals></board></drawing></eagle>""")


def pour(points, *, layer=1, holes=()):
    def contour(tag, ring):
        return f'<{tag}>' + ''.join(f'<vertex x="{x}" y="{y}"/>' for x, y in ring) + f'</{tag}>'

    shape = contour("polygonoutlinesegments", points)
    shape += ''.join(contour("polygonholesegments", hole) for hole in holes)
    return (f'<polygonpour layer="{layer}"><polygonfilldetails><polygonshape layer="{layer}">'
            f'{shape}</polygonshape></polygonfilldetails></polygonpour>')


def outline_edges(plain, contour):
    for (x1, y1), (x2, y2) in zip(contour, contour[1:] + contour[:1]):
        ET.SubElement(plain, "wire", layer="20", width="0",
                      x1=str(x1), y1=str(y1), x2=str(x2), y2=str(y2))


@unittest.skipUnless(find_spec("scipy") and find_spec("shapely"), "requires the power extra")
class PowerRailTests(unittest.TestCase):
    def solve(self, root, **kwargs):
        from fusion_offline.power_rails import check
        return check(root, ["J1", "1"], [{"pad": ["J2", "1"], "current_a": 1}], **kwargs)

    def test_contact_weights_reproduce_position_inside_triangle(self):
        from shapely.geometry import Polygon, box

        from fusion_offline.power_rails import _mesh

        sheet, _ = _mesh(Polygon([(0, 0), (1, 0), (0, 1)]), 2, 100)
        ids, weights = sheet.port(box(0.1, 0.1, 0.2, 0.2))
        self.assertGreaterEqual(weights.min(), 0)
        self.assertAlmostEqual(weights.sum(), 1)
        for coordinate in weights @ sheet.points[ids]:
            self.assertAlmostEqual(coordinate, 0.15)

    def test_identical_meshes_cannot_verify_limits(self):
        root = board(pour([(0, 0), (10, 0), (10, 10), (0, 10)]))
        root.find(".//smd").attrib.update(dx="0.2", dy="0.2")
        for terminal, x in zip(root.findall(".//element"), ("2", "8")):
            terminal.attrib.update(x=x, y="5")
        result = self.solve(root, mesh_mm=100, max_drop_mv=0.5, max_density_a_mm2=100)
        self.assertEqual(result["status"], "unverified", result)
        self.assertIn("refine", result["reason"])

    def test_refinement_must_reach_a_current_carrying_island(self):
        root = board('<via x="0.995" y="0.5" drill="0.02" diameter="0.04" extent="1-16"/>'
                     '<via x="1.055" y="0.5" drill="0.02" diameter="0.04" extent="1-16"/>'
                     '<wire x1="0.995" y1="0.5" x2="1.055" y2="0.5" width="0.04" layer="16"/>')
        root.find(".//element[@name='J2']").set("x", "1.55")
        result = self.solve(root, via_plating_um=3, mesh_mm=0.25, max_drop_mv=20000,
                            max_density_a_mm2=10000)
        self.assertEqual(result["status"], "unverified", result)
        self.assertIn("refine all current-carrying copper", result["reason"])

    def test_rectangular_pour_agrees_with_sheet_resistance(self):
        root = board(pour([(0, 0), (10, 0), (10, 1), (0, 1)]))
        result = self.solve(root, mesh_mm=0.25, max_drop_mv=5, max_density_a_mm2=30)
        self.assertEqual(result["status"], "pass", result)
        self.assertTrue(result["converged"])
        self.assertAlmostEqual(result["loads"][0]["drop_mv"], 4.269, delta=0.03)
        self.assertAlmostEqual(result["peak_density"]["a_mm2"], 1 / 0.035, delta=0.8)
        fail = self.solve(root, mesh_mm=0.25, max_drop_mv=4, max_density_a_mm2=30)
        self.assertEqual(fail["status"], "fail")

    def test_pour_slot_disconnects_and_outline_cannot_replace_fill(self):
        left = pour([(0, 0), (4.9, 0), (4.9, 1), (0, 1)])
        right = pour([(5.1, 0), (10, 0), (10, 1), (5.1, 1)])
        self.assertIn("disconnected", self.solve(board(left + right))["reason"])
        self.assertIn("fill", self.solve(board('<polygon layer="1"/>'))["reason"])

    def test_barrel_current_and_finish_depend_on_supplied_plating(self):
        copper = (pour([(0, 0), (6, 0), (6, 1), (0, 1)])
                  + pour([(4, 0), (10, 0), (10, 1), (4, 1)], layer=16)
                  + '<via x="5" y="0.5" extent="1-16" drill="0.3" diameter="0.6"/>')
        root = board(copper, bottom=True)
        self.assertIn("plating", self.solve(root)["reason"])
        result = self.solve(root, mesh_mm=0.2, via_plating_um=25)
        via = result["rail"]["barrels"][0]
        self.assertAlmostEqual(via["current_a"], 1)
        self.assertAlmostEqual(via["density_a_mm2"], 46.30, delta=0.04)
        self.assertGreater(result["loads"][0]["drop_mv"], via["drop_mv"])
        root.find(".//via").set("shape", "square")
        self.assertIn("non-round", self.solve(root, via_plating_um=25)["reason"])

    def test_flat_arc_caps_do_not_bridge_gaps(self):
        wire = '<wire x1="1.1" y1="0.5" x2="8.9" y2="0.5" width="0.5" layer="1" curve="0.1" cap="{}"/>'
        self.assertIn("disconnected", self.solve(board(wire.format("flat")))["reason"])
        self.assertIn("max_drop_mv", self.solve(board(wire.format("round"))))

    def test_parallel_native_stitch_and_manual_via_share_current(self):
        copper = (pour([(0, 0), (6, 0), (6, 1), (0, 1)])
                  + pour([(4, 0), (10, 0), (10, 1), (4, 1)], layer=16)
                  + '<via x="4.5" y="0.5" extent="1-16" drill="0.3" diameter="0.6"/>'
                  + '<viastitch><template><via extent="1-16" drill="0.3" diameter="0.6"/></template>'
                  '<vias><pos x="5.5" y="0.5"/></vias></viastitch>')
        result = self.solve(board(copper, bottom=True), via_plating_um=25, mesh_mm=0.25)
        barrels = result["rail"]["barrels"]
        self.assertEqual(len(barrels), 2)
        self.assertAlmostEqual(sum(v["current_a"] for v in barrels), 1)
        for via in barrels:
            self.assertAlmostEqual(via["current_a"], 0.5, delta=0.04)

    def test_board_cutout_interrupts_current_and_unknown_milling_stays_unverified(self):
        root = board(pour([(0, 0), (10, 0), (10, 1), (0, 1)]))
        plain = root.find(".//plain")
        outline_edges(plain, [(-1, -1), (11, -1), (11, 2), (-1, 2)])
        outline_edges(plain, [(4.9, -0.2), (5.1, -0.2), (5.1, 1.2), (4.9, 1.2)])
        self.assertIn("disconnected", self.solve(root)["reason"])
        ET.SubElement(plain, "wire", layer="46", width="0.5", x1="5", y1="-1", x2="5", y2="2")
        self.assertIn("Milling", self.solve(root)["reason"])

    def test_machined_hole_cannot_carry_barrel_current(self):
        copper = (pour([(0, 0), (6, 0), (6, 1), (0, 1)])
                  + pour([(4, 0), (10, 0), (10, 1), (4, 1)], layer=16)
                  + '<via x="5" y="0.5" extent="1-16" drill="0.3" diameter="0.9"/>')
        for machining in ("cutout", "non-plated hole"):
            with self.subTest(machining=machining):
                root = board(copper, bottom=True)
                plain = root.find(".//plain")
                outline_edges(plain, [(-1, -1), (11, -1), (11, 2), (-1, 2)])
                if machining == "cutout":
                    outline_edges(plain, [(4.84, 0.34), (5.16, 0.34), (5.16, 0.66), (4.84, 0.66)])
                else:
                    ET.SubElement(plain, "hole", x="5", y="0.5", drill="0.4")
                result = self.solve(root, via_plating_um=25, max_drop_mv=20, max_density_a_mm2=1000)
                self.assertEqual(result["status"], "unverified", result)
                self.assertIn("barrel", result["reason"])

    def test_offline_mcp_entry_point_adds_return_drop_for_simultaneous_loads(self):
        from fusion_mcp.server import check_power_rail
        root = board(pour([(0, 0), (10, 0), (10, 1), (0, 1)]))
        elements = root.find(".//elements")
        for ref, x in [("J3", "0.5"), ("J4", "9.5")]:
            ET.SubElement(elements, "element", name=ref, library="P", package="PAD", x=x, y="2.5")
        ground = ET.SubElement(root.find(".//signals"), "signal", name="GND")
        for ref in ("J3", "J4"):
            ET.SubElement(ground, "contactref", element=ref, pad="1")
        ground.append(ET.fromstring(pour([(0, 2), (10, 2), (10, 3), (0, 3)])))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "copper.brd"
            ET.ElementTree(root).write(path)
            result = check_power_rail(["J1", "1"], [
                {"pad": ["J2", "1"], "return_pad": ["J4", "1"], "current_a": 1},
                {"pad": ["J2", "1"], "return_pad": ["J4", "1"], "current_a": 0.5},
            ], return_source=["J3", "1"], board_path=str(path), mesh_mm=0.25)
        self.assertAlmostEqual(result["max_drop_mv"], 4.269 * 3, delta=0.1)
        self.assertEqual(result["return"]["current_a"], 1.5)

    def test_invalid_current_is_rejected(self):
        from fusion_offline.power_rails import check
        root = board(pour([(0, 0), (10, 0), (10, 1), (0, 1)]))
        with self.assertRaisesRegex(ValueError, "positive"):
            check(root, ["J1", "1"], [{"pad": ["J2", "1"], "current_a": 0}])
