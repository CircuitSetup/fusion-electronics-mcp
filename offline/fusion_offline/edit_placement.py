"""Connectivity-aware placement of movable, unrouted parts."""

import math
import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass

from . import part_placement, placement_check, placement_plan
from .design import transform
from .eagle import UnverifiedGeometry, parse_rot
from .sch_plan import GROUND, SUPPLY, prefix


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


@dataclass(frozen=True)
class _Target:
    near: str
    pin: placement_check.Pad
    direction: tuple[int, int]
    bypass: bool
    bridge: placement_check.Pad | None

    def order(self):
        dx, dy = self.direction
        return (not self.bypass, self.pin.ref, self.direction, dx * self.pin.y - dy * self.pin.x)

    def offset(self, near, far):
        """Offset from the IC pin, or between midpoints for a two-pin bridge."""
        u, v = near[0] - self.pin.x, near[1] - self.pin.y
        if self.bridge:
            return (u + far[0] - self.bridge.x) / 2, (v + far[1] - self.bridge.y) / 2
        return u, v

    def alignment_cost(self, near, far):
        dx, dy = self.direction
        u, v = self.offset(near, far)
        lateral = abs(dx * v - dy * u)
        inward = max(0, 0.5 - dx * u - dy * v)
        along = dx * (far[0] - near[0]) + dy * (far[1] - near[1])
        orientation = abs(along) if self.bypass or self.bridge else math.dist(near, far) - along
        return 2 * lateral + 3 * inward + orientation


def _passive_targets(pads, elements, selected):
    """Match local signals first. A bypass cap uses a supply and return of one IC."""
    by_ref, ic_pins = defaultdict(list), defaultdict(list)
    for p in pads:
        by_ref[p.ref].append(p)
        if p.net and component_role(elements[p.ref]) == "ic":
            ic_pins[p.net].append(p)

    targets, used = {}, set()
    for ref in sorted(selected):
        own = by_ref[ref]
        if len(own) != 2 or prefix(ref) not in ("R", "C", "L", "FB"):
            continue
        ground = next((p.net for p in own if p.net and GROUND.match(p.net)), None)
        bypass = prefix(ref) == "C" and bool(ground)
        pairs = [(p, q) for p in own if p.net and not GROUND.match(p.net)
                 and (bypass or not SUPPLY.match(p.net)) for q in ic_pins[p.net]]
        if not pairs:
            continue

        def rank(pair):
            p, q = pair
            missing_return = bypass and not any(r.net == ground for r in by_ref[q.ref])
            distance = math.hypot(q.x - p.x, q.y - p.y)
            return (missing_return, distance + (0 if p.sides & q.sides else 3), distance, q.ref, q.name, p.name)

        near, pin = min(pairs, key=rank)
        if bypass:
            # Share out the supply pins of this IC before doubling up on a pin.
            choices = [pair for pair in pairs if pair[1].ref == pin.ref and pair[0] == near]
            near, pin = min(choices, key=lambda pair: ((pair[1].ref, pair[1].name) in used, rank(pair)))
            used.add((pin.ref, pin.name))
        # Use transformed pad centres so the pattern rotates and mirrors with the IC.
        group = by_ref[pin.ref]
        left, right = min(q.x for q in group), max(q.x for q in group)
        low, high = min(q.y for q in group), max(q.y for q in group)
        dx = (2 * pin.x - left - right) / max(right - left, 1e-6)
        dy = (2 * pin.y - low - high) / max(high - low, 1e-6)
        horizontal = (abs(dx) > abs(dy) + 1e-6 or
                      (abs(abs(dx) - abs(dy)) < 1e-6 and
                       pin.bbox[2] - pin.bbox[0] >= pin.bbox[3] - pin.bbox[1]))
        if bypass and abs(abs(dx) - abs(dy)) < 1e-6:
            # At a corner, prefer the edge shared by the supply and its return.
            returns = [q for q in group if q.net == ground]
            if any(abs(q.y - pin.y) < 1e-6 for q in returns) and abs(dy) > 0:
                horizontal = False
            elif any(abs(q.x - pin.x) < 1e-6 for q in returns) and abs(dx) > 0:
                horizontal = True
        direction = (1 if dx > 0 else -1, 0) if horizontal else (0, 1 if dy > 0 else -1)
        # A resistor between two pins on the same edge lies along the edge.
        other = [q for p, q in pairs if p.net != near.net and q.ref == pin.ref
                 and abs((q.x - pin.x) * direction[0] + (q.y - pin.y) * direction[1]) < 1e-5]
        bridge = min(other, key=lambda q: (math.hypot(q.x - pin.x, q.y - pin.y), q.name), default=None)
        targets[ref] = _Target(near.name, pin, direction, bypass, bridge)
    return targets


