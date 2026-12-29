"""Immutable design pairs, editable copies, and identity-checked Fusion reads."""
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4
import xml.etree.ElementTree as ET

from fusion_offline.compiler.canonical import canonical_json_bytes
from fusion_offline.compiler.model import _validate_source_xml
from fusion_offline.compiler.native import NATIVE_FORMATS, pack_fusion_document, read_fusion_xml
from fusion_offline.compiler.paths import _local_path, _read_local_file, atomic_directory, atomic_write
from fusion_offline.compiler.roundtrip import board_rule_snapshot, changed_board_rules
from fusion_offline.routing_budget import ROUTING_BUDGET_DEFAULTS

from . import design_store
from .addin.FusionElectronicsMCP.eagle_import import signature
from .bridge import BridgeOpError
from .session import Snapshot

XML = {"board": "design.brd", "schematic": "design.sch"}
NATIVE = {"fusion_" + k: "design" + v for k, v in NATIVE_FORMATS.items()}
BASELINE = "drc-baseline.json"
DOCUMENT_FIELDS = ("kind", "name", "document_id", "project_id", "data_file_id", "version", "saved", "modified")


def _read(path):
    return _read_local_file(_local_path(path), 32 * 1024 * 1024)


def _paired(files):
    for kind in XML:
        _validate_source_xml(files[kind], kind)
    try:
        signature(ET.fromstring(files["schematic"]), ET.fromstring(files["board"]), verify_part_details=True)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Board and schematic are out of sync: {exc}") from exc
    return board_rule_snapshot(ET.fromstring(files["board"]))


class Design:
    """One pinned input to all review, optimization and manufacturing paths."""

    def __init__(self, project, revision=None, *, staged_pair=None):
        self.project = project
        self.revision = revision or project.head
        if staged_pair:
            stage, self.row = staged_pair
            self.candidate = None
        else:
            if self.revision not in project.data["revisions"]:
                raise ValueError("Unknown or absent revision. Use prepare_design_edit first.")
            self.row = project.data["revisions"][self.revision]
            self.candidate = project.candidate(self.revision)
        self.files = {}
        self.paths = {}
        self.intent = None
        self.diagnostics = None
        self.request = {}
        if self.candidate:
            c = self.candidate
            artifacts = c.data["artifacts"]
            for kind in (*XML, *NATIVE):
                if kind in artifacts:
                    self.files[kind] = c.read_artifact(kind)
                    self.paths[kind] = "candidate/" + artifacts[kind]["path"]
            self.paths["manifest"] = "candidate/candidate-manifest.json"
            self.paths["html"] = "candidate/index.html"
            if "drc_baseline" in artifacts:
                self.paths["drc_baseline"] = "candidate/" + BASELINE
            self.intent = json.loads(c.read_artifact("routing_intent"))
            if c.data["routing_job"]:
                self.diagnostics = json.loads(c.read_artifact("routing_diagnostics"))
                self.request = json.loads(c.read_artifact("routing_request"))
        else:
            def read(key):
                return _read(stage / key) if staged_pair else project.file(self.revision, key)

            for kind, key in {**XML, **NATIVE, "drc_baseline": BASELINE}.items():
                if key in self.row["files"]:
                    self.paths[kind] = key
                    self.files[kind] = read(key)
            if "intent.json" in self.row["files"]:
                self.intent = json.loads(read("intent.json"))
        self.paths = {key: f"revisions/{self.revision}/{value}" for key, value in self.paths.items()}
        self.snapshot = Snapshot(self.files["board"], self.files["schematic"])
        self.root = ET.fromstring(self.files["board"])
        if not self.intent:
            self.intent = dict(allow_outside=[], nets=dict.fromkeys(self.snapshot.board().signals, True),
                               routing=dict(selected_nets=[], protected_nets=[], policies={},
                                            require_fully_routed=False, budget=dict(ROUTING_BUDGET_DEFAULTS)))

    def work_copy(self):
        folder = "work/" + self.revision + "-" + uuid4().hex
        with atomic_directory(self.project.path(folder)) as stage:
            for kind, filename in XML.items():
                atomic_write(stage / filename, self.files[kind])
        return {"work_" + k: folder + "/" + v for k, v in XML.items()}

    def write_edit(self, stage, board, schematic):
        files = dict(board=board, schematic=schematic)
        before = board_rule_snapshot(self.root)
        after = _paired(files)
        changes = changed_board_rules(before, after)
        if changes:
            raise ValueError("DRC baseline changed: " + ", ".join(changes))
        for kind in XML:
            template = self.files.get("fusion_" + kind)
            if template:
                raw = pack_fusion_document(template, files[kind], kind)
                if read_fusion_xml(raw, kind) != files[kind]:
                    raise ValueError("Native payload differs from validated XML")
                files["fusion_" + kind] = raw
        intent = dict(self.intent)
        intent["nets"] = {n: self.intent["nets"].get(n, True) for n in Snapshot(board).board().signals}
        atomic_write(stage / "intent.json", canonical_json_bytes(intent))
        _write_pair(stage, files, before, self.files)


