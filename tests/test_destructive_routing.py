"""Verified PCB edits using a disposable, in-memory board and undo history."""

from pathlib import Path
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from mcp.server.mcpserver.exceptions import ToolError

from fusion_mcp import server as S
from fusion_mcp.bridge import BridgeOpError
from fusion_mcp.session import Session
from test_move_parts import FakeFusion


class RoutingBridge(FakeFusion):
    def __init__(self, *, collateral=False, cutback="success"):
        root = ET.parse(Path(__file__).parent / "fixtures" / "mini.brd").getroot()
        # R1.1 joins a 10 mm trace with a branch halfway along it.
        root.find(".//element[@name='R1']").attrib.update(x="1.5", y="2")
        signal = root.find(".//signal[@name='D_P']")
        ET.SubElement(signal, "wire", x1="6", y1="2", x2="6", y2="4", width="0.2", layer="1")
        pour = ET.SubElement(signal, "polygon", layer="1", width="0.2")
        for x, y in (("1", "1"), ("4", "1"), ("4", "3"), ("1", "3")):
            ET.SubElement(pour, "vertex", x=x, y=y)
        super().__init__(root)
        self.confirmations = []
        self.collateral = collateral
        self.cutback = cutback

    def call(self, op, args=None, timeout=60, answers=None, forms=None):
        if op == "layers":
            return {"layers": [{"name": "Top", "number": 1, "visible": True, "used": True}]}
        if op == "design_rules":
            return {"xml": '<layerstackup><layerdef type="Signal" layer="1" name="Top"/>'
                           '<layerdef type="Signal" layer="304" name="Bottom"/></layerstackup>'}
        if op == "errors":
            return {"kind": "board", "count": 0, "errors": []}
        if op == "run":
            commands = args["commands"]
            if "DRC;" in commands:
                return {"raw": "", "messages": ["DRC: No errors."]}
            if any(verb in commands for verb in ("RIPUP", "DELETE", "WIRE 'D_P'")):
                self.ran.append(commands)
                self.undo.append(self.xml)
                self.confirmations.extend(answers or [])
                root = ET.fromstring(self.xml)
                signals = {node.get("name"): node for node in root.findall(".//signal")}
                if "RIPUP" in commands:
                    selected = signals if "RIPUP;" in commands or self.collateral else {"D_P": signals["D_P"]}
                    for signal in selected.values():
                        for node in list(signal):
                            if node.tag in ("wire", "via"):
                                signal.remove(node)
                else:
                    signal = signals["D_P"]
                    if "DELETE" in commands:
                        if self.cutback == "wrong pick":
                            signals["D_N"].remove(signals["D_N"].find("wire"))
                        else:
                            signal.remove(signal.find("wire[@x2='11']"))
                    if "WIRE 'D_P'" in commands and self.cutback in ("success", "wrong pick"):
                        ET.SubElement(signal, "wire", x1="1", y1="2", x2="6", y2="2", width="0.2", layer="1")
                    if self.cutback == "timeout" or ("DELETE" not in commands and self.cutback == "ignored"):
                        self.xml = ET.tostring(root)
                        raise BridgeOpError("timeout", "timed out while running")
                self.xml = ET.tostring(root)
                return {"raw": ""}
        return super().call(op, args, timeout, answers, forms)


