from copy import deepcopy
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from fusion_offline.edit_obstacles import obstructed_runs
from fusion_offline.eagle import UnverifiedGeometry
from test_placement_check import board, el


class EditObstacleTest(unittest.TestCase):
    def test_blind_via_during_unrelated_pad_move(self):
        source = self.fixture()
        ET.SubElement(source.find(".//designrules"), "param", name="layerSetup", value="(1*2+15*16)")
        ET.SubElement(source.find(".//signal[@name='A']"), "via", x="6", y="7", drill="0.3", extent="1-2")
        from fusion_offline.stitch import board_obstacles
        vias = [obs for obs in board_obstacles(source)[0] if obs.is_via]
        self.assertEqual(set().union(*(obs.layers for obs in vias)), {1, 2})
        edited = deepcopy(source)
        edited.find(".//element").set("x", "26")
        self.assertEqual(obstructed_runs(source, edited), {})

    def fixture(self):
        root = board(el("R1", 25, 25), {"A": [], "B": [("R1", "1"), ("R1", "2")]},
                     rules='<param name="mdWireWire" value="0.2mm"/><param name="mdWirePad" value="0.2mm"/>')
        signal = root.find(".//signal[@name='A']")
        ET.SubElement(signal, "wire", x1="5", y1="10", x2="20", y2="10", width="0.3", layer="1")
        return root

    def test_moved_or_expanded_pad_blocks_existing_trace(self):
        for expanded in (False, True):
            with self.subTest(expanded=expanded):
                source = self.fixture()
                original = source.find(".//element[@name='R1']")
                original.set("x", "12")
                original.set("y", "12")
                edited = deepcopy(source)
                if expanded:
                    edited.find(".//package[@name='RES_0402']/smd").set("dy", "5")
                else:
                    edited.find(".//element[@name='R1']").set("y", "10")
                runs = obstructed_runs(source, edited)
                self.assertEqual(list(runs), ["A"])
                self.assertIs(runs["A"][0], edited.find(".//signal[@name='A']/wire"))

    def test_new_keepout_or_outline_intersection_is_detected(self):
        source = self.fixture()
        for kind in ("keepout", "outline"):
            with self.subTest(kind=kind):
                edited = deepcopy(source)
                if kind == "keepout":
                    ET.SubElement(edited.find(".//board/plain"), "rectangle", x1="10", y1="9", x2="12", y2="11", layer="41")
                else:
                    for wire in edited.findall(".//board/plain/wire[@layer='20']"):
                        for axis in ("x1", "x2"):
                            if wire.get(axis) == "40":
                                wire.set(axis, "15")
                self.assertEqual(list(obstructed_runs(source, edited)), ["A"])

    def test_preexisting_violation_is_not_repaired_by_unrelated_edit(self):
        source = self.fixture()
        ET.SubElement(source.find(".//board/plain"), "rectangle", x1="10", y1="9", x2="12", y2="11", layer="41")
        edited = deepcopy(source)
        edited.find(".//element[@name='R1']").set("x", "26")
        self.assertEqual(obstructed_runs(source, edited), {})

    def test_new_wire_is_checked_against_existing_obstacles(self):
        source = self.fixture()
        ET.SubElement(source.find(".//board/plain"), "rectangle", x1="10", y1="20", x2="12", y2="22", layer="41")
        edited = deepcopy(source)
        signal = edited.find(".//signal[@name='A']")
        wire = ET.SubElement(signal, "wire", x1="5", y1="21", x2="20", y2="21", width="0.3", layer="1")
        self.assertEqual(obstructed_runs(source, edited), {"A": [wire]})

    def test_obstructed_via_or_locked_trace_fails_explicitly(self):
        for kind in ("via", "locked"):
            with self.subTest(kind=kind):
                source = self.fixture()
                if kind == "via":
                    ET.SubElement(source.find(".//signal[@name='A']"), "via", x="30", y="10", drill="0.3", diameter="0.6", extent="1-16")
                    x = "30"
                else:
                    source.find(".//signal[@name='A']/wire").set("locked", "yes")
                    x = "10"
                edited = deepcopy(source)
                ET.SubElement(edited.find(".//board/plain"), "circle", x=x, y="10", radius="0.6", width="0", layer="41")
                with self.assertRaises(UnverifiedGeometry):
                    obstructed_runs(source, edited)

    def test_curved_geometry_after_an_edit_is_unverified(self):
        source = self.fixture()
        source.find(".//signal[@name='A']/wire").set("curve", "90")
        edited = deepcopy(source)
        edited.find(".//element[@name='R1']").attrib.update(x="12", y="10")
        with self.assertRaises(UnverifiedGeometry):
            obstructed_runs(source, edited)

    def test_remote_curved_trace_does_not_block_unrelated_edit(self):
        source = self.fixture()
        source.find(".//signal[@name='A']/wire").set("curve", "90")
        edited = deepcopy(source)
        edited.find(".//element[@name='R1']").set("x", "26")
        self.assertEqual(obstructed_runs(source, edited), {})

    def test_directional_class_clearance_and_smd_spacing_are_enforced(self):
        for rule in ("class", "smd"):
            with self.subTest(rule=rule):
                source = self.fixture()
                if rule == "class":
                    classes = ET.SubElement(source.find(".//board"), "classes")
                    first = ET.SubElement(classes, "class", number="1", name="a", width="0", drill="0")
                    ET.SubElement(first, "clearance", **{"class": "2", "value": "2"})
                    ET.SubElement(classes, "class", number="2", name="b", width="0", drill="0")
                    source.find(".//signal[@name='A']").set("class", "2")
                    source.find(".//signal[@name='B']").set("class", "1")
                else:
                    ET.SubElement(source.find(".//board/designrules"), "param", name="mdWireSmd", value="2mm")
                edited = deepcopy(source)
                edited.find(".//element[@name='R1']").attrib.update(x="12", y="12")
                self.assertEqual(list(obstructed_runs(source, edited)), ["A"])

    def test_native_stitch_via_obstruction_is_explicit(self):
        source = self.fixture()
        signal = source.find(".//signal[@name='A']")
        signal.append(ET.fromstring('''<viastitch stitchType="Area" offset="0" spacing="1000000" staggered="no">
          <template><via x="0" y="0" extent="1-16" drill="0.3" diameter="0.6"/></template>
          <stitchwires/><vias><pos x="30" y="10"/></vias></viastitch>'''))
        edited = deepcopy(source)
        ET.SubElement(edited.find(".//board/plain"), "circle", x="30", y="10", radius="0.6", width="0", layer="43")
        with self.assertRaisesRegex(UnverifiedGeometry, "via"):
            obstructed_runs(source, edited)

    def test_rule_expanded_auto_via_is_compared_using_old_diameter(self):
        source = self.fixture()
        ET.SubElement(source.find(".//signal[@name='A']"), "via", x="30", y="10", drill="0.3", extent="1-16")
        ET.SubElement(source.find(".//board/plain"), "circle", x="30.7", y="10", radius="0.1", width="0", layer="41")
        edited = deepcopy(source)
        ET.SubElement(edited.find(".//board/designrules"), "param", name="rvViaOuter", value="3")
        with self.assertRaisesRegex(UnverifiedGeometry, "via"):
            obstructed_runs(source, edited)

    def test_local_edit_checks_nearby_shapes_on_a_large_board(self):
        from fusion_offline import edit_obstacles

        source = board("", {})
        signals = source.find(".//board/signals")
        for i in range(40):
            for j in range(40):
                signal = ET.SubElement(signals, "signal", name=f"N{i}_{j}")
                x, y = .5 + i * .95, .5 + j * .95
                ET.SubElement(signal, "wire", x1=str(x), y1=str(y), x2=str(x + .4), y2=str(y), width="0.1", layer="1")
        edited = deepcopy(source)
        ET.SubElement(edited.find(".//board/plain"), "circle", x=".7", y=".5", radius=".15", width="0", layer="41")
        with mock.patch.object(edit_obstacles, "_clearance", wraps=edit_obstacles._clearance) as clearance:
            self.assertEqual(list(obstructed_runs(source, edited)), ["N0_0"])
        self.assertLess(clearance.call_count, 150_000)

    def test_spatial_index_handles_oversized_shapes_and_queries(self):
        from fusion_offline.edit_obstacles import _Spatial

        huge, small = object(), object()
        index = _Spatial([(huge, (-1000, -1000, 1000, 1000)), (small, (0, 0, 1, 1))])
        self.assertEqual(set(index.near((0, 0, 1, 1), 0)), {huge, small})
        self.assertEqual(set(index.near((-2000, -2000, 2000, 2000), 0)), {huge, small})
