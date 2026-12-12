"""Routing outcomes at the copper geometry boundary."""
import unittest
import xml.etree.ElementTree as ET

from fusion_offline import router as R
from fusion_offline.route_all import Conn, route_all
from fusion_offline.routing_budget import RoutingBudget
from test_routing_budgets import board, conn


def pour(root, name, layer, left=1, right=39, bottom=1, top=19, **attrs):
    signal = root.find(f".//signal[@name='{name}']")
    if signal is None:
        signal = ET.SubElement(root.find(".//signals"), "signal", name=name)
    polygon = ET.SubElement(signal, "polygon", layer=str(layer), width=".15", **attrs)
    for x, y in ((left, bottom), (right, bottom), (right, top), (left, top)):
        ET.SubElement(polygon, "vertex", x=str(x), y=str(y))


def stack(setup="(1*2*15*16)"):
    root = board()
    root.find(".//signal[@name='X']").remove(root.find(".//signal[@name='X']/wire"))
    ET.SubElement(root.find(".//designrules"), "param", name="layerSetup", value=setup)
    return root


class TraceQualityTest(unittest.TestCase):
    def test_smoothing_keeps_gentle_turns_on_both_sides_of_a_shortcut(self):
        grid = R.Grid(board(), "S", .25, None, .25, (5, 10))
        # Pass beneath the vertical wall ending at (20, 2).
        path = [(13, 9), (13, 4), (16, 1), (20, 1), (25, 6), (27, 6), (29, 8)]
        clean = R._smooth(grid, 1, path)
        self.assertEqual((clean[0], clean[-1]), (path[0], path[-1]))
        self.assertLess(len(clean), len(path))
        for a, b, c in zip(clean, clean[1:], clean[2:]):
            self.assertGreater((b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]), 0, clean)
        self.assertTrue(all(R._seg_clear(grid, 1, a, b) for a, b in zip(clean, clean[1:])))

    def test_no_width_steps_at_unobstructed_pads(self):
        root = stack("(1*16)")
        c = conn()
        c.width = 1.2
        result = route_all(root, [c], vias=False, budget=RoutingBudget())
        self.assertFalse(result.failed)
        wires = result.root.findall(".//signal[@name='S']/wire")
        self.assertEqual({float(w.get("width")) for w in wires}, {1.2})
        self.assertEqual(len(wires), 2)

    def test_wide_trunk_obeys_clearance_declared_by_foreign_class(self):
        root = stack("(1*16)")
        classes = ET.SubElement(root.find(".//board"), "classes")
        ET.SubElement(classes, "class", number="0", name="default", width=".4")
        power = ET.SubElement(classes, "class", number="1", name="power", width=".5")
        ET.SubElement(power, "clearance", **{"class": "0", "value": ".8"})
        signal = root.find(".//signal[@name='X']")
        signal.set("class", "1")
        ET.SubElement(signal, "wire", x1="14", y1="11", x2="25", y2="11", layer="1", width=".5")
        result = R.route(root, "S", (5, 10), (1,), (35, 10), (1,), width=.2, step=.125, vias=False)
        self.assertFalse(result.problems)
        for _, points, width in result.pieces(.2):
            self.assertEqual(width, .4)
            for a, b in zip(points, points[1:]):
                for x in (14, 20, 25):
                    self.assertGreaterEqual(R._seg_dist(x, 11, (*a, *b)), 1.25 - 1e-6)

    def test_full_width_cannot_clip_the_required_smd_gap(self):
        root = stack("(1*16)")
        ET.SubElement(root.find(".//designrules"), "param", name="mdWireSmd", value=".6mm")
        ET.SubElement(root.find(".//elements"), "element", name="C", library="L", package="P",
                      x="15", y="11.5")
        result = R.route(root, "S", (5, 10), (1,), (35, 10), (1,), width=1.2, vias=False, step=.125)
        self.assertFalse(result.problems)
        self.assertTrue(any(y <= 9.8 for _, pts in result.legs for x, y in pts))

    def test_unset_smd_via_rule_keeps_the_board_pad_via_gap(self):
        root = stack("(1*16)")
        ET.SubElement(root.find(".//designrules"), "param", name="mdPadVia", value=".75mm")
        grid = R.Grid(root, "S", .25, None, .25, (5.03, 10.07))
        self.assertTrue(grid.via_blocked[grid.ij(6.28, 10.07)])
        self.assertFalse(grid.via_blocked[grid.ij(6.78, 10.07)])

    def test_short_detour_stays_on_one_layer_on_a_fine_grid(self):
        root = board()
        root.find(".//signal[@name='X']/wire").attrib.update(y1="7", y2="13")
        c = conn()
        result = route_all(root, [c], step=.127, budget=RoutingBudget())
        self.assertFalse(result.failed)
        self.assertEqual(result.routes["s"].vias, [])
        self.assertLess(result.routes["s"].length_mm, 34)

    def test_less_flexible_route_gets_the_crossing_first(self):
        root = stack("(1*16)")
        # Placing X first blocks the only layer S can use, forcing a rip-up.
        across = Conn("a", "X", (20, .5), (1,), (20, 19.5), (1,))
        result = route_all(root, [across, conn()], step=.254, budget=RoutingBudget(),
                           policies={"S": {"allowed_layers": [1]}})
        self.assertFalse(result.failed)
        self.assertEqual(result.rips, 0)
        self.assertFalse(result.routes["s"].vias)
        self.assertEqual(len(result.routes["a"].vias), 2)


