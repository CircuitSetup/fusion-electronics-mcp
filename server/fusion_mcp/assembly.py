"""Document-bound schematic assembly variants and library refresh readback."""
from contextlib import contextmanager
import re

from fusion_offline import assembly, bompnp, design, eagle, footprint_editor
from fusion_offline.compiler.model import _MAX_XML_BYTES
from fusion_offline.compiler.paths import read_pinned_file
from .session import WriteFailed, WriteUncertain, valid_receipt


def _name(name):
    if name and (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. +\-]{0,63}", name) or name != name.strip()):
        raise ValueError("Unsupported assembly variant name")
    return f"'{name}'"


def check_command(reply, command, document_id, editor="board"):
    """An error toast or failed batch overrides even a matching footprint."""
    if not isinstance(reply, dict):
        raise WriteUncertain(f"Missing {command} receipt")
    replace = command.startswith("REPLACE ")
    if (not valid_receipt(reply, editor, document_id, expected_dialogs=replace, allow_batch=replace)
            or reply.get("raw") or reply.get("messages")):
        detail = (reply.get("dialogs") or reply.get("messages") or reply.get("raw")
                  or reply.get("error") or reply.get("batch") or "invalid receipt")
        raise WriteUncertain(f"Fusion did not confirm {command}: {str(detail)[:500]}. "
                             "Inspect both linked documents and the base assembly variant before retrying.")


def _command(session, schematic_id, body):
    reply = session.bridge.call("run", dict(editor="schematic", expected_document_id=schematic_id,
                                            commands=f"VARIANT {body};"))
    check_command(reply, "VARIANT", schematic_id, "schematic")


def _select(session, schematic_id, name):
    _command(session, schematic_id, _name(name))
    if session.assembly_variant("schematic", schematic_id) != name:
        raise WriteUncertain(f"Fusion did not select assembly variant {name!r}")


def _restore(session, sid, board_id, previous):
    if previous:
        # Selecting a deleted name can create a new, fully populated variant.
        snap = session.snapshot(editor="board", expected_document_id=sid, target_document_id=board_id)
        for xml in (snap.board_xml, snap.sch_xml):
            names = [v.get("name") for v in design.read_xml(xml).findall(".//variantdefs/variantdef")]
            if names.count(previous) != 1:
                raise WriteUncertain(f"Cannot restore missing or ambiguous variant {previous!r}. Inspect both editors.")
    _select(session, sid, previous)


def versions(snap):
    """Resolve library versions on embedded definitions and on individual references."""
    def by_ref(xml, kind, path, definition):
        doc = design.read_xml(xml).find(f"./drawing/{kind}")
        definitions = {}
        for library in doc.findall("libraries/library"):
            for node in library.findall(f"{definition}s/{definition}"):
                key = library.get("name"), node.get("name")
                if key in definitions:
                    raise WriteUncertain(f"Ambiguous {definition} version for {key}")
                definitions[key] = node.get("library_version")
        result = {}
        for node in doc.findall(path):
            ref = node.attrib["name"]
            embedded = definitions.get((node.get("library"), node.get(definition)))
            version = node.get("library_version", embedded)
            if embedded is not None and version != embedded:
                raise WriteUncertain(f"Conflicting {kind} library versions for {ref}: {version} and {embedded}")
            result[ref] = version
        return result

    return (by_ref(snap.board_xml, "board", "elements/element", "package"),
            by_ref(snap.sch_xml, "schematic", "parts/part", "deviceset"))


def _verify_selection(before, after):
    a, b = (design.read_xml(s.board_xml) for s in (before, after))
    if (assembly.elements(a) != assembly.elements(b) or assembly.routing(a) != assembly.routing(b)
            or versions(before) != versions(after)):
        raise WriteUncertain("PCB geometry or library versions changed while switching assembly variants")


def _populations(snap, selected):
    """Require the same default and per-variant DNP lists in the linked pair."""
    groups = []
    for xml, kind, path in ((snap.sch_xml, "schematic", "parts/part"), (snap.board_xml, "board", "elements/element")):
        doc = design.read_xml(xml).find(f"./drawing/{kind}")
        if eagle.selected_variant(doc) != selected:
            raise WriteUncertain(f"{kind} variant disagrees with native selection")
        names = {v.attrib["name"] for v in doc.findall("variantdefs/variantdef")}
        parts = doc.findall(path)
        if (len(parts) != len({el.attrib["name"] for el in parts})
                or any(v.get("name") not in names for el in parts for v in el.findall("variant"))):
            raise WriteUncertain(f"Ambiguous {kind} assembly variant or part")
        groups.append({name: {el.attrib["name"] for el in parts if not eagle.population(el, name)}
                       for name in names | {""}})
    if groups[0] != groups[1]:
        raise WriteUncertain("Schematic and PCB assembly populations disagree")
    return groups[0]


