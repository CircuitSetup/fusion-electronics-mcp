"""Current-carrying width (offline): IPC-2221 trace widths per layer from the copper weight,
and checks of routed copper and vias against a net's current.

IPC-2221 (the conservative chart most calculators use): I = k * dT^0.44 * A^0.725, I in A,
dT in degC rise, A the cross-section in mil^2; k = 0.048 for outer layers, 0.024 for inner
layers. Width = A / copper thickness. With k halved, inner layers need 2^(1/0.725), about 2.6x
the cross-section of an outer layer for the same current and rise, and on a stackup with 0.5 oz
inner copper (JLC 3313) about 5x the width of 1 oz outer layers.

Vias: the same formula with the inner k (the barrel is enclosed in the board) on the barrel's
plated cross-section, pi/4 * (drill^2 - (drill - 2 * plating)^2). A 0.3 mm drill with 25 um
plating at a 10 degC rise gives about 0.84 A (about 0.95 A if the plating is counted outside the
drill); with thinner plating (about 18 um) about 0.68 A. The 0.8 A per via default of check()
sits just under the 25 um figure; pass a lower via_current_a (see ipc2221_via_current) for
thinner plating.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET

from .design import parse_board_design, via_span
from .pour_clearance import _seg_dist

K_OUTER, K_INNER = 0.048, 0.024
TRANSITION_RADIUS_MM = 2.0     # maximum separation within a local parallel bank


def ipc2221_width(current_a: float, delta_t_c: float, copper_mm: float, outer: bool) -> float:
    """Trace width in mm for current_a at a delta_t_c rise on copper_mm thick copper."""
    if current_a <= 0 or delta_t_c <= 0 or copper_mm <= 0:
        raise ValueError("current, temperature rise and copper thickness must be positive")
    k = K_OUTER if outer else K_INNER
    area_mil2 = (current_a / (k * delta_t_c ** 0.44)) ** (1 / 0.725)
    return area_mil2 / (copper_mm / 0.0254) * 0.0254


def ipc2221_via_current(drill_mm: float = 0.3, plating_mm: float = 0.025, delta_t_c: float = 10.0) -> float:
    """Current in A one via barrel carries at a delta_t_c rise: IPC-2221 with the inner k on the
    plated cross-section inside the drill. 0.3 mm drill, 25 um, 10 degC: about 0.84 A."""
    if drill_mm <= 0 or plating_mm <= 0 or delta_t_c <= 0 or 2 * plating_mm >= drill_mm:
        raise ValueError("drill, plating and temperature rise must be positive, plating under half the drill")
    area_mm2 = math.pi / 4 * (drill_mm ** 2 - (drill_mm - 2 * plating_mm) ** 2)
    return K_INNER * delta_t_c ** 0.44 * (area_mm2 / 0.0254 ** 2) ** 0.725


def via_transitions(vias: list, wires: list, stack=(1, 16), poured=()) -> list[list]:
    """Credit nearby barrels only when straight copper joins them on both transition layers."""
    groups, _ = _via_topology(vias, wires, stack, poured)
    return groups


def _via_topology(vias, wires, stack, poured):
    parent = {}

    def component(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    spans = [via_span(stack, v.extent) for v in vias]
    contacts = [set() for v in vias]
    for w in wires:
        if w.layer not in stack or w.width <= 0 or w.curve:
            continue
        a, b = (w.x1, w.y1), (w.x2, w.y2)
        start = (w.layer, *a)
        parent[component((w.layer, *b))] = component(start)
        for i, v in enumerate(vias):
            if w.layer in spans[i] and _seg_dist((v.x, v.y), a, b) <= 1e-7:
                contacts[i].add(w.layer)
                parent[component((w.layer, v.x, v.y))] = component(start)

    banks = {}
    single = []
    verified = True
    for i, via in enumerate(vias):
        layers = contacts[i]
        # Additional possible plane connections or missing trace evidence leave sharing unproven.
        if len(layers) != 2 or (set(spans[i]) & set(poured)) - layers:
            verified = False
            single.append([via])
            continue
        key = (spans[i], tuple(component((l, via.x, via.y)) for l in sorted(layers)))
        groups = banks.setdefault(key, [])
        group = next((g for g in groups if all(
            0 < math.hypot(v.x - via.x, v.y - via.y) <= TRANSITION_RADIUS_MM for v in g)), None)
        if group is None:
            groups.append([via])
        else:
            group.append(via)
    # After determining parallel banks, join only the copper islands touched by each barrel.
    for via, layers in zip(vias, contacts):
        nodes = [(layer, via.x, via.y) for layer in layers]
        for node in nodes[1:]:
            parent[component(node)] = component(nodes[0])
    islands = {component((w.layer, x, y)) for w in wires if w.layer in stack
               for x, y in ((w.x1, w.y1), (w.x2, w.y2))}
    verified = verified and len(islands) == 1
    return sorted(single + [g for groups in banks.values() for g in groups], key=len, reverse=True), verified


def copper_by_layer(board_root: ET.Element, stack_copper_mm: list[float] | None = None) -> dict[int, dict]:
    """Export layer number -> {copper_mm, outer, name, source}. stack_copper_mm: the V2 stackup's
    copper thicknesses top to bottom (preferred); else the design's mtCopper; else 35 um."""
    b = parse_board_design(board_root)
    layers = b.copper_layers
    st = b.stackup()["copper_layers"]
    out = {}
    for i, n in enumerate(layers):
        if stack_copper_mm and len(stack_copper_mm) == len(layers):
            cu, src = stack_copper_mm[i], "stackup"
        elif st[i]["copper_mm"]:
            cu, src = st[i]["copper_mm"], "mtCopper (design rules)"
        else:
            cu, src = 0.035, "assumed 35 um (1 oz)"
        out[n] = {"copper_mm": cu, "outer": i in (0, len(layers) - 1), "name": st[i]["name"], "source": src}
    return out