def place_changed_parts(root, refs, *, fixed=(), automatic=()):
    """Improve actual connected-pad distances without moving unrelated or routed parts.

    Candidates retain their side and pass the normal placement geometry checks. Callers
    include parts with externally constrained positions in ``fixed``. Of the ``automatic``
    candidates only two-terminal passives with a matching IC pin can move.
    """
    elements = {e.get("name"): e for e in root.findall("./drawing/board/elements/element")}
    automatic = set(automatic)
    selected = set(refs) | automatic
    unknown = selected - elements.keys()
    if unknown:
        raise ValueError(f"Unknown placement parts: {', '.join(sorted(unknown))}")
    try:
        initial = placement_check.pads(root)
    except UnverifiedGeometry:
        if refs:
            raise
        return []  # Compiler preflight will flag the unsupported footprint.
    protected = set(fixed) | placement_plan.routed_parts(root, initial)
    critical, _ = placement_plan.critical_parts(root, initial)
    protected.update(ref for ref, reason in critical.items() if not reason.startswith("decoupling"))
    selected -= protected | {r for r, e in elements.items() if e.get("locked", "").lower() in ("yes", "true", "1")}
    # Explicitly movable anchors settle before the support parts are assigned.
    anchors = {r for r in selected if r not in automatic and component_role(elements[r]) != "unknown"}
    moves = _place(root, elements, sorted(anchors), {})
    targets = _passive_targets(placement_check.pads(root) if moves else initial, elements, selected - anchors)
    order = sorted(targets, key=lambda r: (targets[r].order(), r))
    moves += _place(root, elements, [r for r in order if targets[r].bypass], targets)
    rows = _place_rows(root, elements, order, targets)
    moves += rows
    placed = {row["ref"] for row in rows}
    order = [r for r in order if not targets[r].bypass and r not in placed]
    order += sorted(selected - anchors - targets.keys() - automatic)
    return moves + _place(root, elements, order, targets)


