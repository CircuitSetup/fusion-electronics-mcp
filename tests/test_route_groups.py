"""Measure the parallel run that survives smoothing and serialization."""

import unittest
import xml.etree.ElementTree as ET

from fusion_offline.route_all import Conn, route_all
from fusion_offline.edit_obstacles import obstructed_runs
from fusion_offline.router import _seg_dist
from fusion_offline.routing_budget import RoutingBudget
from test_routing_quality import stack


def fixture(name, neighbour, y=8, width=.2):
    root = stack("(1*16)")
    for part, x in zip(root.findall(".//element"), (5, 35)):
        part.attrib.update(x=str(x), y="10")
    root.find(".//signal[@name='S']").set("name", name)
    other = root.find(".//signal[@name='X']")
    other.set("name", neighbour)
    ET.SubElement(other, "wire", x1="8", y1=str(y), x2="32", y2=str(y), width=str(width), layer="1")
    return root


def route_run(root, policies=None, width=.2):
    name = root.find(".//signal").get("name")
    conn = Conn("run", name, (5, 10), (1,), (35, 10), (1,), width)
    result = route_all(root, [conn], budget=RoutingBudget(), step=.125, policies=policies)
    if result.failed:
        raise AssertionError(result.failed)
    wires = result.root.find(".//signal").findall("wire")
    return [(float(w.get("x1")), float(w.get("x2")), float(w.get("y1"))) for w in wires
            if w.get("layer") == "1" and float(w.get("y1")) == float(w.get("y2"))]


