"""Portable PCB project storage. Only the discovery index contains machine paths."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from fusion_offline import requirements as rules
from fusion_offline.compiler.canonical import canonical_json_bytes
from fusion_offline.compiler.compile import compile_candidate
from fusion_offline.compiler.manifest import load_candidate_manifest
from fusion_offline.compiler.model import load_design_spec
from fusion_offline.compiler.paths import (
    _check_parents, _local_path, _read_local_file, atomic_directory, atomic_write,
    normalize_artifact_path, read_pinned_file,
)

from . import data_dir
from .fusion_lock import FusionLock

LIMIT = 64 * 1024 * 1024
FOLDERS = ("sources", "libraries", "datasheets", "requirements", "revisions", "routing-jobs",
           "reviews", "manufacturing", "work")


def _json(path):
    return json.loads(_read_local_file(path, 8 * 1024 * 1024))


def _files(folder):
    return {p.relative_to(folder).as_posix(): sha256(_read_local_file(p, LIMIT)).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def _lock(key):
    return FusionLock(data_dir("project-locks", key + ".lock")).hold("PCB project " + key)


def _index():
    try:
        return _json(Path(data_dir("project-index.json")))
    except FileNotFoundError:
        return {}


def _read_project(root):
    data = _json(root / "project.json")
    if (data.get("version") != 1 or not re.fullmatch("[0-9a-f]{32}", data.get("id", ""))
            or not isinstance(data.get("name"), str) or not isinstance(data.get("revisions"), dict)):
        raise ValueError("Invalid project or unsupported project version")
    return Project(root, data)


def register(directory, *, origins=None):
    """Attach a moved folder. Two different active copies cannot share one identity."""
    root = _local_path(directory)
    key = _read_project(root).id
    with _lock(key):
        project = _read_project(root)
        if project.id != key:
            raise ValueError("Project identity changed during registration")
        project.verify()
        with _lock("index"):
            index = _index()
            old = index.get(project.id)
            if old and Path(old["root"]) != root and (Path(old["root"]) / "project.json").exists():
                raise ValueError("A different copy of this project is registered at " + old["root"])
            index[project.id] = {"name": project.name, "root": str(root),
                                 "origins": origins or (old or {}).get("origins", {})}
            atomic_write(Path(data_dir("project-index.json")), canonical_json_bytes(index))
    return project


@contextmanager
def open_project(project, expected_revision=None):
    with _lock("index"):
        index = _index()
        matches = [k for k, row in index.items() if row["name"].casefold() == project.casefold()]
        if project in index:
            matches = [project]
        if not matches:
            raise ValueError("Project not registered. Use start_project with its directory.")
        if len(matches) > 1:
            raise ValueError("Project name is ambiguous. Use one ID: " + ", ".join(matches))
        key, = matches
        root = _local_path(index[key]["root"], require_absolute=True)
    with _lock(key):
        p = _read_project(root)
        if p.id != key:
            raise ValueError("Registered project identity changed")
        if expected_revision is not None and p.head != expected_revision:
            raise ValueError(f"Current revision is {p.head}, expected {expected_revision}. Resume before editing.")
        p.origins = index[key].get("origins", {})
        p.verify()
        yield p


class Project:
    def __init__(self, root, data):
        self.root = root
        self.data = data
        self.id = data["id"]
        self.name = data["name"]
        self.origins = {}

    @property
    def head(self):
        return self.data["current"]

    def path(self, relative):
        if normalize_artifact_path(relative) != relative:
            raise ValueError("Project paths must be relative and normalized")
        path = _local_path(self.root / relative)
        _check_parents(path)
        return path

    def save(self):
        atomic_write(self.root / "project.json", canonical_json_bytes(self.data))

    def verify(self):
        for path, pin in self.data["assets"].items():
            read_pinned_file(self.path(path), pin, LIMIT)
        for revision, row in self.data["revisions"].items():
            if not re.fullmatch(r"rev-[0-9]{4,}", revision) or not row["files"]:
                raise ValueError("Invalid revision")
            for file, pin in row["files"].items():
                read_pinned_file(self.path(f"revisions/{revision}/{file}"), pin, LIMIT)
        if self.head and self.head not in self.data["revisions"]:
            raise ValueError("Missing current revision")
        for row in self.data["operations"].values():
            for path, pin in row.get("files", {}).items():
                read_pinned_file(self.path(path), pin, LIMIT)

    def watch(self, source, pin):
        self.origins[str(_local_path(source))] = pin

    def save_origins(self):
        with _lock("index"):
            index = _index()
            index[self.id]["origins"] = self.origins
            atomic_write(Path(data_dir("project-index.json")), canonical_json_bytes(index))

    def drift(self):
        changed = []
        for path, pin in self.origins.items():
            try:
                read_pinned_file(path, pin, LIMIT)
            except (OSError, ValueError) as exc:
                changed.append(str(exc))
        return changed

    def output(self, folder, revision, files, summary):
        """Keep generated reports outside immutable candidate directories."""
        key = uuid4().hex
        relative = f"{folder}/{revision}-{key}"
        with atomic_directory(self.path(relative)) as stage:
            for filename, content in files.values():
                atomic_write(stage / filename, content)
        paths = {k: f"{relative}/{name}" for k, (name, _) in files.items()}
        self.data["operations"][key] = dict(
            revision=revision, kind=folder, summary=summary, artifacts=paths,
            files={paths[k]: sha256(raw).hexdigest() for k, (_, raw) in files.items()})
        self.data["last_output"] = key
        self.save()
        return paths

    def asset(self, relative):
        return read_pinned_file(self.path(relative), self.data["assets"][relative], LIMIT)

    def file(self, revision, filename):
        row = self.data["revisions"][revision]
        pin = row["files"][filename]
        return read_pinned_file(self.path(f"revisions/{revision}/{filename}"), pin, LIMIT)

    def candidate(self, revision):
        row = self.data["revisions"][revision]
        key = "candidate/candidate-manifest.json"
        if key in row["files"]:
            return load_candidate_manifest(self.path(f"revisions/{revision}/{key}"), row["files"][key])

    def publish(self, build, *, kind, select=True, check=None, **metadata):
        """Publish bytes before changing the index. Never reuse an orphan after a crash."""
        n = len(self.data["revisions"]) + 1
        while self.path(f"revisions/rev-{n:04d}").exists():
            n += 1
        revision = f"rev-{n:04d}"
        target = self.path("revisions/" + revision)
        with atomic_directory(target) as stage:
            build(stage)
            files = _files(stage)
            if not files:
                raise ValueError("Cannot publish an empty revision")
            record = dict(kind=kind, parent=self.head, files=files, **metadata)
            if check:
                check(stage, revision, record)
        self.data["revisions"][revision] = record
        if select:
            self.data["current"] = revision
        self.save()
        return revision

    def design(self):
        """Materialize compiler paths on the current machine without rewriting the pinned source."""
        spec = json.loads(self.asset("sources/design.json"))
        for row in [*spec["templates"].values(), *spec["libraries"]]:
            relative = self.data["spec_assets"][row["sha256"].lower() + Path(row["path"]).suffix.lower()]
            row["path"] = str(self.path(relative))
        return spec

    def store(self, folder, raw, suffix, expected=None):
        digest = sha256(raw).hexdigest()
        if expected and digest != expected.lower():
            raise ValueError("Evidence SHA-256 mismatch")
        key = f"{folder}/{digest}{suffix}"
        atomic_write(self.path(key), raw)
        self.data["assets"][key] = digest
        return key

    def capture_requirements(self, path, expected=None):
        source = _local_path(path)
        raw = _read_local_file(source, LIMIT)
        spec = rules.validate(json.loads(raw.decode("utf-8-sig")))
        bundle = {"file": self.store("requirements", raw, ".json", expected), "sources": {}, "devices": {}}
        self.watch(source, self.data["assets"][bundle["file"]])

        def copy(path, folder, pin=None):
            path = _local_path(path)
            key = self.store(folder, _read_local_file(path, LIMIT), path.suffix.lower(), pin)
            self.watch(path, self.data["assets"][key])
            return key

        for name, row in spec.get("sources", {}).items():
            manifest = source.parent / row["manifest_path"]
            key = copy(manifest, "datasheets")
            data = json.loads(self.asset(key))
            if data["sha256"] != row["sha256"]:
                raise ValueError("Requirements and datasheet hashes disagree")
            copy(manifest.parent / data["pdf_path"], "datasheets", row["sha256"])
            for page in data.get("inspected_pages", {}).values():
                for field in ("text", "image"):
                    copy(manifest.parent / page[field + "_path"], "datasheets", page[field + "_sha256"])
            bundle["sources"][name] = key
        for ref, row in spec.get("devices", {}).items():
            files = {}
            if row.get("part_path"):
                files["part"] = copy(source.parent / row["part_path"], "libraries")
            if row.get("pin_evidence_path"):
                path = source.parent / row["pin_evidence_path"]
                files["pins"] = copy(path, "requirements")
                pins = json.loads(self.asset(files["pins"]))
                for label, obj in (("pin_source", pins), ("land_source", pins.get("land_pattern", {}))):
                    if obj.get("source"):
                        files[label] = copy(path.parent / obj["source"], "datasheets")
            bundle["devices"][ref] = files
        return bundle

    def requirements(self, revision=None):
        record = self.data["revisions"].get(revision or self.head, {})
        bundle = record.get("requirements", self.data.get("requirements"))
        if not bundle:
            return None, {}, {}
        spec = json.loads(self.asset(bundle["file"]).decode("utf-8-sig"))
        evidence = {k: json.loads(self.asset(v)) for k, v in bundle["sources"].items()}
        return spec, evidence, bundle["devices"]


def create(name, directory=None, *, spec_path=None, spec_sha256=None, requirements_path=None,
           settings=None, manifest_path=None, manifest_sha256=None):
    if not name.strip() or len(name) > 160:
        raise ValueError("Provide a project name of 1 to 160 characters")
    if spec_path and manifest_path:
        raise ValueError("Choose either a design spec or an existing candidate")
    if bool(spec_path) != bool(spec_sha256) or bool(manifest_path) != bool(manifest_sha256):
        raise ValueError("Each spec or manifest needs its matching SHA-256")
    uid = uuid4().hex
    if directory is None:
        base = Path(data_dir("offline-compiler", "projects"))
        base.mkdir(parents=True, exist_ok=True)
        directory = base / uid
    root = _local_path(directory)
    with atomic_directory(root) as stage:
        for folder in FOLDERS:
            (stage / folder).mkdir()
        p = Project(stage, dict(version=1, id=uid, name=name.strip(), current=None, revisions={},
                                assets={}, spec_assets={}, settings=settings or {}, operations={}))
        if requirements_path:
            p.data["requirements"] = p.capture_requirements(requirements_path)
        if spec_path:
            spec = load_design_spec(spec_path, spec_sha256)
            raw = read_pinned_file(spec_path, spec_sha256, LIMIT)
            atomic_write(stage / "sources/design.json", raw)
            p.data["assets"]["sources/design.json"] = spec_sha256.lower()
            p.watch(spec_path, spec_sha256)
            for folder, assets in (("sources", spec.templates.values()), ("libraries", spec.libraries)):
                for asset in assets:
                    suffix = Path(asset.path).suffix.lower()
                    key = p.store(folder, asset.data, suffix, asset.sha256)
                    p.data["spec_assets"][asset.sha256 + suffix] = key
                    p.watch(asset.path, asset.sha256)
            p.publish(lambda out: compile_candidate(spec_path, spec_sha256, out / "candidate"), kind="compiled")
        elif manifest_path:
            original = load_candidate_manifest(manifest_path, manifest_sha256)
            p.watch(original.path, original.sha256)

            def adopt(dest):
                folder = dest / "candidate"
                folder.mkdir()
                for key, row in original.data["artifacts"].items():
                    atomic_write(folder / row["path"], original.read_artifact(key))
                path = folder / "candidate-manifest.json"
                atomic_write(path, read_pinned_file(original.path, original.sha256, LIMIT))
                load_candidate_manifest(path, original.sha256)

            p.publish(adopt, kind="adopted")
        p.save()
    return register(root, origins=p.origins)
