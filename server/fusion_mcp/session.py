"""Design session: exports as the source of truth, and verified writes.

Every write follows: build commands -> run in Fusion -> export -> parse ->
verify the intended change (and nothing else unexpected) -> on mismatch run
UNDO and raise with what was observed. The bridge's command return value is
always empty in Fusion, so read-back is the only success signal.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable

from fusion_offline import design as D
from fusion_offline import drc as DRC
from fusion_offline import eagle

from .bridge import Bridge, BridgeOpError, BridgeUnavailable, describe
from .fusion_lock import FusionBusy


class WriteFailed(Exception):
    pass


class WriteUncertain(WriteFailed):
    """The intended document needs inspection before another attempt."""


@dataclass
class Snapshot:
    board_xml: bytes | None = None
    sch_xml: bytes | None = None
    document_id: str | None = None
    editor: str | None = None
    target_document_id: str | None = None

    def write_options(self, editor: str | None = None) -> dict:
        options = {"expected_document_id": self.document_id}
        if self.target_document_id and (editor is None or editor == self.editor):
            options["expected_target_document_id"] = self.target_document_id
        if self.board_xml is not None:
            options["expected_board_sha256"] = hashlib.sha256(self.board_xml).hexdigest()
        return options

    def board(self) -> D.BoardDesign:
        return D.parse_board_design(D.read_xml(self.board_xml))

    def fab(self) -> eagle.Board:
        return eagle.parse_board(self.board_xml)

    def schematic(self) -> D.SchematicDesign:
        return D.parse_schematic_design(D.read_xml(self.sch_xml))

    def same_as(self, other: Snapshot) -> bool:
        return self.board_xml == other.board_xml and self.sch_xml == other.sch_xml


UndoFields = Callable[[Snapshot, Snapshot], set]


@dataclass
class _Written:
    """The snapshots and undo bounds for a verified write or a partial batch."""
    editor: str
    before: Snapshot
    after: Snapshot
    board: bool
    schematic: bool
    max_undos: int
    # state the exports do not show (autoroute's settings, whose AUTO LOAD is an undo step that
    # changes nothing in them): undo_call stops only once the design matches AND this says so
    settled: Callable[[], bool] | None = None
    undo_fields: UndoFields | None = None


_NOT_UNDO_STEPS = {"GRID", "SET", "DISPLAY"}


def undo_steps(commands: str) -> int:
    """Upper bound on the undo steps an ungrouped write takes: one per command that edits.
    Verified on Fusion 2707.1.23: GRID changes are not undo steps, each VIA in a call is."""
    n = sum(1 for c in commands.split(";")
            if c.strip() and c.split(None, 1)[0].upper() not in _NOT_UNDO_STEPS)
    return max(1, n)


def valid_receipt(reply, editor, document_id, *, expected_dialogs=False, allow_batch=False):
    """Reject contradictory bridge evidence. Each operation still needs its own readback."""
    if not isinstance(reply, dict):
        return False
    dialogs = reply.get("dialogs", [])
    active = reply.get("active_document", {"document_id": document_id})
    batch = reply.get("batch")
    return (reply.get("document_id", document_id) == document_id
            and reply.get("editor", editor) == editor and reply.get("kind", editor) == editor
            and reply.get("active_editor", editor) == editor
            and isinstance(active, dict) and active.get("document_id") == document_id
            and reply.get("ok", True) is True and reply.get("success", True) is True
            and not reply.get("error") and isinstance(dialogs, list)
            and all(expected_dialogs and isinstance(d, dict) and d.get("expected") is True for d in dialogs)
            and ("batch" not in reply or allow_batch and isinstance(batch, dict)
                 and batch.get("success") is True and not batch.get("failed")))


def _display_batch(commands, reply, before, after):
    """For a stopOnError batch, return the missing view restores and whether a pick started."""
    def valid_list(items, kind):
        return isinstance(items, list) and all(isinstance(item, kind) for item in items)

    # Dialogs and failed commands get their own checks so genuine partial edits can be undone.
    receipt = {k: v for k, v in reply.items() if k not in ("batch", "dialogs")}
    if (not receipt or not valid_receipt(receipt, "board", after.document_id)
            or not valid_list(reply.get("dialogs", []), dict) or not valid_list(reply.get("messages", []), str)
            or type(reply.get("grouped", True)) is not bool):
        raise ValueError("Unconfirmed board command receipt")
    if "batch" not in reply:
        return "", True
    batch = reply["batch"]
    if reply.get("grouped") is not True or not isinstance(batch, dict):
        raise ValueError("Unconfirmed display batch")
    sent = [c.strip() for c in commands.split(";") if c.strip()]
    started, failed = batch.get("started"), batch.get("failed")
    if (batch.get("success") is True and type(started) is int and started == len(sent)
            and failed is None):
        return "", True
    if (batch.get("success") is not False or type(started) is not int or not 1 <= started <= len(sent)
            or not isinstance(failed, dict) or type(failed.get("index")) is not int
            or not valid_list(failed.get("messages", []), str)
            or failed["index"] != started - 1 or failed.get("command", "").strip().rstrip(";") != sent[started - 1]):
        raise ValueError("Inconsistent command batch. Check layer visibility and grid")

    def view(snapshot):
        drawing = D.read_xml(snapshot.board_xml).find("drawing")
        grid = drawing.find("grid")
        return (grid.attrib if grid is not None else None,
                {l.get("number"): l.get("visible", "yes") for l in drawing.findall("layers/layer")})

    # LAST is a toggle. A command can fail after the original settings are already back.
    grid, layers = view(before)
    current_grid, current_layers = view(after)
    if grid is None or current_grid is None or not layers or current_layers.keys() != layers.keys():
        raise ValueError("Cannot confirm the grid or layer inventory after a stopped batch")
    cleanup = []
    if current_layers != layers and sent[started - 1].startswith(("CHANGE ", "DISPLAY ")):
        cleanup.append("DISPLAY LAST;")
    if current_grid != grid:
        cleanup.append("GRID LAST;")
    return " ".join(cleanup), any(c.startswith("CHANGE ") for c in sent[:started])


class Session:
    def __init__(self, bridge: Bridge | None = None):
        self.bridge = bridge or Bridge()
        self._drc_cache: tuple[tuple[str, int], list] | None = None
        self.last_drc: dict | None = None
        self.last_requirements: dict | None = None
        self._writes: list[_Written | None] = []

    # -- primitives ----------------------------------------------------------
    def context(self, target_editor: str | None = None) -> dict:
        return self.bridge.call("context", {"target_editor": target_editor}) if target_editor else self.bridge.call("context")

    def require_active(self, document_id: str) -> None:
        if (self.context().get("active_document") or {}).get("document_id") != document_id:
            raise BridgeOpError("wrong_document", "The reviewed document changed")

    def edit_target(self, editor: str, expected_document_id: str | None = None) -> tuple[dict, dict]:
        context = self.context(editor)
        source = context.get("active_document") or {}
        target = context.get("target_document") or (source if source.get("kind") == editor else {})
        source_id = source.get("document_id")
        if not source_id or (expected_document_id and source_id != expected_document_id):
            raise WriteFailed("The planned document changed or could not be identified. Nothing was written.")
        if not target.get("document_id"):
            raise WriteFailed(f"Could not identify the linked {editor} document. Nothing was written.")
        return source, target

    def activate(self, kind: str, *, expected_document_id: str | None = None,
                 target_document_id: str | None = None) -> dict:
        if expected_document_id:
            self.require_active(expected_document_id)
        args = _document_args(kind, expected_document_id)
        if target_document_id:
            args["target_document_id"] = target_document_id
        result = self.bridge.call("activate", args)
        if target_document_id and (result.get("active_document") or {}).get("document_id") != target_document_id:
            raise BridgeOpError("wrong_document", "The linked target document changed")
        return result

    def activate_target(self, editor: str) -> dict:
        source, target = self.edit_target(editor)
        if source["document_id"] != target["document_id"]:
            self.activate(editor, expected_document_id=source["document_id"], target_document_id=target["document_id"])
        return target

    def export(self, kind: str, *, expected_document_id: str | None = None,
               target_document_id: str | None = None) -> bytes:
        args = _document_args(kind, expected_document_id)
        if target_document_id:
            args["target_document_id"] = target_document_id
        res = self.bridge.call("export", args, timeout=120)
        path = res["path"]
        try:
            with open(path, "rb") as f:
                return f.read()
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)

    def snapshot(self, board: bool = True, schematic: bool = True, *,
                 expected_document_id: str | None = None, editor: str | None = None,
                 target_document_id: str | None = None) -> Snapshot:
        targets = {editor: target_document_id}
        if board and schematic:
            # Resolve both members before the first export. A tab switch or a
            # newly linked revision must invalidate the whole pair.
            for kind in ("board", "schematic"):
                if expected_document_id and targets.get(kind):
                    continue
                context = self.context(kind)
                active = context.get("active_document") or {}
                active_id = active.get("document_id")
                if not active_id or (expected_document_id and active_id != expected_document_id):
                    raise BridgeOpError("wrong_document", "Active document changed or is unidentified")
                expected_document_id = active_id
                target = context.get("target_document") or (active if active.get("kind") == kind else {})
                targets[kind] = target.get("document_id")
        snap = Snapshot(document_id=expected_document_id, editor=editor, target_document_id=target_document_id)
        for kind, include, field in (("board", board, "board_xml"), ("schematic", schematic, "sch_xml")):
            if not include or (board and schematic and not targets.get(kind)):
                continue
            try:
                setattr(snap, field, self.export(kind, expected_document_id=expected_document_id,
                                                 target_document_id=targets.get(kind)))
            except BridgeOpError as ex:
                if ex.code != "not_linked":
                    raise
        if expected_document_id:
            self.require_active(expected_document_id)
        return snap

    def edit_snapshot(self, board: bool = True, schematic: bool = True, *,
                      expected_document_id: str | None = None, editor: str | None = None) -> Snapshot:
        editor = editor or ("schematic" if schematic else "board")
        source, target = self.edit_target(editor, expected_document_id)
        return self.snapshot(board, schematic, expected_document_id=source["document_id"],
                             editor=editor, target_document_id=target["document_id"])

    def active_design(self) -> str | None:
        return ((self.context() or {}).get("active_document") or {}).get("name")

    def require_design(self, design: str | None, *, document: dict | None = None) -> str | None:
        """Fusion's active design name; WriteFailed if `design` is given and is not it.
        Another session (or the person) can switch Fusion to another design between calls,
        and part names like R1 exist on most boards, so a write must name its target."""
        name = self.active_design() if document is None else document.get("name")
        if design and (name or "").strip().casefold() != design.strip().casefold():
            raise WriteFailed(f"Fusion's active design is {name!r}, not {design!r}: nothing was written. "
                              "Switch Fusion back to that design (or check which design you meant) and run "
                              "the call again.")
        return name

    def errors(self, kind: str, *, expected_document_id: str | None = None) -> dict:
        return self.bridge.call("errors", _document_args(kind, expected_document_id))

    def assembly_variant(self, editor: str, document_id: str) -> str:
        reply = self.bridge.call("run_bundled_ulp", {"name": "probe", "expected_document_id": document_id})
        data = reply.get("data") if isinstance(reply, dict) else None
        if (not document_id or not valid_receipt(reply, editor, document_id) or not isinstance(data, dict)
                or reply.get("document_id") != document_id or reply.get("editor") != editor
                or data.get("editor") != editor or data.get("complete") is not True
                or not isinstance(data.get("variant"), str)):
            raise ValueError("Unverified assembly variant or editor identity")
        return data["variant"]

    def native_errors(self, kind: str, *, expected_document_id: str, evidence: dict | None = None) -> list[dict]:
        """Read errors only after Fusion confirms a fresh DRC or ERC."""
        if kind not in ("board", "schematic") or not expected_document_id:
            raise BridgeOpError("native_check_unverified", "Check requires a pinned board or schematic")
        command, label = ("DRC", "Design Rule Check") if kind == "board" else ("ERC", "Electrical Rule Check")
        result = self.run(command + ";", kind, check_dialogs=False, expected_document_id=expected_document_id)
        if (not valid_receipt(result, kind, expected_document_id) or not isinstance(result.get("raw"), str)
                or not isinstance(result.get("messages", []), list)
                or not all(isinstance(m, str) for m in result.get("messages", ()))):
            raise BridgeOpError("native_check_unverified", f"{command} completion receipt invalid for {expected_document_id}")
        messages = [line.strip() for message in [result["raw"], *result.get("messages", ())]
                    for line in message.splitlines() if line.strip()]
        states = [result.get(key) for key in ("before", "after")]
        transition = False
        if any(key in result for key in ("before", "after")):
            before, after = states
            if (not expected_document_id or not all(
                    isinstance(s, dict) and s.get("editor") == kind and s.get("document_id") == expected_document_id
                    and "unavailable" not in s and type(s.get("checked")) is int for s in states)
                    or not isinstance(before.get("variant"), str) or before["variant"] != after.get("variant")
                    or before["checked"] not in (0, 1) or after["checked"] != 1):
                raise BridgeOpError("native_check_unverified", f"{command} completion conflicts with probes: {states}")
            transition = before["checked"] == 0
        completion = re.compile(
            rf"(?:(?:{label}(?: \({command}\))?|{command})\s*[:\-]?\s*)?"
            rf"(?:(?:completed|finished)(?: successfully)?[.:,\s-]*)?"
            rf"(no|\d+)\s+(?:{command}\s+)?error(?:s|\(s\))?(?:\s+(?:found|detected))?"
            r"(?:[,;\s]+(?:and\s+)?(no|\d+)\s+warning(?:s|\(s\))?)?[.!]?", re.I)
        counts = set()
        reads = []
        for message in messages:
            match = completion.fullmatch(message)
            if not match:
                break
            counts.add(sum(int(count) for count in match.groups() if count and count.isdecimal()))
        else:
            if len(counts) == 1 or (not messages and transition):
                reply = self.errors(kind, expected_document_id=expected_document_id)
                rows = reply.get("errors") if isinstance(reply, dict) else None
                reads.append(len(rows) if isinstance(rows, list) else None)
                if (valid_receipt(reply, kind, expected_document_id) and reply.get("kind") == kind
                        and not reply.get("messages") and not reply.get("raw") and isinstance(rows, list)
                        and all(isinstance(row, dict) and row for row in rows)
                        and type(reply.get("count")) is int and len(rows) == reply["count"]):
                    if len(rows) in counts:
                        return rows
                    # A silent check can expose violations, never certify zero errors.
                    if not messages and rows:
                        repeated = self.errors(kind, expected_document_id=expected_document_id)
                        if (repeated == reply and type(repeated.get("count")) is int
                                and valid_receipt(repeated, kind, expected_document_id)):
                            if evidence is not None:
                                evidence.update(document_id=expected_document_id, editor=kind, checked=[0, 1],
                                                variant=states[0]["variant"], matching_reads=2)
                            return rows
                        reads.append("inconsistent second read")
        raise BridgeOpError("native_check_unverified",
                            f"{command} completion or findings unverified for {expected_document_id}: "
                            f"messages={messages}, probes={states}, reported counts={sorted(counts)}, readback={reads}. "
                            "A silent check needs a 0 to 1 transition and stable nonempty findings.")

    def drc_errors(self, restore_editor: bool = True, *, expected_document_id: str | None = None,
                   expected_board_id: str | None = None) -> list[dict]:
        return self.check_native("board", restore_editor=restore_editor, expected_document_id=expected_document_id,
                                 expected_target_document_id=expected_board_id)

    def check_native(self, kind: str, *, restore_editor: bool = False, expected_document_id: str | None = None,
                     expected_target_document_id: str | None = None, evidence: dict | None = None) -> list[dict]:
        """Pin the source and target editors across command execution and findings readback."""
        lock = getattr(self.bridge, "lock", None)
        with (lock.hold("native check") if lock else contextlib.nullcontext()):
            source, target = self.edit_target(kind, expected_document_id)
            source_id, target_id = source["document_id"], target["document_id"]
            if expected_target_document_id and target_id != expected_target_document_id:
                raise BridgeOpError("wrong_document", "The linked document changed before the native check")
            switched = source_id != target_id
            if switched:
                self.activate(kind, expected_document_id=source_id, target_document_id=target_id)
            try:
                errors = self.native_errors(kind, expected_document_id=target_id, evidence=evidence)
                self.require_active(target_id)
                return errors
            finally:
                if switched and restore_editor:
                    with contextlib.suppress(BridgeOpError, BridgeUnavailable):
                        self.activate(source["kind"], expected_document_id=target_id, target_document_id=source_id)

    @staticmethod
    def with_grid(commands: str) -> str:
        """Run commands on a 0.0001 mm grid and restore the user's grid after.
        Verified on 2705.1.15: MOVE snaps relative to the part's current
        (possibly off-grid) position, so a coarse grid moves parts to the wrong
        spot; and a bare GRID MM would permanently change the user's grid.
        GRID LAST restores the exact previous setting (unit, distance, alt)."""
        parts = commands.split("'")
        for index in range(0, len(parts), 2):
            text = re.sub(r"(?<![A-Za-z])GRID\s+MM(?:\s+[\d.]+)?\s*;", "", parts[index], flags=re.I)
            parts[index] = re.sub(r"\s+", " ", text)
        body = "'".join(parts).strip()
        if re.fullmatch(r"(?:\s*(UNDO|REDO)\s*;)+\s*", body, re.I):
            return body
        return f"GRID MM 0.0001; {body} GRID LAST;"

    def run(self, commands: str, editor: str, answers: list[tuple[str, str]] | None = None,
            forms: list[dict] | None = None, timeout: float = 60.0, check_dialogs: bool = True,
            expected_document_id: str | None = None) -> dict:
        command = commands.strip().upper()
        commands = command if command in {"DRC;", "ERC;"} else self.with_grid(commands)
        if expected_document_id:
            self.require_active(expected_document_id)
        else:
            self.activate(editor)
        args = {"commands": commands, "editor": editor}
        if expected_document_id:
            args["expected_document_id"] = expected_document_id
        res = self.bridge.call("run", args, answers=answers, forms=forms,
                               timeout=timeout)
        # a question nobody expected got the watchdog's safe answer (No / Cancel): the command most
        # likely did not do what was meant, so say so instead of carrying on (a "different version
        # of device set ... update?" answered No silently blocked a library update, 2026-10-04)
        if not check_dialogs:
            return res
        unexpected = [d for d in (res or {}).get("dialogs") or [] if not d.get("expected")]
        if unexpected:
            raise WriteFailed("Fusion asked something this call did not expect and it got the safe answer: "
                              + "; ".join(describe(d) for d in unexpected)
                              + f". Check the design; commands sent: {commands}")
        return res

    def run_script(self, script: str, editor: str, *, expected_document_id: str | None = None,
                   timeout: float = 180, answers=None, forms=None) -> dict:
        if expected_document_id is None:
            expected_document_id = self.activate_target(editor)["document_id"]
        self.require_active(expected_document_id)
        result = self.bridge.call("run_script", {"script": script, "editor": editor,
                                  "expected_document_id": expected_document_id}, timeout=timeout,
                                  answers=answers, forms=forms)
        self.require_active(expected_document_id)
        if (not isinstance(result, dict) or result.get("editor") != editor or result.get("raw") != ""
                or (result.get("batch") or {}).get("success") is False
                or result.get("messages") or any(not d.get("expected") for d in result.get("dialogs", ()))):
            raise WriteUncertain(f"Fusion did not confirm the script on {editor} {expected_document_id}: {result}")
        return result

    def undo(self, editor: str, *, expected_document_id: str | None = None) -> None:
        """Send one native UNDO step."""
        self.run("UNDO;", editor, expected_document_id=expected_document_id)

    def _rollback(self, document_id: str, write: _Written) -> tuple[bool, int]:
        """Stop at the recorded state or the maximum number of steps for this write."""
        remaining = write.undo_fields(write.before, write.after) if write.undo_fields else None
        if remaining is not None and not remaining:
            return True, 0
        for step in range(1, write.max_undos + 1):
            self.undo(write.editor, expected_document_id=document_id)
            restored = self.snapshot(write.board, write.schematic, expected_document_id=document_id,
                                     editor=write.editor, target_document_id=document_id)
            done = restored.same_as(write.before)
            if not done and write.undo_fields:
                fields = write.undo_fields(write.before, restored)
                if not fields < remaining:
                    return False, step
                remaining = fields
                done = not fields
            if done and (write.settled is None or write.settled()):
                return True, step
        return False, write.max_undos

    def undo_call(self, editor: str) -> dict:
        """Revert a recorded multi-step write only when its document and exports still match."""
        lock = getattr(self.bridge, "lock", None)
        with lock.hold("undo") if lock else contextlib.nullcontext():
            document_id = self.activate_target(editor)["document_id"]
            record = self._writes.pop() if self._writes else None
            self._drc_cache = None
            if record is None:
                self.undo(editor, expected_document_id=document_id)
                return {"undo_steps": 1}
            try:
                if record.editor == editor and record.after.document_id == document_id:
                    now = self.snapshot(record.board, record.schematic, expected_document_id=document_id,
                                        editor=editor, target_document_id=document_id)
                    if now.same_as(record.after) and (record.settled is None or record.settled()):
                        clean, steps = self._rollback(document_id, record)
                        if not clean:
                            raise WriteUncertain(f"Undo could not restore the recorded state of {document_id}")
                        return {"undo_steps": steps}
                self.undo(editor, expected_document_id=document_id)
            except (BridgeOpError, BridgeUnavailable, OSError, WriteFailed, ValueError, ET.ParseError) as ex:
                self._writes.clear()
                raise WriteUncertain(f"Could not verify undo on {document_id}: {ex}") from None
            self._writes.clear()
            return {"undo_steps": 1, "note": "The last recorded write did not match the current design"}

    def record_write(self, editor: str, before: Snapshot, after: Snapshot, max_undos: int,
                     settled: Callable[[], bool] | None = None,
                     board: bool = True, schematic: bool = False) -> None:
        """Note a write made outside verified_write that may have taken up to `max_undos` undo
        steps, some invisible in the exports; settled() tells when those are reverted too (see
        _Written.settled). undo_call then reverts it as a whole."""
        self._remember(_Written(editor, before, after, board, schematic, max_undos, settled))

    def _remember(self, write: _Written) -> None:
        if write.max_undos <= 0:
            return
        self._writes.append(None if write.max_undos == 1 and write.settled is None else write)
        del self._writes[:-10]
        self._drc_cache = None

    # -- verified write ------------------------------------------------------
    def verified_write(self, editor: str, commands: str,
                       verify: Callable[[Snapshot, Snapshot], tuple[bool, str]],
                       board: bool = True, schematic: bool = True,
                       answers: list[tuple[str, str]] | None = None,
                       forms: list[dict] | None = None, timeout: float = 60.0,
                       design: str | None = None, expected_board_sha256: str | None = None,
                       expected_document_id: str | None = None,
                       expected_target_document_id: str | None = None,
                       before_dispatch: Callable[[], None] | None = None,
                       undo_fields: UndoFields | None = None) -> tuple[Snapshot, str]:
        """Run `commands` in `editor` (the add-in groups them into ONE undo
        step), then check verify(before, after). Returns (after, detail).

        The source and its target editor are pinned before the before snapshot.
        If provided, design must match the source document's name.
        On failure the change is undone, but only if the design actually
        changed: an UNDO after a no-op would revert the previous tool call.
        When provided, undo_fields identifies the changed fields attributable to the
        write. Each UNDO must strictly reduce that set before attempting another.
        Dialogs Fusion raised (and how they were answered) are included in
        the error so the agent learns why.
        The whole sequence (export, write, read-back, undo) holds the lock all
        server processes share, so another session cannot act on Fusion in between."""
        lock = getattr(self.bridge, "lock", None)
        try:
            with (lock.hold("write") if lock else contextlib.nullcontext()):
                return self._verified_write(editor, commands, verify, board, schematic, answers, forms,
                                            timeout, design, expected_board_sha256, expected_document_id,
                                            expected_target_document_id, before_dispatch, undo_fields)
        except FusionBusy as ex:
            raise WriteFailed(f"{ex} Nothing was written.") from None

    def _verified_write(self, editor, commands, verify, board, schematic, answers, forms, timeout, design,
                        expected_board_sha256=None, expected_document_id=None, expected_target_document_id=None,
                        before_dispatch=None, undo_fields=None):
        source, target = self.edit_target(editor, expected_document_id)
        source_id, target_id = source["document_id"], target["document_id"]
        if expected_target_document_id and target_id != expected_target_document_id:
            raise WriteFailed("The planned target document changed. Nothing was written.")
        if design and (source.get("name") or "").strip().casefold() != design.strip().casefold():
            raise WriteFailed(f"Fusion's active design is {source.get('name')!r}, not {design!r}: nothing was written.")
        before = self.snapshot(board, schematic, expected_document_id=source_id,
                               editor=editor, target_document_id=target_id)
        if expected_board_sha256 and hashlib.sha256(before.board_xml or b'').hexdigest() != expected_board_sha256:
            raise WriteFailed('The planned board changed; re-plan before writing')
        from . import design_requirements as DR
        constraints = DR.bound(self, document=target) if editor == 'board' and before.board_xml is not None else None
        requirements_before = (DR.report(self, D.read_xml(before.board_xml), constraints, document=target,
                                         expected_document_id=source_id) if constraints else None)
        if source_id != target_id:
            self.activate(editor, expected_document_id=source_id, target_document_id=target_id)
        # DRC before and after (bridge.drc_after_writes): the reply says what the write broke. Only
        # for board-editor writes: DRC runs in the board editor, so a schematic write would end in it
        drc_before, drc_note = None, ""
        if (editor == "board" and board and before.board_xml is not None
                and getattr(self.bridge, "drc_after_writes", False)):
            h = (target_id, hash(before.board_xml))
            try:
                if self._drc_cache and self._drc_cache[0] == h:
                    drc_before = self._drc_cache[1]
                else:
                    drc_before = self.drc_errors(restore_editor=False, expected_document_id=target_id)
                    self._drc_cache = (h, drc_before)
            except BridgeUnavailable as ex:                 # Fusion busy or gone: do not send the write
                raise BridgeUnavailable(f"{ex} (while running DRC before the write; nothing was written)") from None
            except Exception as ex:                         # optional DRC, but the document must still match
                self.require_active(target_id)
                drc_note = f"; DRC not run ({ex})"
        # The classic export hash excludes the saved V2 stack and filled copper.
        if before_dispatch is not None:
            before_dispatch()
        pre, commands, post = split_settings(commands)
        if pre:                                   # editor settings (e.g. SET WIRE_BEND) cannot be grouped:
            self.run(pre, editor, timeout=30, expected_document_id=target_id)
        uncertain = f"Check the original {editor} {target.get('name')!r} ({target_id}) before retrying"
        try:
            res = self.run(commands, editor, answers=answers, forms=forms, timeout=timeout,
                           check_dialogs=False, expected_document_id=target_id) or {}
        except (BridgeUnavailable, BridgeOpError) as ex:
            if isinstance(ex, BridgeOpError) and ex.code in ("wrong_document", "wrong_editor", "bad_args", "needs_addin"):
                if post:
                    try:
                        self.run(post, editor, timeout=30, expected_document_id=target_id)
                    except (BridgeUnavailable, BridgeOpError, WriteFailed, OSError) as restore_error:
                        raise WriteUncertain(f"Could not restore editor settings: {restore_error}. {uncertain}.") from ex
                raise
            raise WriteUncertain(f"{ex}. {uncertain}.") from None
        try:
            if post:
                self.run(post, editor, timeout=30, expected_document_id=target_id)
            after = self.snapshot(board, schematic, expected_document_id=target_id,
                                  editor=editor, target_document_id=target_id)
            batch = res.get("batch") or {}
            attempted = True
            if editor == "board" and commands.startswith("DISPLAY NONE ") and commands.endswith("DISPLAY LAST;"):
                cleanup, attempted = _display_batch(self.with_grid(commands), res, before, after)
                if cleanup:
                    self.require_active(target_id)
                    reply = self.bridge.call("run", {"commands": cleanup, "editor": editor,
                                                     "expected_document_id": target_id}, timeout=30)
                    if not valid_receipt(reply, editor, target_id) or reply.get("raw") != "" or reply.get("messages"):
                        raise WriteUncertain("Could not restore display and grid after a stopped batch")
                    after = self.snapshot(board, schematic, expected_document_id=target_id,
                                          editor=editor, target_document_id=target_id)
            if ((before.board_xml is not None and after.board_xml is None)
                    or (before.sch_xml is not None and after.sch_xml is None)):
                raise ValueError("A previously available design export is missing")
            shown = list(res.get("dialogs", []))
            messages = list(res.get("messages", []))
            ok, detail = verify(before, after)
            changed = not after.same_as(before) and (undo_fields is None or bool(undo_fields(before, after)))
            if changed and not attempted:
                raise ValueError("The PCB changed before a pick started")
        except (BridgeUnavailable, BridgeOpError, WriteFailed, OSError, ValueError, LookupError, ET.ParseError,
                StopIteration, TypeError, AttributeError, OverflowError) as ex:
            self._drc_cache = None
            operation = commands.split(maxsplit=1)[0] if commands.strip() else "write"
            raise WriteUncertain(f"Could not verify {operation} on {editor} {target_id}: {ex}. {uncertain}.") from ex
        if editor == 'board' and after.board_xml is not None:
            from fusion_offline import requirements as requirements_checks
            try:
                fresh_constraints = DR.bound(self, document=target)
                if constraints:
                    if not fresh_constraints or fresh_constraints[0] != constraints[0]:
                        raise ValueError('Requirements binding changed during write')
                self.last_requirements = DR.report(self, D.read_xml(after.board_xml), fresh_constraints,
                                                   document=target, expected_document_id=target_id)
                bad = requirements_checks.regressions(requirements_before, self.last_requirements) if requirements_before else []
                if bad:
                    ok, detail = False, 'Datasheet requirement regression: ' + ', '.join(bad)
            except (BridgeUnavailable, BridgeOpError) as ex:
                raise WriteUncertain(f"Could not verify requirements: {ex}. {uncertain}.") from None
            except (ValueError, OSError, KeyError) as ex:
                ok, detail = False, 'Datasheet requirements could not be verified: ' + str(ex)
        if batch.get("success") is False:
            failed = batch.get("failed") or {}
            why = "; ".join(failed.get("messages") or []) or "no reason given"
            ok, detail = False, f"Fusion rejected {failed.get('command', 'a command')!r} ({why}); {detail}"
        unexpected = [d for d in shown if not d.get("expected")]
        note = ("; Fusion showed " + "; ".join(describe(d) for d in shown)) if shown else ""
        if messages:
            note += "; Fusion said: " + " | ".join(messages)
        after_drc = None
        if ok and not unexpected and drc_before is not None:
            try:
                errs = self.drc_errors(restore_editor=False, expected_document_id=target_id)
                d = DRC.diff(drc_before, errs, pair_moved=True,
                             boards=(before.fab(), after.fab()) if drc_before and errs else None)
                after_drc = errs
                self.last_drc = d
                drc_note = "; " + DRC.line(d)
                if d["new_copper"] and getattr(self.bridge, "undo_on_new_drc", False):
                    ok, detail = False, f"{detail}; the write added {d['new_copper']} copper DRC error(s) ({DRC.line(d)})"
            except BridgeOpError as ex:
                if ex.code == "wrong_document":
                    raise WriteUncertain(f"{ex}. {uncertain}.") from None
                drc_note = f"; DRC not run after the write ({ex})"
            except Exception as ex:
                drc_note = f"; DRC not run after the write ({ex})"
        # an add-in older than this flag always grouped; without grouping each command is a step
        max_undos = 1 if res.get("grouped", True) else undo_steps(commands)
        write = _Written(editor, before, after, board, schematic, max_undos, undo_fields=undo_fields)
        if ok and not unexpected:
            try:
                self.require_active(target_id)
            except (BridgeOpError, BridgeUnavailable) as ex:
                raise WriteUncertain(f"{ex}. {uncertain}.") from None
            if changed:
                self._remember(write)
            if after_drc is not None and after.board_xml is not None:
                self._drc_cache = ((target_id, hash(after.board_xml)), after_drc)
            elif after.board_xml != before.board_xml:
                self._drc_cache = None
            return after, detail + drc_note + note
        if changed:
            try:
                if undo_fields:
                    current = self.snapshot(board, schematic, expected_document_id=target_id,
                                            editor=editor, target_document_id=target_id)
                    if not current.same_as(after):
                        raise ValueError("Board changed after verification. No undo was sent")
                clean, _ = self._rollback(target_id, write)
            except BridgeOpError as ex:
                detail = "Active document changed before rollback" if ex.code == "wrong_document" else str(ex)
                raise WriteUncertain(f"{detail}. {uncertain}.") from None
            except (BridgeUnavailable, OSError, WriteFailed, ValueError, ET.ParseError) as ex:
                raise WriteUncertain(f"Could not verify rollback: {ex}. {uncertain}.") from None
            if not clean:
                self._drc_cache = None
                raise WriteUncertain(f"The design differs after rollback. {uncertain}.")
            how = "The change was undone"
        else:
            how = "Nothing was changed"         # the board is unchanged, so its cached DRC still holds
        reason = detail if not ok else "an unexpected dialog appeared"
        raise WriteFailed(f"{reason}{note}. {how}. Commands sent: {commands}")


def _document_args(kind: str, document_id: str | None) -> dict:
    args = {"kind": kind}
    if document_id:
        args["expected_document_id"] = document_id
    return args


def split_settings(commands: str) -> tuple[str, str, str]:
    """(leading SETs, the rest, trailing SETs). The add-in cannot group a write containing
    SET into one undo step (SET is in its NO_GROUP list), and a SET in the middle of a write
    then left a multi-step write that one UNDO only partly reverted. Leading
    and trailing SETs are pulled out; a SET in the middle is moved to the front, as these are
    editor settings (wire bend) meant for the whole write."""
    parts = [c.strip() for c in commands.split(";") if c.strip()]
    is_set = lambda c: c.split(None, 1)[0].upper() == "SET"
    body = [c for c in parts if not is_set(c)]
    sets = [c for c in parts if is_set(c)]
    if not sets:
        return "", commands, ""
    pre, post, seen = [], [], set()
    for c in sets:                    # first value of a setting applies to the write, a later one restores it
        key = " ".join(c.split()[:2]).upper()
        (post if key in seen else pre).append(c)
        seen.add(key)
    j = lambda xs: " ".join(c + ";" for c in xs)
    return j(pre), j(body), j(post)