def _write_pair(stage, files, rules, source):
    for kind, filename in {**XML, **NATIVE}.items():
        if kind in files:
            atomic_write(stage / filename, files[kind])
    pin = sha256(source.get("fusion_board", source["board"])).hexdigest()
    atomic_write(stage / BASELINE, canonical_json_bytes(dict(source_rules=rules, source_sha256=pin)))


def _documents(session):
    docs = {}
    active = None
    for kind in XML:
        context = session.context(kind)
        current = context.get("active_document") or {}
        if active and active["document_id"] != current.get("document_id"):
            raise ValueError("Active document changed during inspection")
        active = current
        target = context.get("target_document") or current
        if (target.get("kind") != kind or not all(target.get(k) for k in
                ("project_id", "data_file_id", "document_id", "version"))):
            raise ValueError("Activate the identified saved board or linked schematic in Fusion")
        if target.get("modified") is not False or target.get("saved") is not True:
            raise ValueError("Save modified Fusion documents before capturing a revision")
        docs[kind] = {k: target.get(k) for k in DOCUMENT_FIELDS}
    if (active.get("kind") not in docs or active.get("document_id") != docs[active["kind"]]["document_id"]
            or len({d["project_id"] for d in docs.values()}) != 1
            or any(len({d[field] for d in docs.values()}) != 2 for field in ("data_file_id", "document_id"))):
        raise ValueError("Activate the exact linked board or schematic in a single Fusion project")
    return active["kind"], docs


def _export(session, active, docs):
    files = {k: session.export(k, expected_document_id=docs[active]["document_id"],
                               target_document_id=doc["document_id"]) for k, doc in docs.items()}
    if _documents(session) != (active, docs):
        raise ValueError("Fusion documents changed during export")
    return files


def _matches_binding(design, docs):
    def saved_identity(pair):
        return {kind: tuple(doc.get(field) for field in ("project_id", "data_file_id", "version"))
                for kind, doc in (pair or {}).items()}

    current = saved_identity(docs)
    if saved_identity(design.row.get("fusion")) == current:
        return True
    if not design.candidate:
        return False
    from .candidate_import import _saved

    # Import receipts bind the immutable revision without modifying its source record.
    for rid, record in design.project.data.get("imports", {}).items():
        identity = record["identity"]
        ticket = record.get("result", {})
        destination = ticket.get("destination", {})
        if (record["status"] != "saved_linked" or ticket.get("request_id") != rid
                or identity["revision"] != design.revision
                or identity["manifest_sha256"] != design.candidate.sha256
                or destination.get("project_id") != identity["destination"]
                or any(destination.get(k) != identity[k] for k in ("folder", "name"))
                or not _saved(ticket)):
            continue
        saved = {doc["kind"]: doc for doc in ticket["documents"] if doc["kind"] in XML}
        if saved_identity(saved) == current:
            return True
    return False


