"""Conservative connectivity-aware placement of explicitly selected, unrouted parts."""

import math
import re
from copy import deepcopy

from . import part_placement, placement_check, placement_plan
from .design import transform
from .eagle import parse_rot
from .sch_plan import GROUND


def component_role(element):
    ref = element.get("name", "")
    description = " ".join(element.get(field, "") for field in ("package", "value"))
    if re.match(r"(?i)^(U|IC)\d", ref):
        return "ic"
    if (re.match(r"(?i)^(J|P|CN|CON|X)\d", ref)
            or re.search(r"(?i)(connector|header|socket|terminal|molex|jst|hdr|rj45|usb)", description)):
        return "connector"
    if re.search(r"(?i)(qfn|dfn|soic|tssop|msop|bga)", description):
        return "ic"
    return "unknown"


def _pose(element, x, y, angle):
    """Move board-space attributes with their component, retaining its assembly side."""
    old_x, old_y = (float(element.get(axis, "0")) for axis in "xy")
    old_angle, mirror = parse_rot(element.get("rot"))
    delta = math.radians((angle - old_angle) * (-1 if mirror else 1))
    for attr in element.findall("attribute"):
        if attr.get("x") is None or attr.get("y") is None:
            continue
        dx, dy = float(attr.get("x")) - old_x, float(attr.get("y")) - old_y
        attr.set("x", f"{x + dx * math.cos(delta) - dy * math.sin(delta):.4f}")
        attr.set("y", f"{y + dx * math.sin(delta) + dy * math.cos(delta):.4f}")
        attr_angle, attr_mirror = parse_rot(attr.get("rot"))
        turn = (angle - old_angle) * (-1 if mirror != attr_mirror else 1)
        flags = (attr.get("rot") or "R0").split("R", 1)[0]
        attr.set("rot", flags + f"R{(attr_angle + turn) % 360:g}")
    element.set("x", f"{x:g}")
    element.set("y", f"{y:g}")
    element.set("rot", ("M" if mirror else "") + f"R{angle:g}")


