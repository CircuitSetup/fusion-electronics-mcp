"""PCB lettering contracts on synthetic EAGLE exports, without a Fusion connection."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from mcp.server.mcpserver.exceptions import ToolError

from fusion_mcp import server as S
from fusion_mcp.session import Session
from isolated_profile import isolated_profile
from test_server import FakeBridge, load_addin


BOARD = b'''<eagle><drawing>
<grid distance="50" unit="mil" altdistance="5"/>
<layers><layer number="21" name="tPlace" visible="yes"/><layer number="22" name="bPlace" visible="no"/></layers>
<board><plain>
  <text x="8" y="21" layer="21" size="1" font="vector">GND</text>
  <text x="12" y="21" layer="21" size="1" font="vector">GND</text>
  <text x="12" y="21" layer="22" size="1" font="vector" rot="MR0">GND</text>
  <text x="12" y="19" layer="22" size="1" rot="MR0">+</text>
</plain><libraries><library name="test"><packages><package name="HEADER">
  <pad name="7" x="-1" y="2" drill="1"/><pad name="3" x="1" y="2" drill="1"/>
  <text x="0" y="4" size="1" layer="25" font="vector">&gt;NAME</text>
</package></packages></library></libraries><elements>
<element name="J1" library="test" package="HEADER" x="8" y="20" rot="MR90" smashed="yes" value="POWER">
  <attribute name="NAME" x="10" y="17" layer="26" size="1" font="vector" rot="MR90" ratio="12"/>
  <attribute name="VALUE" x="10" y="23" layer="28" size="1" font="vector" rot="MR90"/>
</element></elements><signals>
  <signal name="GND"><contactref element="J1" pad="3"/></signal>
  <signal name="VCC"><contactref element="J1" pad="7"/></signal>
</signals></board></drawing></eagle>'''

BOTTOM = dict(text="GND", x_mm=12, y_mm=21, layer="bottom_silk")
NAME = dict(ref="J1", label="NAME")
VALUE = dict(ref="J1", label="VALUE")
PINS = [dict(ref="J1", pad="3", net="GND", text="GND", layer=22, dx_mm=2, dy_mm=0),
        dict(ref="J1", pad="7", net="VCC", text="+", layer="bottom_silk", dx_mm=2, dy_mm=0)]


class TextBridge(FakeBridge):
    def __init__(self, before=BOARD, *, variants=("", ""), **receipt):
        super().__init__()
        self.xml = self.result = self.restored = before
        self.variants = iter(variants)
        self.receipt = {"grouped": True, **receipt}

    def call(self, op, args=None, **kwargs):
        if op == "run_bundled_ulp":
            return {"document_id": args["expected_document_id"], "editor": "board",
                    "data": {"editor": "board", "complete": True, "variant": next(self.variants)}}
        if op == "run":
            self.ran.append(args["commands"])
            if args["commands"] == "UNDO;":
                self.xml = self.restored
                return {"raw": ""}
            self.xml = self.result
            return self.receipt
        return super().call(op, args, **kwargs)


class BoardTextTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(S.session, "bridge", object()))
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(isolated_profile(folder))
        self.source, self.after = folder / "old.brd", folder / "new.brd"
        self.source.write_bytes(BOARD)

    def test_mixed_plan_restores_each_layer_and_grid_and_accepts_omitted_default(self):
        plan = S.plan_text_style(str(self.source), [BOTTOM, NAME, VALUE], font="proportional")
        self.assertIsNone(plan["verified"])
        self.assertEqual(load_addin().validate(plan["commands"]), [
            "GRID MM 0.0001",
            "DISPLAY NONE 22", "CHANGE FONT PROPORTIONAL (12 21)", "DISPLAY LAST",
            "DISPLAY NONE 26", "CHANGE FONT PROPORTIONAL 'J1>NAME'", "DISPLAY LAST",
            "DISPLAY NONE 28", "CHANGE FONT PROPORTIONAL 'J1>VALUE'", "DISPLAY LAST",
            "GRID LAST",
        ])
        root = ET.fromstring(BOARD)
        root.findall(".//plain/text")[2].attrib.pop("font")
        root.find(".//element/attribute").set("font", "PROPORTIONAL")
        root.find(".//attribute[@name='VALUE']").attrib.pop("font")
        self.after.write_bytes(ET.tostring(root))
        result = S.plan_text_style(str(self.source), [BOTTOM, NAME, VALUE], font="proportional",
                                   readback_path=str(self.after))
        self.assertTrue(result["verified"], result)
        self.assertEqual(self.source.read_bytes(), BOARD)

    def test_readback_allows_only_the_selected_font_changes(self):
        root = ET.fromstring(BOARD)
        root.findall(".//plain/text")[2].attrib.pop("font")
        root.find(".//element/attribute").attrib.pop("font")
        ET.indent(root)
        self.after.write_bytes(ET.tostring(root))
        self.assertTrue(S.plan_text_style(str(self.source), [BOTTOM, NAME], font="proportional",
                                         readback_path=str(self.after))["verified"])
        for path, key, value in [
            (".//plain/text[1]", "font", "fixed"), (".//plain/text[2]", "font", "fixed"),
            (".//plain/text[3]", "rot", "R0"), (".//plain/text[3]", "font", "vector"),
            (".//attribute[@name='NAME']", "font", "custom"), (".//element/attribute", "x", "11"),
            (".//attribute[@name='VALUE']", "font", "fixed"), (".//package/text", "size", "2"),
            (".//pad", "x", "-1.01"), (".//element", "rot", "R90"), (".//contactref", "pad", "7"),
            (".//grid", "unit", "mm"), (".//layers/layer", "visible", "no"),
        ]:
            with self.subTest(path=path, key=key):
                changed = ET.fromstring(ET.tostring(root))
                changed.find(path).set(key, value)
                self.after.write_bytes(ET.tostring(changed))
                result = S.plan_text_style(str(self.source), [BOTTOM, NAME], font="proportional",
                                           readback_path=str(self.after))
                self.assertFalse(result["verified"], result)

    def test_live_tool_and_offline_plan_agree_and_undo_a_wrong_pick(self):
        bridge = TextBridge(variants=("",) * 4)
        args = dict(targets=[BOTTOM, VALUE], font="fixed", size_mm=1.5)
        plan = S.plan_text_style(str(self.source), **args)
        self.assertIn("CHANGE SIZE 1.5 'J1>VALUE';", plan["commands"])
        root = ET.fromstring(BOARD)
        root.find(".//attribute[@name='VALUE']").attrib.update(font="FIXED", size="1.5")
        with patch.object(S, "session", Session(bridge)):
            bridge.result = ET.tostring(root)
            with self.assertRaisesRegex(ToolError, "undone"):
                S.set_text_style(**args)
            self.assertEqual(bridge.ran, [plan["commands"], "UNDO;"])
            root.findall(".//plain/text")[2].attrib.update(font="fixed", size="1.50")
            bridge.result = ET.tostring(root)
            self.assertEqual(S.set_text_style(**args)["count"], 2)
            self.assertEqual(bridge.ran[-1], plan["commands"])

    def test_stopped_batch_restores_view_without_undoing_previous_work(self):
        class Stopped(FakeBridge):
            def call(self, op, args=None, **kwargs):
                if op != "run":
                    return super().call(op, args, **kwargs)
                commands = args["commands"]
                self.ran.append(commands)
                if commands.startswith("GRID MM"):
                    if grid_changed:
                        self.xml = self.xml.replace(b'unit="mil"', b'unit="mm"')
                    if layers_changed:
                        self.xml = self.xml.replace(b'visible="no"', b'visible="yes"')
                    failed = load_addin().validate(commands)[index]
                    return {"grouped": True, "batch": {"success": False, "started": index + 1,
                            "failed": {"index": index, "command": failed}}}
                if commands == cleanup and args["expected_document_id"] == "board":
                    self.xml = BOARD
                return {"raw": ""}

        for index, grid_changed, layers_changed, cleanup in [
            (0, True, False, "GRID LAST;"), (1, True, False, "GRID LAST;"),
            (1, False, True, "DISPLAY LAST;"), (2, True, True, "DISPLAY LAST; GRID LAST;"),
            (3, True, True, "DISPLAY LAST; GRID LAST;"), (4, True, False, "GRID LAST;"),
            (2, True, True, None),
        ]:
            bridge = Stopped()
            bridge.xml = BOARD
            with self.subTest(index=index, cleanup=cleanup), patch.object(S, "session", Session(bridge)):
                with self.assertRaisesRegex(ToolError, "Nothing was changed" if cleanup else "before retrying"):
                    S.set_text_style([BOTTOM], font="proportional")
                self.assertNotIn("UNDO;", bridge.ran)
                if cleanup:
                    self.assertEqual(bridge.ran[1:], [cleanup])
                    self.assertEqual(bridge.xml, BOARD)

    def test_stopped_batch_cannot_toggle_already_restored_settings(self):
        failed = {"index": 2, "command": "CHANGE FONT PROPORTIONAL (12 21)"}
        bridge = TextBridge(batch={"success": False, "started": 3, "failed": failed})
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "Nothing was changed"):
            S.set_text_style([BOTTOM], font="proportional")
        self.assertEqual(len(bridge.ran), 1)

    def test_missing_view_evidence_is_not_a_reason_to_toggle_settings(self):
        failed = {"index": 2, "command": "CHANGE FONT PROPORTIONAL (12 21)"}
        for missing in [b'<grid distance="50" unit="mil" altdistance="5"/>',
                        b'<layer number="22" name="bPlace" visible="no"/>']:
            bridge = TextBridge(batch={"success": False, "started": 3, "failed": failed})
            bridge.result = BOARD.replace(missing, b"")
            with self.subTest(missing=missing), patch.object(S, "session", Session(bridge)):
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    S.set_text_style([BOTTOM], font="proportional")
                self.assertEqual(len(bridge.ran), 1)

    def test_contradictory_native_batch_cannot_succeed_restore_or_undo(self):
        failed = {"index": 2, "command": "CHANGE FONT PROPORTIONAL (12 21)"}
        for batch in (dict(success=True, started=2), dict(success=True, started=5, failed=failed),
                      dict(success=False, started=2, failed=failed),
                      dict(success=False, started=3, failed=dict(failed, command="CHANGE FONT FIXED (12 21)")),
                      dict(success=False, started=3, failed=None)):
            bridge = TextBridge(batch=batch)
            bridge.result = BOARD.replace(b'font="vector" rot="MR0"', b'rot="MR0"')
            with self.subTest(batch=batch), patch.object(S, "session", Session(bridge)):
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    S.set_text_style([BOTTOM], font="proportional")
                self.assertEqual(len(bridge.ran), 1)

    def test_contradictory_editor_or_operation_status_cannot_verify_or_undo(self):
        for receipt in [dict(editor="schematic"), dict(document_id="other"), dict(ok=False), dict(grouped=None),
                        dict(dialogs=[None]), dict(messages=[None])]:
            bridge = TextBridge(**receipt)
            bridge.result = BOARD.replace(b'font="vector" rot="MR0"', b'rot="MR0"')
            with self.subTest(receipt=receipt), patch.object(S, "session", Session(bridge)):
                with self.assertRaisesRegex(ToolError, "before retrying"):
                    S.set_text_style([BOTTOM], font="proportional")
                self.assertEqual(len(bridge.ran), 1)

    def test_failure_before_the_first_change_cannot_claim_a_style_edit(self):
        bridge = TextBridge(batch=dict(success=False, started=2, failed=dict(index=1, command="DISPLAY NONE 22")))
        bridge.result = BOARD.replace(b'font="vector" rot="MR0"', b'rot="MR0"')
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "before retrying"):
            S.set_text_style([BOTTOM], font="proportional")
        self.assertEqual(len(bridge.ran), 1)

    def test_no_undo_for_serialization_only_or_unrelated_changes(self):
        default = BOARD.replace(b'rot="MR0">+', b'font="proportional" rot="MR0">+')
        for result in [default, default.replace(b'unit="mil"', b'unit="mm"'),
                       BOARD.replace(b'x="-1"', b'x="-2"'),
                       BOARD.replace(b'font="vector">&gt;NAME', b'font="fixed">&gt;NAME'),
                       BOARD.replace(b'font="vector">GND', b'font="fixed">GND'),
                       BOARD.replace(b'smashed="yes"', b'smashed="yes" populate="no"')]:
            bridge = TextBridge()
            bridge.result = result
            with self.subTest(result=result[:60]), patch.object(S, "session", Session(bridge)):
                with self.assertRaises(ToolError):
                    S.set_text_style([BOTTOM], font="proportional")
                self.assertNotIn("UNDO;", bridge.ran)

    def test_wrong_standalone_pick_is_still_reverted(self):
        bridge = TextBridge()
        bridge.result = BOARD.replace(b'font="vector">GND', b'>GND', 1)
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "undone"):
            S.set_text_style([BOTTOM], font="proportional")
        self.assertEqual(bridge.ran[1:], ["UNDO;"])
        self.assertEqual(bridge.xml, BOARD)

    def test_same_document_edit_after_readback_prevents_automatic_undo(self):
        class Concurrent(TextBridge):
            def call(self, op, args=None, **kwargs):
                reply = super().call(op, args, **kwargs)
                if op == "export" and len(self.ran) == 1:
                    self.xml = self.xml.replace(b'x="-1"', b'x="-2"')
                return reply

        bridge = Concurrent()
        bridge.result = BOARD.replace(b'font="vector" rot="MR0"', b'font="fixed" rot="MR0"')
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "before retrying"):
            S.set_text_style([BOTTOM], font="fixed", size_mm=2)
        self.assertNotIn("UNDO;", bridge.ran)
        self.assertIn(b'x="-2"', bridge.xml)

    def test_dialog_on_a_verified_noop_cannot_undo_the_previous_edit(self):
        bridge = TextBridge(dialogs=[dict(expected=False, title="Warning")])
        bridge.result = BOARD.replace(b'rot="MR0">+', b'font="proportional" rot="MR0">+')
        with patch.object(S, "session", Session(bridge)), self.assertRaises(ToolError):
            S.set_text_style([BOTTOM], font="vector")
        self.assertNotIn("UNDO;", bridge.ran)

    def test_ungrouped_partial_edit_never_undoes_past_the_last_style_change(self):
        partial = BOARD.replace(b'font="vector" rot="MR0"', b'font="fixed" rot="MR0"')
        for restored in [BOARD.replace(b'rot="MR0">+', b'font="proportional" rot="MR0">+'),
                         BOARD.replace(b'unit="mil"', b'unit="mm"'), partial]:
            bridge = TextBridge(grouped=False)
            bridge.result, bridge.restored = partial, restored
            with self.subTest(restored=restored[:60]), patch.object(S, "session", Session(bridge)):
                with self.assertRaises(ToolError):
                    S.set_text_style([BOTTOM], font="fixed", size_mm=2)
                self.assertEqual(bridge.ran.count("UNDO;"), 1)

    def test_ungrouped_rollback_can_continue_while_each_step_removes_a_style_edit(self):
        class TwoSteps(TextBridge):
            def call(self, op, args=None, **kwargs):
                if op == "run" and args["commands"] == "UNDO;":
                    self.restored = partial if len(self.ran) == 1 else BOARD
                return super().call(op, args, **kwargs)

        bridge = TwoSteps(grouped=False)
        partial = BOARD.replace(b'font="vector" rot="MR0"', b'font="fixed" rot="MR0"')
        bridge.result = partial.replace(b'size="1" font="fixed"', b'size="2" font="fixed"')
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "undone"):
            S.set_text_style([BOTTOM, NAME], font="fixed", size_mm=2)
        self.assertEqual(bridge.ran[1:], ["UNDO;", "UNDO;"])
        self.assertEqual(bridge.xml, BOARD)

    def test_recorded_multistep_undo_stops_when_only_export_spelling_differs(self):
        bridge = TextBridge(grouped=False)
        bridge.result = BOARD.replace(b'font="vector" rot="MR0"', b'font="fixed" rot="MR0"')
        bridge.restored = BOARD.replace(b'rot="MR0">+', b'font="proportional" rot="MR0">+')
        with patch.object(S, "session", Session(bridge)):
            S.set_text_style([BOTTOM], font="fixed", size_mm=1)
            self.assertEqual(S.session.undo_call("board"), {"undo_steps": 1})
            self.assertEqual(bridge.ran.count("UNDO;"), 1)

    def test_switch_from_custom_accepts_dropped_family_but_not_a_different_family(self):
        self.source.write_bytes(BOARD.replace(b'font="vector" rot="MR0"', b'font="custom" fontFamily="Arial" rot="MR0"'))
        for family, valid in [(b"", True), (b'fontFamily="Arial"', True), (b'fontFamily="Other"', False)]:
            with self.subTest(family=family):
                self.after.write_bytes(BOARD.replace(b'font="vector" rot="MR0"', family + b' rot="MR0"'))
                result = S.plan_text_style(str(self.source), [BOTTOM], font="proportional", readback_path=str(self.after))
                self.assertEqual(result["verified"], valid, result)

    def test_default_font_may_be_omitted_on_unchanged_text_and_size_only_edits(self):
        self.source.write_bytes(BOARD.replace(b'rot="MR0">+', b'font="proportional" rot="MR0">+'))
        self.after.write_bytes(BOARD.replace(b'size="1" rot="MR0">+', b'size="2" rot="MR0">+'))
        result = S.plan_text_style(str(self.source), [dict(BOTTOM, text="+", y_mm=19)], size_mm=2,
                                   readback_path=str(self.after))
        self.assertTrue(result["verified"], result)

    def test_height_rounding_must_get_closer_to_the_requested_size(self):
        for size, expected in [("1", False), ("0.99999", False), ("1.00004", True)]:
            self.after.write_bytes(BOARD.replace(b'size="1" font="vector" rot="MR0"',
                                                 f'size="{size}" font="vector" rot="MR0"'.encode()))
            result = S.plan_text_style(str(self.source), [BOTTOM], size_mm=1.00005, readback_path=str(self.after))
            self.assertEqual(result["verified"], expected, size)

    def test_offline_copy_preserves_document_metadata_and_accepts_path_objects(self):
        from fusion_mcp import board_text

        header = b'<?xml version="1.0"?>\n<!DOCTYPE eagle SYSTEM "eagle.dtd">\n<!-- prior -->\n'
        footer = b'\n<!-- trailing comment -->\n<?proc metadata?>\n'
        self.source.write_bytes(header + BOARD.replace(b"<drawing>", b"<drawing><!-- inside -->") + footer)
        xml = board_text.read_board(self.source)
        edited = board_text.apply_text_style(xml, [BOTTOM], font="fixed")
        self.assertTrue(edited.startswith(header))
        self.assertIn(b"<!-- inside -->", edited)
        self.assertTrue(edited.endswith(footer))
        self.assertEqual(self.source.read_bytes(), xml)

    def test_coordinate_pick_cannot_overlap_an_attribute_origin(self):
        self.source.write_bytes(BOARD.replace(b'x="10" y="17" layer="26"', b'x="12" y="21" layer="22"'))
        with self.assertRaisesRegex(ToolError, "ambiguous"):
            S.plan_text_style(str(self.source), [BOTTOM], font="proportional")

    def test_unpopulated_labels_block_the_entire_live_batch_but_can_be_edited_offline(self):
        from fusion_mcp import board_text

        root = ET.fromstring(BOARD)
        board = root.find(".//board")
        ET.SubElement(ET.SubElement(board, "variantdefs"), "variantdef", name="BARE", current="yes")
        targets = [BOTTOM]
        for ref, x in (("H1", "4"), ("H2", "8")):
            part = ET.SubElement(board.find("elements"), "element", name=ref, x=x, y="3", smashed="yes",
                                 library="test", package="HEADER")
            ET.SubElement(part, "attribute", name="NAME", x=x, y="5", size="1", layer="25", font="vector")
            targets.append(dict(ref=ref, label="NAME"))
        ET.SubElement(board.find(".//element[@name='H1']"), "variant", name="BARE", populate="no")
        board.find(".//element[@name='H2']").set("populate", "no")
        bridge = FakeBridge()
        bridge.xml = ET.tostring(root)
        with patch.object(S, "session", Session(bridge)), self.assertRaisesRegex(ToolError, "BARE.*H1>NAME.*H2>NAME"):
            S.set_text_style(targets, font="proportional")
        self.assertEqual(bridge.ran, [])

        self.source.write_bytes(bridge.xml)
        partial = board_text.apply_text_style(bridge.xml, [BOTTOM], font="proportional")
        self.after.write_bytes(partial)
        self.assertFalse(S.plan_text_style(str(self.source), targets, font="proportional",
                                          readback_path=str(self.after))["verified"])
        edited = board_text.apply_text_style(bridge.xml, targets, font="proportional")
        for ref in ("H1", "H2"):
            label = ET.fromstring(edited).find(f".//element[@name='{ref}']/attribute")
            self.assertEqual(label.get("font"), "proportional")
        self.after.write_bytes(edited)
        plan = S.plan_text_style(str(self.source), targets, font="proportional", readback_path=str(self.after))
        self.assertTrue(plan["verified"], plan)
        self.assertIsNone(plan["commands"])
        self.assertIn("H2>NAME", plan["live_blocked"])
        for old, new in ((b'current="yes"', b'current="no"'), (b'populate="no"', b'populate="yes"')):
            self.after.write_bytes(edited.replace(old, new))
            self.assertFalse(S.plan_text_style(str(self.source), targets, font="proportional",
                                              readback_path=str(self.after))["verified"])

    def test_smashed_labels_require_the_native_variant_to_match_before_and_after(self):
        xml = BOARD.replace(b"<board>", b'<board><variantdefs><variantdef name="BARE"/>'
                            b'<variantdef name="FULL" current="yes"/></variantdefs>').replace(
                                b"</element>", b'<variant name="BARE" populate="no"/></element>')
        for source, variants, runs in [
            (xml, ("BARE",), 0), (xml.replace(b' current="yes"', b''), ("BARE",), 0),
            (xml, ("FULL", "BARE"), 1), (xml, ("FULL", "FULL"), 1),
        ]:
            bridge = TextBridge(source, variants=variants)
            bridge.result = source.replace(b'font="vector" rot="MR90"/>', b'rot="MR90"/>')
            with self.subTest(variants=variants, current=source == xml), patch.object(S, "session", Session(bridge)):
                if "BARE" in variants:
                    with self.assertRaisesRegex(ToolError, "variant"):
                        S.set_text_style([VALUE], font="proportional")
                else:
                    self.assertTrue(S.set_text_style([VALUE], font="proportional")["ok"])
                self.assertEqual(len(bridge.ran), runs)
                self.assertNotIn("UNDO;", bridge.ran)

    def test_ambiguous_or_undeclared_dnp_override_never_enables_a_live_write(self):
        base = BOARD.replace(b"<board>", b'<board><variantdefs><variantdef name="BARE" current="yes"/>'
                             b'</variantdefs>').replace(b'smashed="yes"', b'smashed="yes" populate="no"')
        for override in (b'<variant name="BARE" value="alternate"/>',
                         b'<variant name="BARE" populate="yes"/><variant name="bare" populate="no"/>'):
            bridge = TextBridge(base.replace(b"</element>", override + b"</element>"), variants=("BARE",))
            with self.subTest(override=override), patch.object(S, "session", Session(bridge)):
                with self.assertRaisesRegex(ToolError, "J1"):
                    S.set_text_style([BOTTOM, NAME], font="proportional")
                self.assertEqual(bridge.ran, [])

    def test_explicit_active_population_override_can_enable_a_default_dnp_label(self):
        xml = BOARD.replace(b"<board>", b'<board><variantdefs><variantdef name="FULL" current="yes"/>'
                            b'</variantdefs>').replace(b'smashed="yes"', b'smashed="yes" populate="no"')
        bridge = TextBridge(xml.replace(b"</element>", b'<variant name="FULL" populate="yes"/></element>'),
                            variants=("FULL", "FULL"))
        bridge.result = bridge.xml.replace(b'font="vector" rot="MR90"/>', b'rot="MR90"/>')
        with patch.object(S, "session", Session(bridge)):
            self.assertTrue(S.set_text_style([VALUE], font="proportional")["ok"])
        self.assertEqual(len(bridge.ran), 1)

    def test_rejects_invalid_or_ambiguous_selections_before_writing(self):
        with self.assertRaises(ToolError):
            S.set_text_style([], font="vector")
        for targets, options in [
            ([BOTTOM], dict(font="fixed", font_family="Arial")), ([BOTTOM], dict(font="custom")),
            ([NAME], dict(font="fixed; DELETE")), ([NAME, NAME], {}), ([BOTTOM, NAME, BOTTOM], {}),
            ([dict(NAME, label="MPN")], {}), ([dict(NAME, ref="J2")], {}), ([dict(BOTTOM, **NAME)], {}),
        ]:
            with self.subTest(targets=targets, options=options), self.assertRaises(ToolError):
                S.plan_text_style(str(self.source), targets, **(options or dict(font="vector")))
        for xml in (BOARD.replace(b'smashed="yes"', b'smashed="no"'),
                    BOARD.replace(b'name="NAME" x="10"', b'name="NAME"'),
                    BOARD.replace(b'name="VALUE"', b'name="NAME"')):
            self.source.write_bytes(xml)
            with self.assertRaises(ToolError):
                S.plan_text_style(str(self.source), [NAME], font="vector")

    def test_registered_tools_support_offline_batches_and_refuse_mixed_selectors(self):
        with asyncio.Runner() as runner:
            tools = {t.name: t for t in runner.run(S.mcp.list_tools())}
            for name in ("plan_text_style", "check_pin_labels"):
                self.assertTrue(tools[name].annotations.read_only_hint)
            args = dict(board_path=str(self.source), targets=[BOTTOM, NAME], font="proportional")
            plan = runner.run(S.mcp.call_tool("plan_text_style", args))
            self.assertEqual(plan.structured_content["count"], 2)
            pins = runner.run(S.mcp.call_tool("check_pin_labels", dict(board_path=str(self.source), labels=PINS)))
            self.assertTrue(pins.structured_content["ok"])
            with self.assertRaises(ToolError):
                runner.run(S.mcp.call_tool("plan_text_style", dict(args, targets=[dict(BOTTOM, **NAME)])))

    def test_missing_font_does_not_verify_as_vector(self):
        result = S.plan_text_style(str(self.source), [dict(BOTTOM, text="+", y_mm=19)],
                                   font="vector", readback_path=str(self.source))
        self.assertIn("CHANGE FONT VECTOR (12 19);", result["commands"])
        self.assertFalse(result["verified"])

    def test_pin_check_uses_mirrored_package_coordinates_and_real_contactrefs(self):
        path = self.source.with_suffix(".fbrd")
        with ZipFile(path, "w") as archive:
            archive.writestr("manifest.dat", "")
            archive.writestr("asset/electron.BlobParts/test.brd", BOARD)
        result = S.check_pin_labels(str(path), PINS)
        self.assertTrue(result["ok"], result)
        ground, power = result["checks"]
        self.assertEqual(ground["pad_mm"], [10, 21])
        self.assertEqual(power["pad_mm"], [10, 19])
        self.assertEqual(power["text_mm"], [12, 19])
        self.assertEqual(power["net"], "VCC")
        self.assertTrue(S.check_pin_labels(str(path), [dict(PINS[0], layer=21)])["ok"])

    def test_pin_check_refuses_a_different_managed_library_with_the_same_name(self):
        self.source.write_bytes(BOARD.replace(b'library="test"', b'library="test" library_urn="other"'))
        self.assertFalse(S.check_pin_labels(str(self.source), PINS)["ok"])

    def test_pin_check_fails_on_reversed_pins_wrong_side_offset_or_ambiguous_evidence(self):
        for change in (dict(pad="3"), dict(net="GND"), dict(layer=21), dict(dx_mm=1.99), dict(text="-")):
            with self.subTest(change=change):
                result = S.check_pin_labels(str(self.source), [PINS[0], dict(PINS[1], **change)])
                self.assertFalse(result["ok"])
                self.assertTrue(result["checks"][0]["ok"])
                self.assertFalse(result["checks"][1]["ok"])
        contact = b'<contactref element="J1" pad="7"/>'
        for xml in (BOARD.replace(contact, b""), BOARD.replace(contact, contact * 2),
                    BOARD.replace(b'rot="MR90"', b'rot="R90"'), BOARD.replace(b'name="3" x=', b'name="7" x='),
                    BOARD.replace(b'rot="MR0">+', b'rot="R0">+'),
                    BOARD.replace(b'</plain>', b'<text x="12" y="19" layer="22" size="1">-</text></plain>')):
            self.source.write_bytes(xml)
            self.assertFalse(S.check_pin_labels(str(self.source), PINS)["ok"])