def _place_rows(root, elements, order, targets):
    """Fit adjacent terminations as a row, including the real rotated courtyards."""
    groups = defaultdict(list)
    for ref in order:
        t = targets[ref]
        if not t.bypass and not t.bridge:
            groups[t.pin.ref, t.direction, parse_rot(elements[ref].get("rot"))[1]].append(ref)
    moves = []
    for (ic, direction, mirror), refs in groups.items():
        if len(refs) < 2:
            continue
        # Keep single-pin pull-up/down networks out of the adjacent-pin solver.
        if len({targets[r].pin.name for r in refs}) != len(refs):
            continue
        trial = deepcopy(root)
        parts = {e.get("name"): e for e in trial.findall("./drawing/board/elements/element")}
        pads = placement_check.pads(root)
        own = {r: [p for p in pads if p.ref == r] for r in refs}
        dx, dy = direction
        along = lambda x, y: dx * y - dy * x
        outward = lambda x, y: dx * x + dy * y
        angles, before = {}, {}
        for r in refs:
            t = targets[r]
            near, far = sorted(own[r], key=lambda p: p.name != t.near)
            angle = parse_rot(parts[r].get("rot"))[0]
            turn = math.degrees(math.atan2(dy, dx) - math.atan2(far.y-near.y, far.x-near.x))
            angles[r] = round(angle + (-turn if mirror else turn), 4) % 360
            before[r] = math.hypot(near.x-t.pin.x, near.y-t.pin.y)
            _pose(parts[r], 0, 0, angles[r])
        local = {p.ref: p for p in placement_check.pads(trial)
                 if p.ref in own and p.name == targets[p.ref].near}
        bounds = defaultdict(list)
        for cy in part_placement._courtyards(trial):
            if cy.ref in own:
                bounds[cy.ref].extend(along(x, y) for poly in cy.polygons for x, y in poly)
        if not all(bounds[r] for r in refs):
            continue
        slots = [along(targets[r].pin.x - local[r].x, targets[r].pin.y - local[r].y) for r in refs]
        depths = [outward(targets[r].pin.x - local[r].x, targets[r].pin.y - local[r].y) for r in refs]
        # Keep pin escapes free for unrelated signals, with more room for a rail via.
        pins = {targets[r].pin.name for r in refs}
        escapes = [p for p in pads if p.ref == ic and p.net and p.name not in pins
                   and abs(outward(p.x, p.y) - outward(targets[refs[0]].pin.x, targets[refs[0]].pin.y)) < .01]
        grid, origin = part_placement.placement_grid(root)
        for pitch in dict.fromkeys((grid, min(grid, .25), min(grid, .05))):
            # Start at pin pitch. Spread only the congested part of the row and
            # centre the displaced parts on their pins before snapping to the grid.
            base = along(*origin)
            centres = [round((v-base)/pitch) for v in slots]
            for i, (left, right) in enumerate(zip(refs, refs[1:])):
                spacing = math.ceil((max(bounds[left])-min(bounds[right]))/pitch - 1e-6)
                centres[i+1] = max(centres[i+1], centres[i] + spacing)
            shift = round(sum((v-base)/pitch - c for v, c in zip(slots, centres)) / len(refs))
            centres = [base + (c+shift)*pitch for c in centres]
            if max(abs(c-v) for c, v in zip(centres, slots)) > 1.5:
                continue
            offset = outward(*origin)
            candidates = []
            for gap in (1.5, 1, 2, 2.5, 3):
                for stagger in (None, 0, 1):
                    layout, lengths = {}, {}
                    for i, r in enumerate(refs):
                        extra = .75 if i % 2 == stagger else 0
                        u = offset + round((depths[i] + gap + extra - offset) / pitch) * pitch
                        v = centres[i]
                        layout[r] = round(dx*u - dy*v, 4), round(dy*u + dx*v, 4)
                        lengths[r] = math.hypot(u-depths[i], v-slots[i])
                    if sum(lengths.values()) >= sum(before.values()) - .25:
                        continue
                    if any(outward(*layout[r]) <= z for r, z in zip(refs, depths)):
                        continue
                    candidates.append((sum(lengths.values()), layout, lengths))
            tried = set()
            for _, layout, lengths in sorted(candidates, key=lambda row: row[0]):
                key = tuple(layout.values())
                if key in tried:
                    continue
                tried.add(key)
                for r, xy in layout.items():
                    _pose(parts[r], *xy, angles[r])
                if escapes and _blocks_escape(trial, refs, escapes, direction):
                    continue
                try:
                    for r, xy in layout.items():
                        part_placement.plan(trial, r, xy, exact=True)
                except ValueError:
                    continue
                for r, (x, y) in layout.items():
                    original = elements[r]
                    at = [float(original.get(k)) for k in "xy"]
                    _pose(original, x, y, angles[r])
                    moves.append({"ref": r, "from": at, "to": [x, y], "angle": angles[r],
                                  "bottom": mirror, "ic_pin": f"{ic}.{targets[r].pin.name}",
                                  "pad_distance_before_mm": round(before[r], 4),
                                  "pad_distance_after_mm": round(lengths[r], 4),
                                  "placement_score_before": round(sum(before.values()), 4),
                                  "placement_score_after": round(sum(lengths.values()), 4)})
                    if any(abs((v-o)/grid - round((v-o)/grid)) > 1e-5 for v, o in zip((x,y), origin)):
                        moves[-1]["off_grid_reason"] = f"crowded {ic} edge, {pitch:g} mm grid"
                break
            else:
                continue
            break
    return moves


