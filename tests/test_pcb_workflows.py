"""Exercise the same project from MCP, CLI and offline Python, with a guarded fake Fusion."""
import asyncio
import contextlib
from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from fusion_mcp import cli, projects, server
from fusion_offline.compiler.native import read_fusion_xml
from test_compiler_schema import minimal_design


class WorkflowsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.object(projects, "data_dir", lambda *p: str(self.root.joinpath("user", *p))))
        self.spec = self.root / "design.json"
        self.spec.write_bytes(json.dumps(minimal_design()).encode())
        self.sha = sha256(self.spec.read_bytes()).hexdigest()
        self.directory = self.root / "project"

    def start(self, **kwargs):
        from fusion_mcp import workflows
        self.w = workflows
        return workflows.start_project("Blink", str(self.directory), spec_path=str(self.spec),
                                       spec_sha256=self.sha, **kwargs)

    def cli(self, *args):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cli.main(list(args))
        self.assertEqual(code, 0, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_mcp_and_cli_share_one_portable_history(self):
        tools = {t.name for t in asyncio.run(server.mcp.list_tools())}
        names = {"start_project", "prepare_design_edit", "resume_project", "review_design",
                 "optimize_layout", "compare_revisions", "prepare_manufacturing"}
        self.assertFalse(names - tools)
        created = server.start_project("Blink", str(self.directory), spec_path=str(self.spec), spec_sha256=self.sha)
        uid = created["project_id"]
        result = self.cli("review-design", "--project", uid)
        self.assertEqual(result["summary"]["open_connections"], 5)
        self.assertEqual(result["summary"]["datasheets"], "unverified")
        self.assertTrue(Path(result["artifacts"]["html"]).is_file())
        self.assertNotIn("details", result)
        moved = self.directory.rename(self.root / "moved")
        self.assertEqual(self.cli("start-project", "--directory", str(moved))["project_id"], uid)
        resumed = server.resume_project("Blink", detailed=True)
        self.assertEqual(resumed["revision"], "rev-0001")
        self.assertTrue(Path(resumed["artifacts"]["html"]).is_relative_to(moved))
        self.assertIn("details", resumed)
        self.assertTrue(resumed["next_action"])

    def test_import_journal_is_pinned_and_never_replays_on_resume(self):
        receipt = self.start()
        uid = receipt["project_id"]
        args = [receipt["artifacts"]["manifest"], receipt["manifest_sha256"], "a" * 32, "dest", "test"]
        with patch("fusion_mcp.candidate_import.import_candidate") as submit:
            submit.return_value = {"status": "pending", "request_id": args[2]}
            server.import_eagle_candidate(*args, local_project=uid)
            self.assertEqual(self.w.resume_project(uid)["pending_imports"], {args[2]: "pending"})
            self.assertEqual(submit.call_count, 1)
            with self.assertRaisesRegex(ValueError, "pending"):
                self.w.optimize_layout(uid, receipt["revision"])
            submit.return_value = {"status": "pending", "request_id": "b" * 32}
            server.import_eagle_candidate(*args, local_project=uid)
            self.assertEqual(self.w.resume_project(uid)["pending_imports"], {args[2]: "pending"})
            submit.return_value = {"status": "state_unknown", "request_id": args[2]}
            server.import_eagle_candidate(*args, local_project=uid)
            self.assertEqual(server.import_eagle_candidate(*args, local_project=uid)["status"], "state_unknown")
            self.assertEqual(submit.call_count, 3)

    def test_interrupted_job_and_selection_guard(self):
        receipt = self.start()
        uid, rev = receipt["project_id"], receipt["revision"]
        with patch("fusion_mcp.project_optimize.plan_routing_job", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.w.optimize_layout(uid, rev, max_alternatives=1)
        self.assertEqual(self.w.resume_project(uid)["status"], "interrupted")
        with patch("fusion_mcp.project_optimize.requirements.regressions", return_value=["power"]):
            result = self.w.optimize_layout(uid, rev, max_alternatives=1)
        self.assertEqual(result["recommended_revision"], rev)
        self.assertIn("power", str(result["outstanding_issues"]))
        with self.assertRaisesRegex(ValueError, "accepted"):
            self.w.optimize_layout(uid, rev, select_revision="rev-0002")
        self.assertEqual(self.w.resume_project(uid)["revision"], rev)

    def test_terminal_import_reconciles_unknown_and_interrupted_without_replay(self):
        from fusion_mcp import candidate_import as ci
        receipt = self.start()
        uid, path = receipt["project_id"], receipt["artifacts"]["manifest"]
        journal = self.root / "journal"
        bridge = Mock()
        bridge.lock.hold.side_effect = lambda *args: contextlib.nullcontext()
        with (patch.object(ci, "data_dir", lambda *args: str(journal.joinpath(*args))),
              patch.object(server.session, "bridge", bridge), patch.object(ci, "import_candidate") as submit):
            for index in range(2):
                rid = str(index) * 32
                args = [path, receipt["manifest_sha256"], rid, "dest", "Test"]
                if not index:
                    submit.return_value = {"status": "state_unknown", "request_id": rid}
                    server.import_eagle_candidate(*args, local_project=uid)
                else:
                    submit.side_effect = OSError("interrupted")
                    with self.assertRaises(OSError):
                        server.import_eagle_candidate(*args, local_project=uid)
                pins = ci._validate(path, args[1], dict(request_id=rid, project_id="dest", name="Test", folder=""))
                file = journal / "candidate-imports" / (rid + ".json")
                terminal = dict(status="failed", request_id=rid)
                ci._write(file, dict(pins={**pins, "manifest_sha256": "a"*64}, result=terminal))
                with self.assertRaisesRegex(ValueError, "pins"):
                    server.import_eagle_candidate(*args, local_project=uid, reconcile_only=True)
                self.assertIn(rid, self.w.resume_project(uid)["pending_imports"])
                ci._write(file, dict(pins=pins, result=terminal))
                status = server.import_eagle_candidate(*args, local_project=uid, reconcile_only=True)
                self.assertEqual(status, terminal)
                self.assertEqual(self.w.resume_project(uid)["status"], "ready")
            self.assertEqual(submit.call_count, 2)
            bridge.call.assert_not_called()
            self.assertIn("work_board", self.w.prepare_design_edit(uid)["artifacts"])

    def test_reconcile_project_interruption_before_native_start(self):
        from fusion_mcp import candidate_import as ci
        receipt = self.start()
        uid, path = receipt["project_id"], receipt["artifacts"]["manifest"]
        bridge = Mock()
        bridge.lock.hold.side_effect = lambda *args: contextlib.nullcontext()
        write = ci._write

        def interrupt_start_marker(path, data):
            if data.get("stage") == "start_attempted":
                raise SystemExit
            write(path, data)

        with (patch.object(ci, "data_dir", lambda *p: str(self.root.joinpath(*p))),
              patch.object(server.session, "bridge", bridge),
              patch.object(ci.picker, "_session", return_value=dict(session_id="session", pid=1))):
            for index, (interruption, effect) in enumerate((("import_candidate", SystemExit),
                                                          ("_advance", SystemExit), ("_write", interrupt_start_marker))):
                rid = str(index) * 32
                args = [path, receipt["manifest_sha256"], rid, "dest", "Test"]
                with patch.object(ci, interruption, side_effect=effect):
                    with self.assertRaises(SystemExit):
                        server.import_eagle_candidate(*args, local_project=uid)
                low_level = self.root / "import-requests" / (rid + ".json")
                ci._write(low_level, {})
                self.assertEqual(server.import_eagle_candidate(
                    *args, local_project=uid, reconcile_only=True)["status"], "state_unknown")
                low_level.unlink()
                result = server.import_eagle_candidate(*args, local_project=uid, reconcile_only=True)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["native_status"], "not_started")
                self.assertEqual(server.import_eagle_candidate(*args), result)
                self.assertEqual(self.w.resume_project(uid)["status"], "ready")
        bridge.call.assert_not_called()

    def test_reconcile_cannot_infer_no_dispatch_from_lost_journals(self):
        from fusion_mcp import candidate_import as ci
        receipt = self.start()
        uid, rid = receipt["project_id"], "c" * 32
        args = [receipt["artifacts"]["manifest"], receipt["manifest_sha256"], rid, "dest", "Test"]
        bridge = Mock()
        bridge.lock.hold.side_effect = lambda *args: contextlib.nullcontext()
        with (patch.object(ci, "data_dir", lambda *p: str(self.root.joinpath(*p))),
              patch.object(server.session, "bridge", bridge),
              patch.object(ci.picker, "_session", return_value=dict(session_id="session", pid=1)),
              patch.object(ci.picker, "begin", side_effect=SystemExit)):
            with self.assertRaises(SystemExit):
                server.import_eagle_candidate(*args, local_project=uid)
            (self.root / "candidate-imports" / (rid + ".json")).unlink()
            result = server.import_eagle_candidate(*args, local_project=uid, reconcile_only=True)
            self.assertEqual(result["status"], "state_unknown")
            self.assertIn(rid, self.w.resume_project(uid)["pending_imports"])
        bridge.call.assert_not_called()

    def test_reconcile_existing_native_result_checks_destination(self):
        from fusion_mcp import candidate_import as ci
        receipt = self.start()
        path, rid = receipt["artifacts"]["manifest"], "b" * 32
        args = [path, receipt["manifest_sha256"], rid, "dest", "Test"]
        pins = ci._validate(path, args[1], dict(request_id=rid, project_id="dest", name="Test", folder=""))
        binding = dict(session_id="s", pid=5)
        ticket = dict(status="saved_linked", request_id=rid, session_id="s", expected=pins["expected"],
                      destination=dict(project_id="wrong", name="Test", folder="", folder_id="abc"),
                      staged=dict(board="b", schematic="s"), link_verification="verified_after_save",
                      documents=[dict(kind=k, data_file_id="file-" + k, document_id=k, project_id="dest",
                                      saved=True, modified=False) for k in ("board", "schematic", "design")])
        bridge = Mock()
        bridge.lock.hold.side_effect = lambda *args: contextlib.nullcontext()
        bridge.call.return_value = ticket
        with (patch.object(ci, "data_dir", lambda *p: str(self.root.joinpath(*p))),
              patch.object(ci.picker, "_session", return_value=binding)):
            ci._write(self.root / "candidate-imports" / (rid + ".json"),
                      dict(pins=pins, session=binding, result={"status": "state_unknown"}))
            with self.assertRaisesRegex(ValueError, "destination"):
                ci.inspect_terminal(bridge, *args, "")
            ticket["destination"]["project_id"] = "dest"
            self.assertEqual(ci.inspect_terminal(bridge, *args, ""), ticket)
            self.assertEqual([c.args[0] for c in bridge.call.call_args_list], ["eagle_pair_import_status"] * 2)

    def test_shared_deadline_includes_preparation_for_both_routers(self):
        from fusion_offline.compiler import routing_job, layout_repair
        self.start(settings={"budget": {"max_seconds_per_job": 10}})
        with projects.open_project("Blink") as p:
            c = p.candidate(p.head)
            # At entry the workflow has ten seconds left. Compiling and checking inputs costs eight.
            with (patch.object(routing_job, "monotonic", return_value=108, create=True),
                  patch.object(routing_job, "route_all", side_effect=ValueError("observed")) as route):
                with self.assertRaisesRegex(ValueError, "observed"):
                    routing_job.plan_routing_job(c.path, c.sha256, ["VCC"], output_directory=self.root, deadline=110)
                self.assertEqual(route.call_args.kwargs["budget"].max_seconds_per_job, 2)
            sch, board = c.read_artifact("schematic"), c.read_artifact("board")
            with (patch.object(layout_repair, "monotonic", return_value=108),
                  patch("fusion_offline.edit_router.route_edit_connection", side_effect=ValueError("observed")) as route):
                with self.assertRaisesRegex(ValueError, "observed"):
                    layout_repair.repair_layout(sch, board, sch, board, {"extra_nets": ["VCC"]}, deadline=110)
                self.assertEqual(route.call_args.kwargs["budget"].max_seconds_per_job, 2)

    def test_adopt_historical_candidate_check_cam_and_pin_report(self):
        receipt = self.start()
        original = Path(receipt["artifacts"]["manifest"])
        index = original.parent / "index.html"
        before = index.read_bytes()
        uid = self.w.start_project("Existing", manifest_path=str(original),
                                   manifest_sha256=receipt["manifest_sha256"])["project_id"]
        result = self.w.review_design(uid)
        self.assertNotEqual(index, Path(result["artifacts"]["html"]))
        self.assertEqual(before, index.read_bytes())
        with patch("fusion_mcp.project_review.gerbers.check", return_value={"ok": False, "problems": ["missing drill"]}) as cam:
            output = self.w.prepare_manufacturing(uid, gerbers_path="CAM.zip")
            self.assertEqual(output["summary"]["gerbers"], "fail")
            self.assertEqual(cam.call_args.kwargs["copper_layers"], 2)
        Path(output["artifacts"]["bom"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.w.resume_project(uid)

    def test_optimization_requires_selection_and_preserves_input(self):
        initial = self.start()
        manifest = Path(initial["artifacts"]["manifest"])
        before = manifest.read_bytes()
        uid, base = initial["project_id"], initial["revision"]
        job = self.w.optimize_layout(uid, base, max_alternatives=1)
        self.assertEqual(job["revision"], base)
        self.assertEqual(self.w.resume_project(uid)["revision"], base)
        best = job["recommended_revision"]
        self.assertEqual(self.w.resume_project(uid)["recommended_revision"], best)
        self.assertNotEqual(best, base)
        self.assertEqual(job["alternatives"][0]["summary"]["open_connections"], 0)
        self.assertEqual(self.w.optimize_layout(uid, base, max_alternatives=1)["recommended_revision"], best)
        diff = self.cli("compare-revisions", "--project", uid, "--before", base, "--after", best)
        self.assertEqual(diff["summary"]["open_connections_delta"], -5)
        self.assertIn("VCC", Path(diff["artifacts"]["html"]).read_text(encoding="utf-8"))
        chosen = self.w.optimize_layout(uid, base, select_revision=best)
        self.assertEqual(chosen["revision"], best)
        self.assertEqual(manifest.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "revision"):
            self.w.optimize_layout(uid, base, select_revision=best)
        fab = self.w.prepare_manufacturing(uid, best)
        for key in ("bom", "cpl", "bom_excluded", "cpl_excluded", "report"):
            self.assertTrue(Path(fab["artifacts"][key]).is_file())
        self.assertEqual(fab["summary"]["gerbers"], "unverified")
        self.assertEqual(fab["summary"]["orientation"], "unverified")
        self.assertNotEqual(fab["status"], "pass")

    def test_one_job_scope_does_not_restrict_further_optimization(self):
        initial = self.start()
        uid, base = initial["project_id"], initial["revision"]
        first = self.w.optimize_layout(uid, base, selected_nets=["VCC"], max_alternatives=1)
        rev = first["recommended_revision"]
        selected = self.w.optimize_layout(uid, base, select_revision=rev)
        self.assertEqual(selected["summary"]["open_connections"], 4)
        second = self.w.optimize_layout(uid, rev, max_alternatives=1)
        self.assertEqual(second["status"], "recommended", second["outstanding_issues"])
        last = self.w.optimize_layout(uid, rev, select_revision=second["recommended_revision"])
        self.assertEqual(last["summary"]["open_connections"], 0)
        self.assertTrue(last["summary"]["import_eligible"])
        self.assertIn("manifest_sha256", last)
        with projects.open_project(uid) as p:
            def routing(revision):
                return json.loads(p.candidate(revision).read_artifact("routing_intent"))["routing"]
            for revision in (rev, last["revision"]):
                self.assertEqual(routing(revision)["selected_nets"], routing(base)["selected_nets"])
                self.assertEqual(routing(revision)["budget"], routing(base)["budget"])

    def test_optimizer_does_not_replay_results_from_a_previous_router(self):
        initial = self.start()
        uid, base = initial["project_id"], initial["revision"]
        with patch("fusion_offline.compiler.ROUTER_CONTRACT_VERSION", 9):
            first = self.w.optimize_layout(uid, base, selected_nets=["VCC"], max_alternatives=1)
        next_run = self.w.optimize_layout(uid, base, selected_nets=["VCC"], max_alternatives=1)
        self.assertNotEqual(first["recommended_revision"], next_run["recommended_revision"])
        self.assertEqual(self.w.resume_project(uid)["revision"], base)

    def test_one_job_override_keeps_declared_default_nets(self):
        spec = minimal_design()
        spec["routing"]["selected_nets"] = ["GND"]
        self.spec.write_bytes(json.dumps(spec).encode())
        self.sha = sha256(self.spec.read_bytes()).hexdigest()
        initial = self.start()
        uid, base = initial["project_id"], initial["revision"]
        first = self.w.optimize_layout(uid, base, selected_nets=["VCC"], max_alternatives=1)
        rev = first["recommended_revision"]
        self.w.optimize_layout(uid, base, select_revision=rev)
        second = self.w.optimize_layout(uid, rev, max_alternatives=1)
        self.assertEqual(second["status"], "recommended", second["outstanding_issues"])
        self.assertEqual(second["alternatives"][0]["summary"]["open_connections"], 3)
        with projects.open_project(uid) as p:
            c = p.candidate(second["recommended_revision"])
            self.assertEqual(json.loads(c.read_artifact("routing_request"))["policy"]["selected_nets"], ["GND"])

    def test_optimization_scope_protection_and_source_drift(self):
        initial = self.start(settings={"protected_nets": ["VCC"]})
        uid, base = initial["project_id"], initial["revision"]
        with self.assertRaisesRegex(ValueError, "protected"):
            self.w.optimize_layout(uid, base, selected_nets=["VCC"])
        no_work = self.w.optimize_layout(uid, base, selected_nets=[])
        self.assertEqual(no_work["status"], "skipped")
        limited = self.w.optimize_layout(uid, base, max_alternatives=3)
        self.assertLessEqual(len(limited["alternatives"]), 3)
        self.assertGreaterEqual(limited["alternatives"][0]["summary"]["open_connections"], 1)
        self.spec.write_bytes(b"changed")
        self.assertEqual(self.w.resume_project(uid)["status"], "stale")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.w.optimize_layout(uid, base, select_revision=limited["recommended_revision"])

    def test_invalid_edit_or_source_does_not_publish_or_watch_bad_geometry(self):
        initial = self.start()
        uid, rev = initial["project_id"], initial["revision"]
        edit = self.w.prepare_design_edit(uid)
        board = Path(edit["artifacts"]["work_board"])
        sch = edit["artifacts"]["work_schematic"]
        original = board.read_bytes()
        xml = ET.fromstring(original)
        xml.find("./drawing/board/elements/element").set("x", "bad")
        board.write_bytes(ET.tostring(xml))
        empty = self.w.start_project("New")["project_id"]
        with self.assertRaisesRegex(ValueError, "bad"):
            self.w.prepare_design_edit(uid, rev, edited_board=str(board))
        with self.assertRaisesRegex(ValueError, "bad"):
            self.w.prepare_design_edit(empty, source_board=str(board), source_schematic=sch)
        board.write_bytes(original.replace(b"<board>", b"<board><!--corrected-->"))
        with patch("fusion_mcp.project_design.Design.work_copy", side_effect=OSError("no space")):
            with self.assertRaisesRegex(OSError, "no space"):
                self.w.prepare_design_edit(uid, rev, edited_board=str(board))
        self.assertEqual(self.w.resume_project(uid)["revision"], rev)
        self.assertEqual(self.w.resume_project(empty)["status"], "empty")
        self.assertEqual(self.w.prepare_design_edit(uid, rev, edited_board=str(board))["revision"], "rev-0002")
        self.assertEqual(self.w.prepare_design_edit(empty, source_board=str(board),
                                                    source_schematic=sch)["revision"], "rev-0001")

    def test_native_pair_edit_keeps_baseline_and_archives(self):
        self.start()
        files = {}
        with projects.open_project("Blink") as p:
            for kind, ext in (("board", "brd"), ("schematic", "sch")):
                path = self.root / ("source.f" + ext)
                with ZipFile(path, "w") as archive:
                    archive.writestr("Manifest.dat", b"metadata")
                    archive.writestr(f"{kind}/electron.BlobParts/ExtFile.test.{ext}",
                                     p.candidate(p.head).read_artifact(kind))
                files["source_" + kind] = str(path)
        uid = self.w.start_project("Edit")["project_id"]
        edit = self.w.prepare_design_edit(uid, **files)
        xml = Path(edit["artifacts"]["work_board"])
        self.assertEqual(Path(edit["artifacts"]["fusion_board"]).read_bytes(), Path(files["source_board"]).read_bytes())
        original = xml.read_bytes()
        xml.write_bytes(original.replace(b'dpMaxLengthDifference" value="0.5mm"', b'dpMaxLengthDifference" value="0.8mm"'))
        with self.assertRaisesRegex(ValueError, "baseline"):
            self.w.prepare_design_edit(uid, edit["revision"], edited_board=str(xml))
        xml.write_bytes(original.replace(b"<board>", b"<board><!--adjusted-->"))
        next_edit = self.w.prepare_design_edit(uid, edit["revision"], edited_board=str(xml))
        self.assertNotEqual(edit["revision"], next_edit["revision"])
        self.assertEqual(read_fusion_xml(Path(next_edit["artifacts"]["fusion_board"]).read_bytes(), "board"),
                         xml.read_bytes())
        self.assertIsNone(self.w.review_design(uid)["summary"]["import_eligible"])

    def test_live_checks_require_exact_clean_export_and_distinct_versions(self):
        self.start()
        uid = self.w.start_project("Linked")["project_id"]
        with projects.open_project("Blink") as p:
            xml = {k: p.candidate(p.head).read_artifact(k) for k in ("board", "schematic")}
        docs = {k: dict(kind=k, name=k, document_id=k, data_file_id="f-" + k,
                        project_id="P", version=v, saved=True, modified=False)
                for k, v in (("board", 7), ("schematic", 3))}
        mock = Mock()
        mock.bridge.lock.hold.side_effect = lambda *args: contextlib.nullcontext()
        active = ["board"]
        mock.context.side_effect = lambda kind=None: dict(active_document=docs[active[0]], target_document=docs.get(kind))
        mock.export.side_effect = lambda kind, **kw: xml[kind]
        mock.activate.side_effect = lambda kind, **kw: active.__setitem__(0, kind)
        mock.native_errors.side_effect = lambda *a, **kw: server.Session.native_errors(mock, *a, **kw)
        mock.run.side_effect = lambda command, *a, **kw: {"raw": command.rstrip(";") + ": No errors."}
        mock.errors.side_effect = lambda kind, **kw: {"kind": kind, "count": 0, "errors": []}
        with patch.object(server, "session", mock):
            docs["schematic"]["modified"] = True
            with self.assertRaisesRegex(ValueError, "saved|modified"):
                self.w.prepare_design_edit(uid, from_fusion=True)
            docs["schematic"]["modified"] = False
            result = self.w.prepare_design_edit(uid, from_fusion=True)
            self.assertNotIn("fusion_board", result["artifacts"])
            self.assertEqual(self.w.review_design(uid, native_checks=True)["summary"]["native_drc"], "pass")
            self.assertEqual(active, ["board"])
            for kind, doc in docs.items():
                doc["document_id"] = "reopened-" + kind
            self.assertEqual(self.w.resume_project(uid, check_fusion=True)["status"], "ready")
            docs["board"]["version"] += 1
            self.assertEqual(self.w.resume_project(uid, check_fusion=True)["status"], "stale")
            with self.assertRaisesRegex(ValueError, "changed"):
                self.w.review_design(uid, native_checks=True)
            self.assertEqual(mock.run.call_count, 2)

            docs["board"]["version"] -= 1
            mock.run.side_effect = None
            mock.run.return_value = {"raw": "command failed"}
            stale = self.w.review_design(uid, native_checks=True)["summary"]
            self.assertEqual((stale["native_erc"], stale["native_drc"]), ("unverified", "unverified"))
