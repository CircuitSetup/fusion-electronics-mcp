"""Exercise package comparison from a pinned, synthetic two-device resistor library."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from fusion_mcp import projects, workflows
from test_compiler_schema import minimal_design


def option():
    return dict(device="SMALL", original_mpn="TEST-RESISTOR", mpn="TEST-SMALL", value="330R",
                role="signal", source="Test drawing, table 1", profile="vishay-crcw-0402-reflow",
                approved=True, assembly_approved=True, stock=100, quantity=10, unit_cost=.01, max_unit_cost=.02,
                voltage_v=3.3, rated_voltage_v=25, power_w=.01, derated_power_w=.04)


def fixture(folder, *, wrong_map=False):
    spec = minimal_design()
    source = spec["libraries"][0]
    tree = ET.parse(source["path"])
    package = ET.SubElement(tree.find(".//packages"), "package", name="R_0402")
    for i, x in enumerate((-.525, .525), 1):
        ET.SubElement(package, "smd", name=str(i), x=str(x), y="0", dx=".6", dy=".6", layer="1")
    devices = tree.find(".//deviceset[@name='RESISTOR']/devices")
    device = deepcopy(devices.find("device"))
    device.attrib.update(name="SMALL", package="R_0402")
    for key, value in (("MPN", "TEST-SMALL"), ("JLCPCB", "C123456")):
        ET.SubElement(device.find(".//technology"), "attribute", name=key, value=value)
    if wrong_map:
        for c in device.findall(".//connect"):
            c.set("pad", "1" if c.get("pad") == "2" else "2")
    devices.append(device)
    path = folder / "parts.lbr"
    tree.write(path, encoding="utf-8")
    source.update(path=str(path), sha256=sha256(path.read_bytes()).hexdigest())
    return spec


class PassiveOptionsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(projects, "data_dir", lambda *p: str(self.root.joinpath("user", *p))))

    def start(self, spec):
        raw = json.dumps(spec).encode()
        path = self.root / "design.json"
        path.write_bytes(raw)
        result = workflows.start_project("Alternate", str(self.root / "project"), spec_path=str(path),
                                         spec_sha256=sha256(raw).hexdigest())
        return result["project_id"], result["revision"]

    def test_ratings_and_assembly_constraints(self):
        from fusion_mcp.passive_options import validate_option
        validate_option("R1", option())
        for change in (dict(rated_voltage_v=2), dict(derated_power_w=.005), dict(assembly_approved=False),
                       dict(role="current_sense"), dict(stock=1), dict(unit_cost=.03), dict(power_w=True),
                       dict(source=""), dict(profile="tdk-mlcc-0603-reflow"), dict(approved=False)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_option("R1", dict(option(), **change))
        cap = dict(option(), role="bypass", profile="tdk-mlcc-0402-reflow", value="1uF",
                   effective_uf=.44, required_uf=.5)
        with self.assertRaisesRegex(ValueError, "effective"):
            validate_option("C1", cap)
        validate_option("C1", dict(cap, effective_uf=.6))

    def test_pad_envelope_uses_actual_rotated_dimensions(self):
        from fusion_mcp.passive_options import _span
        package = ET.Element("package")
        for x in (-1, 1):
            ET.SubElement(package, "smd", x=str(x), y="0", dx=".5", dy="1", rot="R90", layer="1")
        self.assertEqual(_span(package), [.5, 3])
        package.find("smd").set("rot", "R45")
        with self.assertRaises(ValueError):
            _span(package)

    def test_swapped_pin_numbers_cannot_be_accepted(self):
        uid, base = self.start(fixture(self.root, wrong_map=True))
        result = workflows.optimize_layout(uid, base, passive_options=[{"R1": option()}], max_alternatives=2,
                                           detailed=True)
        self.assertIn("pin mapping", str(result["outstanding_issues"]))
        self.assertEqual(workflows.resume_project(uid)["revision"], base)

    def test_cannot_reuse_the_larger_package_order_code(self):
        spec = fixture(self.root)
        spec["parts"][1]["attributes"]["JLCPCB"] = "C123456"
        uid, base = self.start(spec)
        result = workflows.optimize_layout(uid, base, passive_options=[{"R1": option()}], max_alternatives=2)
        self.assertIn("JLCPCB", str(result["outstanding_issues"]))
        self.assertEqual(workflows.resume_project(uid)["revision"], base)

    def test_equivalent_layout_keeps_original_package(self):
        uid, base = self.start(fixture(self.root))
        result = workflows.optimize_layout(uid, base, passive_options=[{"R1": option()}], max_alternatives=2)
        self.assertFalse(any(a.get("package_changes") for a in result["alternatives"]), result)
        self.assertIn("routing benefit", str(result["outstanding_issues"]))

    def test_recommended_device_is_explicitly_selected_and_both_files_match(self):
        spec = fixture(self.root)
        spec["parts"] = spec["parts"][:2]
        spec["parts"][1]["board"].update(x=7.62, y=12.7, rotation=270)
        spec["nets"] = [
            dict(name=name, **{"class":"default"}, route=True, schematic_style="labels", port="inter-block",
                 pins=[dict(part="J1", gate="G$1", pin=str(i)), dict(part="R1", gate="G$1", pin=f"P${i}")])
            for i, name in enumerate(("A", "B"), 1)]
        uid, base = self.start(spec)
        result = workflows.optimize_layout(uid, base, passive_options=[{"R1": option()}], max_alternatives=2)
        best = result["alternatives"][0]
        self.assertTrue(best.get("package_changes"), result)
        self.assertEqual(best["summary"]["open_connections"], 0)
        self.assertEqual(workflows.resume_project(uid)["revision"], base)
        workflows.optimize_layout(uid, base, select_revision=best["revision"])
        with projects.open_project(uid) as p:
            original, selected = p.candidate(base), p.candidate(p.head)
            self.assertNotIn(b"TEST-SMALL", original.read_artifact("board"))
            for kind, tag in (("board", "element"), ("schematic", "part")):
                element = ET.fromstring(selected.read_artifact(kind)).find(f".//{tag}[@name='R1']")
                self.assertEqual(element.find("attribute[@name='MPN']").get("value"), "TEST-SMALL")
                self.assertEqual(element.get("value"), "330R")
                self.assertEqual(element.find("attribute[@name='JLCPCB']").get("value"), "C123456")