class RoutingScopeTest(unittest.TestCase):
    def test_empty_rip_up_never_dispatches(self):
        bridge = RoutingBridge()
        with patch.object(S, "session", Session(bridge)):
            for arguments in ({}, {"nets": []}, {"nets": ["ABSENT"]}):
                with self.subTest(arguments=arguments), self.assertRaises(ToolError):
                    S.rip_up(**arguments)
        self.assertEqual(bridge.ran, [])

    def test_named_rip_up_rejects_collateral_copper_loss(self):
        bridge = RoutingBridge(collateral=True)
        before = bridge.xml
        with patch.object(S, "session", Session(bridge)):
            with self.assertRaisesRegex(ToolError, "unselected|outside"):
                S.rip_up(["D_P"])
        self.assertEqual(bridge.xml, before)
        self.assertEqual(bridge.confirmations, [])
        self.assertEqual(bridge.ran.count("UNDO;"), 1)

    def test_named_rip_up_leaves_other_routing_alone(self):
        bridge = RoutingBridge()
        before = ET.fromstring(bridge.xml).find(".//signal[@name='D_N']")
        with patch.object(S, "session", Session(bridge)):
            self.assertTrue(S.rip_up(["D_P"])["ok"])
        after = ET.fromstring(bridge.xml)
        self.assertEqual(ET.tostring(after.find(".//signal[@name='D_N']")), ET.tostring(before))
        self.assertIsNotNone(after.find(".//signal[@name='D_P']/polygon"))
        self.assertEqual(bridge.confirmations, [])

    def test_explicit_whole_board_rip_up(self):
        bridge = RoutingBridge()
        with patch.object(S, "session", Session(bridge)):
            self.assertTrue(S.rip_up(all_nets=True)["ok"])
        root = ET.fromstring(bridge.xml)
        self.assertEqual(bridge.confirmations, [(S.RIPUP_PROMPT, "Yes")])
        self.assertEqual(root.findall(".//signal/wire"), [])
        self.assertIsNotNone(root.find(".//signal/polygon"))

    def test_rip_up_refuses_a_selected_editable_via_stitch(self):
        bridge = RoutingBridge()
        root = ET.fromstring(bridge.xml)
        stitch = ET.SubElement(root.find(".//signal[@name='D_P']"), "viastitch", stitchType="Area")
        ET.SubElement(ET.SubElement(stitch, "template"), "via", drill="0.3", diameter="0.6", extent="1-16")
        ET.SubElement(ET.SubElement(stitch, "vias"), "pos", x="2", y="3")
        bridge.xml = ET.tostring(root)
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "Via Stitching"):
            S.rip_up(["D_P"])
        self.assertEqual(bridge.ran, [])


class StubRepairTest(unittest.TestCase):
    def repair(self, bridge):
        from fusion_offline import stitch

        candidates = stitch.stub_candidates(ET.fromstring(bridge.xml))
        tapped = next(candidate for candidate in candidates if candidate.get("keep_to"))
        session = Session(bridge)
        with (patch.object(S, "session", session),
              patch.object(S, "_write_layer", return_value="Top"),
              patch.object(stitch, "stub_candidates", side_effect=[[tapped], []])):
            return S.remove_stubs(max_rounds=1)

    def test_failed_cutback_preserves_tapped_branch(self):
        bridge = RoutingBridge(cutback="ignored")
        before = bridge.xml
        with self.assertRaises(ToolError):
            self.repair(bridge)
        self.assertEqual(bridge.xml, before)
        self.assertEqual(bridge.ran, [bridge.ran[0], "UNDO;"])

    def test_cutback_preserves_tap_with_one_grouped_edit(self):
        bridge = RoutingBridge()
        self.assertTrue(self.repair(bridge)["ok"])
        self.assertEqual(len(bridge.ran), 1)
        self.assertIn("DELETE", bridge.ran[0])
        self.assertIn("WIRE 'D_P'", bridge.ran[0])
        signal = ET.fromstring(bridge.xml).find(".//signal[@name='D_P']")
        self.assertEqual({(w.get("x1"), w.get("x2"), w.get("y2")) for w in signal.findall("wire")},
                         {("1", "6", "2"), ("6", "6", "4")})

    def test_uncertain_cutback_does_not_retry_or_undo(self):
        bridge = RoutingBridge(cutback="timeout")
        with self.assertRaisesRegex(ToolError, "original board|before retrying"):
            self.repair(bridge)
        self.assertEqual(len(bridge.ran), 1)
        self.assertIn("WIRE 'D_P'", bridge.ran[0])

    def test_wrong_pick_restores_unrelated_copper(self):
        bridge = RoutingBridge(cutback="wrong pick")
        before = bridge.xml
        with self.assertRaises(ToolError):
            self.repair(bridge)
        self.assertEqual(bridge.xml, before)
        self.assertEqual(bridge.ran.count("UNDO;"), 1)

    def test_verified_cutback_failure_restores_view_even_if_commands_stopped_early(self):
        class InterruptedView(RoutingBridge):
            restored = False
            visible = True

            def call(self, op, args=None, **kwargs):
                if op == "layers":
                    layers = super().call(op, args, **kwargs)
                    layers["layers"][0]["visible"] = self.visible
                    return layers
                if op == "run":
                    commands = args["commands"]
                    if "DELETE" in commands:
                        self.visible = False
                    elif "DISPLAY NONE" in commands:
                        self.restored = True
                        self.visible = True
                        self.assert_document(args["expected_document_id"])
                        return {"raw": ""}
                return super().call(op, args, **kwargs)

            def assert_document(self, document_id):
                if document_id != self._document("board")["document_id"]:
                    raise AssertionError("view restoration was not pinned")

        bridge = InterruptedView(cutback="ignored")
        with self.assertRaises(ToolError):
            self.repair(bridge)
        self.assertTrue(bridge.restored)
