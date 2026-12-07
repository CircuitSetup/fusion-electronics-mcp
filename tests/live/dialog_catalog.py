"""Catalog Fusion dialogs on an explicitly selected disposable Electronics family.

    python tests/live/dialog_catalog.py --disposable-document-id SESSION_ID

Read the active session ID from get_context. Each changed probe must restore both
exports before another command can run. The catalog never saves the design.
"""

import argparse
import json
import os

from fusion_mcp.bridge import Bridge, BridgeOpError, describe
from fusion_mcp.session import Session

PASSIVES = os.environ.get("FUSION_MCP_TEST_PASSIVES", "GPLIB_PASSIVE")


def probes(snap):
    sch = snap.schematic()
    pins = {(p.part, p.pin): p for p in sch.pins}
    nets = sorted(sch.nets)
    inst = {i.part: i for i in sch.instances}
    r1, r2 = inst["R1"], inst["R2"]
    p_r1 = pins[("R1", "P$2")]
    p_r2 = pins[("R2", "P$1")]
    print("nets:", nets)

    return [
        ("schematic", "value_fixed_part", "VALUE 'R2' '1k';"),
        ("schematic", "unknown_command", "FROBNICATE 'R1';"),
        ("schematic", "add_unknown_device", "GRID MM; ADD 'NOPE_DEVICE@NOPE_LIB' 'R50' R0 (60 60);"),
        ("schematic", "add_duplicate_name", f"GRID MM; ADD 'RES_0603_10K_1%_1/10W@{PASSIVES}' 'R1' R0 (60 60);"),
        ("schematic", "name_part_to_existing", f"GRID MM; NAME 'R1' ({r2.x} {r2.y});"),
        ("schematic", "name_nothing_at_point", "GRID MM; NAME 'XX' (90 90);"),
        ("schematic", "edit_missing_sheet", "EDIT .s9;"),
        ("schematic", "net_from_empty_point", "GRID MM; NET 'N_FREE' (80 80) (85 80);"),
        ("schematic", "net_join_two_named_nets", f"GRID MM; NET 'JOIN_A' ({p_r1.x} {p_r1.y}) ({p_r1.x + p_r1.outward[0]*2.54} {p_r1.y + p_r1.outward[1]*2.54}); "
                                                  f"NET 'JOIN_B' ({p_r2.x} {p_r2.y}) ({p_r2.x + p_r2.outward[0]*2.54} {p_r2.y + p_r2.outward[1]*2.54}); "
                                                  f"NET ({p_r1.x + p_r1.outward[0]*2.54} {p_r1.y + p_r1.outward[1]*2.54}) ({p_r2.x + p_r2.outward[0]*2.54} {p_r2.y + p_r2.outward[1]*2.54});"),
        ("schematic", "variant_missing", f"GRID MM; PACKAGE '_NOPE_VARIANT' ({r1.x} {r1.y});"),
        ("schematic", "delete_part", f"GRID MM; DELETE ({r1.x} {r1.y});"),
        ("board", "move_unknown_part", "GRID MM; MOVE 'NOPE99' (1 1);"),
        ("board", "via_auto_diameter", "GRID MM; CHANGE DRILL 0.3; VIA 'VIA_TEST' auto round (2 2);"),
        ("board", "signal_on_linked_board", "SIGNAL 'SIG_T' 'R1' '1' 'R2' '1';"),
        ("board", "delete_element_on_board", "DELETE 'R1';"),
        ("board", "add_on_linked_board", f"GRID MM; ADD 'RES_0603_10K_1%_1/10W@{PASSIVES}' 'R51' R0 (5 5);"),
        ("board", "wire_unknown_layer", "GRID MM; LAYER 77; WIRE 'X' 0.2 (1 1) (2 2);"),
    ]



def probe(session, editor, name, cmd, document_id):
    def snapshot():
        snap = session.snapshot(expected_document_id=document_id, editor=editor, target_document_id=document_id)
        if not snap.board_xml or not snap.sch_xml:
            raise RuntimeError("Could not read both documents of the disposable family")
        return snap

    before = snapshot()
    rec = {"probe": name, "editor": editor, "commands": cmd}
    try:
        r = session.bridge.call("run", {"commands": cmd, "editor": editor,
                                        "expected_document_id": document_id}, timeout=40)
        rec["ms"] = r.get("ms")
        rec["dialogs"] = r.get("dialogs", [])
    except BridgeOpError as ex:
        if ex.code != "command_not_allowed":
            raise
        rec["refused"] = str(ex)
        rec["dialogs"] = session.bridge.last_dialogs
    after = snapshot()
    rec["changed"] = (after.board_xml != before.board_xml) or (after.sch_xml != before.sch_xml)
    if rec["changed"]:
        session.undo(editor, expected_document_id=document_id)
        again = snapshot()
        if again.board_xml != before.board_xml or again.sch_xml != before.sch_xml:
            raise RuntimeError(f"Could not restore disposable document {document_id} after {name}; probes stopped")
        rec["undone_clean"] = True
    for d in rec["dialogs"]:
        d.pop("hwnd", None)
    print(f"{name:28s} dialogs={len(rec['dialogs'])} changed={rec['changed']} "
          + ("; ".join(describe(d) for d in rec["dialogs"]) or rec.get("refused", "")))
    return rec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-document-id", required=True)
    args = parser.parse_args()
    source_id = args.disposable_document_id.strip()
    if not source_id:
        parser.error("Specify the active disposable document ID")
    bridge = Bridge()
    session = Session(bridge)
    with bridge.lock.hold("disposable dialog catalog"):
        targets = {}
        for editor in ("board", "schematic"):
            source, target = session.edit_target(editor, expected_document_id=source_id)
            if source.get("kind") not in ("board", "schematic", "design"):
                raise RuntimeError("Select the disposable Electronics design or a linked editor")
            if source["modified"] or target["modified"]:
                raise RuntimeError("Save the disposable design before running destructive probes")
            targets[editor] = target["document_id"]
        current = source_id
        out = []
        for editor, name, cmd in probes(session.snapshot(expected_document_id=source_id, editor="schematic",
                                                         target_document_id=targets["schematic"])):
            target_id = targets[editor]
            session.activate(editor, expected_document_id=current, target_document_id=target_id)
            current = target_id
            out.append(probe(session, editor, name, cmd, target_id))
        path = os.path.join(os.path.dirname(__file__), "..", "..", "docs", "dialog-catalog.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"fusion": bridge.call("ping")["fusion_version"], "probes": out}, f, indent=2, ensure_ascii=False)
        print("wrote", os.path.abspath(path))


if __name__ == "__main__":
    main()
