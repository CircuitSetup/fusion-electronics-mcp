"""Run the read/validation tools over real designs in the active project.

    python tests/live/validate_designs.py ["Design name" ...]

Reports go to %LOCALAPPDATA%/fusion-electronics-mcp/validation/ (OUTSIDE the
repo: they contain design data and must never be committed). Only counts are
printed. Designs are opened, checked, and closed WITHOUT saving (DRC/ERC can
mark a design modified).
"""

import json
import os
import sys
import time
import traceback
from collections import Counter

from mcp.server.mcpserver.exceptions import ToolError

from fusion_mcp import server as S

OUT = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "fusion-electronics-mcp", "validation")
os.makedirs(OUT, exist_ok=True)

designs, offset = [], 0
while True:
    page = S.list_designs(offset=offset)
    designs.extend(page["designs"])
    if page["complete"]:
        break
    offset = page["next_offset"]
wanted = sys.argv[1:] or [d["name"] for d in designs if d["name"] != "Basic Board"]

for d in [x for x in designs if x["name"] in wanted]:
    name = d["name"]
    report, timing = {"design": name}, {}

    def run(key, fn):
        t = time.perf_counter()
        try:
            report[key] = fn()
        except ToolError as ex:
            report[key] = {"error": str(ex)}
        except Exception:
            report[key] = {"error": traceback.format_exc()[-800:]}
        timing[key] = round(time.perf_counter() - t, 1)

    def validate():
        original = S.get_context()["documents"]
        before = {doc["document_id"] for doc in original}
        if (not d.get("data_file_id") or any(not doc.get("document_id") or doc.get("modified") is not False
                or (doc.get("name") or "").casefold() == name.casefold()
                or doc.get("data_file_id") == d["data_file_id"] for doc in original)):
            report["skipped"] = "Target already open or unsafe open documents"
            return
        run("open", lambda: S.open_design(name, d["folder"], data_file_id=d["data_file_id"]))
        opened = report["open"]
        active = opened.get("active_document") or {}
        if (opened.get("already_open") or active.get("data_file_id") != d["data_file_id"]
                or active.get("kind") != "design" or not active.get("document_id")):
            report["skipped"] = "Could not confirm a freshly opened design"
            return
        source = active["document_id"]
        members = {"design": source}
        for kind in ("board", "schematic"):
            _, target = S.session.edit_target(kind, expected_document_id=source)
            members[kind] = target["document_id"]
        opened_ids = {row["document_id"] for row in opened["documents"]}
        owned = set(members.values())
        if len(owned) != 3 or opened_ids - before != owned or not before <= opened_ids:
            report["skipped"] = "Open document changes did not match a single fresh family"
            return
        current = source
        def activate(kind):
            nonlocal current
            S.session.activate(kind, expected_document_id=current, target_document_id=members[kind])
            current = members[kind]
        def check(kind, command):
            S.session.run(command, kind, expected_document_id=members[kind], check_dialogs=kind != "board")
            return S.session.errors(kind, expected_document_id=members[kind])
        try:
            activate("schematic")
            run("review", lambda: {**S.review_schematic(include_erc=False), "erc": check("schematic", "ERC;")})
            activate("board")
            for key, fn in (("summary", S.get_board_summary), ("layer_stack", S.get_layer_stack),
                            ("drc", lambda: check("board", "DRC;")), ("diff_pairs", S.list_diff_pairs),
                            ("bom", S.export_bom), ("cpl", S.export_cpl)):
                S.session.require_active(current)
                run(key, fn)
        finally:
            run("close", lambda: S.session.bridge.call("close_design", {
                "name": name, "discard_changes": True, "expected_document_ids": sorted(owned)}, timeout=120))

    try:
        validate()
    except Exception as ex:
        report["skipped"] = str(ex)
    if "skipped" in report:
        print(f"{name} skipped: {report['skipped']}")
    report["timing_s"] = timing
    safe = "".join(c if c.isalnum() else "_" for c in name)
    with open(os.path.join(OUT, f"{safe}.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, ensure_ascii=False, default=str)

    errs = [k for k, v in report.items() if isinstance(v, dict) and "error" in v]
    summ = report.get("summary") or {}
    rev = report.get("review") or {}
    findings = Counter((x["severity"], x["rule"]) for x in rev.get("findings", []))
    pairs = report.get("diff_pairs") if isinstance(report.get("diff_pairs"), list) else []
    drc = report.get("drc") or {}
    print(f"\n== {name}: {summ.get('parts')} parts, {summ.get('nets')} nets, "
          f"{len(summ.get('copper_layers') or [])} copper layers; tool errors: {errs or 'none'}")
    print("   review:", dict(findings))
    print("   ERC:", (rev.get("erc") or {}).get("count"), " DRC:", drc.get("count"),
          dict(Counter(e.get("description") for e in drc.get("errors", []))))
    print("   diff pairs:", len(pairs), "worst skew mm:", max((p["skew_mm"] for p in pairs), default=None))
    print("   BOM lines:", (report.get("bom") or {}).get("lines"), " timing:", timing)
print("\nreports in", OUT)
