"""Reconnect changed pad locations on a private copy of a saved Fusion board."""
from dataclasses import replace
from itertools import combinations
import math
from time import monotonic
import xml.etree.ElementTree as ET

from ..current import copper_by_layer, edit_trace_width, ipc2221_via_current, routing_width_mm
from ..design import parse_board_design, parse_schematic_design
from ..edit_placement import component_role, place_changed_parts
from ..edit_plan import geometry_hash
from ..part_placement import plan as check_placement
from ..placement_plan import pair_nets
from ..route_all import Conn
from ..route_groups import grouped, trace_profiles
from ..router import route_minimums, routing_drill
from ..routing_budget import RoutingBudget
from .canonical import eagle_xml_bytes
from .model import _number, _object, _routing
from .validate import (_drill_spacing, _keepouts, _outline, _pad_centres, _route_components,
                       _trace_overlaps, _via_annulus_overlaps)


def _signals(board):
    return {s.attrib["name"]: s for s in board.findall("./signals/signal")}


def _contacts(signal):
    return [(c.attrib["element"], c.attrib["pad"]) for c in signal.findall("contactref")]


def _placement_changes(old_board, board, old_pads, pads):
    changed = {ref for (ref, pad), points in pads.items() if old_pads.get((ref, pad)) != points}
    def packages(scope):
        return {(lib.get("name"), pkg.get("name")): geometry_hash(pkg)
                for lib in scope.findall("./libraries/library") for pkg in lib.findall("./packages/package")}
    old, new = packages(old_board), packages(board)
    original_elements = {e.get("name"): e for e in old_board.findall("./elements/element")}
    outline_changed = _outline(old_board) != _outline(board)
    for element in board.findall("./elements/element"):
        key = element.get("library"), element.get("package")
        ref = element.attrib["name"]
        previous = original_elements.get(ref)
        if (outline_changed or old.get(key) != new.get(key) or previous is None or any(
                element.get(k) != previous.get(k) for k in ("x", "y", "rot", "library", "package"))):
            changed.add(ref)
    return changed


def _geometry(node):
    return node.tag, tuple(sorted(node.attrib.items()))


def _copper(signal):
    return sorted(_geometry(node) for node in signal if node.tag in ("wire", "via") and node.get("layer") != "19")


def _names(options, field, available):
    names = options.get(field, [])
    if not isinstance(names, list) or any(not isinstance(n, str) or n not in available for n in names):
        raise ValueError(f"{field} requires a list of known names")
    return set(names)


def _ends(wire):
    return [tuple(float(wire.attrib[f"{axis}{i}"]) for axis in "xy") + (int(wire.attrib["layer"]),)
            for i in (1, 2)]


def _trim_terminals(signal, old_signal, old_positions, positions):
    """Trim only source wire ends vacated by a pad. Keep the remainder of each routed branch."""
    old_wires = {_geometry(w) for w in old_signal.findall("wire")}
    anchors = {node for nodes in positions.values() for node in nodes}
    vias = {(float(v.attrib["x"]), float(v.attrib["y"])) for v in signal.findall("via")}
    wires = [w for w in signal.findall("wire") if w.get("layer") != "19"]
    trimmable = {w for w in wires if _geometry(w) in old_wires and not float(w.get("curve", 0))
                 and w.get("locked", "no") == "no" and not len(w)}
    junctions = {}
    for w in wires:
        for node in _ends(w):
            junctions.setdefault(node, []).append(w)
    reattach = []
    trimmed = 0
    for contact, locations in sorted(old_positions.items()):
        for old_node in locations:
            node = old_node
            while node not in anchors and node[:2] not in vias:
                attached = junctions.get(node, [])
                if len(attached) != 1:
                    break
                wire = attached[0]
                if wire not in trimmable:
                    break
                a, b = _ends(wire)
                other = b if a == node else a
                # Native boards may tap the middle of an unsplit wire. Stop at the nearest
                # landing and retain its whole far side, including any further branch points.
                landings = (set(junctions) | anchors | {(*xy, node[2]) for xy in vias}) - {a, b}
                length = math.dist(a[:2], b[:2])
                def interior(p):
                    if p[2] != node[2] or length == 0:
                        return False
                    dx, dy = other[0] - node[0], other[1] - node[1]
                    px, py = p[0] - node[0], p[1] - node[1]
                    return (0 < px * dx + py * dy < length * length
                            and abs(px * dy - py * dx) <= 0.000071 * length)
                stop = min((p for p in landings if interior(p)),
                           key=lambda p: math.dist(p[:2], node[:2]), default=None)
                junctions[node].remove(wire)
                if stop is None:
                    signal.remove(wire)
                    junctions[other].remove(wire)
                else:
                    end = 1 if a == node else 2
                    wire.set(f"x{end}", str(stop[0]))
                    wire.set(f"y{end}", str(stop[1]))
                    junctions.setdefault(stop, []).append(wire)
                    other = stop
                trimmed += 1
                if contact in positions:
                    # Reuse the far end of this segment if the retained copper needs a landing.
                    if junctions.get(other) or other[:2] in vias:
                        reattach.append((contact, other))
                    break
                node = other  # A removed pad leaves a stub up to the next surviving junction.
    return trimmed, reattach