def set_variant(session, schematic_id, name, refs, dry_run):
    quoted = _name(name)
    source, board = session.edit_target("board", schematic_id)
    if not schematic_id or source.get("kind") != "schematic":
        raise ValueError("Activate the pinned schematic before selecting an assembly variant")
    guard = dict(editor="board", expected_document_id=schematic_id, target_document_id=board["document_id"])
    previous = session.assembly_variant("schematic", schematic_id)
    _name(previous)
    snap = session.snapshot(**guard)
    sch = design.read_xml(snap.sch_xml).find("./drawing/schematic")
    variants = _populations(snap, previous)
    before = design.read_xml(snap.board_xml)
    elements = assembly.elements(before)
    parts = {p.attrib["name"] for p in sch.findall("parts/part")}
    existing = name in variants
    if not existing and (not refs or name.casefold() in {n.casefold() for n in variants}):
        raise ValueError("Supply an exact variant name or DNP references for a new variant")
    expected = variants[name] if existing else set(refs)
    if refs is not None and (not name or len(set(refs)) != len(refs) or set(refs) != expected):
        raise ValueError("Cannot change the default or overwrite an existing variant")
    if not expected <= parts & elements.keys() or any(not re.fullmatch(r"[A-Za-z0-9_.$+\-]{1,64}", r) for r in expected):
        raise ValueError("Every DNP reference must identify a placed schematic part")
    result = dict(variant=name, previous_variant=previous, dnp_refs=sorted(expected), written=False)
    if dry_run:
        return result
    try:
        if not existing:
            _command(session, schematic_id, "+ " + quoted)
            for ref in sorted(expected):
                _command(session, schematic_id, f"{quoted} '{ref}' NOPOPULATE")
        if name != previous:
            _select(session, schematic_id, name)
        after = session.snapshot(**guard)
        _verify_selection(snap, after)
        if _populations(after, name) != variants | {name: expected}:
            raise WriteUncertain("Assembly variant or default population changed unexpectedly")
        export = bompnp.generate(after.fab())
        bom = {ref for row in export.bom for ref in row.designators}
        if bom != {row.designator for row in export.pnp} or bom & expected:
            raise WriteUncertain("BOM/CPL population differs from the selected variant")
        return dict(result, written=name != previous, bom_cpl_excluded=sorted(elements.keys() - bom))
    except Exception:
        if session.assembly_variant("schematic", schematic_id) != previous:
            _restore(session, schematic_id, board["document_id"], previous)
        raise


@contextmanager
def default_variant(session, board_id):
    """UPDATE and REPLACE only work with the default selected in the schematic."""
    _, schematic = session.edit_target("schematic", board_id)
    sid = schematic["document_id"]
    previous = session.assembly_variant("board", board_id)
    _name(previous)
    guard = dict(expected_document_id=board_id, target_document_id=sid, editor="schematic")
    initial = last = session.snapshot(**guard)
    populations = _populations(initial, previous)

    def read_default():
        nonlocal last
        if session.assembly_variant("board", board_id):
            raise WriteUncertain("Expected the base assembly variant on the PCB for UPDATE and REPLACE")
        last = session.snapshot(**guard)
        if _populations(last, "") != populations:
            raise WriteUncertain("Assembly population changed during library update")
        return last

    session.activate("schematic", expected_document_id=board_id, target_document_id=sid)
    if session.assembly_variant("schematic", sid) != previous:
        raise WriteFailed("Linked schematic and board have different active variants")
    completed = False
    try:
        if previous:
            _select(session, sid, "")
        session.activate("board", expected_document_id=sid, target_document_id=board_id)
        _verify_selection(initial, read_default())
        yield previous, last, read_default
        completed = True
    finally:
        if previous:
            active = (session.context().get("active_document") or {}).get("document_id")
            if active != sid:
                session.activate("schematic", expected_document_id=board_id, target_document_id=sid)
            _restore(session, sid, board_id, previous)
            session.activate("board", expected_document_id=sid, target_document_id=board_id)
        restored = session.snapshot(**guard)
        if (session.assembly_variant("board", board_id) != previous
                or _populations(restored, previous) != populations):
            raise WriteUncertain("PCB did not return to the intended assembly variant and population")
        if completed:
            _verify_selection(last, restored)


def expected_geometry(board, pins):
    libraries = {}
    result = {}
    for ref, pin in pins.items():
        if ref not in board:
            raise ValueError(f"No board element {ref!r}")
        key = pin["path"], pin["sha256"]
        if key not in libraries:
            raw = read_pinned_file(*key, _MAX_XML_BYTES)
            libraries[key] = footprint_editor.packages(footprint_editor.read_library(raw))
        package = board[ref][0][1]
        if package not in libraries[key]:
            raise ValueError(f"Missing package {package!r} in the pinned library")
        geometry = assembly.package_geometry(libraries[key][package])
        if not geometry:
            raise ValueError("Expected package contains no verifiable geometry")
        result[ref] = geometry
    return result
