"""Bounded offline search. Only the workflow's explicit selection updates the head."""
from copy import deepcopy
from hashlib import sha256
from time import monotonic
import xml.etree.ElementTree as ET

from fusion_offline import compiler, placement_plan, placement_check, requirements
from fusion_offline.compiler.canonical import canonical_digest, canonical_json_bytes
from fusion_offline.compiler.compile import compile_candidate
from fusion_offline.compiler.layout_repair import repair_layout
from fusion_offline.compiler.paths import atomic_write
from fusion_offline.compiler.roundtrip import board_rule_snapshot, changed_board_rules
from fusion_offline.compiler.routing_job import plan_routing_job, promote_routing_job
from fusion_offline.edit_placement import component_role

from .project_design import Design
from .project_review import Review, compare
from . import passive_options as variants


def _scope(view, selected):
    d = view.design
    p = d.project
    opts = p.data["settings"]
    routing = deepcopy(d.intent["routing"])
    budget = routing["budget"]
    for key, value in opts.get("budget", {}).items():
        budget[key] = min(value, budget[key])
    signals = d.snapshot.board().signals
    protected = set(routing["protected_nets"]) | set(opts.get("protected_nets", []))
    if protected - signals.keys() or set(opts.get("fixed_parts", [])) - view.sites.keys():
        raise ValueError("Unknown protected nets or fixed parts")
    protected.update(placement_plan.pair_nets(signals))
    protected.update(n for pair in routing.get("matched_pairs", []) for n in pair)
    protected.update(n for n in signals if not d.intent["nets"].get(n))
    protected.update(n["name"] for n in view.model["nets"] if n["plane"] == "unverified")
    saved = p.data.get("routing_settings", {})
    for group in saved.get("length_groups", {}).values():
        for member in group["members"]:
            protected.update(member if isinstance(member, list) else [member])
    policies = routing["policies"]
    for net, overrides in opts.get("policies", {}).items():
        if net not in signals or not isinstance(overrides, dict):
            raise ValueError("Supply policies for known signals")
        policy = policies.setdefault(net, {})
        for key, value in overrides.items():
            if key in policy and value != policy[key]:
                raise ValueError(f"Cannot replace pinned {net} {key} in project settings")
            policy[key] = value
    for net, current in saved.get("net_currents", {}).items():
        if policies.get(net, {}).get("current", {}).get("expected_a", -1) < current["a"]:
            protected.add(net)
    spec = p.requirements(d.revision)[0]
    for net in signals:
        limits = requirements.routing_policy(spec, net)
        if not limits:
            continue
        policy = policies.setdefault(net, {})
        if limits.get("min_width_mm"):
            policy["min_width_mm"] = max(policy.get("min_width_mm", 0), limits["min_width_mm"])
        if "layers" in limits:
            policy["allowed_layers"] = sorted(set(policy.get("allowed_layers", limits["layers"])) & set(limits["layers"]))
        if not limits["allow_vias"]:
            policy["via_spans"] = []
        elif "via_spans" in limits:
            policy["via_spans"] = [v for v in limits["via_spans"] if v in policy.get("via_spans", limits["via_spans"])]
    if selected is None:
        eligible = {row["name"] for row in view.model["nets"] if row["open"]}
        if routing["selected_nets"]:
            eligible.intersection_update(routing["selected_nets"])
        selected = sorted(eligible - protected)
    if not isinstance(selected, list) or not all(isinstance(n, str) and n in signals for n in selected):
        raise ValueError("selected_nets must be a list of board net names")
    if blocked := set(selected) & protected:
        raise ValueError("Cannot change protected nets: " + ", ".join(sorted(blocked)))
    routing["protected_nets"] = sorted(protected & signals.keys())
    routing["require_current_evidence"] = bool(
        routing.get("require_current_evidence") or opts.get("require_current_evidence", "fusion_board" in d.files))
    if routing["require_current_evidence"]:
        missing = [n for n in selected if "current" not in policies.get(n, {})]
        if missing:
            raise ValueError("Missing current evidence for " + ", ".join(missing))
    fixed = set(opts.get("fixed_parts", []))
    fixed.update(d.intent.get("allow_outside", []))
    fixed.update(placement_plan.critical_parts(d.root)[0])
    for el in d.root.findall("./drawing/board/elements/element"):
        if el.get("locked") in ("yes", "true", "1") or component_role(el) == "connector":
            fixed.add(el.get("name"))
    for net in signals.keys() - set(selected):
        fixed.update(ref for ref, _ in signals[net].contacts)
    return routing, sorted(set(selected)), sorted(fixed)


