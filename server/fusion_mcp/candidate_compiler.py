"""Offline MCP adapters for pinned EAGLE compiler artifacts."""
from __future__ import annotations

from functools import wraps
import json
from pathlib import Path
import stat
from xml.etree.ElementTree import ParseError

from mcp.server.mcpserver.exceptions import ToolError

from fusion_offline.compiler import SPEC_VERSION
from fusion_offline.compiler.compile import compile_candidate
from fusion_offline.compiler.manifest import MANIFEST_FILENAME, ArtifactManifest, CandidateManifest, load_candidate_manifest
from fusion_offline.compiler.paths import _checked_stat, _local_path, normalize_artifact_path
from fusion_offline.compiler.render import candidate_status, render_candidate
from fusion_offline.compiler.routing_job import JOB_MANIFEST_FILENAME, plan_routing_job, promote_routing_job
from fusion_offline.routing_budget import MAX_SEARCH_STATES, ROUTING_BUDGET_DEFAULTS, ROUTING_BUDGET_MAXIMUMS

from . import data_dir


_ROUTING_LIMITS = {"node_limit", "attempt_limit", "time_limit", "job_deadline", "max_vias"}


def _input_errors(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ValueError, ParseError, FileNotFoundError, FileExistsError, NotADirectoryError,
                IsADirectoryError, PermissionError) as error:
            raise ToolError(str(error)) from None
    return call


def _workspace() -> Path:
    return _local_path(data_dir("offline-compiler"), require_absolute=True)


def _output_directory(directory: str | None, *, routing: bool = False) -> Path:
    root = _workspace()
    if directory is None and routing:
        target = root
    elif not directory:
        raise ValueError("output directory must name a path under the compiler workspace")
    else:
        path = Path(directory)
        target = _local_path(path if path.is_absolute() else root / normalize_artifact_path(directory))
        if not target.is_relative_to(root) or (target == root and not routing):
            raise ValueError(f"output directory must be inside the compiler workspace: {root}")
        if target != root:
            normalize_artifact_path(target.relative_to(root).as_posix())

    # Check each existing ancestor before descending through it. Only the workspace
    # and its missing parents are created here; the compiler publishes the artifacts.
    destination = target / "routing-jobs" if routing else target
    for path in (*reversed(destination.parents), destination):
        try:
            mode = _checked_stat(path).st_mode
        except FileNotFoundError:
            if not root.is_relative_to(path):
                break
            path.mkdir(exist_ok=True)
            mode = _checked_stat(path).st_mode
        if not stat.S_ISDIR(mode):
            raise ValueError(f"workspace output parent must be a directory: {path}")
        for marker in (MANIFEST_FILENAME, JOB_MANIFEST_FILENAME):
            try:
                (path / marker).lstat()
            except FileNotFoundError:
                continue
            raise ValueError(f"cannot write inside a published candidate or routing job: {path}")
    return target


def workflow() -> dict:
    return {
        "schema_path": str(Path(__file__).with_name("data") / "offline-design.schema.json"),
        "schema_version": SPEC_VERSION,
        "workspace": str(_workspace()),
        "project_workflow": [
            "Use start_project for a pinned spec, an existing candidate or an empty project. Keep the returned ID.",
            "Use prepare_design_edit for a saved pair. Live XML exports alone cannot provide native archives.",
            "Use resume_project to verify the revision and pending requests, then review_design to inspect the HTML.",
            "Use optimize_layout and compare_revisions. Select explicitly with select_revision and expected_revision.",
            "Use prepare_manufacturing for BOM, CPL and supplied Gerbers. Native acceptance is separate.",
        ],
        "tool_selection": {
            "default": "Honor the user's workflow choice. Otherwise select the workflow by the task.",
            "new_board": "Build new PCBs offline, including schematic, placement, and routing.",
            "existing_board": ("For substantial edits, start with read-only get_context if Fusion is the source. "
                               "Confirm the exact design, revision, and unsaved state. Verify the matching saved "
                               ".fbrd and .fsch pair for that revision, run capture-drc-baseline, and edit offline. "
                               "A verified pair supplied by the user can serve as the source. Ask only if the "
                               "target or revision remains ambiguous, or unsaved edits make the handoff unclear."),
            "live_fusion": ("Use live MCP for targeted edits to the active design, importing reviewed pairs, "
                            "refill_pours, run_erc, and check_drc. Verify the exact target design and revision "
                            "or the import destination immediately before each live write."),
        },
        "supported": [
            "Flat EAGLE schematic/board candidates from local hash-pinned empty templates and EAGLE libraries",
            "Paired Fusion archive output from matching .fsch and .fbrd templates",
            "Multiple sheets, multi-unit parts, explicit placements, nets, keepouts and pour declarations",
            "Automatic placement of eligible two-pad passives in IC pin order. Use optimize_placement=false to opt out",
            "Board grid placement, 50 mil schematic symbols and 5 mil routing with local refinement under the same design rules",
            "Use optimize_layout with passive_options to compare approved smaller library variants before explicit selection",
            "Layer planning favors signals beside ground pours and avoids cutting through foreign power pours",
            "Related signals share routing lanes. Use routing.policies.<net>.route_group for custom groups "
            "and sensitive=true for extra separation. Set mandatory spacing in the board's net classes",
            "New vias use Auto diameter and a drill sized from trunk width and board rules. Check barrel capacity separately",
            "Bounded selected-net routing, immutable routing jobs, offline validation and SVG/HTML review",
            "repair_edited_fusion_pair places new parts and reconnects changed pads on an existing saved pair",
            "Horizontal, vertical and 45-degree routing with trace widths sized at 120% of documented load current",
        ],
        "unsupported": [
            "Hierarchical EAGLE modules, library acquisition and automatic part substitution",
            "Blind or buried vias, arbitrary native slot geometry checks and actual polygon fill verification",
            "Native Fusion ERC/DRC, manufacturing approval and datasheet compliance",
        ],
        "sequence": [
            "Choose the fabricator and stackup, then save the reviewed DRC rules in the pinned board template",
            "compile_eagle_candidate",
            "plan_eagle_candidate_routing (optional; inspect the saved job preview)",
            "promote_eagle_candidate_routing (optional; uses the exact saved job)",
            "render_eagle_candidate",
            "validate_eagle_candidate and review the exact manifest and artifacts",
            "import_eagle_candidate (explicit native import after review)",
        ],
        "routing_budget": {
            "defaults": dict(ROUTING_BUDGET_DEFAULTS),
            "maximums": dict(ROUTING_BUDGET_MAXIMUMS),
            "max_search_states": MAX_SEARCH_STATES,
        },
        "output_policy": "Use a relative or contained absolute path with an existing parent in the workspace.",
        "drc_baseline": ("Compilation captures the template rules before layout and records the effective rules "
                         "in drc-baseline.json. For an existing PCB, capture the exact saved revision with "
                         "capture-drc-baseline before editing. export-edited-pair checks for rule changes."),
        "layer_planning": ("Declare the intended power and ground polygons in board.pours before routing. "
                           "Use allowed_layers per net to reserve planes. A pour outline guides routing only. "
                           "Check return paths and refill and verify copper in Fusion."),
        "current_evidence": ("Cross-reference the exact connected ICs' manufacturer datasheets and calculate the "
                             "maximum simultaneous load on each routed net. Record expected_a, basis, and datasheet "
                             "locations under routing.policies.<net>.current. Native templates require this evidence "
                             "by default."),
        "fusion_writes": False,
        "fusion_effects": "Offline compilation and routing never open, alter, or save a Fusion document.",
    }


