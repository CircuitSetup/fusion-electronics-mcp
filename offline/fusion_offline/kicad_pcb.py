"""Read part placement from a KiCad board (.kicad_pcb) in Fusion's frame.

Frame mapping, verified against a real board built both ways:
- origin = bottom-left of the KiCad Edge.Cuts bounding box (Fusion boards
  are drawn from (0, 0) at bottom-left), and y flips: KiCad y points down;
- top parts keep their angle (both count counter-clockwise as seen from
  the top);
- bottom parts: KiCad flips a footprint top-to-bottom (mirror in y) and stores
  the angle negated; EAGLE and Fusion mirror left-to-right (in x). A KiCad
  bottom part at angle R is therefore Fusion's mirrored part at 180 - R
  (checked pad for pad against pcbnew at R = 0 and R = 90; R + 180, used
  before, is only right at 0 and 180 and swaps the pads at 90 and 270).
"""

from __future__ import annotations

import math
import re

from .kicad_import import _find, _one, sexp


def _footprint_text(footprint, key):
    value = next((row[2] for row in _find(footprint, "property") if len(row) > 2 and row[1] == key), None)
    if value is not None:
        return value
    return next((row[2] for row in _find(footprint, "fp_text") if len(row) > 2 and row[1] == key.lower()), None)


def _declared_nets(root):
    return {str(row[1]): row[2] for row in _find(root, "net") if len(row) > 2}


def _net_of(item, names):
    row = _one(item, "net")
    if row is None or len(row) < 2 or str(row[1]) == "0":
        return None
    return (row[2] if len(row) > 2 else names.get(str(row[1]), row[1])) or None


def fusion_net_names(names) -> dict[str, str]:
    """Map source names consistently and reject collisions before importing either editor."""
    mapping = {}
    sources = {}
    for name in sorted(set(names)):
        target = re.sub(r"[^A-Za-z0-9_+-]", "_", name)[:40] if name.startswith("Net-(") else name
        target = target.upper()
        if target in sources:
            raise ValueError(f"KiCad net names {sources[target]!r} and {name!r} collide as Fusion net {target!r}")
        mapping[name] = target
        sources[target] = name
    return mapping


def _point(node, key):
    return tuple(map(float, _one(node, key)[1:3]))


def _arc(geometry):
    start, mid, end = (_point(geometry, key) for key in ("start", "mid", "end"))
    mx, my = (m - s for s, m in zip(start, mid))
    ex, ey = (e - s for s, e in zip(start, end))
    determinant = 2 * (mx * ey - my * ex)
    if determinant == 0:
        raise ValueError("KiCad arc needs three distinct non-collinear points")
    m2, e2 = mx * mx + my * my, ex * ex + ey * ey
    ux = (m2 * ey - e2 * my) / determinant
    uy = (mx * e2 - ex * m2) / determinant
    angle = math.atan2(-uy, -ux)
    end_angle = math.atan2(ey - uy, ex - ux)
    sweep = ((end_angle - angle) % math.tau if determinant > 0
             else -((angle - end_angle) % math.tau))
    return start, end, (start[0] + ux, start[1] + uy), math.hypot(ux, uy), angle, sweep


def _outline_bounds(root):
    points = []
    for shape in root:
        if not isinstance(shape, list) or not (layer := _one(shape, "layer")) or layer[1] != "Edge.Cuts":
            continue
        kind = shape[0]
        if kind in ("gr_rect", "gr_line"):
            points.extend(_point(shape, key) for key in ("start", "end"))
        elif kind == "gr_arc":
            start, end, (cx, cy), radius, angle, sweep = _arc(shape)
            points.extend((start, end))
            for cardinal, (x, y) in enumerate(((cx + radius, cy), (cx, cy + radius),
                                                (cx - radius, cy), (cx, cy - radius))):
                travel = (cardinal * math.pi / 2 - angle) * (1 if sweep > 0 else -1)
                if travel % math.tau <= abs(sweep):
                    points.append((x, y))
        elif kind == "gr_circle":
            cx, cy = center = _point(shape, "center")
            radius = math.dist(center, _point(shape, "end"))
            points.extend(((cx - radius, cy - radius), (cx + radius, cy + radius)))
        elif kind == "gr_poly":
            points.extend(tuple(map(float, point[1:3])) for point in _find(_one(shape, "pts"), "xy"))
        else:
            raise ValueError(f"Unsupported KiCad Edge.Cuts geometry: {kind}")
    if not points:
        raise ValueError("the KiCad board has no Edge.Cuts outline")
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def read_placement(text: str) -> dict:
    root = sexp(text)
    x0, y0, x1, y1 = _outline_bounds(root)
    parts = {}
    for fp in _find(root, "footprint"):
        ref = _footprint_text(fp, "Reference")
        if not ref:
            continue
        at = _one(fp, "at")
        rot = float(at[3]) if len(at) > 3 else 0.0
        bottom = _one(fp, "layer")[1] == "B.Cu"
        parts[ref] = {"x_mm": round(float(at[1]) - x0, 4), "y_mm": round(y1 - float(at[2]), 4),
                      "angle": round(((180 - rot) if bottom else rot) % 360, 4), "bottom": bottom,
                      "footprint": str(fp[1]), "kicad_angle": rot}
    return {"board_mm": [round(x1 - x0, 4), round(y1 - y0, 4)], "parts": parts}


