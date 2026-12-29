from contextlib import nullcontext
import os
from pathlib import Path
import re
import runpy
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fusion_mcp import autoroute, server, staleness
from fusion_mcp.bridge import Bridge, BridgeOpError, BridgeUnavailable
from fusion_mcp.session import Snapshot, WriteFailed, WriteUncertain
from fusion_offline.gerbers import copper_artwork
from test_document_lifecycle import Document, Product, family
from test_server import load_addin


class FusionReviewRegressions(unittest.TestCase):
    def test_export_reads_resolved_board_product(self):
        addin = load_addin()
        design, schematic, board = family()
        schematic.schematic.linkedBoard = Product(name="other")
        addin._app = SimpleNamespace(activeDocument=schematic, activeProduct=schematic.schematic)
        addin._docs = lambda: [design, schematic, board]
        addin._kind_of = lambda doc: doc.kind
        addin._product_kind = lambda: "schematic"
        addin._active_product = lambda kind: schematic.schematic
        addin._export_product = Mock()
        addin.op_export({"kind": "board", "expected_document_id": addin._document_id(schematic),
                         "target_document_id": addin._document_id(board)})
        self.assertIs(addin._export_product.call_args.args[0], board.board)

    def test_close_does_not_discard_a_reopened_document(self):
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                self._close_reopened(pinned)

    def _close_reopened(self, pinned):
        addin = load_addin()
        design, schematic, board = family()
        docs = [design, schematic, board]
        schematic.dataFile = SimpleNamespace(id="file", versionId="rev")
        replacement = Document(schematic.name, "schematic", modified=True)
        replacement.dataFile = schematic.dataFile
        addin._kind_of = lambda doc: doc.kind
        addin._docs = lambda: [doc for doc in docs if not doc.closed]
        addin.op_context = Mock(return_value={})

        def switch(_):
            if board.closed and not schematic.closed:
                schematic.closed = True
                docs.append(replacement)

        addin._settle = switch
        args = {"name": design.name, "discard_changes": True}
        if pinned:
            args["expected_document_ids"] = [addin._document_id(doc) for doc in docs]
        with self.assertRaises(addin.BridgeError):
            addin.op_close_design(args)
        self.assertFalse(replacement.closed)

    def test_same_named_libraries_are_not_closed(self):
        addin = load_addin()
        docs = [Document("Lib", "library"), Document("Lib", "library")]
        addin._kind_of = lambda doc: doc.kind
        addin._docs = lambda: docs
        addin._settle = Mock()
        addin.op_context = Mock()
        with self.assertRaises(addin.BridgeError):
            addin.op_close({"name": "Lib"})
        self.assertFalse(any(doc.closed for doc in docs))

    def test_library_close_checks_document_disappeared(self):
        addin = load_addin()
        library = Document("Lib", "library")
        addin._docs = lambda: [library]
        addin._kind_of = lambda doc: doc.kind
        addin._settle = Mock()
        addin.op_context = Mock()
        with self.assertRaisesRegex(addin.BridgeError, "still open"):
            addin.op_close({"name": "Lib"})

    def test_unavailable_fusion_version_blocks_3d_attach(self):
        with patch.object(server, "session") as session:
            session.bridge.call.side_effect = [BridgeUnavailable("ping failed"),
                                               {"package": "PKG", "devices": [{"packages3d": ["PKG"]}]}]
            with self.assertRaises(ValueError):
                server.attach_3d_model.__wrapped__("PKG", "part.step", name="PKG")
            self.assertEqual([call.args[0] for call in session.bridge.call.call_args_list], ["ping"])

    def test_old_package_link_does_not_verify_replacement(self):
        with patch.object(server, "session") as session, patch.object(server, "_check_3d_build"):
            session.context.return_value = {"active_editor": "library", "active_document": {"document_id": "lib"}}
            session.bridge.call.return_value = {"package": "PKG", "devices": [{"packages3d": ["PKG"]}]}
            with self.assertRaises(WriteFailed):
                server.attach_3d_model.__wrapped__("PKG", "part.step", name="PKG_V2")

    def test_3d_attach_stops_if_name_in_use_or_previous_links_unreadable(self):
        existing = {"devices": [{"package": "PKG", "packages3d": ["PKG"]}]}
        for name, response in (("PKG", existing), (None, BridgeUnavailable("lookup failed"))):
            with (self.subTest(name=name), patch.object(server, "session") as session,
                  patch.object(server, "_check_3d_build")):
                session.context.return_value = {"active_editor": "library", "active_document": {"document_id": "lib"}}
                session.bridge.call.side_effect = [response, existing]
                with self.assertRaises((WriteFailed, BridgeUnavailable)):
                    server.attach_3d_model.__wrapped__("PKG", "part.step", name=name)
                self.assertEqual([c.args[0] for c in session.bridge.call.call_args_list], ["lib_device3d"])

    def test_3d_attach_never_imports_into_an_existing_design(self):
        addin = load_addin()
        lib, existing = Document("lib", "library"), Document("Existing CAD", "other")
        design = SimpleNamespace(rootComponent=SimpleNamespace(occurrences=SimpleNamespace(count=0)))
        fusion = ModuleType("adsk.fusion")
        fusion.Design = SimpleNamespace(cast=lambda product: product)
        addin.adsk.fusion = fusion
        addin._app = SimpleNamespace(activeDocument=lib, executeTextCommand=Mock(), importManager=Mock())
        addin._app.importManager.importToTarget.return_value = False
        addin._docs = lambda: [lib, existing]
        addin._ui = Mock()

        def switch(_):
            addin._app.activeDocument = existing
            addin._app.activeProduct = design

        def export(path):
            Path(path).write_text('<eagle><package name="PKG"/></eagle>', encoding="utf-8")

        addin._settle = switch
        addin._active_product = lambda _: SimpleNamespace(exportManager=SimpleNamespace(
            createEagleLbrExportOptions=lambda path: path, execute=export))
        with TemporaryDirectory() as folder, patch.dict(sys.modules, {"adsk": addin.adsk, "adsk.fusion": fusion}):
            addin.WORK_DIR = folder
            step = Path(folder) / "part.step"
            step.touch()
            with self.assertRaises(addin.BridgeError):
                addin.op_create_package3d({"package": "PKG", "step_path": str(step)})
        addin._app.importManager.importToTarget.assert_not_called()

    def test_empty_final_copper_fails_artwork(self):
        self.assertFalse(copper_artwork(
            "%FSLAX34Y34*%%MOMM*%%ADD10C,1.0*%D10*X10000Y10000D03*%LPC*%X10000Y10000D03*M02*"))

    def test_link_checks_remove_only_transient_exports(self):
        addin = load_addin()
        design, schematic, board = family()
        docs = [design, schematic, board]
        addin._kind_of = lambda doc: doc.kind
        with TemporaryDirectory() as folder:
            root = Path(folder)
            addin.WORK_DIR = folder
            baseline = {kind: {"path": str(root / kind)} for kind in ("schematic", "board")}
            for export in baseline.values():
                Path(export["path"]).write_bytes(b"data")

            def export(_, kind):
                path = root / f"export-{len(list(root.iterdir()))}.{'brd' if kind == 'board' else 'sch'}"
                path.write_bytes(b"data")
                return {"path": str(path)}

            addin._export_product = export
            addin._verify_import_links(design, schematic, board, docs, baseline)
            self.assertEqual({p.name for p in root.iterdir()}, {"schematic", "board"})

    def test_failed_native_export_removes_its_partial_file(self):
        addin = load_addin()
        with TemporaryDirectory() as folder:
            addin.WORK_DIR = folder
            retained = Path(folder) / "export-kept.brd"
            retained.write_bytes(b"prior export")
            for raises in (False, True):
                def execute(path):
                    Path(path).write_bytes(b"partial")
                    if raises:
                        raise RuntimeError("export interrupted")
                    return False

                em = SimpleNamespace(createEagleBrdExportOptions=lambda path: path, execute=execute)
                with self.subTest(raises=raises), self.assertRaises(RuntimeError if raises else addin.BridgeError):
                    addin._export_product(SimpleNamespace(exportManager=em, name="PCB"), "board")
                self.assertEqual(list(Path(folder).iterdir()), [retained])

    def test_live_basic_board_stops_before_writing_on_context_mismatch(self):
        fake = Mock()
        fake.get_context.return_value = {"active_document": {"name": "other", "document_id": "production"}}
        fake.list_parts.return_value = [{"ref": "R1", "angle": 0, "side": "top", "x_mm": 1, "y_mm": 2}]
        with (patch("fusion_mcp.server", fake),
              patch.object(sys, "argv", ["e2e_basic_board.py", "--document-id", "disposable"]),
              patch("builtins.print")):
            try:
                runpy.run_path(str(Path(__file__).parent / "live/e2e_basic_board.py"), run_name="__main__")
            except (SystemExit, RuntimeError):
                pass
        fake.move_part.assert_not_called()

    def test_staleness_reports_both_areas(self):
        addin = str(Path(staleness.ADDIN_DIR) / "addin.py")
        with (patch.object(staleness, "newest", side_effect=lambda server_only=False, **kwargs:
                (105, addin) if kwargs.get("addin_only") else (106, "server.py")),
              patch.object(staleness, "STARTED", 100),
              patch.object(staleness, "_cache", {"at": -1000, "note": None})):
            note = staleness.note(lambda: 0)
        self.assertIn("addin.py changed", note)
        self.assertIn("server.py changed", note)

    def test_staleness_finds_nested_compiler_changes(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            server_root, offline_root = root / "server", root / "offline"
            addin_root = server_root / "addin" / "FusionElectronicsMCP"
            updated = offline_root / "compiler" / "validate.py"
            updated.parent.mkdir(parents=True)
            addin_root.mkdir(parents=True)
            updated.touch()
            os.utime(updated, (500, 500))
            import fusion_offline

            with (patch.object(fusion_offline, "__file__", str(offline_root / "__init__.py")),
                  patch.object(staleness, "ADDIN_DIR", str(addin_root)),
                  patch.object(staleness, "_DIRS", [str(server_root), str(addin_root), str(offline_root)])):
                self.assertEqual(staleness.newest(server_only=True), (500, str(updated)))

    def test_old_bridge_cannot_accept_new_document_guards(self):
        bridge = Bridge()
        with (patch.object(bridge, "transport", return_value="addin"),
              patch.object(bridge, "_info", return_value={"addin_version": "0.15.1", "protocol": 1}),
              patch("fusion_mcp.bridge.socket.create_connection") as connect):
            for op in ("pours", "elements3d", "update_libraries", "export", "create_package3d"):
                with self.subTest(op=op), self.assertRaises(BridgeOpError):
                    bridge._call(op, {"expected_document_id": "A", "target_document_id": "B"})
            for op in ("close_library", "close_design"):
                with self.subTest(op=op), self.assertRaises(BridgeOpError):
                    bridge._call(op, {"name": "A"})
        connect.assert_not_called()

    def test_public_autoroute_checks_existing_window_before_work(self):
        existing = SimpleNamespace(title="Routing Variants Dialog", is_toast=False)
        with (patch.object(server, "session") as session,
              patch.object(autoroute.dg, "supported", return_value=True),
              patch.object(autoroute.dg, "windows", return_value=[existing])):
            session.bridge.lock.hold.return_value = nullcontext()
            session.bridge._info.return_value = {"pid": 1}
            result = server.autoroute.__wrapped__()
        self.assertEqual(result["status"], "state_unknown")
        session.edit_target.assert_not_called()
        session.bridge.call.assert_not_called()

    def test_silent_auto_load_does_not_claim_settings_restored(self):
        settings = "[Default]\nTopRouterVariant = 1"
        restore_paths = []

        def command(op, args, **kwargs):
            nonlocal settings
            text = args["commands"]
            path = Path(re.search("'([^']+)'", text).group(1))
            if text.startswith("AUTO SAVE"):
                path.write_text(settings, encoding="utf-8")
            elif path.name == "job.ctl":
                settings = path.read_text(encoding="utf-8")
            else:
                restore_paths.append(path)
            return {"raw": ""}

        with (TemporaryDirectory() as folder, patch("tempfile.tempdir", folder),
              patch.object(server, "session") as session,
              patch("fusion_mcp.design_requirements.bound", return_value=None),
              patch.object(autoroute.dg, "supported", return_value=False),
              patch.object(autoroute, "run", return_value={"applied": {}, "variants": [],
                                                           "seconds": 1, "other_dialogs": []}),
              patch.object(server, "_routing_state", side_effect=[{"segments": 0}, {"segments": 1}])):
            session.bridge.lock.hold.return_value = nullcontext()
            session.edit_target.return_value = ({"document_id": "B"}, {"document_id": "B"})
            session.snapshot.side_effect = [Snapshot(board_xml=b"before"), Snapshot(board_xml=b"after")]
            session.bridge.call.side_effect = command
            with self.assertRaisesRegex(WriteUncertain, "original settings"):
                server.autoroute.__wrapped__()
            self.assertTrue(restore_paths[0].exists())
