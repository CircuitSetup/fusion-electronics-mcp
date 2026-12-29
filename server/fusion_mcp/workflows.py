"""Project-level entry points shared by MCP and the CLI."""
from pathlib import Path
from typing import Any

from fusion_offline.compiler.render import candidate_status
from fusion_offline.routing_budget import RoutingBudget

from . import projects
from .project_design import Design, fusion_read, prepare
from .project_review import Review, compare, manufacturing


def _settings(settings):
    if not isinstance(settings, dict) or set(settings) - {
        "fixed_parts", "protected_nets", "policies", "budget", "via_plating_mm", "require_current_evidence"
    }:
        raise ValueError("Unknown project settings. Use fixed_parts, protected_nets, policies, budget, "
                         "via_plating_mm or require_current_evidence")
    for name in ("fixed_parts", "protected_nets"):
        items = settings.get(name, [])
        if not isinstance(items, list) or not all(isinstance(item, str) and item for item in items):
            raise ValueError(name + " must be a list of names")
    if not isinstance(settings.get("policies", {}), dict) or not isinstance(settings.get("budget", {}), dict):
        raise ValueError("Use JSON objects for policies and budget")
    if not isinstance(settings.get("require_current_evidence", True), bool):
        raise ValueError("require_current_evidence must be boolean")
    try:
        RoutingBudget(**settings.get("budget", {}))
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


def _pending(p):
    return {rid: row["status"] for rid, row in p.data.get("imports", {}).items()
            if row["status"] in ("pending", "state_unknown", "interrupted")}


def tracked_import(project, submit, manifest_path, pin, request_id, project_id, name, folder, *, reconcile_only):
    """Mirror the existing native journal without advancing it from resume_project."""
    from .addin.FusionElectronicsMCP.eagle_import import request_id as validate_id
    validate_id(request_id)
    with projects.open_project(project) as p:
        candidate = p.candidate(p.head) if p.head else None
        if not candidate or candidate.path != Path(manifest_path) or candidate.sha256 != pin:
            raise ValueError("Supply the current local project's exact candidate manifest and SHA-256")
        imports = p.data.setdefault("imports", {})
        identity = dict(revision=p.head, manifest_sha256=pin, destination=project_id, name=name, folder=folder)
        record = imports.get(request_id)
        if record:
            if record["identity"] != identity:
                raise ValueError("Request ID already used for a different revision or destination")
            if record["status"] in ("state_unknown", "interrupted") and not reconcile_only:
                return dict(request_id=request_id, status="state_unknown",
                            next_action="Inspect the existing ticket with the same arguments and reconcile_only=true.")
            if record["status"] in ("failed", "saved_linked"):
                return record["result"]
        else:
            if reconcile_only:
                raise ValueError("No such tracked request to reconcile")
            _ready(p)
        previous = record
        if reconcile_only:
            options = {"allow_missing": record["status"] == "interrupted"
                       and record.get("native_dispatch_possible") is False}
        else:
            record = imports[request_id] = dict(
                identity=identity, status="interrupted",
                native_dispatch_possible=previous is not None and previous.get("native_dispatch_possible") is not False,
            )
            p.save()

            def before_native_dispatch():
                if not record["native_dispatch_possible"]:
                    record["native_dispatch_possible"] = True
                    p.save()

            options = {"before_native_dispatch": before_native_dispatch}
        result = submit(manifest_path, pin, request_id, project_id, name, folder, **options)
        if result["request_id"] != request_id:
            # A session-wide blocker belongs to another ticket. Undo only our provisional
            # entry, preserving any prior evidence for the requested ID.
            if not reconcile_only:
                if previous:
                    imports[request_id] = previous
                else:
                    del imports[request_id]
                p.save()
            return result
        if reconcile_only and result["status"] not in ("failed", "saved_linked"):
            return result
        record["status"] = result["status"]
        if result["status"] in ("failed", "saved_linked"):
            record["result"] = result
        p.save()
        return result


def _ready(p):
    if _pending(p):
        raise ValueError("Resolve the pending or uncertain import before changing the current revision")
    if changed := p.drift():
        raise ValueError("Source changed or is missing. Review the pinned copy or start a new project. " + changed[0])
    _settings(p.data["settings"])