def read_netlist(text: str) -> dict:
    """{'parts': {ref: {'footprint', 'value', 'pads': [pad...]}}, 'nets': {net: [(ref, pad)]}}
    from a .kicad_pcb: every pad's net assignment. Unnamed pads (mounting
    holes) and net-less pads are skipped; KiCad's auto names (Net-(...)) are
    kept, so connectivity is exact even where nets are unnamed."""
    root = sexp(text)
    names = _declared_nets(root)
    parts, nets = {}, {}
    for fp in _find(root, "footprint"):
        ref = _footprint_text(fp, "Reference")
        if not ref:
            continue
        import math
        at = _one(fp, "at")
        fx, fy = float(at[1]), float(at[2])
        a = math.radians(float(at[3]) if len(at) > 3 else 0.0)
        pads, pad_xy = [], {}
        for p in _find(fp, "pad"):
            name = str(p[1])
            net = _net_of(p, names)
            if not name or not net:
                continue
            pads.append(name)
            nets.setdefault(net, []).append((ref, name))
            pa = _one(p, "at")
            px, py = float(pa[1]), float(pa[2])
            pad_xy[name] = (fx + px * math.cos(a) + py * math.sin(a), fy - px * math.sin(a) + py * math.cos(a))
        parts[ref] = {"footprint": str(fp[1]).split(":")[-1], "value": _footprint_text(fp, "Value") or "", "pads": pads,
                      "xy": (fx, fy), "pad_xy": pad_xy}
    return {"parts": parts, "nets": {k: sorted(set(v)) for k, v in nets.items()}}


def _frame(root):
    x0, _, _, y1 = _outline_bounds(root)
    return lambda x, y: (round(float(x) - x0, 4), round(y1 - float(y), 4))


def read_routing(text: str) -> dict:
    """Tracks, arcs and vias of a KiCad board in Fusion's frame (see read_placement):
    {'segments': [(net, 'top'|'bottom'|layer, width, (x1, y1), (x2, y2))],
     'arcs': [(net, layer, width, start, end, angle_deg)],
     'vias': [(net, x, y, drill, size, layers, kind)], 'net_names': [net, ...]}.
    Arc angles are + for counter-clockwise as seen from the top in Fusion's frame."""
    root = sexp(text)
    T = _frame(root)
    names = _declared_nets(root)

    def layer(item):
        lay = _one(item, "layer")[1]
        inner = re.fullmatch(r"In([1-9][0-9]*)\.Cu", lay)
        if inner:
            return f"inner{inner[1]}"
        return {"F.Cu": "top", "B.Cu": "bottom"}.get(lay, lay)

    segs, arcs, vias = [], [], []
    for s in _find(root, "segment"):
        segs.append((_net_of(s, names), layer(s), float(_one(s, "width")[1]),
                     T(*_one(s, "start")[1:3]), T(*_one(s, "end")[1:3])))
    for a in _find(root, "arc"):
        start, end, _, _, _, sweep = _arc(a)
        arcs.append((_net_of(a, names), layer(a), float(_one(a, "width")[1]),
                     T(*start), T(*end), round(-math.degrees(sweep), 3)))
    for v in _find(root, "via"):
        x, y = T(*_one(v, "at")[1:3])
        span = tuple((_one(v, "layers") or [])[1:])
        kind = next((flag for flag in v[1:] if flag in ("blind", "buried", "micro")), "through")
        vias.append((_net_of(v, names), x, y, float(_one(v, "drill")[1]), float(_one(v, "size")[1]), span, kind))
    net_names = set(names.values())
    net_names.update(_net_of(pad, names) for fp in _find(root, "footprint") for pad in _find(fp, "pad"))
    net_names.update(row[0] for row in segs + arcs + vias)
    return {"segments": segs, "arcs": arcs, "vias": vias, "net_names": sorted(n for n in net_names if n)}