def fusion_read(design=None, *, checks=False):
    """Never infer a matching design from its name, or a native archive from an export."""
    from .server import session
    with session.bridge.lock.hold("Project revision check"):
        first, docs = _documents(session)
        if design and not _matches_binding(design, docs):
            raise ValueError("Fusion identity or version changed, or this revision has no live binding")
        files = _export(session, first, docs)
        if design and any(files[k] != design.files[k] for k in XML):
            raise ValueError("Fusion geometry changed since the saved snapshot")
        results = {}
        if checks:
            active = first
            try:
                for kind, command in (("schematic", "ERC"), ("board", "DRC")):
                    target = docs[kind]["document_id"]
                    if kind != active:
                        session.activate(kind, expected_document_id=docs[active]["document_id"],
                                         target_document_id=target)
                        active = kind
                    if _documents(session) != (active, docs):
                        raise ValueError("Linked documents changed before native check")
                    try:
                        findings = session.native_errors(kind, expected_document_id=target)
                    except BridgeOpError as error:
                        if error.code != "native_check_unverified":
                            raise
                        continue
                    if _documents(session) != (active, docs):
                        raise ValueError("Native check incomplete or linked documents changed")
                    results["native_" + command.lower()] = findings
            finally:
                if active != first and _documents(session) == (active, docs):
                    session.activate(first, expected_document_id=docs[active]["document_id"],
                                     target_document_id=docs[first]["document_id"])
            if files != _export(session, first, docs):
                raise ValueError("Fusion geometry changed during native checks")
        return files, docs, results


def prepare(p, source_schematic, source_board, from_fusion, edited_schematic, edited_board):
    from .project_review import Review

    prepared = None

    def check(stage, revision, record):
        # The pair must be readable by the next resume, even when its review has open findings.
        nonlocal prepared
        staged = Design(p, revision, staged_pair=(stage, record))
        summary = Review(staged).summary
        prepared = staged.work_copy(), summary

    if bool(source_schematic) != bool(source_board):
        raise ValueError("Supply both saved board and schematic files")
    if edited_board or edited_schematic:
        if from_fusion or source_board:
            raise ValueError("Capture the original pair before applying an edit")
        design = Design(p)
        board = _read(edited_board) if edited_board else design.files["board"]
        sch = _read(edited_schematic) if edited_schematic else design.files["schematic"]
        if board != design.files["board"] or sch != design.files["schematic"]:
            p.publish(lambda stage: design.write_edit(stage, board, sch), kind="edited", check=check)
    elif source_board or from_fusion:
        if p.head:
            raise ValueError("This project already has a source. Supply edited XML or start a new project.")
        files, docs = {}, None
        if from_fusion:
            files, docs, _ = fusion_read()
            legacy = design_store.load(docs["board"]["data_file_id"])
            p.data["routing_settings"] = {k: legacy[k] for k in ("length_groups", "net_currents") if k in legacy}
            binding = legacy.get("datasheet_requirements")
            if binding:
                if p.data.get("requirements") and p.data["assets"][p.data["requirements"]["file"]] != binding["sha256"]:
                    raise ValueError("Project and Fusion requirements disagree")
                p.data["requirements"] = p.capture_requirements(binding["path"], binding["sha256"])
        if source_board:
            sources = {"board": Path(source_board), "schematic": Path(source_schematic)}
            native = sources["board"].suffix.lower() == ".fbrd"
            if sources["board"].stem.casefold() != sources["schematic"].stem.casefold():
                raise ValueError("Supply same-basename paired board and schematic")
            for k, path in sources.items():
                if path.suffix.lower() != (NATIVE_FORMATS[k] if native else Path(XML[k]).suffix):
                    raise ValueError("Use a matched .fsch/.fbrd or .sch/.brd pair")
                raw = _read(path)
                xml = read_fusion_xml(raw, k) if native else raw
                if k in files and files[k] != xml:
                    raise ValueError("Saved archive does not match the exact Fusion export")
                if native:
                    files["fusion_" + k] = raw
                files[k] = xml
                p.watch(path, sha256(raw).hexdigest())
        rules = _paired(files)
        p.publish(lambda stage: _write_pair(stage, files, rules, files), kind="source", fusion=docs, check=check)
        p.save_origins()
    return prepared or (Design(p).work_copy(), None)
