import unittest
import xml.etree.ElementTree as ET

from fusion_offline.edit_router import route_edit_connection
from fusion_offline.route_all import Conn
from test_routing_budgets import board, conn


class EditRouterTests(unittest.TestCase):
    def parallel_board(self):
        root = board()
        wire = root.find(".//signal[@name='X']/wire")
        wire.attrib.update(x1="1", y1="10.5", x2="39", y2="10.5", width="0.5", custom="retained")
        return root

    def test_parallel_trace_nudge_beats_bent_detour(self):
        root = self.parallel_board()
        original = ET.tostring(root)
        routed, decision = route_edit_connection(root, conn(goal=(35.11, 10.07)), movable_nets={"X"}, policy={})
        self.assertEqual(decision["strategy"], "shove")
        self.assertEqual(decision["vias"], 0)
        self.assertEqual(ET.tostring(root), original)
        wires = routed.findall(".//signal[@name='X']/wire")
        self.assertEqual(len(wires), 3)
        self.assertTrue(all(w.get("width") == "0.5" and w.get("custom") == "retained" for w in wires))
        self.assertEqual((wires[0].get("x1"), wires[0].get("y1")), ("1.0", "10.5"))
        self.assertEqual((wires[-1].get("x2"), wires[-1].get("y2")), ("39.0", "10.5"))

    def test_protected_copper_forces_via_or_detour(self):
        root = board(wall=True)
        original_wire = dict(root.find(".//signal[@name='X']/wire").attrib)
        routed, decision = route_edit_connection(root, conn(), movable_nets=set(), policy={})
        self.assertEqual(decision["strategy"], "vias")
        self.assertEqual(decision["vias"], 2)
        self.assertEqual(routed.find(".//signal[@name='X']/wire").attrib, original_wire)

    def test_small_same_layer_detour_keeps_a_movable_neighbor_in_place(self):
        root = self.parallel_board()
        wire = root.find(".//signal[@name='X']/wire")
        wire.attrib.update(x1="8", x2="32")
        connection = conn(goal=(35.11, 10.07))
        routed, choice = route_edit_connection(root, connection, movable_nets={"X"}, policy={})
        self.assertEqual((choice["strategy"], choice["vias"], choice["bends"]), ("detour", 0, 2))
        self.assertLess(choice["length_mm"], 30.4)
        self.assertEqual(routed.find(".//signal[@name='X']/wire").attrib, wire.attrib)

    def test_a_45_degree_neighbor_can_shift_using_clean_corners(self):
        from fusion_offline.edit_router import _eligible, _points, _shove
        from fusion_offline.router import _octi
        root = self.parallel_board()
        signals = root.findall(".//board/signals/signal")
        neighbor = next(s for s in signals if s.get("name") == "X")
        wire = neighbor.find("wire")
        wire.attrib.update(x1="8", y1="4", x2="16", y2="12")
        self.assertTrue(_eligible(root, neighbor, wire))
        shifted, _, _ = _shove(root, signals.index(neighbor), 0, .5)
        legs = [_points(w) for w in shifted.findall(".//signal[@name='X']/wire")]
        self.assertTrue(all(_octi(a, b) for a, b in legs))
        self.assertEqual((legs[0][0], legs[-1][1]), ((8, 4), (16, 12)))

    def test_interior_tap_is_never_displaced(self):
        root = self.parallel_board()
        signal = root.find(".//signal[@name='X']")
        signal.find("wire").attrib.update(x1="10", x2="30")
        ET.SubElement(signal, "wire", x1="20", y1="10.5", x2="20", y2="15", width="0.5", layer="1")
        before = [dict(w.attrib) for w in signal.findall("wire")]
        routed, decision = route_edit_connection(root, conn(), movable_nets={"X"}, policy={})
        self.assertEqual(decision["moved_nets"], [])
        self.assertEqual([w.attrib for w in routed.findall(".//signal[@name='X']/wire")], before)

    def test_layer_policy_can_refuse_a_forced_via(self):
        root = board(wall=True)
        original = ET.tostring(root)
        with self.assertRaisesRegex(ValueError, "No safe route"):
            route_edit_connection(root, conn(), movable_nets=set(), policy={"allowed_layers": [1]})
        self.assertEqual(ET.tostring(root), original)

    def test_far_wires_do_not_consume_shove_attempts(self):
        root = self.parallel_board()
        signal = root.find(".//signal[@name='X']")
        remote = ET.Element("wire", x1="1", y1="2", x2="39", y2="2", width="0.5", layer="1")
        signal.insert(0, remote)
        routed, decision = route_edit_connection(root, conn(goal=(35.11, 10.07)), movable_nets={"X"}, policy={})
        self.assertEqual(decision["strategy"], "shove")
        self.assertIn(remote.attrib, [w.attrib for w in routed.findall(".//signal[@name='X']/wire")])
        self.assertFalse(any("mcp_conn" in node.attrib for node in routed.iter()))

    def test_keepout_blocks_the_nudge(self):
        root = self.parallel_board()
        root.find(".//signal[@name='X']/wire").attrib.update(x1="10", x2="30")
        keepout = ET.SubElement(root.find(".//plain"), "rectangle", x1="9", y1="11.2", x2="31", y2="12.5", layer="41")
        routed, decision = route_edit_connection(root, conn(), movable_nets={"X"}, policy={})
        self.assertEqual(decision["moved_nets"], [])
        self.assertIn(keepout.attrib, [n.attrib for n in routed.findall(".//rectangle")])

    def test_pairwise_class_gap_applies_in_both_directions(self):
        root = self.parallel_board()
        root.find(".//signal[@name='X']/wire").attrib.update(x1="10", x2="30")
        classes = ET.SubElement(root.find(".//board"), "classes")
        first = ET.SubElement(classes, "class", number="0", name="default", width="0", drill="0")
        second = ET.SubElement(classes, "class", number="1", name="isolated", width="0", drill="0")
        ET.SubElement(first, "clearance", {"class": "1", "value": "2"})
        root.find(".//signal[@name='S']").set("class", "1")
        routed, _ = route_edit_connection(root, conn(), movable_nets=set(), policy={"allowed_layers": [1]})
        ys = [float(w.get(axis)) for w in routed.findall(".//signal[@name='S']/wire") for axis in ("y1", "y2")]
        self.assertLess(min(ys), 8.5)

    def test_unrelated_class_gap_does_not_put_a_jog_in_the_repair(self):
        root = self.parallel_board()
        root.find(".//signal[@name='X']/wire").attrib.update(x1="10", x2="30", y1="11", y2="11")
        classes = ET.SubElement(root.find(".//board"), "classes")
        ET.SubElement(classes, "class", number="0", name="default")
        isolated = ET.SubElement(classes, "class", number="1", name="isolated")
        ET.SubElement(isolated, "clearance", {"class": "0", "value": "2"})
        _, decision = route_edit_connection(root, conn(goal=(35.11, 10.07)), movable_nets=set(),
                                            policy={"allowed_layers": [1]})
        self.assertEqual(decision["bends"], 0)

    def test_exact_terminal_does_not_stop_at_nearer_existing_copper(self):
        root = board()
        root.find(".//signal[@name='X']").remove(root.find(".//signal[@name='X']/wire"))
        signal = root.find(".//signal[@name='S']")
        ET.SubElement(signal, "wire", x1="5", y1="10", x2="30", y2="10", width=".25", layer="1")
        connection = Conn("terminal", "S", (20, 12), (1,), (25, 10), (1,))
        routed, decision = route_edit_connection(root, connection, movable_nets=set(), policy={}, join_existing=False)
        ends = [(float(w.get("x2")), float(w.get("y2"))) for w in routed.findall(".//signal[@name='S']/wire")]
        self.assertIn((25, 10), ends)
        self.assertEqual(decision["goal"], [25, 10])
