"""Per-design data the tools keep (length groups, net currents): one JSON file per design in
the per-user data folder, so it survives server restarts. It lives on this machine, not in the
Fusion design.

The file name is the design name made safe for a file system plus a short hash of the exact
name (and folder / project when given), so "Board v1" and "Board_v1" keep separate data and a
name like NUL or COM1 still makes a valid file. Read-modify-write goes through update(), which
holds the lock every server process shares, so two sessions cannot lose each other's changes.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from . import data_dir


class StoreError(ValueError):
    """The design's data file could not be read or written (the message says which and why)."""


def _safe(design: str) -> str:
    return re.sub(r"[^\w.+-]+", "_", design or "unnamed").strip("_.") or "unnamed"


def path(design: str, folder: str | None = None, project: str | None = None) -> str:
    """The data file for a design. The "d_" prefix keeps Windows reserved names (NUL, CON,
    COM1...) from being the file's stem."""
    exact = "\x1f".join([project or "", folder or "", design or "unnamed"])
    digest = hashlib.sha1(exact.encode("utf-8")).hexdigest()[:10]
    return data_dir("designs", f"d_{_safe(design)[:80]}_{digest}.json")


def _legacy_path(design: str) -> str:
    """Where data was kept before names were hashed (read only, when the new file is missing)."""
    safe = re.sub(r"[^\w.+-]+", "_", design or "unnamed").strip("_") or "unnamed"
    return os.path.join(os.path.dirname(_path(design)), safe + ".json")


def _path(design: str, folder: str | None = None, project: str | None = None) -> str:
    return path(design, folder, project) if (folder or project) else path(design)


def load(design: str, folder: str | None = None, project: str | None = None) -> dict:
    p = _path(design, folder, project)
    for c in ([p] if (folder or project) else [p, _legacy_path(design)]):
        try:
            return _read(c)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as ex:
            if c == p:
                raise StoreError(f"the saved data for design {design!r} ({p}) could not be read ({ex}); fix or "
                                 "delete that file") from None
            continue                         # a legacy file that is unreadable (or a reserved name): ignore it
    return {}


def _read(filename) -> dict:
    with open(filename, encoding="utf-8") as stream:
        data = json.load(stream)
    return data if isinstance(data, dict) else {}


def save(design: str, data: dict, folder: str | None = None, project: str | None = None) -> str:
    """Write the design's data atomically (a temp file in the same folder, then a replace)."""
    p = _path(design, folder, project)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=os.path.dirname(p))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, sort_keys=True)
            os.replace(tmp, p)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise
    except OSError as ex:
        raise StoreError(f"could not save the data for design {design!r} to {p}: {ex}") from None
    return p


@contextlib.contextmanager
def locked():
    """Hold the lock every server process shares (re-entrant) while reading, changing and saving."""
    from .fusion_lock import LOCK, FusionBusy
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(LOCK.hold("design data"))
        except FusionBusy as ex:
            raise StoreError(f"{ex} The design data was not changed.") from None
        yield


def update(design: str, change, folder: str | None = None, project: str | None = None) -> tuple[dict, str]:
    """Load the design's data, call change(data) to edit it in place, and save it, all under the
    shared lock. Returns (data, the file it was saved to)."""
    with locked():
        data = load(design, folder, project)
        change(data)
        return data, save(design, data, folder, project)


_ROUTING_FIELDS = ("length_groups", "net_currents")


def _routing_fields(record):
    return {field: record[field] for field in _ROUTING_FIELDS if field in record}