def _receipt(handle: ArtifactManifest, data: dict) -> dict:
    artifacts = {key: {**entry, "path": str(handle.path.parent / entry["path"])}
                 for key, entry in data["artifacts"].items()}
    return {
        "manifest_path": str(handle.path), "manifest_sha256": handle.sha256,
        "artifacts": artifacts, "preview_path": artifacts["preview"]["path"],
    }


def _routing_outcome(handle: ArtifactManifest, prefix: str = "") -> dict:
    diagnostics = json.loads(handle.read_artifact(f"{prefix}diagnostics"))
    outcome = json.loads(handle.read_artifact(f"{prefix}routes"))
    status = "pass"
    if outcome["failed"]:
        status = "partial" if any(row["termination"] in _ROUTING_LIMITS
                                  for row in diagnostics.values()) else "fail"
    return {"routing_status": status, "failed_connections": outcome["failed"], "diagnostics": diagnostics}


def _candidate_receipt(candidate: CandidateManifest) -> dict:
    data = candidate.data
    result = _receipt(candidate, data)
    result.update(candidate_id=data["candidate_id"], status=data["status"], review=candidate_status(candidate),
                  validation_status=data["status"], findings=data["findings"])
    if job := data["routing_job"]:
        result.update(job_id=job["job_id"], job_manifest_sha256=job["manifest_sha256"],
                      **_routing_outcome(candidate, "routing_"))
    return result


@_input_errors
def compile_eagle(spec_path: str, spec_sha256: str, output_directory: str) -> dict:
    return _candidate_receipt(compile_candidate(spec_path, spec_sha256, _output_directory(output_directory)))


@_input_errors
def repair_pair(source_schematic, source_board, output_directory, edited_schematic, edited_board,
                drc_baseline, options):
    from fusion_offline.compiler.export import export_edited_pair

    paths = export_edited_pair(source_schematic, source_board, _output_directory(output_directory),
                               edited_schematic=edited_schematic, edited_board=edited_board,
                               drc_baseline=drc_baseline, repair_options={} if options is None else options)
    return {**{name: str(path) for name, path in paths.items()},
            "report": json.loads(paths["layout_repair"].read_bytes())}


@_input_errors
def plan_routing(manifest_path: str, manifest_sha256: str, selected_nets: list[str] | None,
                 output_directory: str | None) -> dict:
    job = plan_routing_job(manifest_path, manifest_sha256, selected_nets,
                           output_directory=_output_directory(output_directory, routing=True))
    data = job.data
    result = _receipt(job, data)
    result.update(_routing_outcome(job))
    return dict(result, status=result["routing_status"], job_id=data["job_id"],
                routing_skipped=not result["diagnostics"], attempted=len(result["diagnostics"]),
                job_manifest_path=result["manifest_path"], job_manifest_sha256=job.sha256)


@_input_errors
def promote_routing(manifest_path: str, manifest_sha256: str, job_manifest_path: str,
                    job_manifest_sha256: str, output_directory: str) -> dict:
    candidate = promote_routing_job(manifest_path, manifest_sha256, job_manifest_path,
                                    job_manifest_sha256, _output_directory(output_directory))
    return dict(_candidate_receipt(candidate), job_manifest_path=job_manifest_path)


@_input_errors
def render(manifest_path: str, manifest_sha256: str) -> dict:
    return _candidate_receipt(render_candidate(manifest_path, manifest_sha256))


@_input_errors
def validate(manifest_path: str, manifest_sha256: str) -> dict:
    candidate = load_candidate_manifest(manifest_path, manifest_sha256)
    return dict(_candidate_receipt(candidate), report=json.loads(candidate.read_artifact("report")))
