"""Opt-in acceptance on an existing, saved disposable Fusion Electronics pair.

This runs native ERC and DRC and switches editors. No save, import, refill or
design edit is requested. An exact project and both file IDs are mandatory.
"""
import argparse
import json
from pathlib import Path

from fusion_mcp import workflows
from fusion_mcp.project_design import _documents
from fusion_mcp.server import session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-project-id", required=True)
    parser.add_argument("--board-file-id", required=True)
    parser.add_argument("--schematic-file-id", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    first, docs = _documents(session)
    for kind, target in docs.items():
        if (target["project_id"] != args.disposable_project_id or
                target["data_file_id"] != getattr(args, kind + "_file_id")):
            raise RuntimeError("The active pair differs from the disposable test design")
    uid = workflows.start_project("Native acceptance", str(args.directory))["project_id"]
    receipt = workflows.prepare_design_edit(uid, from_fusion=True, detailed=True)
    if receipt["details"]["fusion"] != docs:
        raise RuntimeError("The linked revision changed before the test")
    review = workflows.review_design(uid, native_checks=True, detailed=True)
    if set(review["details"]["native"]) != {"native_erc", "native_drc"} or _documents(session) != (first, docs):
        raise RuntimeError("Incomplete native checks or changed context")
    print(json.dumps(review["summary"], indent=2))
    print(review["artifacts"]["html"])


if __name__ == "__main__":
    main()
