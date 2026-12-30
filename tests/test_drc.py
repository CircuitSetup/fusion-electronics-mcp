import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from fusion_mcp import server as S
from fusion_mcp.bridge import BridgeOpError
from fusion_mcp.session import Session, WriteFailed
from fusion_offline import drc as DRC

from test_move_parts import FakeFusion, parts_root

AIR = {"code": "Air-Wire", "description": "Air-Wire", "x_mm": 1, "y_mm": 1}


def cc(x, y, sig=None):
    e = {"code": "CopperClearance", "description": "Copper Clearance - Net Class: 7 eth_100", "layer": "Top",
         "x_mm": x, "y_mm": y}
    if sig:
        e["signature"] = sig
    return e


class OfflineTest(unittest.TestCase):
    def test_diff_counts_two_errors_at_the_same_rounded_location(self):
        result = DRC.diff([cc(20, 5)], [cc(20, 5), cc(20.003, 5)], pair_moved=True)
        self.assertEqual((result["new_copper"], result["unchanged_count"]), (1, 1))
        self.assertEqual(result["new"]["Copper Clearance"]["at"], [[20.003, 5, "Top"]])

    def test_summary_groups_and_counts_airwires(self):
        s = DRC.summarize([AIR, AIR, cc(1, 2), cc(3, 4), {"code": "Overlap", "description": "Overlap"}])
        self.assertEqual(s, {"total": 5, "airwires": 2, "by_type": {"Copper Clearance": 2, "Overlap": 1}})

    def test_diff_by_signature_or_position(self):
        before = [AIR, AIR, cc(1, 2, "s1"), cc(3, 4)]
        after = [AIR, cc(1.5, 2.5, "s1"), cc(5, 6), {"code": "Width", "description": "Width"}]
        d = DRC.diff(before, after)
        self.assertEqual(d["new_count"], 2)                       # (5, 6) and the width error; s1 is the same error
        self.assertEqual(d["new"]["Copper Clearance"]["at"], [[5, 6, "Top"]])
        self.assertEqual((d["fixed_count"], d["unchanged_count"], d["airwires"]), (1, 1, [2, 1]))
        self.assertEqual(d["new_copper"], 2)
        self.assertEqual(DRC.line(d), "DRC: 2 new (Copper Clearance x1 at [5, 6], Width x1); 1 fixed; airwires 2 -> 1")
        self.assertEqual(DRC.line(DRC.diff(before, before)), "DRC: no new errors")


class DrcFusion(FakeFusion):
    """A FakeFusion with DRC: R1 at x 8 has a clearance error; every DRC run is counted."""
    drc_after_writes = True
    undo_on_new_drc = False

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.drc_runs = 0

    def call(self, op, args=None, timeout=60, answers=None, forms=None):
        r1 = next(e for e in ET.fromstring(self.xml).iter("element") if e.get("name") == "R1")
        if op == "run" and args["commands"].replace("GRID MM 0.0001;", "").replace("GRID LAST;", "").strip() == "DRC;":
            self.drc_runs += 1
            return {"raw": "", "messages": [f"DRC: {2 if r1.get('x') == '8' else 1} errors."]}
        if op == "errors":
            errs = [AIR] + ([cc(8, 5)] if r1.get("x") == "8" else [])
            return {"kind": "board", "count": len(errs), "errors": errs}
        return super().call(op, args, timeout, answers, forms)