def _assessment(root, net, positions, outline, policy):
    design = parse_board_design(root)
    board = root.find("./drawing/board")
    signal = _signals(board)[net]
    stack = tuple(design.copper_layers)
    width, drill = route_minimums(board, signal.get("class", "0"), design.rules)
    if "current" in policy:
        width = max(width, routing_width_mm(policy["current"], copper_by_layer(root),
                                            policy.get("allowed_layers", stack)))
    model = design.signals[net]
    groups, errors, unknown = _route_components(
        model, positions, stack, set(policy.get("allowed_layers", stack)),
        len(model.vias), [None] * len(model.vias), outline, design.rules, policy.get("via_spans"),
        (max(width, policy.get("min_width_mm", 0)), drill), has_pour=bool(model.polygons),
    )
    return groups, errors + unknown


def _nearest(groups, positions):
    return min(((a, b) for first, second in combinations(groups, 2) for a in first for b in second),
               key=lambda pair: (math.dist(positions[pair[0]][0][:2], positions[pair[1]][0][:2]), pair))


def _remove_obstructions(signal, blocked, positions):
    """Retain fixed junctions when several newly obstructed segments meet at a corner."""
    blocked = set(blocked) & set(signal)
    anchors = {p for nodes in positions.values() for p in nodes}
    vias = {(float(v.attrib["x"]), float(v.attrib["y"])) for v in signal.findall("via")}
    neighbors = {}
    for wire in signal.findall("wire"):
        if wire.get("layer") == "19":
            continue
        a, b = _ends(wire)
        if wire in blocked:
            if wire.get("locked", "no") != "no" or float(wire.get("curve", 0)) or len(wire):
                raise ValueError(f"{signal.get('name')}: obstructed run is locked or unsupported")
            neighbors.setdefault(a, set()).add(b)
            neighbors.setdefault(b, set()).add(a)
        else:
            anchors.update((a, b))
    pairs = []
    for start in sorted(neighbors):
        if start not in neighbors:
            continue
        frontier, terminals, visited = [start], [], set()
        while frontier:
            point = frontier.pop()
            if point in visited:
                continue
            visited.add(point)
            linked = neighbors.pop(point)
            if len(linked) == 1 or point in anchors or point[:2] in vias:
                terminals.append(point)
            frontier.extend(linked - visited)
        if len(terminals) < 2:
            raise ValueError(f"{signal.get('name')}: cannot relocate an unanchored copper loop")
        connected = {min(terminals)}
        remaining = set(terminals) - connected
        while remaining:
            a, b = min(((a, b) for a in connected for b in remaining),
                       key=lambda edge: (math.dist(edge[0][:2], edge[1][:2]), edge))
            pairs.append((a, b))
            remaining.remove(b)
            connected.add(b)
    for wire in blocked:
        signal.remove(wire)
    return pairs