def read_pads(text: str) -> dict:
    """{ref: {'bottom': bool, 'pads': {pad name: (x, y)}}}: every named pad's centre in Fusion's
    frame (see read_placement). Pads sharing a name (a QFN's exposed pad split up, thermal-via
    pads) give their centroid. KiCad stores a pad's position in the footprint's frame; the
    board position is the footprint's plus that offset turned by the footprint's angle
    (counter-clockwise as seen from the top, in KiCad's y-down coordinates)."""
    import math
    root = sexp(text)
    T = _frame(root)
    out = {}
    for fp in _find(root, "footprint"):
        ref = _footprint_text(fp, "Reference")
        if not ref:
            continue
        at = _one(fp, "at")
        fx, fy = float(at[1]), float(at[2])
        a = math.radians(float(at[3]) if len(at) > 3 else 0.0)
        acc = {}
        for p in _find(fp, "pad"):
            name = str(p[1])
            if not name:
                continue
            pa = _one(p, "at")
            px, py = float(pa[1]), float(pa[2])
            x = fx + px * math.cos(a) + py * math.sin(a)
            y = fy - px * math.sin(a) + py * math.cos(a)
            acc.setdefault(name, []).append(T(x, y))
        out[ref] = {"bottom": _one(fp, "layer")[1] == "B.Cu",
                    "pads": {n: (round(sum(q[0] for q in v) / len(v), 4), round(sum(q[1] for q in v) / len(v), 4))
                             for n, v in acc.items()}}
    return out


def package_pads(pkg) -> dict:
    """{pad name: (x, y)} of an EAGLE <package> element (SMDs and through-hole pads; pads
    sharing a name give their centroid)."""
    acc = {}
    for p in list(pkg.iterfind("smd")) + list(pkg.iterfind("pad")):
        acc.setdefault(p.get("name"), []).append((float(p.get("x")), float(p.get("y"))))
    return {n: (sum(q[0] for q in v) / len(v), sum(q[1] for q in v) / len(v)) for n, v in acc.items()}


def fit_pose(local: dict, target: dict, mirror: bool) -> dict | None:
    """Where a part must go so its package pads (`local`, package frame) land on `target`
    (board positions by pad name): EAGLE places a pad at T + M(R(angle) p), M flipping x when
    mirrored. Least squares over the shared pad names (2-D Procrustes), so a footprint whose
    origin or pin-1 orientation differs from the reference board's still lands pad-for-pad.
    None when fewer than two pads are shared. The residual says whether the footprints agree."""
    import math
    names = [n for n in local if n in target]
    if len(names) < 2:
        return None
    sgn = -1.0 if mirror else 1.0
    P = [local[n] for n in names]
    Q = [(sgn * target[n][0], target[n][1]) for n in names]       # M applied to the targets
    pc = (sum(p[0] for p in P) / len(P), sum(p[1] for p in P) / len(P))
    qc = (sum(q[0] for q in Q) / len(Q), sum(q[1] for q in Q) / len(Q))
    s = c = 0.0
    for (px, py), (qx, qy) in zip(P, Q):
        px, py, qx, qy = px - pc[0], py - pc[1], qx - qc[0], qy - qc[1]
        c += px * qx + py * qy
        s += px * qy - py * qx
    a = math.atan2(s, c)
    deg = math.degrees(a) % 360
    snap = round(deg / 90) * 90 % 360
    if abs((deg - snap + 180) % 360 - 180) < 0.05:
        deg, a = float(snap), math.radians(snap)
    ca, sa = math.cos(a), math.sin(a)
    tx = qc[0] - (ca * pc[0] - sa * pc[1])
    ty = qc[1] - (sa * pc[0] + ca * pc[1])
    errs = []
    for n, (px, py) in zip(names, P):
        wx = sgn * (tx + ca * px - sa * py)
        wy = ty + sa * px + ca * py
        errs.append(math.dist((wx, wy), target[n]))
    return {"x_mm": round(sgn * tx, 4), "y_mm": round(ty, 4), "angle": round(deg, 2), "mirror": mirror,
            "pads": len(names), "worst_mm": round(max(errs), 4)}