class WriteDrcTest(unittest.TestCase):
    def setUp(self):
        S._PREVIEWED_ON.clear()

    def move(self, fake, x):
        with mock.patch.object(S, "session", self.session), mock.patch.object(S, "_move_picture", lambda *a: None):
            return json.loads(S._move_parts([{"ref": "R1", "x_mm": x}], False)[-1])

    def test_new_errors_reported_and_the_baseline_reused(self):
        fake = DrcFusion(parts_root())
        self.session = Session(fake)
        res = self.move(fake, 8)
        self.assertIn("DRC: 1 new (Copper Clearance x1 at [8, 5])", res["detail"])
        self.assertEqual(fake.drc_runs, 2)                         # before and after
        res = self.move(fake, 9)                                   # board unchanged since: no DRC before
        self.assertIn("DRC: no new errors; 1 fixed", res["detail"])
        self.assertEqual(fake.drc_runs, 3)

    def test_undo_on_new_copper_errors(self):
        fake = DrcFusion(parts_root())
        fake.undo_on_new_drc = True
        self.session = Session(fake)
        before = fake.xml
        with self.assertRaises(Exception) as cm:
            self.move(fake, 8)
        self.assertIn("added 1 copper DRC error", str(cm.exception))
        self.assertEqual(fake.xml, before)

    def test_off_by_default_for_bridges_without_the_setting(self):
        fake = FakeFusion(parts_root())
        self.session = Session(fake)
        res = self.move(fake, 8)
        self.assertNotIn("DRC", res["detail"])

    def test_second_copper_error_at_same_rounded_location_rolls_back(self):
        class CrowdedErrors(DrcFusion):
            def call(self, op, args=None, **kw):
                result = super().call(op, args, **kw)
                if op == "errors":
                    result["errors"] = [cc(20, 5)] + ([cc(20.003, 5)] if result["count"] == 2 else [])
                return result

        fake = CrowdedErrors(parts_root())
        fake.undo_on_new_drc = True
        self.session = Session(fake)
        before = fake.xml
        with self.assertRaisesRegex(WriteFailed, "added 1 copper DRC"):
            self.move(fake, 8)
        self.assertEqual(fake.xml, before)

    def test_rejected_write_restores_editor_settings(self):
        class RejectBody(DrcFusion):
            bend = 1
            code = "bad_args"

            def call(self, op, args=None, **kw):
                commands = (args or {}).get("commands", "")
                if op == "run" and "SET WIRE_BEND" in commands:
                    self.bend = int(commands.split("SET WIRE_BEND ")[1][0])
                if op == "run" and "MOVE" in commands:
                    raise BridgeOpError(self.code, "Rejected command")
                return super().call(op, args, **kw)

        for code in ("bad_args", "needs_addin", "wrong_editor", "wrong_document"):
            with self.subTest(code=code):
                fake = RejectBody(parts_root())
                fake.code = code
                with self.assertRaisesRegex(BridgeOpError, code):
                    Session(fake).verified_write("board", "SET WIRE_BEND 2; MOVE 'R1' (8 5); SET WIRE_BEND 1;",
                                                 lambda *_: (True, ""), schematic=False)
                self.assertEqual(fake.bend, 1)


class NativeCheckTest(unittest.TestCase):
    def test_clean_message_does_not_override_failure_or_conflicting_identity(self):
        session = Session(DrcFusion(parts_root()))
        for change in (dict(document_id="other"), dict(editor="schematic"), dict(success=False),
                       dict(ok=False), dict(error="failed"), dict(dialogs=None)):
            for stage in ("run", "errors"):
                replies = {"run": dict(raw="No errors"), "errors": dict(kind="board", count=0, errors=[])}
                replies[stage].update(change)
                with self.subTest(stage=stage, change=change), \
                        mock.patch.object(session, "run", return_value=replies["run"]), \
                        mock.patch.object(session, "errors", return_value=replies["errors"]), \
                        self.assertRaises(BridgeOpError):
                    session.native_errors("board", expected_document_id="pinned")

    def test_silent_check_requires_a_pinned_transition_and_stable_nonempty_findings(self):
        session = Session(DrcFusion(parts_root()))
        for kind, check in (("board", S.run_drc), ("schematic", S.run_erc)):
            target = session.bridge._document(kind)["document_id"]
            state = dict(document_id=target, editor=kind, variant="", checked=0)
            receipt = dict(raw="", messages=[], before=state, after=dict(state, checked=1), editor=kind)
            reply = dict(kind=kind, count=1, errors=[AIR])
            with self.subTest(kind=kind), mock.patch.object(S, "session", session), \
                    mock.patch.object(session, "run", return_value=receipt) as run, \
                    mock.patch.object(session, "errors", return_value=reply) as read:
                result = check.__wrapped__()
                self.assertEqual(result["errors"], [AIR])
                self.assertEqual(result["evidence"]["document_id"], target)
                self.assertEqual(result["evidence"]["checked"], [0, 1])
                self.assertEqual(read.call_args_list, [mock.call(kind, expected_document_id=target)] * 2)
                for change in ({"before": receipt["after"]}, {"after": state}, {"after": None},
                               {"after": dict(receipt["after"], document_id="other")},
                               {"after": dict(receipt["after"], variant="DNP")},
                               {"after": dict(receipt["after"], editor="other")},
                               {"after": dict(receipt["after"], checked=True)}, {"raw": "failed"},
                               {"dialogs": [{"expected": False}]}, {"batch": {"success": False}}):
                    run.return_value = receipt | change
                    with self.assertRaisesRegex(BridgeOpError, "completion"):
                        check.__wrapped__()
                run.return_value = receipt
                empty = dict(reply, count=0, errors=[])
                for rows in ([empty], [reply, empty], [dict(reply, count=0)], [dict(reply, errors=[{}])],
                             [reply, dict(reply, count=True)], [dict(reply, messages=["readback failed"])]):
                    read.side_effect = rows
                    with self.assertRaisesRegex(BridgeOpError, "unverified.*readback="):
                        check.__wrapped__()

    def test_public_checks_fail_closed_or_return_raw_findings_for_the_pinned_editor(self):
        class NativeChecks(DrcFusion):
            confirmed = False

            def call(self, op, args=None, **kwargs):
                if op == "run" and args["commands"] in ("DRC;", "ERC;"):
                    command = args["commands"].rstrip(";")
                    return {"raw": f"{command}: No errors." if self.confirmed else ""}
                if op == "errors":
                    if args.get("expected_document_id") != self._document(self.editor)["document_id"]:
                        raise BridgeOpError("wrong_document", "Findings should be document-bound")
                    return {"kind": self.editor, "count": 0, "errors": []}
                return super().call(op, args, **kwargs)

        fake = NativeChecks(parts_root())
        with mock.patch.object(S, "session", Session(fake)):
            for check, kind in ((S.run_drc.__wrapped__, "board"), (S.run_erc.__wrapped__, "schematic")):
                with self.subTest(kind=kind):
                    fake.confirmed = False
                    with self.assertRaisesRegex(BridgeOpError, "completion"):
                        check()
                    fake.confirmed = True
                    self.assertEqual(check(), {"kind": kind, "count": 0, "errors": []})

    def test_drc_requires_fresh_completion_and_sends_bare_command(self):
        fake = DrcFusion(parts_root())
        session = Session(fake)
        findings = {"kind": "board", "count": 0, "errors": []}
        for receipt in ({"raw": ""}, {"raw": "command failed", "messages": ["DRC: No errors."]},
                        {"raw": "No errors", "messages": None}, {"raw": "No errors", "dialogs": [None]}):
            with self.subTest(receipt=receipt), mock.patch.object(session, "run", return_value=receipt):
                with self.assertRaisesRegex(BridgeOpError, "completion"):
                    session.drc_errors(restore_editor=False)

        with mock.patch.object(session, "run", return_value={"raw": "", "messages": ["1 error(s)"]}):
            self.assertEqual(session.drc_errors(restore_editor=False), [AIR])
        with mock.patch.object(fake, "call", wraps=fake.call) as call:
            self.assertEqual(session.drc_errors(restore_editor=False), [AIR])
            commands = [entry.args[1]["commands"] for entry in call.call_args_list if entry.args[0] == "run"]
            self.assertEqual(commands, ["DRC;"])
        with mock.patch.object(session, "run", return_value={"raw": "", "messages": ["DRC: No errors."]}), \
                mock.patch.object(session, "errors", return_value=findings):
            self.assertEqual(session.drc_errors(restore_editor=False), [])


