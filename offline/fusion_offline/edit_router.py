"""Bounded routing choices for an edited board, including local trace displacement."""

import copy
import math
import xml.etree.ElementTree as ET

import numpy as np

from . import router as RT
from .junctions import canonicalize_signal
from .route_all import _commit, _not_joined, _route_direction
from .routing_budget import BudgetStop, RoutingBudget, RoutingJob, SearchProgress


def _points(wire):
    return tuple(tuple(float(wire.attrib[f"{axis}{end}"]) for axis in ("x", "y")) for end in (1, 2))


def _clearance(root, net):
    board = root.find("./drawing/board")
    rules = {p.get("name"): p.get("value") for p in board.findall("./designrules/param")}
    values = [RT.rule_mm(rules.get(name)) or 0 for name in
              ("mdWireWire", "mdWirePad", "mdWireVia", "mdWireSmd")]
    if "mdWireWire" not in rules:
        values.append(.2)
    signal = next(s for s in board.findall("./signals/signal") if s.get("name") == net)
    number = signal.get("class", "0")
    for cls in board.findall("./classes/class"):
        for gap in cls.findall("clearance"):
            if cls.get("number") == number or gap.get("class") == number:
                values.append(RT.rule_mm(gap.get("value")) or 0)
    return max(values)


def _eligible(root, signal, wire, progress=None):
    """Interior contacts cannot follow a displaced run. Its endpoint anchors stay fixed."""
    if (signal.findall("polygon") or float(wire.get("curve", "0"))
            or wire.get("locked", "no").lower() != "no" or len(wire)
            or wire.get("style", "continuous") != "continuous"):
        return False
    a, b = _points(wire)
    if not RT._octi(a, b) or math.dist(a, b) < 2:
        return False
    for other in signal.findall("wire"):
        if other is wire or other.get("layer") != wire.get("layer"):
            continue
        p, q = _points(other)
        shared = set((a, b)) & set((p, q))
        if RT.segments_intersect(a, b, p, q) and not shared:
            return False
        for point in (p, q):
            if point not in (a, b) and RT._seg_dist(*point, (*a, *b)) < .002:
                return False
    without = copy.deepcopy(root)
    other_signal = next(s for s in without.findall("./drawing/board/signals/signal")
                        if s.get("name") == signal.get("name"))
    other_signal.remove(other_signal.findall("wire")[signal.findall("wire").index(wire)])
    check = (lambda: progress.job.check(progress.job.clock())) if progress else None
    obstacles = RT.board_obstacles(without, checkpoint=check)[0]
    count = max(2, math.ceil(math.dist(a, b) / .025))
    if count > 20_000:
        return False
    t = np.linspace(0, 1, count + 1)[1:-1]
    xs, ys = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
    layer = int(wire.attrib["layer"])
    half = float(wire.attrib["width"]) / 2
    for obstacle in obstacles:
        if check:
            check()
        if obstacle.net != signal.get("name") or not RT._layer_ok(obstacle, layer):
            continue
        # Endpoint contacts are retained. Any contact beyond that endpoint's copper is fixed.
        distances = RT._dist_field(obstacle, xs, ys)
        touching = distances < half + .002
        if obstacle.is_pad or obstacle.is_via:
            center = obstacle.data[:2]
            if obstacle.kind == "seg":
                center = ((obstacle.data[0] + obstacle.data[2]) / 2,
                          (obstacle.data[1] + obstacle.data[3]) / 2)
            if np.any(touching) and min(math.dist(center, a), math.dist(center, b)) > .002:
                return False
            continue
        end_contact = obstacle.distance(*a) <= half + .002 or obstacle.distance(*b) <= half + .002
        if np.any(touching) and not end_contact:
            return False
        if end_contact and np.any(touching & (np.minimum(t, 1 - t) * math.dist(a, b) > 2 * half + .5)):
            return False
    return True


def _shove(root, signal_index, wire_index, offset, progress=None):
    work = copy.deepcopy(root)
    signal = work.findall("./drawing/board/signals/signal")[signal_index]
    wire = signal.findall("wire")[wire_index]
    a, b = _points(wire)
    length = math.dist(a, b)
    run = abs(offset)
    if length <= 2 * run + .25:
        return None
    dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    pts = [a, (round(a[0] + dx * run - dy * offset, 5), round(a[1] + dy * run + dx * offset, 5)),
           (round(b[0] - dx * run - dy * offset, 5), round(b[1] - dy * run + dx * offset, 5)), b]
    width, layer = float(wire.attrib["width"]), int(wire.attrib["layer"])
    signal.remove(wire)
    window = (min(a[0], b[0]) - 2, min(a[1], b[1]) - 2,
              max(a[0], b[0]) + 2, max(a[1], b[1]) + 2)
    grid = RT.Grid(work, signal.attrib["name"], width, _clearance(work, signal.attrib["name"]),
                   .127, a, layers=(layer,), progress=progress, window=window)
    replacement = RT.Route(signal.attrib["name"], legs=[(layer, pts)])
    if RT.check_route(grid, replacement):
        return None
    for p, q in zip(pts, pts[1:]):
        attrs = dict(wire.attrib)
        attrs.pop("mcp_conn", None)
        attrs.update(x1=str(p[0]), y1=str(p[1]), x2=str(q[0]), y2=str(q[1]))
        ET.SubElement(signal, "wire", attrs)
    disturbance = sum(math.dist(p, q) for p, q in zip(pts, pts[1:])) - length + abs(offset)
    return work, disturbance, signal.attrib["name"]


