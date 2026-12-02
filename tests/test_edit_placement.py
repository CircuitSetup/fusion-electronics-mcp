import json
import math
import unittest
import xml.etree.ElementTree as ET

from fusion_offline.edit_placement import place_changed_parts
from fusion_offline import part_placement, placement_check
from test_placement_check import board, el, RULES


class EditPlacementTest(unittest.TestCase):
    def fixture(self, rotation="R90", extra=""):
        return board(el("J1", 8, 10, "", "HDR1") + el("R1", 25, 25, rotation, extra=extra),
                     {"SIGNAL": [("J1", "1"), ("R1", "1")]}, rules=RULES)

    def test_connects_selected_passive_near_its_actual_pin(self):
        root = self.fixture()
        anchor = ET.tostring(root.find("./drawing/board/elements/element[@name='J1']"))
        moves = place_changed_parts(root, ["R1"])
        self.assertEqual(len(moves), 1)
        self.assertLess(moves[0]["pad_distance_after_mm"], 3)
        self.assertLess(moves[0]["pad_distance_after_mm"], moves[0]["pad_distance_before_mm"])
        self.assertEqual(ET.tostring(root.find("./drawing/board/elements/element[@name='J1']")), anchor)
        part_placement.plan(root, "R1", moves[0]["to"], exact=True)
        json.dumps(moves)

    def test_fixed_locked_and_routed_parts_keep_their_pose(self):
        for mode in ("fixed", "locked", "routed"):
            with self.subTest(mode=mode):
                root = self.fixture()
                element = root.find("./drawing/board/elements/element[@name='R1']")
                if mode == "locked":
                    element.set("locked", "yes")
                if mode == "routed":
                    pad = next(p for p in placement_check.pads(root) if p.ref == "R1" and p.name == "1")
                    ET.SubElement(root.find("./drawing/board/signals/signal"), "wire",
                                  x1=str(pad.x), y1=str(pad.y), x2=str(pad.x + 1), y2=str(pad.y),
                                  width="0.2", layer="1")
                before = ET.tostring(root)
                self.assertEqual(place_changed_parts(root, ["R1"], fixed=["R1"] if mode == "fixed" else []), [])
                self.assertEqual(ET.tostring(root), before)

    def test_mirrored_part_and_smashed_attributes_follow_rigid_move(self):
        attrs = '<attribute name="NAME" x="26" y="25" rot="MR90" size="0.5" layer="26"/>'
        root = self.fixture("MR90", attrs)
        moves = place_changed_parts(root, ["R1"])
        self.assertTrue(moves[0]["bottom"])
        element = root.find("./drawing/board/elements/element[@name='R1']")
        label = element.find("attribute")
        self.assertTrue(element.get("rot").startswith("M"))
        self.assertAlmostEqual(math.dist((float(element.get("x")), float(element.get("y"))),
                                         (float(label.get("x")), float(label.get("y")))), 1, places=3)
        self.assertEqual(label.get("layer"), "26")

    def test_already_close_part_and_unconnected_part_stay_put(self):
        root = self.fixture()
        place_changed_parts(root, ["R1"])
        before = ET.tostring(root)
        self.assertEqual(place_changed_parts(root, ["R1"]), [])
        self.assertEqual(ET.tostring(root), before)
        isolated = board(el("R1", 20, 20))
        self.assertEqual(place_changed_parts(isolated, ["R1"]), [])

    def test_unknown_part_refused(self):
        with self.assertRaises(ValueError):
            place_changed_parts(self.fixture(), ["R99"])

    def test_decoupler_follows_nearest_ic_supply_pad(self):
        root = board(el("J1", 22, 20, "", "HDR1") + el("U1", 10, 10, "", "IC4")
                     + el("C1", 25, 25), {"VCC": [("J1", "1"), ("U1", "1"), ("C1", "1")],
                                          "GND": [("C1", "2")]}, rules=RULES)
        packages = root.find("./drawing/board/libraries/library/packages")
        package = ET.SubElement(packages, "package", name="IC4")
        for number, (x, y) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1)), 1):
            ET.SubElement(package, "smd", name=str(number), x=str(x), y=str(y), dx="0.5", dy="0.5", layer="1")
        moves = place_changed_parts(root, ["C1"])
        self.assertEqual(len(moves), 1)
        pads = placement_check.pads(root)
        capacitor = next(p for p in pads if p.ref == "C1" and p.name == "1")
        ic = next(p for p in pads if p.ref == "U1" and p.name == "1")
        self.assertLess(math.dist((capacitor.x, capacitor.y), (ic.x, ic.y)), 3)

    def test_candidates_respect_nonrectangular_board_outline(self):
        root = self.fixture()
        plain = root.find("./drawing/board/plain")
        plain[:] = []
        vertices = [(0, 0), (40, 0), (40, 40), (20, 40), (20, 15), (0, 15)]
        for a, b in zip(vertices, vertices[1:] + vertices[:1]):
            ET.SubElement(plain, "wire", x1=str(a[0]), y1=str(a[1]), x2=str(b[0]), y2=str(b[1]), width="0", layer="20")
        moves = place_changed_parts(root, ["R1"])
        self.assertTrue(moves)
        part_placement.plan(root, "R1", moves[0]["to"], exact=True)
