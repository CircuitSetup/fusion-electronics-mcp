"""Exercise the saved-pair editing workflow, including its rollback boundary."""
import json
import asyncio
import unittest
import xml.etree.ElementTree as ET
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from unittest.mock import patch

from fusion_offline.compiler.compile import compile_candidate
from fusion_offline.compiler.export import export_edited_pair
from fusion_offline.compiler.native import read_fusion_xml
from test_compiler_schema import minimal_design


class LayoutRepairTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        spec = minimal_design()
        for part in spec["parts"]:
            part["board"]["off_grid"] = True
        pin_net = next(net for net in spec["nets"] if net["name"] == "LED_A")
        pin_net["wires"] = [dict(x1=15.95, y1=21, x2=23.05, y2=21, layer=1, width=0.45)]
        self.spec = spec
        path = self.folder / "spec.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        base = compile_candidate(path, sha256(path.read_bytes()).hexdigest(), self.folder / "base")
        self.sources = []
        for kind, suffix in (("schematic", ".sch"), ("board", ".brd")):
            native = self.folder / ("source.f" + suffix[1:])
            self.sources.append(native)
            with ZipFile(native, "w") as archive:
                archive.writestr("Manifest.dat", b"original sidecar")
                archive.writestr(f"data/electron.BlobParts/ExtFile.test{suffix}", base.read_artifact(kind))
        self.original = base.read_artifact("board")
        self.edit = ET.fromstring(self.original)
        self.output = self.folder / "repaired"

    def repair(self, options):
        edited = self.folder / "edit.brd"
        edited.write_bytes(ET.tostring(self.edit))
        return export_edited_pair(*self.sources, self.output, edited_board=edited, repair_options=options)

    def test_move_reconnects_only_incident_nets_and_preserves_trunk_width(self):
        self.edit.find(".//element[@name='D1']").set("y", "23")
        files = self.repair({})
        report = json.loads(files["layout_repair"].read_bytes())
        self.assertEqual(report["affected_nets"], ["LED_A", "LED_K"])
        board = ET.fromstring(read_fusion_xml(files["board"].read_bytes(), "board"))
        wires = board.findall(".//signal[@name='LED_A']/wire")
        self.assertTrue(wires)
        self.assertEqual({float(w.get("width")) for w in wires}, {0.45})
        self.assertFalse(board.findall(".//signal[@name='LED_A']/via"))
        self.assertEqual(report["unjoined_after"], {"LED_A": 0, "LED_K": 0})
        self.assertEqual(ET.tostring(board.find(".//signal[@name='GND']")),
                         ET.tostring(self.edit.find(".//signal[@name='GND']")))
        with ZipFile(files["board"]) as archive:
            self.assertEqual(archive.read("Manifest.dat"), b"original sidecar")
        self.assertEqual(read_fusion_xml(self.sources[1].read_bytes(), "board"), self.original)

    def test_protected_connection_refuses_partial_pair(self):
        self.edit.find(".//element[@name='D1']").set("y", "23")
        with self.assertRaisesRegex(ValueError, "LED_A.*protected|protected.*LED_A"):
            self.repair({"protected_nets": ["LED_A"]})
        self.assertFalse(self.output.exists())

    def test_new_keepout_alone_reroutes_a_branch_on_the_same_layer(self):
        ET.SubElement(self.edit.find(".//board/plain"), "rectangle",
                      x1="18", y1="20", x2="20", y2="22", layer="41")
        files = self.repair({})
        report = json.loads(files["layout_repair"].read_bytes())
        self.assertEqual(report["affected_nets"], ["LED_A"])
        self.assertEqual(report["unjoined_after"], {"LED_A": 0})
        self.assertEqual(report["routes"][0]["vias"], 0)
        board = ET.fromstring(read_fusion_xml(files["board"].read_bytes(), "board"))
        self.assertGreater(len(board.findall(".//signal[@name='LED_A']/wire")), 1)

    def test_repair_preserves_source_trunk_width_after_removal(self):
        signal = self.edit.find(".//signal[@name='LED_A']")
        signal.remove(signal.find("wire"))
        files = self.repair({})
        board = ET.fromstring(read_fusion_xml(files["board"].read_bytes(), "board"))
        wires = board.findall(".//signal[@name='LED_A']/wire")
        self.assertEqual({float(w.get("width")) for w in wires}, {0.45})

    def test_repair_replaces_the_trunk_at_source_width_beside_a_narrow_escape(self):
        wire = self.edit.find(".//signal[@name='LED_A']/wire")
        wire.attrib.update(x1="22.05", width="0.2")
        files = self.repair({})
        report = json.loads(files["layout_repair"].read_bytes())
        self.assertEqual(report["trace_widths_mm"]["LED_A"], 0.45)
        board = ET.fromstring(read_fusion_xml(files["board"].read_bytes(), "board"))
        widths = {float(w.get("width")) for w in board.findall(".//signal[@name='LED_A']/wire")}
        self.assertEqual(widths, {0.2, 0.45})

    def test_forced_layer_change_checks_barrel_capacity_before_publish(self):
        ET.SubElement(self.edit.find(".//board/plain"), "rectangle",
                      x1="18", y1="0", x2="20", y2="30", layer="41")
        current = {"expected_a": .1, "basis": "fixture worst-case LED load",
                   "sources": [{"part": "D1", "datasheet": "fixture", "section": "current"}]}
        options = {"extra_nets": ["LED_A"], "policies": {"LED_A": {"current": current}}}
        with self.assertRaisesRegex(ValueError, "route"):
            self.repair(options)
        self.assertFalse(self.output.exists())
        options["via_plating_mm"] = 0.025
        files = self.repair(options)
        route, = json.loads(files["layout_repair"].read_bytes())["routes"]
        self.assertEqual(route["vias"], 2)
        self.assertGreater(route["single_via_capacity_a"], .12)

    def test_unchanged_pair_keeps_exact_board_payload(self):
        files = export_edited_pair(*self.sources, self.output, repair_options={})
        self.assertEqual(read_fusion_xml(files["board"].read_bytes(), "board"), self.original)
        self.assertEqual(json.loads(files["layout_repair"].read_bytes())["routes"], [])

    def test_capacity_uses_the_actual_wide_route_drill(self):
        from fusion_offline.current import ipc2221_via_current
        ET.SubElement(self.edit.find(".//board/plain"), "rectangle",
                      x1="18", y1="0", x2="20", y2="30", layer="41")
        current = {"expected_a": .1, "basis": "LED load",
                   "sources": [{"part": "D1", "datasheet": "fixture", "section": "current"}]}
        files = self.repair({"extra_nets": ["LED_A"], "via_plating_mm": .025,
                             "policies": {"LED_A": {"current": current, "min_width_mm": .8}}})
        route, = json.loads(files["layout_repair"].read_bytes())["routes"]
        board = ET.fromstring(read_fusion_xml(files["board"].read_bytes(), "board"))
        vias = board.findall(".//signal[@name='LED_A']/via")
        self.assertEqual([float(v.get("drill")) for v in vias], [.4, .4])
        self.assertTrue(all(v.get("diameter") is None for v in vias))
        self.assertAlmostEqual(route["single_via_capacity_a"], ipc2221_via_current(.4, .025))

    def test_registered_mcp_repairs_to_a_new_workspace_output(self):
        from fusion_mcp.server import mcp

        self.edit.find(".//element[@name='D1']").set("y", "23")
        file = self.folder / "edit.brd"
        file.write_bytes(ET.tostring(self.edit))
        workspace = self.folder / "workspace"
        args = dict(source_schematic=str(self.sources[0]), source_board=str(self.sources[1]),
                    edited_board=str(file), output_directory="repaired")
        with patch("fusion_mcp.candidate_compiler.data_dir", return_value=str(workspace)), asyncio.Runner() as runner:
            response = runner.run(mcp.call_tool("repair_edited_fusion_pair", args))
        self.assertFalse(response.is_error)
        self.assertEqual(Path(response.structured_content["board"]).parent, workspace / "repaired")
        self.assertEqual(response.structured_content["report"]["unjoined_after"], {"LED_A": 0, "LED_K": 0})

    def test_terminal_trim_stops_at_an_unsplit_branch(self):
        from fusion_offline.compiler.layout_repair import _trim_terminals

        signal = ET.fromstring('<signal name="S"><wire x1="0" y1="0" x2="10" y2="0" width="0.4" layer="1"/>'
                               '<wire x1="4" y1="0" x2="4" y2="4" width="0.3" layer="1"/></signal>')
        original = deepcopy(signal)
        old = {("U1", "1"): [(0, 0, 1)], ("R1", "1"): [(10, 0, 1)], ("C1", "1"): [(4, 4, 1)]}
        count, anchors = _trim_terminals(signal, original, old, {**old, ("U1", "1"): [(1, 2, 1)]})
        self.assertEqual((count, anchors), (1, [(("U1", "1"), (4, 0, 1))]))
        self.assertEqual(float(signal[0].get("x1")), 4)
        self.assertEqual(signal[0].get("x2"), "10")
        self.assertEqual(signal[1].attrib, original[1].attrib)

    def test_added_resistor_is_placed_and_connected_through_the_public_cli(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from fusion_mcp.cli import main
        from fusion_offline.router import pad_target

        resistor = deepcopy(next(p for p in self.spec["parts"] if p["ref"] == "R1"))
        resistor.update(ref="R2")
        resistor["board"].update(x=33, y=24)
        resistor["units"][0].update(x=65, y=35)
        self.spec["parts"].append(resistor)
        for net, pin in (("LED_A", "P$1"), ("LED_K", "P$2")):
            next(n for n in self.spec["nets"] if n["name"] == net)["pins"].append(
                {"part": "R2", "gate": "G$1", "pin": pin})
        path = self.folder / "addition.json"
        path.write_text(json.dumps(self.spec), encoding="utf-8")
        edited = compile_candidate(path, sha256(path.read_bytes()).hexdigest(), self.folder / "addition")
        args = ["export-edited-pair", "--source-schematic", str(self.sources[0]), "--source-board",
                str(self.sources[1]), "--output-directory", str(self.output), "--repair-layout"]
        for kind in ("board", "schematic"):
            file = self.folder / f"{kind}.xml"
            file.write_bytes(edited.read_artifact(kind))
            args.extend([f"--edited-{kind}", str(file)])
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = main(args)
        self.assertEqual(code, 0, stdout.getvalue())
        written = json.loads(stdout.getvalue())
        report = json.loads(Path(written["layout_repair"]).read_bytes())
        self.assertEqual([row["ref"] for row in report["placements"]], ["R2"])
        self.assertEqual(report["unjoined_after"], {"LED_A": 0, "LED_K": 0})
        repaired = ET.fromstring(read_fusion_xml(Path(written["board"]).read_bytes(), "board"))
        self.assertEqual(pad_target(repaired, "R1", "2")[:2], (15.95, 21.0))
        self.assertFalse(repaired.findall(".//*[@mcp_conn]"))