def _receipt(p, status, action, *, revision=None, summary=None, paths=None, issues=(), details=None,
             cached=False):
    revision = revision or p.head
    artifacts = {}
    out = dict(project_id=p.id, project=p.name, directory=str(p.root), revision=revision, current=p.head,
               status=status, next_action=action, outstanding_issues=list(issues)[:16])
    if revision:
        d = Design(p, revision)
        artifacts.update(d.paths)
        if d.candidate:
            out["manifest_sha256"] = d.candidate.sha256
            if summary is None:
                summary = candidate_status(d.candidate)
            elif cached:
                # Keep the last report's separate native and datasheet evidence, but
                # never carry forward an earlier compiler's validation or eligibility.
                current = candidate_status(d.candidate)
                summary = {**summary, **{k: v for k, v in current.items()
                                         if k not in ("native_erc", "native_drc", "datasheets", "manufacturing_review")}}
        if summary is None:
            summary = Review(d).summary
    artifacts.update(paths or {})
    out.update(summary=summary or {}, artifacts={key: str(p.path(path)) for key, path in artifacts.items()})
    if details is not None:
        out["details"] = details
    if pending := _pending(p):
        out["pending_imports"] = pending
    return out


def start_project(name: str = "", directory: str | None = None, spec_path: str | None = None,
                  spec_sha256: str | None = None, requirements_path: str | None = None,
                  settings: dict[str, Any] | None = None, manifest_path: str | None = None,
                  manifest_sha256: str | None = None, detailed: bool = False) -> dict[str, Any]:
    """Create a portable PCB project, optionally from a pinned spec or candidate. Directory alone
    registers a moved project. Settings may include fixed_parts, protected_nets, policies and budget."""
    if not name and directory and all(x is None for x in (spec_path, spec_sha256, manifest_path,
                                                           manifest_sha256, settings, requirements_path)):
        p = projects.register(directory)
    else:
        _settings({} if settings is None else settings)
        p = projects.create(name, directory, spec_path=spec_path, spec_sha256=spec_sha256,
                            requirements_path=requirements_path, settings=settings,
                            manifest_path=manifest_path, manifest_sha256=manifest_sha256)
    return resume_project(p.id, detailed=detailed)


def resume_project(project: str, check_fusion: bool = False, detailed: bool = False) -> dict[str, Any]:
    """Find a project by ID or unique name. Verify pins and detect drift or unfinished operations.
    Check the linked saved Fusion identities and exports only when check_fusion is requested."""
    with projects.open_project(project) as p:
        changed = p.drift()
        if check_fusion:
            try:
                fusion_read(Design(p))
            except ValueError as exc:
                changed.append(str(exc))
        last = p.data["operations"].get(p.data.get("last_output"), {})
        if last.get("revision") != p.head:
            last = {}
        status, action = ("ready", "Run review_design.") if p.head else ("empty", "Run prepare_design_edit.")
        search = p.data["operations"].get(p.data.get("last_optimization"), {})
        if search.get("revision") != p.head:
            search = {}
        interrupted = search.get("status") == "running"
        if interrupted:
            status, action = "interrupted", "Resume optimize_layout with the same revision and options."
        if changed:
            status, action = "stale", "Inspect the source changes. The pinned revision remains available for review."
        if _pending(p):
            status, action = "pending", "Inspect the existing import with reconcile_only=true. Keep its original ID."
        paths = dict(last.get("artifacts", {}))
        if search.get("alternatives") and search.get("artifacts"):
            paths["comparison"] = search["artifacts"]["html"]
        out = _receipt(p, status, action, summary=last.get("summary") if not last.get("summary", {}).get("before")
                       else None, paths=paths, issues=changed, details=p.data if detailed else None, cached=True)
        if search.get("status") == "complete":
            out["recommended_revision"] = search["recommended_revision"]
            out["alternatives"] = [row["revision"] for row in search["alternatives"]]
        return out