class RouteGroupsTest(unittest.TestCase):
    def test_diagonal_lane_stays_reachable_without_cutting_grid_corners(self):
        root = fixture("UART1_TX", "UART1_RX")
        for part, y in zip(root.findall(".//element"), (4, 17)):
            part.attrib.update(x=str(y + 1), y=str(y))
        root.find(".//signal[@name='UART1_RX']/wire").attrib.update(x1="5", y1="2.6", x2="18", y2="15.6")
        c = Conn("tx", "UART1_TX", (5, 4), (1,), (18, 17), (1,), .2)
        result = route_all(root, [c], budget=RoutingBudget())
        self.assertFalse(result.failed)
        self.assertFalse(obstructed_runs(root, result.root, nets={c.net}))
        (layer, pts), = result.routes[c.id].legs
        self.assertEqual(layer, 1)
        for x in (7, 11, 15):
            distance = min(_seg_dist(x, x - 2.4, (*a, *b)) for a, b in zip(pts, pts[1:]))
            self.assertGreaterEqual(distance, .4)
            self.assertLessEqual(distance, .58)

    def test_five_pin_headers_share_one_compact_run_at_standard_pitch(self):
        root = stack("(1*16)")
        root.find(".//signals").clear()
        for part, x in zip(root.findall(".//element"), (4, 36)):
            part.attrib.update(x=str(x), y="4")
        package = root.find(".//package")
        package.remove(package.find("smd"))
        conns = []
        for i in range(5):
            name = f"DATA{i}"
            ET.SubElement(package, "smd", name=str(i), x="0", y=str(2.54*i), dx=".6", dy=".6", layer="1")
            signal = ET.SubElement(root.find(".//signals"), "signal", name=name)
            for part in ("A", "B"):
                ET.SubElement(signal, "contactref", element=part, pad=str(i))
            y = round(4 + i * 2.54, 4)
            x1, x2 = (4, 36) if i % 2 else (36, 4)
            conns.append(Conn(name, name, (x1, y), (1,), (x2, y), (1,), .2))
        result = route_all(root, conns, budget=RoutingBudget())
        self.assertFalse(result.failed)
        self.assertFalse(obstructed_runs(root, result.root, nets=set(result.routes)))
        self.assertFalse(result.root.findall(".//via"))
        lanes = []
        for signal in result.root.findall(".//signal"):
            lane, = [w for w in signal.findall("wire") if abs(float(w.get("x1")) - float(w.get("x2"))) > 20]
            self.assertEqual(float(lane.get("y1")), float(lane.get("y2")))
            lanes.append(float(lane.get("y1")))
        for a, b in zip(lanes, lanes[1:]):
            self.assertGreaterEqual(b - a, .4 - 1e-6)
            self.assertLessEqual(b - a, .527 + 1e-6)

    def test_no_layer_changes_just_to_follow_an_existing_trace(self):
        root = fixture("DATA0", "DATA1", y=9.5)
        root.find(".//signal[@name='DATA1']/wire").attrib.update(layer="16", x1="3", x2="37")
        self.assertEqual(route_run(root), [(5, 35, 10)])

    def test_sensitive_class_keeps_custom_group_apart(self):
        root = fixture("DATA0", "DATA1")
        classes = ET.SubElement(root.find(".//board"), "classes")
        ET.SubElement(classes, "class", number="1", name="High_Speed")
        root.find(".//signal[@name='DATA1']").set("class", "1")
        self.assertEqual(route_run(root), [(5, 35, 10)])

    def test_two_shared_components_group_otherwise_unrelated_names(self):
        root = fixture("READY", "ACK")
        ET.SubElement(root.find(".//package"), "smd", name="2", x="0", y="-2", dx="1", dy="1", layer="1")
        for ref in ("A", "B"):
            ET.SubElement(root.find(".//signal[@name='ACK']"), "contactref", element=ref, pad="2")
        lanes = route_run(root)
        self.assertTrue(any(b - a >= 20 and 8.4 <= y <= 8.525 for a, b, y in lanes), lanes)

    def test_power_in_the_near_lane_leaves_the_far_lane_available(self):
        root = fixture("D0", "D1")
        power = ET.SubElement(root.find(".//signals"), "signal", name="VCC")
        ET.SubElement(power, "wire", x1="8", y1="9", x2="32", y2="9", width=".2", layer="1")
        lanes = route_run(root)
        self.assertTrue(any(b - a >= 20 and 7.475 <= y <= 7.6 for a, b, y in lanes), lanes)

    def test_bus_members_follow_the_existing_lane_after_smoothing(self):
        for name, neighbour in (("DATA0", "DATA1"), ("SPI2_MISO", "SPI2_MOSI"), ("SCL", "SDA")):
            with self.subTest(name=name):
                lanes = route_run(fixture(name, neighbour))
                # .2 mm trace, .2 mm neighbour, .2 mm edge gap plus at most one grid step.
                self.assertTrue(any(b - a >= 20 and 8.4 <= y <= 8.525 for a, b, y in lanes), lanes)

    def test_other_bus_instance_and_unrelated_copper_do_not_attract(self):
        for other in ("SPI1_MOSI", "DEBUG", "VCC", "USB_DP"):
            with self.subTest(other=other):
                self.assertEqual(route_run(fixture("SPI2_MISO", other)), [(5, 35, 10)])

    def test_explicit_group_follows_reverse_class_gap_and_respects_sensitive_flag(self):
        root = fixture("READY", "ACK")
        classes = ET.SubElement(root.find(".//board"), "classes")
        foreign = ET.SubElement(classes, "class", number="1", name="logic")
        ET.SubElement(foreign, "clearance", {"class": "0", "value": ".75"})
        root.find(".//signal[@name='ACK']").set("class", "1")
        policy = {n: {"route_group": "handshake"} for n in ("READY", "ACK")}
        lanes = route_run(root, policy)
        self.assertTrue(any(b - a >= 20 and 8.95 <= y <= 9.075 for a, b, y in lanes), lanes)
        policy["ACK"]["sensitive"] = True
        self.assertEqual(route_run(root, policy), [(5, 35, 10)])

    def test_power_and_high_speed_traces_leave_room_in_either_order(self):
        for name, other in (("USB_DP", "HOST_5V"), ("3V3", "ETH_TX_P"), ("CLK", "VIN")):
            with self.subTest(name=name):
                lanes = route_run(fixture(name, other, y=9.375, width=.4), width=.4)
                self.assertTrue(any(b - a >= 20 and y >= 10.375 for a, b, y in lanes), lanes)

    def test_related_connections_get_adjacent_turns_within_priority(self):
        root = stack("(1*16)")
        root.find(".//signals").clear()
        conns = []
        for i, net in enumerate(("D0", "OTHER", "D1")):
            ET.SubElement(root.find(".//signals"), "signal", name=net)
            y = (5, 15, 7)[i]
            conns.append(Conn(net, net, (5, y), (1,), (30 + i, y), (1,), .2))
        for budget in (None, RoutingBudget()):
            with self.subTest(budget=budget):
                result = route_all(root, conns, budget=budget, step=.125)
                self.assertFalse(result.failed)
                self.assertEqual(list(result.routes), ["D0", "D1", "OTHER"])
                self.assertFalse(any(r.vias for r in result.routes.values()))
                first = route_all(root, conns, budget=budget, priorities={"OTHER": 1}, step=.125)
                self.assertEqual(list(first.routes), ["OTHER", "D0", "D1"])
