import math
import unittest
import xml.etree.ElementTree as ET

from fusion_offline import placement_check
from fusion_offline.edit_placement import place_changed_parts
from test_placement_check import RULES, board, el


def fixture(elements, signals):
    root = board(elements, signals, rules=RULES)
    packages = root.find("./drawing/board/libraries/library/packages")
    package = ET.SubElement(packages, "package", name="IC4")
    for number, (x, y) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1)), 1):
        ET.SubElement(package, "smd", name=str(number), x=str(x), y=str(y), dx=".5", dy=".5", layer="1")
    return root


def distance(root, first, second):
    pads = {(p.ref, p.name): p for p in placement_check.pads(root)}
    a, b = pads[first], pads[second]
    return math.dist((a.x, a.y), (b.x, b.y))


class PlacementLayerTests(unittest.TestCase):
    def test_ordinary_resistor_retains_shortest_combined_signal_ground_connection(self):
        root = fixture(el("J1", 8, 8, "", "HDR1") + el("J2", 22, 22, "", "HDR1")
                       + el("R1", 15, 15, "R45"),
                       {"S": [("J1", "1"), ("R1", "1")], "GND": [("J2", "1"), ("R1", "2")]})
        before = distance(root, ("R1", "1"), ("J1", "1")) + distance(root, ("R1", "2"), ("J2", "1"))
        moves = place_changed_parts(root, ["R1"])
        after = distance(root, ("R1", "1"), ("J1", "1")) + distance(root, ("R1", "2"), ("J2", "1"))
        self.assertLessEqual(after, before + .0001)
        self.assertEqual(moves, [])

    def test_decoupler_prefers_an_ic_over_a_closer_multipin_connector(self):
        root = fixture(el("J1", 25, 20, "", "IC4") + el("U1", 10, 10, "", "IC4") + el("C1", 25, 25),
                       {"VCC": [("J1", "1"), ("U1", "1"), ("C1", "1")],
                        "GND": [("J1", "2"), ("U1", "2"), ("C1", "2")]})
        moves = place_changed_parts(root, ["C1"])
        self.assertTrue(moves)
        self.assertLess(distance(root, ("C1", "1"), ("U1", "1")), 3)
        self.assertGreater(distance(root, ("C1", "1"), ("J1", "1")), 5)

    def test_two_ics_keep_both_capacitor_connections_at_the_same_ic(self):
        root = fixture(el("U1", 10, 10, "", "IC4") + el("U2", 28, 10, "", "IC4") + el("C1", 25, 25),
                       {"VCC": [("U1", "1"), ("U2", "1"), ("C1", "1")],
                        "GND": [("U1", "2"), ("U2", "2"), ("C1", "2")]})
        moves = place_changed_parts(root, ["C1"])
        self.assertTrue(moves)
        supply = distance(root, ("C1", "1"), ("U2", "1"))
        ground = distance(root, ("C1", "2"), ("U2", "2"))
        self.assertLess(supply + ground, 5)
        self.assertAlmostEqual(moves[0]["pad_distance_after_mm"], supply + ground, places=3)

    def test_equal_length_connection_prefers_same_side_ic(self):
        root = fixture(el("U1", 10, 10, "R0", "IC4") + el("U2", 30, 10, "MR0", "IC4") + el("R1", 20, 25),
                       {"S": [("U1", "1"), ("U2", "2"), ("R1", "1")]})
        moves = place_changed_parts(root, ["R1"])
        self.assertTrue(moves)
        self.assertLess(distance(root, ("R1", "1"), ("U1", "1")), 3)
        self.assertGreater(distance(root, ("R1", "1"), ("U2", "2")), 10)

    def test_side_penalty_is_separate_from_reported_physical_distance(self):
        root = fixture(el("U1", 10, 10, "MR0", "IC4") + el("R1", 25, 25),
                       {"S": [("U1", "1"), ("R1", "1")]})
        before = distance(root, ("R1", "1"), ("U1", "1"))
        moves = place_changed_parts(root, ["R1"])
        self.assertTrue(moves)
        self.assertAlmostEqual(moves[0]["pad_distance_before_mm"], before, places=3)
        self.assertAlmostEqual(moves[0]["pad_distance_after_mm"], distance(root, ("R1", "1"), ("U1", "1")), places=3)
        self.assertAlmostEqual(moves[0]["placement_score_after"] - moves[0]["pad_distance_after_mm"], 3, places=3)

    def test_supply_and_ground_loop_orients_decoupler_toward_both_pins(self):
        root = fixture(el("U1", 10, 10, "", "IC4") + el("C1", 25, 25, "R90"),
                       {"VCC": [("U1", "1"), ("C1", "1")], "GND": [("U1", "2"), ("C1", "2")]})
        moves = place_changed_parts(root, ["C1"])
        self.assertTrue(moves)
        self.assertLess(distance(root, ("C1", "1"), ("U1", "1")), 3)
        self.assertLess(distance(root, ("C1", "2"), ("U1", "2")), 3)