def required(current_a: float, delta_t_c: float, copper: dict[int, dict]) -> dict[int, float]:
    return {n: round(ipc2221_width(current_a, delta_t_c, c["copper_mm"], c["outer"]), 3) for n, c in copper.items()}


def routing_width_mm(spec: dict, copper: dict[int, dict], layers) -> float:
    """Use 120% of expected current and the worst permitted layer for a uniform trace width."""
    current_a = spec["expected_a"] * 1.2
    if not current_a or not layers:
        return 0.0
    widths = []
    for layer in layers:
        row = copper[layer]
        if row["source"] != "mtCopper (design rules)" or row["copper_mm"] <= 0:
            raise ValueError(f"current sizing requires the board copper thickness on layer {layer}")
        widths.append(ipc2221_width(current_a, spec.get("delta_t_c", 10), row["copper_mm"], row["outer"]))
    width = max(widths)
    if not math.isfinite(width):
        raise ValueError("calculated trace width is not finite")
    return math.ceil(width * 1000) / 1000


def edit_trace_width(root: ET.Element, net: str, policy: dict, *, previous_width=0.0) -> float:
    """Resolve a repair width from existing copper and documented electrical constraints.

    Preserve the widest existing same-net copper so short pad escapes cannot size
    the replacement trunk. Existing copper is inspected without modifying it.
    """
    from .compiler.model import _current_evidence, _layers, _number
    from .router import route_minimums

    if not isinstance(policy, dict):
        raise ValueError("routing policy must be an object")
    design = parse_board_design(root)
    if net not in design.signals:
        raise ValueError(f"unknown routing net {net}")
    stack = design.copper_layers
    allowed = policy.get("allowed_layers", stack)
    _layers(allowed)
    if not set(allowed) <= set(stack):
        raise ValueError(f"{net}: policy names absent copper layers")
    minimum = policy.get("min_width_mm", 0)
    if "min_width_mm" in policy:
        _number(minimum, "min_width_mm")
        if minimum <= 0:
            raise ValueError("min_width_mm must be positive")
    board = root.find("./drawing/board")
    signal = next(row for row in board.findall("./signals/signal") if row.get("name") == net)
    class_number = signal.get("class", "0")
    class_width = design.classes.get(int(class_number))
    class_width = class_width.width if class_width is not None else 0
    existing = [wire.width for wire in design.signals[net].wires if wire.layer in allowed]
    if previous_width:
        existing.append(previous_width)
    for width in existing:
        if not math.isfinite(width) or width <= 0:
            raise ValueError(f"{net}: existing copper width must be positive and finite")
    width = max(class_width or max(existing, default=0.25), minimum,
                route_minimums(board, class_number, design.rules)[0], *existing)
    if "current" in policy:
        contacts = [{"part": part} for part, _ in design.signals[net].contacts]
        _current_evidence(net, policy["current"], contacts)
        width = max(width, routing_width_mm(policy["current"], copper_by_layer(root), allowed))
    return width