def prepare_design_edit(project: str, expected_revision: str | None = None,
                        source_schematic: str | None = None, source_board: str | None = None,
                        from_fusion: bool = False, edited_schematic: str | None = None,
                        edited_board: str | None = None, detailed: bool = False) -> dict[str, Any]:
    """Capture a matching saved .fsch/.fbrd or .sch/.brd pair, or verified live XML with from_fusion.
    Make a fresh editable copy. Submit edited XML with expected_revision to publish a checked pair."""
    with projects.open_project(project, expected_revision) as p:
        _ready(p)
        if (edited_board or edited_schematic) and not expected_revision:
            raise ValueError("Supply the expected_revision of the edited pair")
        paths, summary = prepare(p, source_schematic, source_board, from_fusion, edited_schematic, edited_board)
        return _receipt(p, "ready", "Edit the work copies and submit edited XML, or run review_design.",
                        paths=paths, summary=summary, details=p.data["revisions"][p.head] if detailed else None)


def review_design(project: str, revision: str | None = None, native_checks: bool = False,
                  detailed: bool = False) -> dict[str, Any]:
    """Generate a self-contained interactive report from a pinned revision. Optional native ERC/DRC
    requires the exact clean linked documents and temporarily switches between their editors."""
    with projects.open_project(project) as p:
        d = Design(p, revision)
        view = Review(d, native_checks=native_checks)
        return _receipt(p, view.status, "Open the HTML report and inspect findings and open connections.",
                        revision=d.revision, summary=view.summary, paths=view.write(), issues=view.issues(),
                        details=view.details if detailed else None)


def compare_revisions(project: str, before: str, after: str, detailed: bool = False) -> dict[str, Any]:
    """Compare two saved revisions. Inspect changed parts, nets, rules and counts in the HTML overlay."""
    with projects.open_project(project) as p:
        summary, paths, details = compare(p, before, after)
        return _receipt(p, "compared", "Inspect the before, after and overlay views.", revision=after,
                        summary=summary, paths=paths, details=details if detailed else None)


def optimize_layout(project: str, expected_revision: str, selected_nets: list[str] | None = None,
                    max_alternatives: int = 3, select_revision: str | None = None,
                    detailed: bool = False, passive_options: list[dict[str, dict]] | None = None) -> dict[str, Any]:
    """Rank up to three offline routing and placement alternatives. Omit selected_nets for eligible
    open nets. An empty list skips routing. Only select_revision changes the local current revision.
    For a compiled project, passive_options can compare prequalified smaller library variants.
    Supply one reference-to-option mapping per trial. Reserve one attempt for the original packages."""
    from .project_optimize import optimize
    with projects.open_project(project, expected_revision) as p:
        _ready(p)
        if select_revision:
            record = p.data["revisions"].get(select_revision, {})
            if (record.get("kind") != "alternative" or record["parent"] != p.head or
                    not any(select_revision in op.get("accepted", []) for op in p.data["operations"].values()
                            if op.get("status") == "complete")):
                raise ValueError("Select an accepted alternative of the current revision")
            p.data["current"] = select_revision
            p.save()
            return _receipt(p, "selected", "Run review_design on the selected revision.")
        result = optimize(p, selected_nets, max_alternatives, passive_options)
        best = result["recommended_revision"]
        paths = result.get("artifacts", {})
        action = ("Inspect the comparison and pass select_revision to adopt the preferred alternative."
                  if result["alternatives"] else "Inspect the routing scope and issues in review_design.")
        out = _receipt(p, result["outcome"], action, paths=paths, issues=result["rejected"],
                       details=result if detailed else None)
        out.update(alternatives=result["alternatives"], recommended_revision=best)
        return out


def prepare_manufacturing(project: str, revision: str | None = None, gerbers_path: str | None = None,
                          detailed: bool = False) -> dict[str, Any]:
    """Export JLCPCB BOM, CPL and exclusions, check cached orientation, and optionally check supplied
    CAM output. Missing evidence stays unverified. This never submits an order or approves fabrication."""
    with projects.open_project(project) as p:
        view = Review(Design(p, revision))
        summary, paths, details = manufacturing(view, gerbers_path)
        status = "fail" if summary["gerbers"] == "fail" or view.status == "fail" else "incomplete"
        issues = view.issues() + [k for k in ("orientation", "gerbers") if summary[k] != "pass"]
        return _receipt(p, status, "Review exclusions, placement orientation, CAM and native ERC/DRC.",
                        revision=view.design.revision, summary=summary, paths=paths, issues=issues,
                        details=details if detailed else None)


TOOLS = (start_project, prepare_design_edit, resume_project, review_design,
         optimize_layout, compare_revisions, prepare_manufacturing)
