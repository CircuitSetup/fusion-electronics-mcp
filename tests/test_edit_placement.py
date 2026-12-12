import json
import math
import unittest
import xml.etree.ElementTree as ET

from fusion_offline.edit_placement import place_changed_parts
from fusion_offline import part_placement, placement_check
from test_placement_check import board, el, RULES


class EditPlacementTest(unittest.TestCase):
    def crowded_edge(self, grid):
        parts = el("U1", 6, 18, pkg="IC_A", extra=' locked="yes"')
        parts += "".join(el(f"R{i}", 16, 10 + i*3, pkg="RC") for i in range(1, 5))
        signals = {f"S{i}": [("U1", str(i)), (f"R{i}", "2")] for i in range(1, 5)}
        signals["VCC"] = [(f"R{i}", "1") for i in range(1, 5)]
        root = board(parts, signals, rules=RULES)
        ET.SubElement(root.find("drawing"), "grid", distance=str(grid), unitdist="mm")
        packages = root.find(".//packages")
        ic = ET.SubElement(packages, "package", name="IC_A")
        for i in range(1, 5):
            for pad, x in ((str(i), -2), (str(i+4), 2)):
                ET.SubElement(ic, "smd", name=pad, x=str(x), y=str(2.5-i), dx="0.8", dy="0.35", layer="1")
        res = ET.SubElement(packages, "package", name="RC")
        for i, x in (("1", "-.75"), ("2", ".75")):
            ET.SubElement(res, "smd", name=i, x=x, y="0", dx=".75", dy="1", layer="1")
        return root

    def test_crowded_row_spreads_in_pin_order_and_keeps_grid_where_possible(self):
        for pitch in (.25, 2.54):
            root = self.crowded_edge(pitch)
            refs = ["R1", "R2", "R3", "R4"]
            moves = place_changed_parts(root, [], automatic=refs)
            self.assertEqual(len(moves), 4)
            points = [tuple(float(root.find(f".//element[@name='{ref}']").get(k)) for k in "xy")
                      for ref in refs]
            self.assertTrue(all(0 < x < 2.6 for x, _ in points), points)
            self.assertTrue(all(1.49 < p[1] - q[1] <= 1.76 for p, q in zip(points, points[1:])), points)
            for move in moves:
                self.assertEqual(bool(move.get("off_grid_reason")), pitch == 2.54)
                if pitch == .25:
                    self.assertTrue(all(v * 4 == round(v * 4) for v in move["to"]))
                part_placement.plan(root, move["ref"], move["to"], exact=True)
            self.assertEqual(place_changed_parts(root, [], automatic=refs[::-1]), [])

    def test_row_cannot_block_escape_lane_for_adjacent_ground_via(self):
        from fusion_offline.edit_placement import _blocks_escape
        root = self.crowded_edge(.25)
        root.find(".//signal[@name='S2']").set("name", "GND")
        pin = next(p for p in placement_check.pads(root) if p.ref == "U1" and p.name == "2")
        element = root.find(".//element[@name='R1']")
        element.attrib.update(x="1.75", y=str(pin.y+.95))
        self.assertTrue(_blocks_escape(root, ["R1"], [pin], (-1, 0)))
        element.set("y", str(pin.y+1.5))
        self.assertFalse(_blocks_escape(root, ["R1"], [pin], (-1, 0)))

    def test_resistor_between_adjacent_ic_pins_spans_both_in_order(self):
        from test_offline import ClusterPlaceTest

        root = ET.fromstring(ClusterPlaceTest.BOARD)
        link = root.find(".//signal[@name='VCC']")
        link.set("name", "SENSE")
        link.find("contactref[@element='U1']").set("pad", "2")
        place_changed_parts(root, ["R1"])
        pads = {(p.ref, p.name): p for p in placement_check.pads(root)}
        upper, lower = pads["R1", "2"], pads["R1", "1"]
        self.assertEqual(upper.x, lower.x)
        self.assertLess(upper.x, 18)
        self.assertGreater(upper.y, lower.y)
        self.assertAlmostEqual((upper.y + lower.y) / 2, 15)

    def test_pullups_follow_ic_pin_order_instead_of_the_shared_rail(self):
        from test_offline import ClusterPlaceTest

        for mirror in ("", "M"):
            with self.subTest(mirror=mirror):
                root = ET.fromstring(ClusterPlaceTest.BOARD)
                for element in root.findall(".//element"):
                    element.set("rot", mirror + "R0")
                ET.SubElement(root.find(".//elements"), "element", name="R2", library="L",
                              package="R", x="33", y="24", rot=mirror + "R90")
                net = ET.SubElement(root.find(".//signals"), "signal", name="EN")
                ET.SubElement(net, "contactref", element="U1", pad="2")
                ET.SubElement(net, "contactref", element="R2", pad="1")
                ET.SubElement(root.find(".//signal[@name='VCC']"), "contactref", element="R2", pad="2")
                moves = place_changed_parts(root, ["R2", "R1"])
                self.assertEqual(len(moves), 2)
                pads = {(p.ref, p.name): p for p in placement_check.pads(root)}
                for ref, pin, near, far in (("R1", "1", "2", "1"), ("R2", "2", "1", "2")):
                    ic, signal, rail = pads["U1", pin], pads[ref, near], pads[ref, far]
                    self.assertAlmostEqual(signal.y, ic.y)
                    self.assertAlmostEqual(rail.y, ic.y)
                    self.assertTrue(0 < (signal.x - ic.x) * (1 if mirror else -1) < 3.5)
                    self.assertGreater((rail.x - signal.x) * (1 if mirror else -1), 0)
                self.assertAlmostEqual(pads["R1", "2"].x, pads["R2", "1"].x)
                self.assertEqual(place_changed_parts(root, ["R1", "R2"]), [])

    def test_bypass_caps_stay_with_their_own_ic_and_use_distinct_supply_pins(self):
        elements = el("U1", 10, 10, "", "IC4") + el("U2", 31, 10, "", "IC4")
        elements += el("C1", 31, 24) + el("C2", 31, 27)
        root = board(elements, {
            "3V3": [(ref, pin) for ref in ("U1", "U2") for pin in ("1", "2")] +
                   [("C1", "1"), ("C2", "1")],
            "GND": [(ref, pin) for ref in ("U1", "U2") for pin in ("3", "4")] +
                   [("C1", "2"), ("C2", "2")],
        }, rules=RULES)
        package = ET.SubElement(root.find(".//packages"), "package", name="IC4")
        # The supply and return pairs are on the left edge, one pin pitch apart.
        for number, (x, y) in enumerate(((-2, 1.5), (-2, -1.5), (-2, -.5), (-2, .5), (2, 0)), 1):
            ET.SubElement(package, "smd", name=str(number), x=str(x), y=str(y), dx="0.5", dy="0.5", layer="1")
        moves = place_changed_parts(root, ["C1", "C2"])
        self.assertEqual(len(moves), 2)
        pads = [p for p in placement_check.pads(root) if p.ref in ("C1", "C2") and p.name == "1"]
        self.assertEqual(sorted(p.y for p in pads), [8.5, 11.5])
        self.assertTrue(all(26 <= p.x < 29 for p in pads))
        returns = [p for p in placement_check.pads(root) if p.ref in ("C1", "C2") and p.name == "2"]
        self.assertEqual(sorted(p.y for p in returns), [9.5, 10.5])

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

    def test_existing_native_bottom_route_keeps_mirrored_passive_fixed(self):
        root = self.fixture("MR0")
        ET.SubElement(root.find(".//designrules"), "param", name="layerSetup", value="(1*2*303*304)")
        ET.SubElement(root.find(".//signal"), "wire", x1="25.5", y1="25", x2="28", y2="25",
                      width=".25", layer="304")
        before = ET.tostring(root)
        self.assertEqual(place_changed_parts(root, ["R1"]), [])
        self.assertEqual(ET.tostring(root), before)

    def test_capacitor_by_backside_ic_stays_near_that_ic_on_a_shared_rail(self):
        from test_edit_placement_layers import fixture, distance

        root = fixture(el("U1", 10, 10, "MR0", "IC4") + el("U2", 31, 10, "", "IC4")
                       + el("C1", 11, 15), {"VDD": [("U1", "1"), ("U2", "1"), ("C1", "1")],
                                             "GND": [("U1", "2"), ("U2", "2"), ("C1", "2")]})
        place_changed_parts(root, ["C1"])
        self.assertLess(distance(root, ("C1", "1"), ("U1", "1")), 3)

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