def _blocks_escape(root, refs, pins, direction):
    from .footprints import separation
    from .net_classes import _mm
    from .router import _class_gaps, route_minimums
    board = root.find("./drawing/board")
    rules = {p.get("name"): p.get("value") for p in board.findall("./designrules/param")}
    classes = {s.get("name"): s.get("class", "0") for s in board.findall("./signals/signal")}
    pads = [p for p in placement_check.pads(root) if p.ref in refs]
    dx, dy = direction
    for p in pins:
        gaps = _class_gaps(root, p.net)
        width, drill = route_minimums(board, classes.get(p.net, "0"), rules)
        end = (p.x + dx * 1.5, p.y + dy * 1.5)
        rail = GROUND.match(p.net) or SUPPLY.match(p.net)
        for pad in pads:
            if pad.net == p.net or not (p.sides & pad.sides):
                continue
            gap = max(gaps.get(pad.net, 0), _mm(rules.get("mdWireSmd")) or .2)
            lane = placement_check._stadium(p.x, p.y, *end, max(.25, width)/2)
            if separation(pad.poly, lane) < gap - 1e-6:
                return True
            if rail:
                land = placement_check._circle(*end, max(.3, drill/2 + .15))
                if separation(pad.poly, land) < max(gap, _mm(rules.get("mdSmdVia")) or 0) - 1e-6:
                    return True
    return False


def _place(root, elements, order, targets):
    moves = []
    for ref in order:
        element = elements[ref]
        target = targets.get(ref)
        pads = placement_check.pads(root)
        own = [p for p in pads if p.ref == ref]
        links = [(p, [q for q in pads if q.ref != ref and q.net == p.net])
                 for p in own if p.net]
        links = [(p, peers) for p, peers in links if peers]
        if not links:
            continue
        grounds = {}
        supply_links = [(p, peers) for p, peers in links if not GROUND.match(p.net)]
        if target:
            links = [(p, [target.pin] if p.name == target.near else peers) for p, peers in links]
            if target.bridge:
                links = [(p, peers if p.name == target.near else [target.bridge]) for p, peers in links]
            elif target.bypass:
                links = [(p, [q for q in peers if q.ref == target.pin.ref] or peers) for p, peers in links]
        elif (ref.startswith("C") and len(own) == 2 and supply_links
                and any(p.net and GROUND.match(p.net) for p in own)):
            ground_links = [(p, peers) for p, peers in links if GROUND.match(p.net)]
            links = supply_links
            counts = {}
            for pad in pads:
                counts[pad.ref] = counts.get(pad.ref, 0) + 1
            # Fallback for multi-pin parts with unrecognised reference prefixes.
            devices = {q.ref for _, peers in links for q in peers
                       if counts[q.ref] >= 4 and component_role(elements[q.ref]) != "connector"}
            links = [(p, [q for q in peers if q.ref in devices] or peers) for p, peers in links]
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
        if target:
            near_local = local[target.near]
            far_local = next(v for k, v in local.items() if k != target.near)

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
                # A distant rail or connector must not pull a termination across its IC.
                secondary = target and not (target.bypass or target.bridge) and pad.name != target.near
                objective += best[0] * (0.25 if secondary else 1)
                distance += best[1]
            if target:
                objective += target.alignment_cost(transform(*near_local, x, y, angle, mirror),
                                                   transform(*far_local, x, y, angle, mirror))
            return distance, objective

        def score(candidate):
            return measure(candidate)[1]

        baseline = score((ox, oy, old_angle))
        baseline_distance = measure((ox, oy, old_angle))[0]
        candidates = {(ox, oy, old_angle)}
        grid = part_placement.placement_grid(root)
        for angle in sorted({old_angle, 0, 90, 180, 270}):
            search_links = ([(p, peers) for p, peers in links if p.name == target.near]
                            if target else links + list(grounds.values()))
            for pad, peers in search_links:
                # Bound the search using the nearest physical contacts on each net.
                for peer in sorted(peers, key=lambda q: math.dist((pad.x, pad.y), (q.x, q.y)))[:4]:
                    px, py = transform(*local[pad.name], 0, 0, angle, mirror)
                    ux, uy = (target.offset((px, py), transform(*far_local, 0, 0, angle, mirror))
                              if target else (px - peer.x, py - peer.y))
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        gaps = (1, 1.5, 2, 2.5, 3, 4, 5, 6) if target and (dx, dy) == target.direction else (1, 2, 3)
                        for gap in gaps:
                            x, y = dx * gap - ux, dy * gap - uy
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
            if target:
                moves[-1]["ic_pin"] = f"{target.pin.ref}.{target.pin.name}"
            break
        if not moves or moves[-1]["ref"] != ref:
            element.attrib.clear()
            element.attrib.update(original.attrib)
            element[:] = [deepcopy(child) for child in original]
    return moves
