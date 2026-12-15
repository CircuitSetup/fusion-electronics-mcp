"""Portable, crash-safe project storage."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_compiler_schema import minimal_design


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.assertIsNotNone(importlib.util.find_spec("fusion_mcp.projects"))
        from fusion_mcp import projects
        self.enterContext(patch.object(projects, "data_dir", lambda *parts: str(self.root.joinpath("user", *parts))))
        self.store = projects

    def test_move_and_attach_by_id(self):
        old = self.root / "board"
        project = self.store.create("LED", old)
        with self.store.open_project("LED") as p:
            p.publish(lambda stage: (stage / "notes").write_bytes(b"pcb"), kind="source")
        dest = old.rename(self.root / "relocated")
        self.store.register(dest)
        with self.store.open_project(project.id) as p:
            self.assertEqual(p.root, dest)
            self.assertEqual(p.head, "rev-0001")
            self.assertNotIn(str(old), (dest / "project.json").read_text())
        file = dest / "revisions" / "rev-0001" / "notes"
        file.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            with self.store.open_project("LED"):
                pass

    def test_ambiguous_names_and_stale_writers(self):
        a = self.store.create("LED", self.root / "first")
        self.store.create("LED", self.root / "second")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            with self.store.open_project("led"):
                pass
        with self.store.open_project(a.id) as p:
            p.publish(lambda stage: (stage / "test").write_bytes(b"a"), kind="source")
        def publish(name):
            try:
                with self.store.open_project(a.id, expected_revision="rev-0001") as writer:
                    writer.publish(lambda stage: (stage / "test").write_bytes(name), kind="edit")
                return "saved"
            except ValueError as exc:
                self.assertIn("revision", str(exc))
                return "stale"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(publish, (b"b", b"c")), ["saved", "stale"])

    def test_interrupted_publication_does_not_change_head(self):
        p = self.store.create("Controller", self.root / "controller")
        with self.assertRaises(OSError):
            with self.store.open_project(p.id) as writer:
                def fail(stage):
                    (stage / "data").write_bytes(b"half")
                    raise OSError("interrupted")
                writer.publish(fail, kind="edit")
        with self.store.open_project(p.id) as restored:
            self.assertIsNone(restored.head)
            self.assertEqual(list((p.root / "revisions").iterdir()), [])

    def test_portable_spec_and_evidence(self):
        raw = json.dumps(minimal_design()).encode()
        spec = self.root / "spec.json"
        spec.write_bytes(raw)
        req = self.root / "requirements.json"
        req.write_text(json.dumps({"version": 1, "requirements": [], "devices": {}}))
        project = self.store.create("Portable", self.root / "portable", spec_path=str(spec),
                                    spec_sha256=sha256(raw).hexdigest(), requirements_path=str(req))
        dest = project.root.rename(self.root / "new-place")
        self.store.register(dest)
        with self.store.open_project(project.id) as restored:
            for asset in restored.design()["templates"].values():
                self.assertTrue(Path(asset["path"]).is_relative_to(dest))
                self.assertEqual(sha256(Path(asset["path"]).read_bytes()).hexdigest(), asset["sha256"])
            self.assertEqual(restored.requirements()[0]["version"], 1)
            self.assertEqual(restored.head, "rev-0001")
        with self.assertRaisesRegex(ValueError, "relative|traversal"):
            restored.path("../../outside")