def place_changed_parts(root, refs, *, fixed=()):
    """Improve actual connected-pad distances without moving unrelated or routed parts.

    Candidates retain their side and pass the normal placement geometry checks. Callers
    include parts with externally constrained positions in ``fixed``.
    """
    elements = {e.get("name"): e for e in root.findall("./drawing/board/elements/element")}
    selected = set(refs)
    unknown = selected - elements.keys()
    if unknown:
        raise ValueError(f"Unknown placement parts: {', '.join(sorted(unknown))}")
    protected = set(fixed) | placement_plan.routed_parts(root, placement_check.pads(root))
    critical, _ = placement_plan.critical_parts(root)
    protected.update(ref for ref, reason in critical.items() if not reason.startswith("decoupling"))
    moves = []
    for ref in sorted(selected, key=lambda name: (component_role(elements[name]) == "unknown", name)):
        element = elements[ref]
        if ref in protected or element.get("locked", "").lower() in ("yes", "true", "1"):
            continue
        pads = placement_check.pads(root)
        own = [p for p in pads if p.ref == ref]
        links = [(p, [q for q in pads if q.ref != ref and q.net == p.net])
                 for p in own if p.net]
        links = [(p, peers) for p, peers in links if peers]
        if not links:
            continue
        grounds = {}
        supply_links = [(p, peers) for p, peers in links if not GROUND.match(p.net)]
        if (ref.startswith("C") and len(own) == 2 and supply_links
                and any(p.net and GROUND.match(p.net) for p in own)):
            ground_links = [(p, peers) for p, peers in links if GROUND.match(p.net)]
            links = supply_links
            counts = {}
            for pad in pads:
                counts[pad.ref] = counts.get(pad.ref, 0) + 1
            # A bypass capacitor serves an IC supply pin, even when a connector also carries the rail.
            ic_refs = {q.ref for _, peers in links for q in peers if component_role(elements[q.ref]) == "ic"}
            targets = ic_refs or {q.ref for _, peers in links for q in peers
                                 if counts[q.ref] >= 4 and component_role(elements[q.ref]) != "connector"}
            links = [(p, [q for q in peers if q.ref in targets] or peers) for p, peers in links]
            own_ground = next(p for p in own if p.net and GROUND.match(p.net))
            for _, peers in links:
                for peer in peers:
                    returns = [q for q in pads if q.ref == peer.ref and q.net == own_ground.net]
                    if returns:
                        grounds[peer.ref] = (own_ground, returns)
            if grounds:
                links = [(p, [q for q in peers if q.ref in grounds] or peers) for p, peers in links]
            else:
                links += ground_links
        ox, oy = (float(element.get(axis, "0")) for axis in "xy")
        old_angle, mirror = parse_rot(element.get("rot"))
        original = deepcopy(element)
        # Invert the existing element transform to recover each pad's local centre.
        local = {}
        for pad in own:
            dx, dy = (pad.x - ox) * (-1 if mirror else 1), pad.y - oy
            a = math.radians(-old_angle)
            local[pad.name] = (dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a))

        def measure(candidate):
            x, y, angle = candidate
            distance, objective = 0, 0
            for pad, peers in links:
                point = transform(*local[pad.name], x, y, angle, mirror)
                choices = []
                for peer in peers:
                    travel = math.dist(point, (peer.x, peer.y))
                    penalty = 0 if pad.sides & peer.sides else 3
                    if peer.ref in grounds:
                        own_ground, returns = grounds[peer.ref]
                        ground_point = transform(*local[own_ground.name], x, y, angle, mirror)
                        return_distance, return_penalty = min(
                            ((math.dist(ground_point, (q.x, q.y)), 0 if own_ground.sides & q.sides else 3)
                             for q in returns), key=lambda row: (sum(row), row))
                        travel += return_distance
                        penalty += return_penalty
                    choices.append((travel + penalty, travel, peer.ref, peer.name))
                best = min(choices)
                objective += best[0]
                distance += best[1]
            return distance, objective

        def score(candidate):
            return measure(candidate)[1]

        baseline = score((ox, oy, old_angle))
        baseline_distance = measure((ox, oy, old_angle))[0]
        candidates = {(ox, oy, old_angle)}
        grid = part_placement.placement_grid(root)
        for angle in sorted({old_angle, 0, 90, 180, 270}):
            search_links = links + list(grounds.values())
            for pad, peers in search_links:
                # Bound the search using the nearest physical contacts on each net.
                for peer in sorted(peers, key=lambda q: math.dist((pad.x, pad.y), (q.x, q.y)))[:4]:
                    px, py = transform(*local[pad.name], 0, 0, angle, mirror)
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        for gap in (1.0, 2.0, 3.0):
                            x, y = peer.x + dx * gap - px, peer.y + dy * gap - py
                            if grid:
                                pitch, origin = grid
                                x, y = (round((v - o) / pitch) * pitch + o for v, o in zip((x, y), origin))
                            candidates.add((round(x, 4), round(y, 4), angle))
        ranked = sorted(candidates, key=lambda c: (score(c), math.dist(c[:2], (ox, oy)), c))
        for x, y, angle in ranked:
            if score((x, y, angle)) >= baseline - 0.25:
                break
            element.attrib.clear()
            element.attrib.update(original.attrib)
            element[:] = [deepcopy(child) for child in original]
            _pose(element, x, y, angle)
            try:
                part_placement.plan(root, ref, (x, y), exact=True)
            except ValueError:
                continue
            moves.append({"ref": ref, "from": [ox, oy], "to": [x, y], "angle": angle,
                          "bottom": mirror, "pad_distance_before_mm": round(baseline_distance, 4),
                          "pad_distance_after_mm": round(measure((x, y, angle))[0], 4),
                          "placement_score_before": round(baseline, 4),
                          "placement_score_after": round(score((x, y, angle)), 4)})
            break
        if not moves or moves[-1]["ref"] != ref:
            element.attrib.clear()
            element.attrib.update(original.attrib)
            element[:] = [deepcopy(child) for child in original]
    return moves