class CheckDrcTest(unittest.TestCase):
    def test_reopened_saved_board_uses_persistent_comparison_baseline(self):
        class SavedBoard(DrcFusion):
            session_id = "first"

            def _document(self, editor):
                return dict(super()._document(editor), project_id="project", data_file_id=editor,
                            document_id=self.session_id + ":" + editor)

        fake = SavedBoard(parts_root())
        with mock.patch.dict(S._DRC_LAST, clear=True), mock.patch.object(S, "session", Session(fake)):
            self.assertIsNone(S.check_drc()["since_last_check"])
            fake.session_id = "second"
            self.assertEqual(S.check_drc()["since_last_check"]["new_count"], 0)

    def test_same_name_boards_have_separate_comparison_baselines(self):
        class OtherBoard(DrcFusion):
            def _document(self, editor):
                return dict(super()._document(editor), document_id="other:" + editor)

        with mock.patch.dict(S._DRC_LAST, clear=True):
            for fake in (DrcFusion(parts_root()), OtherBoard(parts_root())):
                with mock.patch.object(S, "session", Session(fake)):
                    self.assertIsNone(S.check_drc()["since_last_check"])

    def test_first_and_second_check(self):
        S._DRC_LAST.clear()
        fake = DrcFusion(parts_root())
        with mock.patch.object(S, "session", Session(fake)):
            first = S.check_drc()
            self.assertIsNone(first["since_last_check"])
            self.assertEqual((first["airwires"], first["by_type"]), (1, {}))
            fake.xml = fake.xml.replace(b'name="R1" library="L" package="RES_0402" value="0" x="5"',
                                        b'name="R1" library="L" package="RES_0402" value="0" x="8"')
            second = S.check_drc()
        self.assertEqual(second["since_last_check"]["new_count"], 1)
        self.assertEqual(second["design"], "PoE Magnetics Test Board")


class RuleFileTest(unittest.TestCase):
    def test_same_sanitized_name_preserves_the_first_rule_artifact(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Path(S._save_rule_file("Board 1", "<first/>", folder))
            second = Path(S._save_rule_file("Board_1", "<second/>", folder))
            self.assertEqual(first.read_text(), "<first/>")
            self.assertEqual(second.read_text(), "<second/>")


if __name__ == "__main__":
    unittest.main()