def route_edit_connection(root, conn, *, movable_nets, policy, budget=None, join_existing=True, accept=None):
    """Choose a checked detour, local shove, or via route without mutating the input."""
    budget = budget or RoutingBudget(max_attempts_per_connection=8)
    if conn.net in policy.get("protected_nets", ()):
        raise ValueError(f"Net {conn.net} is protected from routing")
    progress = SearchProgress(RoutingJob(budget), budget.max_vias_per_connection)
    options = {key: value for key, value in policy.items()
               if key in {"min_width_mm", "max_vias_per_connection", "via_spans"}}
    if "allowed_layers" in policy:
        options["layers"] = tuple(policy["allowed_layers"])
    options["neck_len"] = 0
    options["clearance"] = _clearance(root, conn.net)
    candidates = []

    def search(work, kind, disturbance=0, moved=None, vias=False):
        if not progress.can_attempt:
            return
        try:
            target = _route_direction(work, conn, progress.checkpoint) if join_existing else conn
        except BudgetStop:
            return
        route = RT.route(work, conn.net, target.start, target.start_layers, target.goal, target.goal_layers,
                         width=conn.width, vias=vias, join_existing=join_existing, _progress=progress,
                         _tap_exclude=(lambda check: _not_joined(work, target, check)) if join_existing else None,
                         **options)
        if route.problems or not route.legs:
            return
        bends = sum(max(0, len(points) - 2) for _, points in route.legs)
        neighbor_bends = 2 if moved else 0
        cost = route.length_mm + 5 * len(route.vias) + .25 * (bends + neighbor_bends) + .5 * disturbance
        output = copy.deepcopy(work)
        signal = next(s for s in output.findall("./drawing/board/signals/signal") if s.get("name") == conn.net)
        previous = set(signal)
        _commit(output, conn, route)
        for node in signal:
            if node not in previous:
                node.attrib.pop("mcp_conn", None)
        anchors = []
        for contact in signal.findall("contactref"):
            x, y, layers, _ = RT.pad_target(output, contact.attrib["element"], contact.attrib["pad"])
            anchors.extend((x, y, layer) for layer in layers)
        canonicalize_signal(signal, anchors, via_tolerance=0)
        decision = {"strategy": kind, "vias": len(route.vias), "length_mm": round(route.length_mm, 4),
                    "bends": bends, "neighbor_bends": neighbor_bends, "disturbance_mm": round(disturbance, 4),
                    "moved_nets": [moved] if moved else [], "cost": round(cost, 4), "net": conn.net,
                    "start": list(conn.start), "goal": list(conn.goal)}
        candidates.append((cost, len(route.vias), disturbance, output, decision))

    search(root, "detour")
    if candidates and not candidates[0][4]["bends"] and candidates[0][4]["length_mm"] <= math.dist(conn.start, conn.goal) + .001:
        _, _, _, output, decision = candidates[0]
        if accept is None or accept(output, decision):
            return output, decision
        candidates.clear()
    # Keep one attempt for the via fallback even when local displacement candidates fail.
    checked_wires = 0
    movable = set(movable_nets) - {conn.net} - set(policy.get("protected_nets", ()))
    nearby = []
    for si, signal in enumerate(root.findall("./drawing/board/signals/signal")):
        if signal.get("name") not in movable:
            continue
        for wi, wire in enumerate(signal.findall("wire")):
            a, b = _points(wire)
            if RT.segments_intersect(a, b, conn.start, conn.goal):
                distance = 0
            else:
                distance = min(RT._seg_dist(*p, (*q, *r)) for p, q, r in (
                    (a, conn.start, conn.goal), (b, conn.start, conn.goal), (conn.start, a, b), (conn.goal, a, b)))
            if distance <= 2 + conn.width:
                nearby.append((distance, si, wi, signal, wire))
    for _, si, wi, signal, wire in sorted(nearby, key=lambda row: row[:3]):
        try:
            progress.job.check(progress.job.clock())
        except BudgetStop:
            break
        if (checked_wires >= 8 or not progress.can_attempt
                or progress.attempts >= budget.max_attempts_per_connection - 1):
            break
        if int(wire.get("layer", "0")) not in set(conn.start_layers) & set(conn.goal_layers):
            continue
        try:
            eligible = _eligible(root, signal, wire, progress)
        except (BudgetStop, ValueError):
            eligible = False
        if not eligible:
            continue
        checked_wires += 1
        for offset in (.5, -.5, 1., -1.):
            if progress.attempts >= budget.max_attempts_per_connection - 1:
                break
            try:
                result = _shove(root, si, wi, offset, progress)
            except (BudgetStop, ValueError):
                result = None
            if result is not None:
                work, disturbance, moved = result
                search(work, "shove", disturbance, moved)
    search(root, "vias", vias=True)
    for _, _, _, output, decision in sorted(candidates, key=lambda row: row[:3]):
        if accept is None or accept(output, decision):
            return output, decision
    raise ValueError(f"{conn.net}: No safe route within the edit routing budget")