def _attempt(stage, d, routing, selected, fixed, movable, deadline, options=None):
    c = d.candidate
    pinned = {"require_current_evidence": False, **d.intent["routing"]}
    # Recompile placement variants from the actual pinned spec only on the initial compiled
    # revision. Never rebuild a previously edited board from a superseded design spec.
    if d.row["kind"] == "compiled":
        spec = d.project.design()
        if options:
            variants.substitute(spec, d, options, fixed)
            atomic_write(stage / "passive-options.json", canonical_json_bytes(options))
        # A project protection may temporarily exclude a declared default. Keep the
        # default intact and enforce that exclusion in the job selection and guard.
        spec["routing"] = dict(routing, protected_nets=sorted(
            set(routing["protected_nets"]) - set(routing["selected_nets"])))
        placements = {row["ref"]: row for row in spec["board"]["placements"]}
        for part in spec["parts"]:
            position = placements.get(part["ref"], part["board"])
            if position and part["ref"] in movable:
                position.setdefault("optimize_placement", True)
        raw = canonical_json_bytes(spec)
        source = stage / "variant.json"
        atomic_write(source, raw)
        c = compile_candidate(source, sha256(raw).hexdigest(), stage / "base")
    elif not c or movable or routing != pinned:
        # Existing copper is repaired in place on a private copy, including paired native archives.
        opts = d.project.data["settings"]
        options = {key: routing[key] for key in ("policies", "protected_nets", "require_current_evidence", "budget")}
        options.update(extra_nets=selected, movable_nets=selected,
                       fixed_parts=fixed, movable_parts=movable, via_plating_mm=opts.get("via_plating_mm"))
        sch, board = d.files["schematic"], d.files["board"]
        edited, receipt = repair_layout(sch, board, sch, board, options, deadline=deadline)
        d.write_edit(stage, edited, sch)
        atomic_write(stage / "intent.json", canonical_json_bytes(dict(d.intent, routing=routing)))
        atomic_write(stage / "layout-repair.json", canonical_json_bytes(receipt))
        return
    if monotonic() >= deadline:
        raise ValueError("Routing budget exhausted before search")
    # Routing an unchanged candidate keeps both its manifest and prior copper provenance.
    job = plan_routing_job(c.path, c.sha256, selected, output_directory=stage, deadline=deadline)
    promote_routing_job(c.path, c.sha256, job.path, job.sha256, stage / "candidate")


def _guard(before, after, routing, fixed, options=None):
    old, new = before.design, after.design
    if after.summary["validation"] != "pass" or after.summary["routing"] == "unverified":
        raise ValueError("Required checks or routing geometry unverified")
    if before.sites.keys() != after.sites.keys() or (not options and old.files["schematic"] != new.files["schematic"]):
        raise ValueError("Part list or schematic changed")
    changes = variants.verify_variant(old, new, options) if options else []
    if changed_board_rules(board_rule_snapshot(old.root), board_rule_snapshot(new.root)):
        raise ValueError("Board rules changed")
    def geometry(root, path):
        return {x.get("name"): ET.canonicalize(ET.tostring(x), strip_text=True) for x in root.findall(path)}
    for path, names in (("./drawing/board/elements/element", fixed),
                        ("./drawing/board/signals/signal", routing["protected_nets"])):
        a, b = geometry(old.root, path), geometry(new.root, path)
        if any(a.get(n) != b.get(n) for n in names):
            raise ValueError("Fixed placement or protected copper changed")
    if after.summary["clearance"] == "unverified" or after.summary["clearance_count"] > before.summary["clearance_count"]:
        raise ValueError("Clearance regression or unavailable geometry")
    moved = [ref for ref in before.sites if before.sites[ref] != after.sites[ref]]
    if moved and placement_check.move_effects(old.root, new.root, moved)["introduced"]:
        raise ValueError("New placement conflict")
    if failed := requirements.regressions(before.requirements, after.requirements):
        raise ValueError("Requirement regression: " + ", ".join(failed))
    if after.score(before) >= before.score(before):
        raise ValueError("No improvement over the original layout")
    return changes