def check(board_root: ET.Element, currents: dict[str, dict], copper: dict[int, dict],
          via_current_a: float = 0.8) -> list[dict]:
    """For each net with a current: the width it needs per layer, its narrowest routed segment per
    layer, undersized segments (where), and its vias. Vias are grouped into layer changes
    (via_transitions) and each change must have ceil(current / via_current_a) vias, since the
    whole current passes through each one (conservative where the net branches). via_current_a
    defaults to 0.8 A (see ipc2221_via_current). A polygon outline alone does not establish
    a conducting bypass around an undersized trace."""
    b = parse_board_design(board_root)
    out = []
    for net, spec in sorted(currents.items()):
        s = b.signals.get(net)
        if s is None:
            out.append({"net": net, "ok": False, "problems": ["not on the board"]})
            continue
        amps, dt = float(spec["a"]), float(spec.get("delta_t_c", 10.0))
        raw_need = {layer: ipc2221_width(amps, dt, row["copper_mm"], row["outer"]) for layer, row in copper.items()}
        need = {layer: round(width, 3) for layer, width in raw_need.items()}
        poured = {int(pg.get("layer")) for sg in board_root.iter("signal") if sg.get("name") == net
                  for pg in sg.iter("polygon")}
        vias = list(s.physical_vias(b.copper_layers))
        if not vias and not any(w.layer in need for w in s.wires):
            out.append({"net": net, "current_a": amps, "delta_t_c": dt, "required_width_mm": need, "ok": None,
                        "status": "pour current path unverified" if poured else "not routed: nothing checked",
                        "problems": [], "unrouted": True})
            continue
        problems, narrowest = [], {}
        for w in s.wires:
            if w.layer == 19 or w.layer not in need:
                continue
            if w.layer not in narrowest or w.width < narrowest[w.layer]["width_mm"]:
                narrowest[w.layer] = {"width_mm": w.width, "at": [round(w.x1, 3), round(w.y1, 3)]}
        for lay, nw in sorted(narrowest.items()):
            minimum = raw_need[lay] - 1e-4
            if nw["width_mm"] < minimum:
                n_bad = sum(1 for w in s.wires if w.layer == lay and w.width < minimum)
                actual, requested = round(nw["width_mm"], 3), need[lay]
                if actual == requested:
                    actual, requested = nw["width_mm"], raw_need[lay]
                problems.append(f"{n_bad} segment(s) on {copper[lay]['name']} narrower than {requested:.6g} mm "
                                f"(narrowest {actual:.6g} mm at {nw['at']})")
            nw["width_mm"] = round(nw["width_mm"], 3)
        layers_used = {w.layer for w in s.wires if w.layer in need}
        vias_needed = math.ceil(amps / via_current_a - 1e-9)
        transitions, connected = _via_topology(vias, s.wires, b.copper_layers, poured) if vias else ([], True)
        short = [g for g in transitions if len(g) < vias_needed]
        unrouted = any(w.layer == 19 for w in s.wires)
        unknown = "unrouted connections remain" if unrouted else None
        if not connected:
            unknown = "via connections between routed copper layers unverified"
        if short:
            where = "; ".join(f"{len(g)} at {[round(g[0].x, 3), round(g[0].y, 3)]}" for g in short)
            problems.append(f"{len(short)} of {len(transitions)} layer change(s) have too few vias for {amps} A: "
                            f"about {vias_needed} needed at each, {via_current_a} A per via ({where}); "
                            "put them side by side where it changes layer")
        elif not vias and len(layers_used) > 1:
            from .placement_check import pads
            for p in pads(board_root):
                if p.smd or p.net != net:
                    continue
                attached = {w.layer for w in s.wires if not w.curve and w.layer in need and
                            _seg_dist((p.x, p.y), (w.x1, w.y1), (w.x2, w.y2)) <= 1e-7}
                if layers_used <= attached:
                    unknown = "current capacity of plated pad layer transition unverified"
                    break
            if not unknown:
                problems.append("routed on more than one layer but has no verified transition")
        out.append({"net": net, "current_a": amps, "delta_t_c": dt, "required_width_mm": need,
                    "narrowest_mm": {copper[k]["name"]: v["width_mm"] for k, v in narrowest.items()},
                    "vias": len(vias), "via_transitions": [len(g) for g in transitions],
                    "vias_needed_per_transition": vias_needed, "poured_layers": sorted(poured),
                    "ok": False if problems else None if unknown else True, "problems": problems,
                    **({"status": unknown} if unknown and not problems else {}),
                    "unrouted": unrouted})
    return out
