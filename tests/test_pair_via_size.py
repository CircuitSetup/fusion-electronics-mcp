import unittest
import xml.etree.ElementTree as ET

from test_route_pair import board, plan


class PairViaSizeTest(unittest.TestCase):
    def test_pair_obeys_larger_drill_on_negative_member(self):
        root = board(classes='<class number="1" name="HS" drill=".45"/>')
        root.find(".//signal[@name='DN']").set("class", "1")
        root.find(".//param[@name='rlMinViaOuter']").set("value", ".2mm")
        result = plan(root, layer_changes=[{"at": [7, 0]}, {"at": [13, 0]}])
        self.assertTrue(result["ok"], result["conflicts"])
        self.assertEqual(result["via_drill_mm"], .45)
        self.assertEqual(result["via_diameter_mm"], .85)

    def test_auto_rejects_insufficient_restring_instead_of_forcing_a_land(self):
        root = board()
        ET.SubElement(root.find(".//designrules"), "param", name="rlMaxViaOuter", value=".08mm")
        with self.assertRaisesRegex(ValueError, "via copper"):
            plan(root, layer_changes=[{"at": [7, 0]}, {"at": [13, 0]}])

    def test_pair_uses_board_via_diameter_for_spacing_and_writes(self):
        root = board()
        rules = root.find("./drawing/board/designrules")
        ET.SubElement(rules, "param", name="rlMinViaOuter", value="8mil")
        changes = [{"at": [7, 0]}, {"at": [13, 0]}]
        result = plan(root, layer_changes=changes)
        self.assertTrue(result["ok"], result["conflicts"])
        self.assertEqual(result["via_diameter_mm"], 0.7064)
        self.assertEqual(result["rules"]["via_pair_spacing_mm"], 0.8564)
        with self.assertRaisesRegex(ValueError, "via diameter.*0.7064"):
            plan(root, layer_changes=changes, via_diameter=0.6)
        self.assertTrue(plan(root, via_diameter=0.6)["ok"])

    def test_pair_sizes_default_drill_and_rejects_explicit_drill_below_board_minimum(self):
        root = board()
        rules = root.find("./drawing/board/designrules")
        ET.SubElement(rules, "param", name="msDrill", value="0.35mm")
        ET.SubElement(rules, "param", name="rlMinViaOuter", value="0.175mm")
        changes = [{"at": [7, 0]}, {"at": [13, 0]}]
        self.assertEqual(plan(root, layer_changes=changes)["via_drill_mm"], .35)
        with self.assertRaisesRegex(ValueError, "via drill.*0.35"):
            plan(root, layer_changes=changes, via_drill=.3)
        self.assertTrue(plan(root, layer_changes=changes, via_drill=0.35)["ok"])
        self.assertTrue(plan(root)["ok"])

    def test_route_pair_writes_auto_and_the_planned_drill(self):
        from unittest import mock

        from fusion_mcp import server
        from fusion_mcp.session import Snapshot

        root = board()
        rules = root.find("./drawing/board/designrules")
        ET.SubElement(rules, "param", name="rlMinViaOuter", value="8mil")
        snap = Snapshot(board_xml=ET.tostring(root))
        with (
            mock.patch.object(server, "_snap", return_value=snap),
            mock.patch.object(server, "_v2_rules", return_value=(None, "offline fixture")),
            mock.patch.object(server, "_layer_depths", return_value=({1: 0.0, 16: 1.6}, "test")),
            mock.patch.object(server, "_write_layer", side_effect={"top": 1, "bottom": 16}.__getitem__),
            mock.patch.object(server.session, "require_design", return_value="test"),
            mock.patch.object(server.session, "verified_write", return_value=(None, "test")) as write,
        ):
            result = server.route_pair(
                "DP", "DN", [[1, 0], [19, 0]], 0.2, 0.3,
                layer_changes=[{"at": [7, 0]}, {"at": [13, 0]}],
            )
        self.assertTrue(result["written"], result)
        write.assert_called_once()
        commands = write.call_args.args[1]
        self.assertEqual(commands.count(" auto round "), 4)
        self.assertEqual(commands.count("CHANGE DRILL 0.3;"), 4)