def optimize(p, selected, count, passive_options=None):
    if type(count) is not int or not 1 <= count <= 3:
        raise ValueError("max_alternatives must be from 1 to 3")
    d = Design(p)
    if passive_options is None:
        passive_options = []
    if (not isinstance(passive_options, list) or len(passive_options) >= count
            or any(not isinstance(group, dict) or not group or
                   not all(isinstance(ref, str) and isinstance(opt, dict) for ref, opt in group.items())
                   for group in passive_options)):
        raise ValueError("Supply at most max_alternatives - 1 groups of passive options, keyed by reference")
    if passive_options and d.row["kind"] != "compiled":
        raise ValueError("Package comparisons require the original compiled revision and pinned library")
    original = Review(d)
    routing, selected, fixed = _scope(original, selected)
    key = canonical_digest([p.head, d.row["files"], routing, selected, fixed, count, p.data["settings"],
                            compiler.COMPILER_CONTRACT_VERSION, compiler.ROUTER_CONTRACT_VERSION, passive_options])
    op = p.data["operations"].setdefault(key, dict(kind="optimization", revision=p.head, status="running",
        alternatives=[], rejected=[], accepted=[], attempts=0, recommended_revision=p.head, outcome="skipped"))
    p.data["last_optimization"] = key
    if op["status"] == "complete":
        p.save()
        return op
    p.save()
    budget = routing["budget"]["max_seconds_per_job"]
    deadline = monotonic() + budget - op.get("elapsed", 0)
    free = sorted(original.sites.keys() - set(fixed))
    plans = [[]]
    if free:
        plans.append(free)
        if len(free) > 1:
            plans.append(free[::2])
    plans = [(plan, None) for plan in plans[:count - len(passive_options)]]
    plans += [([], options) for options in passive_options]
    if not selected:
        plans = []
    for index in range(op["attempts"], len(plans)):
        if monotonic() >= deadline:
            op["rejected"].append("Shared routing time budget exhausted")
            break
        try:
            movable, options = plans[index]
            if options and "baseline" not in op:
                raise ValueError("Missing same-scope routing baseline for package comparison")
            def build(stage):
                _attempt(stage, d, routing, selected, fixed, movable, deadline, options)
            revision = p.publish(build, kind="alternative", select=False, operation=key, attempt=index)
            after = Review(Design(p, revision))
            if not index and passive_options and after.summary["validation"] == "pass":
                op.update(baseline=after.summary, baseline_score=after.score(original))
            changes = _guard(original, after, routing, fixed, options)
            if options and not variants.improves(op["baseline"], after.summary):
                raise ValueError("No material routing benefit over unchanged packages")
            if any(after.design.files["board"] == Design(p, other).files["board"] for other in op["accepted"]):
                raise ValueError("Duplicate layout")
            op["accepted"].append(revision)
            row = dict(revision=revision, summary=after.summary, score=after.score(original))
            if changes:
                row["package_changes"] = changes
            elif passive_options and ("baseline_score" not in op or row["score"] < op["baseline_score"]):
                op.update(baseline=after.summary, baseline_score=row["score"])
            op["alternatives"].append(row)
        except ValueError as exc:
            op["rejected"].append(f"Option {index + 1}: {exc}")
        op.update(attempts=index + 1, elapsed=budget - (deadline - monotonic()))
        p.save()
    op["alternatives"].sort(key=lambda row: (row["score"], row["revision"]))
    if op["alternatives"]:
        best = op["alternatives"][0]["revision"]
        _, paths, _ = compare(p, p.head, best)
        op.update(outcome="recommended", recommended_revision=best, artifacts=paths)
    elif plans:
        op["outcome"] = "no_improvement"
    op["status"] = "complete"
    p.save()
    return op