def repair_layout(source_schematic, source_board, schematic, edited_board, options, *, deadline=None):
    """Return validated edited XML and a JSON receipt. All inputs remain untouched."""
    from ..edit_router import route_edit_connection
    from ..edit_obstacles import obstructed_runs

    _object(options, "layout repair", optional=("extra_nets movable_nets protected_nets movable_parts "
                                                "fixed_parts policies budget require_current_evidence via_plating_mm"))
    plating = options.get("via_plating_mm")
    if plating is not None:
        _number(plating, "via_plating_mm")
        if plating <= 0:
            raise ValueError("via_plating_mm must be positive")
    root, before = ET.fromstring(edited_board), ET.fromstring(source_board)
    board, old_board = root.find("./drawing/board"), before.find("./drawing/board")
    signals, old_signals = _signals(board), _signals(old_board)
    old_refs = {e.attrib["name"] for e in old_board.findall("./elements/element")}
    elements = {e.attrib["name"]: e for e in board.findall("./elements/element")}
    edited_design, source_design = parse_board_design(root), parse_board_design(before)
    stack = tuple(edited_design.copper_layers)
    old_stack = tuple(source_design.copper_layers)
    sch = parse_schematic_design(ET.fromstring(schematic))
    source_sch = parse_schematic_design(ET.fromstring(source_schematic))
    old_pads = _pad_centres(old_board, source_sch, old_stack)
    protected = _names(options, "protected_nets", signals)
    folded = {name.casefold(): name for name in signals}
    pairs = [[name, folded[n[:-2] + "_n"]] for n, name in folded.items()
             if n.endswith("_p") and n[:-2] + "_n" in folded]
    protected.update(pair_nets(signals))
    fixed = _names(options, "fixed_parts", elements)
    fixed.update(ref for name in protected for ref, _ in _contacts(signals[name]))
    added = {ref for ref in elements.keys() - old_refs if component_role(elements[ref]) != "connector"}
    free = added | _names(options, "movable_parts", elements)
    moves = place_changed_parts(root, free, fixed=fixed) if free else []
    pads = _pad_centres(board, sch, stack)
    old_positions, positions = {}, {}
    affected = _names(options, "extra_nets", signals)
    for net, signal in signals.items():
        positions[net] = {c: pads[c] for c in _contacts(signal)}
        old = old_signals.get(net)
        old_positions[net] = {c: old_pads[c] for c in _contacts(old)} if old is not None else {}
        if old is None or old_positions[net] != positions[net] or _copper(old) != _copper(signal):
            affected.add(net)
    changed_xml = edited_board != source_board or bool(moves)
    blocked = obstructed_runs(before, root) if changed_xml else {}
    if protected & (affected | blocked.keys()):
        raise ValueError("Cannot repair a protected net: " + ", ".join(sorted(protected & (affected | blocked.keys()))))
    policies = options.get("policies", {})
    if not isinstance(policies, dict):
        raise ValueError("policies must be an object")
    movable = (_names(options, "movable_nets", signals) if "movable_nets" in options else
               {n for n, s in signals.items() if s.get("class", "0") == "0" and n not in policies})
    if outside := blocked.keys() - affected - movable:
        raise ValueError("Obstructed copper is outside the movable nets: " + ", ".join(sorted(outside)))
    affected.update(blocked)
    budget_options = options.get("budget", {})
    settings = dict(policies=policies, budget=budget_options, selected_nets=sorted(affected),
                    protected_nets=sorted(protected), matched_pairs=pairs,
                    require_current_evidence=options.get("require_current_evidence", False))
    _routing(settings, {n: {"route": True, "pins": [{"part": c[0]} for c in positions[n]]}
                        for n in signals}, board_nets=signals)
    profiles = trace_profiles(root, policies)
    budget = RoutingBudget(**{"max_attempts_per_connection": 8, **budget_options})
    local_deadline = monotonic() + budget.max_seconds_per_job
    deadline = local_deadline if deadline is None else min(deadline, local_deadline)
    movable -= protected
    movable = {n for n in movable if all(c.tag in ("contactref", "wire", "via") for c in signals[n])}
    report = dict(affected_nets=sorted(affected), placements=moves, routes=[], trimmed_segments={},
                  unjoined_after={}, trace_widths_mm={})
    if not affected and not changed_xml:
        return edited_board, report
    outline = _outline(board)
    initial_root = root
    widths = {}
    for net in affected:
        policy = policies.get(net, {})
        allowed = policy.get("allowed_layers", stack)
        previous = max((w.width for w in source_design.signals[net].wires if w.layer in allowed),
                       default=0.0) if net in source_design.signals else 0.0
        widths[net] = edit_trace_width(root, net, policy, previous_width=previous)
    attachments, displaced = {}, {}
    for net in sorted(affected):
        if net in old_signals and old_positions[net] != positions[net]:
            count, attachments[net] = _trim_terminals(signals[net], old_signals[net],
                                                      old_positions[net], positions[net])
            if count:
                report["trimmed_segments"][net] = count
        if net in blocked:
            displaced[net] = _remove_obstructions(signals[net], blocked[net], positions[net])

    def connect(net, start, goal, *, exact=False):
        nonlocal root
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError("Layout repair reached its routing deadline")
        conn = Conn(f"edit-{len(report['routes'])}", net, start[0][:2], tuple(p[2] for p in start),
                    goal[0][:2], tuple(p[2] for p in goal), widths[net])
        policy = policies.get(net, {})
        current = policy.get("current")
        via_limit = None
        if current and current["expected_a"] > 0:
            class_number = signals[net].get("class", "0")
            minimum = route_minimums(board, class_number, edited_design.rules)[1]
            drill = routing_drill(conn.width, minimum)
            if plating is not None:
                via_limit = ipc2221_via_current(drill, plating, current.get("delta_t_c", 10))
            if via_limit is None or current["expected_a"] * 1.2 > via_limit:
                policy = {**policy, "via_spans": []}
        def acceptable(candidate, choice):
            changed = {net, *choice["moved_nets"]}
            try:
                if obstructed_runs(root, candidate, nets=changed):
                    return False
                for displaced_net in choice["moved_nets"]:
                    constraints = policies.get(displaced_net, {})
                    groups, errors = _assessment(root, displaced_net, pads, outline, constraints)
                    after, findings = _assessment(candidate, displaced_net, pads, outline, constraints)
                    if groups != after or set(findings) - set(errors):
                        return False
            except ValueError:
                return False
            return True

        root, decision = route_edit_connection(root, conn, policy=policy, profiles=profiles,
                                               join_existing=not exact, accept=acceptable,
                                               movable_nets=movable - {net}, budget=replace(
                                                   budget, max_seconds_per_job=remaining))
        if current and current["expected_a"] > 0:
            decision["single_via_capacity_a"] = via_limit
        report["routes"].append(decision)
        report["trace_widths_mm"][net] = widths[net]

    for net in grouped(sorted(affected), profiles, lambda name: name, lambda name: 0):
        policy = policies.get(net, {})
        for a, b in displaced.get(net, []):
            connect(net, [a], [b], exact=True)
        for contact, target in attachments.get(net, []):
            if target not in positions[net][contact]:
                connect(net, positions[net][contact], [target], exact=True)
        groups, errors = _assessment(root, net, pads, outline, policy)
        while len(groups) > 1:
            a, b = _nearest(groups, pads)
            connect(net, pads[a], pads[b])
            updated, errors = _assessment(root, net, pads, outline, policy)
            if len(updated) >= len(groups):
                raise ValueError(f"{net}: saved route did not join the intended contact groups")
            groups = updated
        if errors:
            raise ValueError(f"{net}: " + "; ".join(sorted(set(errors))))
        report["unjoined_after"][net] = max(0, len(groups) - 1)

    final_board = root.find("./drawing/board")
    final_signals = _signals(final_board)
    for net in signals:
        if net in affected or _copper(signals[net]) != _copper(final_signals[net]):
            groups, errors = _assessment(root, net, pads, outline, policies.get(net, {}))
            if net in affected:
                if len(groups) > 1 or errors:
                    raise ValueError(f"{net}: repaired contacts or geometry failed final verification: {errors}")
            else:
                original_groups, _ = _assessment(initial_root, net, pads, outline, policies.get(net, {}))
                if net not in movable or groups != original_groups or errors:
                    raise ValueError(f"{net}: displaced trace failed connectivity or geometry verification")
    design = parse_board_design(root)
    if remaining := obstructed_runs(before, root):
        raise ValueError("Repaired copper still violates clearance: " + ", ".join(sorted(remaining)))
    _trace_overlaps(final_board, design, stack)
    _drill_spacing(root, design.rules)
    _, foreign = _via_annulus_overlaps(design, stack)
    if foreign:
        raise ValueError("Different-net via annuli overlap: " + ", ".join(foreign[:10]))
    _keepouts(root, final_board, stack)
    for ref in sorted(_placement_changes(old_board, final_board, old_pads, pads)):
        node = elements[ref]
        check_placement(root, ref, tuple(float(node.attrib[axis]) for axis in "xy"), exact=True)
    return (eagle_xml_bytes(root, edited_board) if moves or affected else edited_board), report