class PlanePlanningTest(unittest.TestCase):
    def test_stack_order_prefers_the_outer_layer_beside_ground(self):
        for setup, bottom, inner in (("(1*2*15*16)", 16, 15), ("(1*2*303*304)", 304, 303)):
            with self.subTest(setup=setup):
                root = stack(setup)
                pour(root, "3V3", 2)
                pour(root, "GND", inner)
                before = ET.tostring(root)
                # Through-hole endpoints have a choice. Only the outer layers can carry this signal.
                layers = (1, bottom)
                route = R.route(root, "S", (4, 8), layers, (36, 8), layers,
                                layers=layers, vias=False, step=.25)
                self.assertEqual(route.problems, [])
                self.assertEqual(route.legs, [(bottom, [(4, 8), (36, 8)])])
                self.assertEqual(ET.tostring(root), before)

    def test_reference_cutout_favors_the_other_continuous_plane(self):
        root = stack()
        pour(root, "GND", 2)
        pour(root, "GND", 2, left=17, right=21, pour="cutout")
        pour(root, "GND", 15)
        layers = (1, 16)
        route = R.route(root, "S", (4, 8), layers, (36, 8), layers, layers=layers, vias=False)
        self.assertFalse(route.problems)
        self.assertEqual({l for l, pts in route.legs}, {16})
        forced = R.route(root, "S", (4, 8), layers, (36, 8), layers, layers=(1,), vias=False)
        self.assertFalse(forced.problems)
        self.assertEqual({l for l, pts in forced.legs}, {1})

    def test_short_crossing_avoids_carving_a_ground_plane(self):
        root = stack()
        pour(root, "AGND", 2, left=17, right=23, bottom=5, top=11)
        route = R.route(root, "S", (4, 8), (2,), (36, 8), (2,), layers=(2,), vias=False, step=.25)
        self.assertFalse(route.problems)
        self.assertTrue(any(y <= 5 or y >= 11 for _, pts in route.legs for x, y in pts))
        self.assertLess(route.length_mm, 36)

    def test_outer_power_pour_blocks_through_vias_on_native_bottom_except_in_cutout(self):
        root = stack("(1*2*303*304)")
        pour(root, "VCC", 304)
        pour(root, "VCC", 304, left=15, right=25, bottom=5, top=15, pour="cutout")
        grid = R.Grid(root, "S", .25, .2, .25, (5, 10), layers=(1, 303))
        self.assertTrue(grid.via_blocked[grid.ij(8, 8)])
        self.assertFalse(grid.via_blocked[grid.ij(20, 10)])
        # Leave room for the entire via annulus and its clearance, including at a cutout edge.
        self.assertTrue(grid.via_blocked[grid.ij(15.25, 10)])
        self.assertTrue(grid.via_blocked[grid.ij(.75, 10)])

    def test_native_pour_contours_respect_holes_and_real_layer_ids(self):
        from test_pour_clearance import ring, v2
        root = stack("(1*2*303*304)")
        shape = ring(5, 4, 32, 16, "polygonoutlinesegments") + ring(14, 6, 21, 14, "polygonholesegments")
        signal = v2([shape], layer=304).find(".//signal")
        signal.set("name", "VCC")
        root.find(".//signals").append(signal)
        grid = R.Grid(root, "S", .25, .2, .25, (5, 10), layers=(1, 303))
        self.assertTrue(grid.via_blocked[grid.ij(10, 10)])
        self.assertFalse(grid.via_blocked[grid.ij(17, 10)])
