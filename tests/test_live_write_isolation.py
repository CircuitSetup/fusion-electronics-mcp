"""Document changes between RPCs must not redirect native edits or their readback."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import runpy
import sys
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from fusion_mcp import server as S, sch_blocks
from fusion_mcp.bridge import BridgeOpError
from fusion_mcp.session import Session, Snapshot, WriteFailed
from live import e2e_compiled_import as acceptance
from test_server import load_addin


class LiveIsolationTest(unittest.TestCase):
    def test_validation_skips_failed_open_and_existing_targets(self):
        path = Path(acceptance.__file__).with_name("validate_designs.py")
        design = {"name": "scratch", "folder": "", "data_file_id": "file"}
        existing = {"name": "scratch", "document_id": "user", "data_file_id": "file", "modified": True}
        for documents, opens in [([], 1), ([existing], 0)]:
            server = Mock()
            server.list_designs.return_value = {"designs": [design], "complete": True}
            server.get_context.return_value = {"documents": documents}
            server.open_design.side_effect = RuntimeError("open failed")
            for name in ("get_board_summary", "review_schematic", "get_layer_stack", "run_drc",
                         "list_diff_pairs", "export_bom", "export_cpl", "close_design"):
                getattr(server, name).return_value = {}
            with (self.subTest(documents=documents), patch("fusion_mcp.server", server),
                  patch.object(sys, "argv", [str(path)]), TemporaryDirectory() as tmp,
                  patch.dict(os.environ, {"LOCALAPPDATA": tmp}), patch("builtins.print")):
                runpy.run_path(str(path), run_name="__main__")
                self.assertEqual(server.open_design.call_count, opens)
                server.get_board_summary.assert_not_called()
                server.close_design.assert_not_called()
                server.session.bridge.call.assert_not_called()

    def test_dialog_probes_stop_after_unsuccessful_restore(self):
        from live import dialog_catalog
        s = Mock()
        s.bridge.call.return_value = {"raw": ""}
        s.snapshot.side_effect = [SimpleNamespace(board_xml=value, sch_xml=b"S") for value in [b"A", b"B", b"B"]]
        with self.assertRaisesRegex(RuntimeError, "restore"):
            dialog_catalog.probe(s, "board", "probe", "GRID MM;", "scratch")
        s.undo.assert_called_once_with("board", expected_document_id="scratch")

    def test_staging_refs_avoid_existing_and_requested_names_case_insensitively(self):
        blocks = object.__new__(sch_blocks.BlockSchematic)
        blocks.parts = {"MCPSTAGE2": {}}
        blocks.spec = {"MCPSTAGE2": ("IC", "L")}
        _, added = blocks.stage_script({"mcpstage1"}, [("GND", "L"), ("VCC", "L")])
        self.assertEqual(list(added), ["MCPSTAGE2", "MCPSTAGE3", "MCPSTAGE4"])

    def test_values_are_separate_from_adds_and_fixed_mismatches_are_refused(self):
        blocks = object.__new__(sch_blocks.BlockSchematic)
        blocks.spec = {"R1": ("RES", "L")}
        blocks.parts = {"R1": {"value": "4k7"}}
        sheets = {1: SimpleNamespace(parts={"R1": (0, 0, 0, False)}, supplies=[])}
        staged = {"R1": SimpleNamespace(value="10k", user_value=True)}
        place, _ = blocks.place_script(sheets, 1, None, {}, 1, staged_parts=staged)
        self.assertNotIn("VALUE", place[0][1])
        self.assertIn("VALUE 'R1' '4k7';", place[1][1])
        staged["R1"].user_value = False
        with self.assertRaisesRegex(ValueError, "R1.*fixed"):
            blocks.place_script(sheets, 1, None, {}, 1, staged_parts=staged)

    def test_supply_uses_staged_default_and_requires_matching_final_net(self):
        from fusion_offline import sch_layout as L, symbols
        from fusion_offline.design import SchPart, SchPin
        block = object.__new__(sch_blocks.BlockSchematic)
        drawing = L.Drawing(supplies=[("GND", "gnd", 0, 0, (-1, 0))])
        geo = symbols.Geo("AGND", {"P": symbols.Pin("P", 0, 0, -1, 0, 2.54, [])}, {}, [])
        power = {"rails": {}, "gnd": ("AGND", "L"), "geo": {"gnd": geo}, "defaults": {("AGND", "L"): "AGND"}}
        place, names = block.place_script({1: drawing}, 1, None, power, 1, staged_parts={})
        self.assertIn("VALUE 'SUPPLY1' 'GND';", place[-1][1])
        part = SchPart("SUPPLY1", "L", "AGND", "", "", "GND", None, False)
        pin = SchPin("SUPPLY1", "G$1", "AGND", None, "sup", 0, 0, 1)
        model = SimpleNamespace(parts={"SUPPLY1": part}, pins=[pin],
                                nets={"AGND": SimpleNamespace(pins=[pin])})
        self.assertIn("SUPPLY1", sch_blocks.supply_mismatches(model, names))
        model.nets = {"GND": SimpleNamespace(pins=[pin])}
        self.assertEqual(sch_blocks.supply_mismatches(model, names), {})

    def test_partial_stage_deletes_only_observed_matching_new_instances(self):
        def snapshot(parts):
            root = ET.fromstring("<eagle><drawing><schematic><parts/><sheets><sheet><instances/>"
                                 "</sheet></sheets></schematic></drawing></eagle>")
            for ref, dev, x, y in parts:
                ET.SubElement(root.find(".//parts"), "part", name=ref, library="L", deviceset=dev)
                ET.SubElement(root.find(".//instances"), "instance", part=ref, gate="G$1", x=str(x), y=str(y))
            return Snapshot(sch_xml=ET.tostring(root))
        original = [("MCPSTAGE1", "GND", 0, 0)]
        # The second supply exists at an unrelated location and cannot be claimed.
        elsewhere = [("MCPSTAGE3", "VCC", 12, 15)]
        observed = [("R1", "RES", 600, -150), ("MCPSTAGE2", "GND", 560, -150)]
        blocks = object.__new__(sch_blocks.BlockSchematic)
        blocks.parts = {"R1": {"value": "4k7"}}
        blocks.spec = {"R1": ("RES", "L")}
        with patch.object(S, "session") as session:
            session.activate_target.return_value = {"document_id": "sch"}
            session.snapshot.side_effect = [snapshot(original), snapshot(original + observed + elsewhere),
                                            snapshot(original + elsewhere)]
            with self.assertRaisesRegex(WriteFailed, "MCPSTAGE3"):
                S._draw_blocks(blocks, {}, "GND@L", "VCC@L", None, True)
        cleanup = session.run_script.call_args
        self.assertIn("DELETE 'R1';", cleanup.args[0])
        self.assertIn("DELETE 'MCPSTAGE2';", cleanup.args[0])
        self.assertNotIn("MCPSTAGE1", cleanup.args[0])
        self.assertNotIn("MCPSTAGE3", cleanup.args[0])
        self.assertEqual(cleanup.kwargs["expected_document_id"], "sch")

    def test_native_script_refuses_changed_document_before_grouping(self):
        addin = load_addin()
        addin._app = SimpleNamespace(activeDocument="other")
        addin._document_id = lambda d: d
        addin._product_kind = lambda: "library"
        addin._grouped = Mock()
        for identity in ("original", None):
            with self.subTest(identity=identity), self.assertRaisesRegex(addin.BridgeError, "document"):
                addin.op_run_script({"editor": "library", "script": "GRID MM;", "expected_document_id": identity})
        addin._grouped.assert_not_called()

    def test_script_publisher_refuses_silent_success_after_switch(self):
        bridge = Mock()
        contexts = iter(["original", "other"])
        def call(op, args=None, **options):
            if op == "context":
                return {"active_document": {"document_id": next(contexts)}}
            self.assertEqual(args["expected_document_id"], "original")
            return {"raw": "", "editor": "library"}
        bridge.call.side_effect = call
        with self.assertRaisesRegex(BridgeOpError, "document"):
            Session(bridge).run_script("GRID MM;", "library", expected_document_id="original")

    def test_autoroute_pins_settings_dispatch_requirements_and_readback(self):
        import re
        session = Mock()
        session.bridge.lock = None
        session.edit_target.return_value = ({"document_id": "sch"}, {"document_id": "board"})
        def settings(op, args, **kwargs):
            self.assertEqual(args.get("expected_document_id"), "board")
            if "SAVE" in args["commands"]:
                Path(re.search("'([^']+)'", args["commands"]).group(1)).write_text("[Default]")
            return {"raw": ""}
        session.bridge.call.side_effect = settings
        with (patch.object(S, "session", session),
              patch("fusion_mcp.autoroute.require_idle"),
              patch("fusion_mcp.design_requirements.bound", return_value=None) as bound,
              patch("fusion_mcp.autoroute.run", return_value={"applied": {}, "variants": [],
                                                             "seconds": 1, "other_dialogs": []}) as run,
              patch.object(S, "_routing_state", side_effect=[{"segments": 0}, {"segments": 1}])):
            S.autoroute()
        bound.assert_called_with(session, document={"document_id": "board"})
        session.activate.assert_called_once_with("board", expected_document_id="sch", target_document_id="board")
        self.assertEqual(run.call_args.kwargs["expected_document_id"], "board")
        self.assertEqual(session.bridge.call.call_count, 4)
        self.assertTrue(all(call.kwargs.get("expected_document_id") == "board"
                            for call in session.snapshot.call_args_list))
        self.assertEqual(session.record_write.call_args.args[0], "board")
        self.assertIsNotNone(session.record_write.call_args.kwargs["settled"])

    def test_autoroute_without_changes_undoes_only_its_settings_swap(self):
        import re
        session = Mock()
        session.bridge.lock = None
        board = {"document_id": "board"}
        session.edit_target.return_value = (board, board)
        session.snapshot.return_value = Snapshot(board_xml=b"board", document_id="board")
        history = ["prior", "TopRouterVariant = 1"]

        def settings(op, args, **kwargs):
            self.assertEqual(args["expected_document_id"], "board")
            command = args["commands"]
            path = Path(re.search("'([^']+)'", command).group(1))
            if command.startswith("AUTO SAVE"):
                path.write_text(history[-1], encoding="utf-8")
            else:
                history.append(path.read_text(encoding="utf-8"))
            return {"raw": ""}

        def undo(editor, *, expected_document_id):
            self.assertEqual((editor, expected_document_id), ("board", "board"))
            history.pop()

        def route(*args, **kwargs):
            history.append(history[-1])  # Fusion can add a history step for a no-op.
            return {"applied": None, "variants": []}

        session.bridge.call.side_effect = settings
        session.undo.side_effect = undo
        with (patch.object(S, "session", session),
              patch("fusion_mcp.autoroute.require_idle"),
              patch("fusion_mcp.design_requirements.bound", return_value=None),
              patch("fusion_mcp.autoroute.run", side_effect=route),
              patch.object(S, "_routing_state", return_value={"segments": 0}),
              patch.object(S.time, "sleep")):
            with self.assertRaisesRegex(WriteFailed, "board did not change"):
                S.autoroute.__wrapped__()
        self.assertEqual(history, ["prior", "TopRouterVariant = 1"])
        self.assertEqual(session.undo.call_count, 2)
        session.record_write.assert_not_called()

    def test_native_drc_requires_fresh_result_and_rejects_any_failure(self):
        server = Mock()
        doc = {"document_id": "board"}
        server.session.errors.return_value = {"kind": "board", "count": 0, "errors": []}
        for response, accepted in [
            ({"raw": "", "messages": ["DRC: No errors."]}, True),
            ({"raw": ""}, False),
            ({"raw": "command failed", "messages": ["DRC: No errors."]}, False),
            ({"raw": "", "messages": ["DRC: No errors.", "Unable to start DRC"]}, False),
            ({"raw": "", "messages": ["DRC: No errors."], "dialogs": [{"text": "Cancel?"}]}, False),
        ]:
            with (self.subTest(response=response), patch.object(acceptance, "active_member", return_value=doc),
                  patch.object(acceptance, "verify_active")):
                server.session.bridge.call.return_value = response
                if accepted:
                    acceptance.native_check(server, "board", "DRC;", {})
                    server.session.errors.assert_called_with("board", expected_document_id="board")
                else:
                    with self.assertRaises(RuntimeError):
                        acceptance.native_check(server, "board", "DRC;", {})