def _routing_record(document, change=None):
    from .design_requirements import identity

    key = identity(document)
    if not key or document.get("kind") != "board":
        raise StoreError("Routing settings need an identified PCB document")
    data = load(key) if os.path.isfile(path(key)) else {}
    fields = _routing_fields(data)
    if document.get("recorded"):
        if change is not None:
            raise StoreError("Open the identified PCB to change its routing settings")
        return fields, path(key)
    session_id = document.get("document_id")
    source = {}
    if session_id and session_id != key and os.path.isfile(path(session_id)):
        previous = load(session_id)
        owner = previous.get("routing_document", {})
        if ((owner.get("document_id") == session_id and not owner.get("data_file_id"))
                or (not owner and "datasheet_requirements" in previous)):
            source = previous
    if "datasheet_requirements" in source:
        binding = source["datasheet_requirements"]
        if data.get("datasheet_requirements", binding) != binding:
            raise StoreError("First-save requirements conflict with the saved board. Both bindings were preserved.")
        data["datasheet_requirements"] = binding
    if source and data.get("routing_migrated_from") != session_id:
        for field, entries in _routing_fields(source).items():
            fields[field] = {**entries, **fields.get(field, {})}
        data["routing_migrated_from"] = session_id
    if change is not None:
        change(fields)
    stored = data.get("routing_document", {})
    owner = {k: document[k] for k in ("kind", "name", "data_file_id", "document_id", "project_id")
             if document.get(k)}
    names = set(data.get("routing_previous_names", []))
    if stored.get("name") and stored["name"] != owner.get("name"):
        names.add(stored["name"])
    if change is not None or source or (stored and stored != owner):
        data["routing_document"] = owner
        if names:
            data["routing_previous_names"] = sorted(names)
        for field in _ROUTING_FIELDS:
            data.pop(field, None)
        data.update(fields)
        save(key, data)
    if source:
        # Commit the destination first. Its migration marker prevents a retry after
        # interrupted cleanup from restoring an entry the user has since deleted.
        for field in (*_ROUTING_FIELDS, "routing_document", "routing_previous_names", "datasheet_requirements"):
            source.pop(field, None)
        save(session_id, source)
    return fields, path(key)


def requirements_binding(document: dict):
    """Finish a first save made through Fusion itself before checking a write."""
    session_id = document.get("document_id")
    key = document.get("data_file_id") or session_id
    if not key:
        return None
    with locked():
        if session_id and session_id != key and os.path.isfile(path(session_id)):
            _routing_record(document)
        return load(key).get("datasheet_requirements")


def routing_settings(document: dict) -> dict:
    """Read board-bound routing settings and finish a first-save handoff when needed."""
    with locked():
        return _routing_record(document)[0]


def update_routing_settings(document: dict, change) -> tuple[dict, str]:
    """Apply an in-place change to the board's routing settings under the shared lock."""
    with locked():
        return _routing_record(document, change)


def routing_documents() -> list[dict]:
    """List saved boards identifiable from their persisted routing metadata."""
    result = []
    with locked():
        for filename in sorted(Path(data_dir("designs")).glob("d_*.json")):
            try:
                record = _read(filename)
            except (OSError, ValueError):
                continue
            owner = record.get("routing_document")
            if not isinstance(owner, dict) or not owner.get("data_file_id") or not owner.get("name"):
                continue
            if filename != Path(path(owner["data_file_id"])):
                continue
            for name in sorted({owner["name"], *record.get("routing_previous_names", [])}):
                result.append({**owner, "name": name, "recorded": True})
    return result


def legacy_routing_settings(name: str) -> list[tuple[dict, str]]:
    """Locate historical name-only settings for explicit inspection and recovery."""
    records = []
    with locked():
        for filename in (path(name), _legacy_path(name)):
            try:
                record = _read(filename)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                raise StoreError(f"Could not read routing settings at {filename}: {error}") from None
            if "routing_document" not in record:
                fields = _routing_fields(record)
                if any(fields.values()):
                    records.append((fields, filename))
        for filename in sorted(Path(data_dir("designs")).glob("d_session*.json")):
            try:
                record = _read(filename)
            except (OSError, ValueError):
                continue
            owner = record.get("routing_document") or {}
            document_id = owner.get("document_id")
            if (document_id and not owner.get("data_file_id") and filename == Path(path(document_id))
                    and name in {owner.get("name"), *record.get("routing_previous_names", [])}):
                records.append((_routing_fields(record), str(filename)))
    return records
