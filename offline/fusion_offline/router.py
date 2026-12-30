"""Single-net router: one connection at a time, laid like a person would.

A* on a grid (default 0.127 mm) over the board's real obstacles (stitch.board_obstacles:
pads by shape, other nets' traces and vias, holes, keepouts, the outline with the
edge-clearance rule). Moves are the 8 directions; a 45-degree turn costs a little,
90-degree corners are not allowed (two 45s instead), reversing is not allowed, and a
via costs a lot, so routes come out straight, octilinear and on one layer where they
can. The grid is anchored on the start pad, and the last leg is re-aimed so the trace
ends exactly on the target pad centre. Every result is checked against the exact
geometry before it is returned.

Layers use configured export copper IDs in stack order (typically 1 = top, 16 = bottom).
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import replace
from itertools import combinations
from array import array
import xml.etree.ElementTree as ET

import numpy as np
from dataclasses import dataclass, field

from .junctions import overlapping_runs
from .eagle import UnverifiedGeometry
from .route_groups import TraceProfile, trace_profiles
from .sch_plan import GROUND, SUPPLY
from .routing_budget import MAX_SEARCH_STATES, BudgetStop, RoutingBudget, RoutingJob, SearchDiagnostics, SearchProgress
from .stitch import Obstacle, _mm, board_obstacles, drill_keepouts, outline_vertices, segments_intersect
from .net_classes import _mm as rule_mm

DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
DEFAULT_HUG = .18


@dataclass
class Route:
    net: str
    legs: list = field(default_factory=list)      # [(layer, [(x, y), ...])]
    vias: list = field(default_factory=list)      # [(x, y)]
    length_mm: float = 0.0
    problems: list = field(default_factory=list)
    joined: str = ""
    conflicts: set = field(default_factory=set)   # route_all connections this route crosses
    widths: list = field(default_factory=list)    # per leg: None = the route's width, else a neck-down width
    via_drill: float = 0.3
    via_diameter: float = 0.6
    via_tented: bool = False
    via_extent: tuple = (1, 16)
    diagnostics: SearchDiagnostics | None = None
    via_diameter_override: float | None = None

    def pieces(self, width: float):
        """(layer, points, width) per leg: the neck-downs at pads carry their own width."""
        ws = self.widths or [None] * len(self.legs)
        return [(l, pts, w or width) for (l, pts), w in zip(self.legs, ws)]

    def as_dict(self) -> dict:
        ws = self.widths or [None] * len(self.legs)
        return {"net": self.net, "legs": [{"layer": l, "points": [list(p) for p in pts], **({"width": w} if w else {})}
                                          for (l, pts), w in zip(self.legs, ws)],
                "vias": [list(v) for v in self.vias], "length_mm": round(self.length_mm, 3), "ends_on": self.joined,
                "problems": self.problems, "via_drill_mm": self.via_drill,
                "via_diameter_mm": self.via_diameter, "via_tented": self.via_tented,
                "via_diameter_override_mm": self.via_diameter_override,
                "via_extent": list(self.via_extent),
                **({"diagnostics": self.diagnostics.as_dict()} if self.diagnostics else {})}


def copper_layers(root):
    from .design import parse_board_design
    return tuple(parse_board_design(root).copper_layers)


def via_layers(root, via, *, stack=None):
    layers = copper_layers(root) if stack is None else stack
    ends = tuple(int(n) for n in via.get('extent', f'{layers[0]}-{layers[-1]}').split('-'))
    if len(ends) != 2 or any(n not in layers for n in ends):
        raise ValueError('Via extent is not in the configured copper stack')
    i, j = (layers.index(n) for n in ends)
    if i >= j:
        raise ValueError('Via extent must follow copper stack order')
    return layers[i:j+1]


def _layer_ok(o: Obstacle, layer: int) -> bool:
    return o.layers is None or layer in o.layers


def _dist_field(o: Obstacle, XX, YY, checkpoint=None):
    """Distance from grid points (arrays) to an obstacle's copper (<= 0 inside), vectorised."""
    d = o.data
    if o.kind == "circle":
        return np.hypot(XX - d[0], YY - d[1]) - d[2]
    if o.kind == "rect":
        cx, cy, hw, hh, ang = d
        a = math.radians(-ang)
        dx, dy = XX - cx, YY - cy
        lx = dx * math.cos(a) - dy * math.sin(a)
        ly = dx * math.sin(a) + dy * math.cos(a)
        ox, oy = np.abs(lx) - hw, np.abs(ly) - hh
        return np.hypot(np.maximum(ox, 0), np.maximum(oy, 0)) + np.minimum(np.maximum(ox, oy), 0)
    if o.kind == 'polygon':
        points, half = d[2:]
        distance = np.full(np.shape(XX), np.inf)
        for a, b in zip(points, points[1:]+points[:1]):
            if checkpoint:
                checkpoint()
            distance = np.minimum(distance, _dist_field(Obstacle('seg', None, False, (*a, *b, 0)), XX, YY))
        distance = np.where(_in_poly(points, XX, YY, checkpoint), -distance, distance) - half
        for hole in o.trace_holes:
            if checkpoint:
                checkpoint()
            distance = np.maximum(distance, -_dist_field(hole, XX, YY, checkpoint))
        return distance
    x1, y1, x2, y2, half = d
    vx, vy = x2 - x1, y2 - y1
    L2 = vx * vx + vy * vy
    t = np.zeros_like(XX) if L2 == 0 else np.clip(((XX - x1) * vx + (YY - y1) * vy) / L2, 0.0, 1.0)
    return np.hypot(XX - (x1 + t * vx), YY - (y1 + t * vy)) - half


def _in_poly(poly, XX, YY, checkpoint=None):
    """Even-odd point-in-polygon for grid arrays."""
    inside = np.zeros(XX.shape, dtype=bool)
    for (ax, ay), (bx, by) in zip(poly, poly[1:] + poly[:1]):
        if checkpoint:
            checkpoint()
        if ay == by:
            continue
        cond = (ay > YY) != (by > YY)
        xint = ax + (YY - ay) * (bx - ax) / (by - ay)
        inside ^= cond & (XX < xint)
    return inside


class Grid:
    """The routing grid for one net and one connection: blocked cells per layer (other nets'
    copper + clearance, holes, keepouts, the board edge), via-blocked cells, and per-cell extra
    costs (connector pin fields; other nets' pours). Built with numpy over a window around the
    connection; the search reads flat Python sequences (index = i * ny + j)."""

    def __init__(self, root: ET.Element, net: str, width: float, clearance: float | None, step: float,
                 origin: tuple[float, float], layers=(1, 16), via_d: float = 0.6, window=None, cache=None,
                 soft_cost: float = 4.0, pour_cost: float = 30.0, plane_cost: float = 0.25,
                 soft_tags: set | None = None, rip_cost: float = 15.0, necks=(), neck_width: float | None = None,
                 hug: float = DEFAULT_HUG, progress: SearchProgress | None = None, via_states: int = 1,
                 via_radii=None, via_drill=None, wire_clearances=None, net_clearance=None, profiles=None,
                 guide_layers=None):
        checkpoint = self.checkpoint = progress.checkpoint if progress else None
        if not math.isfinite(step) or step <= 0:
            raise ValueError("Routing grid step must be finite and positive")
        dimension = root.iterfind("./drawing/board/plain/*[@layer='20']")
        if any(edge.tag != "wire" or float(edge.get("curve", "0")) for edge in dimension):
            raise UnverifiedGeometry("Routing requires a straight wire Dimension outline")
        obs, rules, outline = cache if cache else board_obstacles(root)
        obs = [replace(o, trace_holes=()) if o.trace_holes and o.trace_holes_for[0] != net else o for o in obs]
        self.rules, self.outline, self.net, self.step = rules, outline, net, step
        self.clear = max(clearance or 0.0, _mm(rules.get("mdWireWire"), 0.2 if clearance is None else 0.0))
        self.edge = _mm(rules.get("mdCopperDimension"), 0.3)
        self.gaps = {kind: max(self.clear, rule_mm(rules.get("md" + kind)) or 0.0)
                     for kind in ("WirePad", "WireSmd", "WireVia", "PadVia", "SmdVia", "ViaVia")}
        if "mdSmdVia" not in rules:
            self.gaps["SmdVia"] = self.gaps["PadVia"]
        if "mdWireSmd" not in rules:
            self.gaps["WireSmd"] = self.gaps["WirePad"]
        if "mdViaVia" not in rules:
            self.gaps["ViaVia"] = self.gaps["WireVia"]
        self.class_gaps = _class_gaps(root, net)
        for kind, distance in (wire_clearances or {}).items():
            self.gaps[kind] = max(self.gaps[kind], distance)
        for other, distance in (net_clearance or {}).items():
            self.class_gaps[other] = max(self.class_gaps.get(other, 0), distance)
        self.half = width / 2
        # neck-down: within each neck circle (cx, cy, r) around a pad the trace may narrow to neck_width
        self.necks = [n for n in necks if neck_width and neck_width < width]
        self.half_n = (neck_width / 2) if self.necks else self.half
        self.via_r = via_d / 2
        self.via_radii = via_radii or {}
        xs = [v for s in outline for v in (s[0], s[2])] or [0, 100]
        ys = [v for s in outline for v in (s[1], s[3])] or [0, 100]
        if window:                         # only the area around the connection (much faster)
            wx0, wy0, wx1, wy1 = window
            xs = [max(min(xs), wx0), min(max(xs), wx1)]
            ys = [max(min(ys), wy0), min(max(ys), wy1)]
        ox, oy = origin
        self.x0 = ox - math.floor((ox - min(xs)) / step) * step
        self.y0 = oy - math.floor((oy - min(ys)) / step) * step
        self.nx = int((max(xs) - self.x0) / step) + 1
        self.ny = int((max(ys) - self.y0) / step) + 1
        if checkpoint:
            checkpoint()
        if self.nx <= 0 or self.ny <= 0:
            raise ValueError("Routing window does not contain a grid cell")
        if self.nx * self.ny * len(layers) * 8 * via_states > MAX_SEARCH_STATES:
            raise ValueError(f"Routing search state space exceeds {MAX_SEARCH_STATES:,} states")
        bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)
        self.outside = lambda x, y: x < bx0 - 1e-6 or x > bx1 + 1e-6 or y < by0 - 1e-6 or y > by1 + 1e-6
        self.layers = layers
        reach = max(3, max(self.half, self.via_r) + max(*self.gaps.values(), *self.class_gaps.values()))
        near = lambda o: _obs_near(o, bx0 - reach, by0 - reach, bx1 + reach, by1 + reach)
        others = [o for o in obs if o.net != net and near(o)]
        # traces route_all laid may be crossed at a cost (they get ripped up and re-routed)
        st = soft_tags or set()
        self.ripable = [o for o in others if o.tag and o.tag in st]
        self.other = [o for o in others if not (o.tag and o.tag in st)]
        self.own = [o for o in obs if o.net == net and near(o)]
        if checkpoint:
            checkpoint()
            progress.blockers = _candidate_blockers(self.other, (bx0, by0, bx1, by1), layers, checkpoint, via_states > 1)
        self.X = self.x0 + np.arange(self.nx) * step
        self.Y = self.y0 + np.arange(self.ny) * step
        XX, YY = np.meshgrid(self.X, self.Y, indexing="ij")
        # board edge: copper keeps the edge-clearance rule from the outline
        self.outline_polygon = []
        if outline:
            poly = (outline_vertices(outline, checkpoint=checkpoint) if len(outline) >= 3
                    else [(s[0], s[1]) for s in outline])
            self.outline_polygon = poly
            inside = _in_poly(poly, XX, YY, checkpoint) if len(poly) >= 3 else np.ones(XX.shape, bool)
            edist = np.full(XX.shape, np.inf)
            for s in outline:
                if checkpoint:
                    checkpoint()
                edist = np.minimum(edist, _dist_field(Obstacle("seg", None, False, (s[0], s[1], s[2], s[3], 0.0)), XX, YY))
        else:
            inside, edist = np.ones(XX.shape, bool), np.full(XX.shape, np.inf)
        blocked = {}
        for l in layers:
            b = ~inside | (edist < self.edge + self.half)
            for o in self.other:
                if _layer_ok(o, l):
                    self._mark(b, o, self.half + self.trace_gap(o))
            if self.necks:
                bn = ~inside | (edist < self.edge + self.half_n)
                for o in self.other:
                    if _layer_ok(o, l):
                        self._mark(bn, o, self.half_n + self.trace_gap(o))
                b = np.where(self._neck_mask(XX, YY), bn, b)
            blocked[l] = b
        vb = ~inside | (edist < self.edge + self.via_r)
        for o in self.other:
            self._mark(vb, o, self.via_radius(o) + G_via_clear(self, o))
        for o in self.own:                       # no via in the net's own pads
            if o.is_pad:
                self._mark(vb, o, self.via_radius(o) + G_via_clear(self, o))
        self.drill_gap = rule_mm(rules.get("mdDrill")) or 0.0
        self.drills = []
        if via_drill is not None:
            for hole in drill_keepouts(root, rules, via_drill, checkpoint=checkpoint):
                if checkpoint:
                    checkpoint()
                if _obs_near(hole, bx0, by0, bx1, by1):
                    self.drills.append(hole)
                    self._mark(vb, hole, 0.0)
        for l in layers:
            vb |= blocked[l]
        # extra cost per cell entered: through-hole pin fields, other nets' pours on that layer
        cost = {l: np.zeros(XX.shape) for l in layers}
        for _ref, (cx0, cy0, cx1, cy1) in _tht_bodies(root):
            if checkpoint:
                checkpoint()
            m = (XX >= cx0) & (XX <= cx1) & (YY >= cy0) & (YY <= cy1)
            for l in layers:
                cost[l][m] += soft_cost
        for o in self.ripable:
            for l in layers:
                if _layer_ok(o, l):
                    m = np.zeros(XX.shape, bool)
                    self._mark(m, o, self.half + self.trace_gap(o))
                    cost[l][m] += rip_cost
        self._trace_preferences(cost, profiles if profiles is not None else trace_profiles(root), hug,
                                guide_layers or layers)
        self._plan_pours(root, XX, YY, cost, vb, plane_cost, pour_cost)
        self.blocked = blocked
        self.via_blocked = vb
        self._cost = cost

    def _trace_preferences(self, cost, profiles, hug, guide_layers):
        """Prefer the closest legal lane only for compatible members of a group.

        Charge for proximity independently of the lane reward, so another
        neighbour on the far side of the lane can outweigh it. Keep these costs
        in smoothing too, or the final shortcut erases the chosen spacing.
        """
        own = profiles.get(self.net, TraceProfile())
        bands = {}
        avoid = {}
        for o in self.other + self.ripable:
            if o.kind != "seg" or o.is_pad or o.net not in profiles:
                continue
            other = profiles[o.net]
            related = own.group and own.group == other.group
            guard = own.sensitive or other.sensitive or own.power != other.power
            if guard and related and own.group[0] == "pair":
                continue  # Leave coupled spacing to the dedicated pair planner.
            if not guard and (not related or own.power or hug <= 0):
                continue
            for layer in self.layers:
                if not _layer_ok(o, layer):
                    continue
                gap = self.half + self.trace_gap(o)
                if guard:
                    if layer not in avoid:
                        avoid[layer] = np.zeros(cost[layer].shape, bool)
                    self._mark(avoid[layer], o, gap + max(.4, 2 * min(self.half, o.data[4])))
                elif layer in guide_layers:
                    if layer not in bands:
                        bands[layer] = np.zeros(cost[layer].shape, bool)
                    self._band(bands[layer], o, gap)
        for layer, mask in avoid.items():
            cost[layer][mask] += .4
            if layer in bands:
                bands[layer] &= ~mask
        self.guides = {layer: mask.tobytes() for layer, mask in bands.items() if mask.any()}
        if self.guides:
            # Nonnegative costs keep the octile distance a lower bound.
            for layer, values in cost.items():
                if layer in bands:
                    values[~bands[layer]] += hug
                else:
                    values += hug

    def _plan_pours(self, root, xx, yy, cost, via_blocked, plane_cost, pour_cost):
        """Use the full physical stack for reference coverage, even on a restricted route.

        A polygon is planning intent only. Never join a route to an assumed fill.
        """
        from .pour_clearance import fills

        pours = []
        cutouts = {}
        for signal in root.iterfind("./drawing/board/signals/signal"):
            for polygon in signal.iterfind("polygon"):
                layer = int(polygon.attrib["layer"])
                ring = [(float(v.attrib["x"]), float(v.attrib["y"])) for v in polygon.iterfind("vertex")]
                if polygon.get("pour") == "cutout":
                    cutouts.setdefault(layer, []).append(ring)
                else:
                    pours.append((signal.get("name"), layer, [ring], float(polygon.get("width", 0)) / 2,
                                  polygon.get("pour", "solid") == "solid"))
        for fill in fills(root):
            pours.append((fill["net"], fill["layer"], fill["rings"], 0, not fill.get("curved")))
        if not pours:
            return
        stack = copper_layers(root)
        ground = {}
        for name, layer, rings, half, solid in pours:
            if layer not in stack or name == self.net:
                continue
            holes = rings[1:] + cutouts.get(layer, [])
            mask = _in_poly(rings[0], xx, yy, self.checkpoint)
            for hole in holes:
                mask &= ~_in_poly(hole, xx, yy, self.checkpoint)
            is_ground = GROUND.match(name)
            if is_ground and solid:
                if layer not in ground:
                    ground[layer] = mask
                else:
                    ground[layer] |= mask
            inner = layer in stack[1:-1]
            if not is_ground and not inner:
                # Protect the full barrel land at the outside edge and inside cutouts.
                via_blocked |= mask
                gap = max(self.gaps["WireVia"], self.class_gaps.get(name, 0))
                for ring in [rings[0], *holes]:
                    for a, b in zip(ring, ring[1:] + ring[:1]):
                        edge = Obstacle("seg", name, False, (*a, *b, half))
                        self._mark(via_blocked, edge, self.via_radii.get(layer, self.via_r) + gap)
            if layer in cost:
                # Avoid splitting a buried plane for a small saving in signal length.
                penalty = plane_cost * (4 if inner else 1) if is_ground else pour_cost
                cost[layer][mask] += penalty
        if not ground or GROUND.match(self.net) or SUPPLY.match(self.net):
            return
        for layer in cost:
            i = stack.index(layer)
            adjacent = [ground[n] for n in stack[max(0, i - 1):i + 2] if n != layer and n in ground]
            if adjacent:
                # Penalize gaps locally. A nearby ground island elsewhere on the board
                # should not make this entire layer a preferred signal layer.
                cost[layer][~np.logical_or.reduce(adjacent)] += plane_cost
            else:
                cost[layer] += plane_cost

    def trace_gap(self, obstacle):
        if obstacle.is_pad:
            kind = "WireSmd" if obstacle.layers else "WirePad"
        else:
            kind = "WireVia" if obstacle.is_via else "WireWire"
        return max(self.gaps.get(kind, self.clear), self.class_gaps.get(obstacle.net, 0))

    def via_radius(self, obstacle):
        if not obstacle.layers:
            return self.via_r
        return max((self.via_radii.get(layer, self.via_r) for layer in obstacle.layers), default=self.via_r)

    def _band(self, grid, o: Obstacle, gap: float):
        """Mark the nearest traversable lane beside a trace."""
        if self.checkpoint:
            self.checkpoint()
        x1, y1, x2, y2, h = o.data
        # A diagonal step also needs both adjacent axial cells clear.
        # Allow two diagonal rows (each step / sqrt(2) apart) for the guide.
        width = self.step * (SQ2 if x1 != x2 and y1 != y2 else 1) + 1e-6
        m = gap + width + h
        i0, j0 = self.ij(min(x1, x2) - m, min(y1, y2) - m)
        i1, j1 = self.ij(max(x1, x2) + m, max(y1, y2) + m)
        i0, j0, i1, j1 = max(i0, 0), max(j0, 0), min(i1, self.nx - 1), min(j1, self.ny - 1)
        if i1 < i0 or j1 < j0:
            return
        XX, YY = np.meshgrid(self.X[i0:i1 + 1], self.Y[j0:j1 + 1], indexing="ij")
        d = _dist_field(o, XX, YY)
        grid[i0:i1 + 1, j0:j1 + 1] |= (d >= gap - 1e-6) & (d <= gap + width)

    def _neck_mask(self, XX, YY):
        m = np.zeros(np.shape(XX), bool)
        for cx, cy, r in self.necks:
            m |= np.hypot(XX - cx, YY - cy) <= r
        return m

    def half_at(self, xs, ys):
        """Trace half-width at sample points (narrower inside the neck circles)."""
        if not self.necks:
            return self.half
        return np.where(self._neck_mask(xs, ys), self.half_n, self.half)

    def freeze(self):
        """Flat read-only views for the search."""
        self.B = {l: self.blocked[l].ravel().tobytes() for l in self.layers}
        self.VB = self.via_blocked.ravel().tobytes()
        self.C = {l: self._cost[l].ravel().tolist() for l in self.layers}

    def xy(self, i, j):
        return (round(self.x0 + i * self.step, 4), round(self.y0 + j * self.step, 4))

    def ij(self, x, y):
        return (int(round((x - self.x0) / self.step)), int(round((y - self.y0) / self.step)))

    def _mark(self, grid, o: Obstacle, margin: float):
        if self.checkpoint:
            self.checkpoint()
        bx0, by0, bx1, by1 = o.bounds
        i0, j0 = self.ij(bx0 - margin, by0 - margin)
        i1, j1 = self.ij(bx1 + margin, by1 + margin)
        i0, j0, i1, j1 = max(i0, 0), max(j0, 0), min(i1, self.nx - 1), min(j1, self.ny - 1)
        if i1 < i0 or j1 < j0:
            return
        XX, YY = np.meshgrid(self.X[i0:i1 + 1], self.Y[j0:j1 + 1], indexing="ij")
        grid[i0:i1 + 1, j0:j1 + 1] |= _dist_field(o, XX, YY, self.checkpoint) < margin - 1e-6

    def free(self, i, j, layer):
        return 0 <= i < self.nx and 0 <= j < self.ny and not self.blocked[layer][i, j]


def _class_gaps(root, net):
    """Class-pair clearances can be declared by either class."""
    board = root.find("./drawing/board")
    classes = {s.get("name"): s.get("class", "0") for s in board.iterfind("./signals/signal")}
    own = classes.get(net, "0")
    gaps = {}
    for row in board.iterfind("./classes/class"):
        for gap in row.iterfind("clearance"):
            a, b = row.get("number"), gap.get("class")
            if own in (a, b):
                other = b if a == own else a
                gaps[other] = max(gaps.get(other, 0), rule_mm(gap.get("value")) or 0)
    return {name: gaps[n] for name, n in classes.items() if n in gaps and name != net}


def _tht_bodies(root):
    from .stitch import part_bodies
    board = root.find("./drawing/board")
    pkgs = {(lib.get("name"), pk.get("name")): pk for lib in board.iterfind("./libraries/library")
            for pk in lib.iterfind("./packages/package")}
    tht = {el.get("name") for el in board.iterfind("./elements/element")
           if (pk := pkgs.get((el.get("library"), el.get("package")))) is not None and len(pk.findall("pad")) >= 4}
    return [(r, b) for r, b in part_bodies(root, margin=0.0) if r in tht]


def G_via_clear(G, o: Obstacle) -> float:
    if o.is_pad:
        kind = "SmdVia" if o.layers else "PadVia"
    else:
        kind = "ViaVia" if o.is_via else "WireVia"
    return max(G.gaps[kind], G.class_gaps.get(o.net, 0))


def route_minimums(board, class_number, rules):
    net_class = next((row for row in board.findall("./classes/class") if row.get("number") == class_number), None)
    return tuple(max(rule_mm(rules.get(param)) or 0.0,
                     (rule_mm(net_class.get(field)) or 0.0) if net_class is not None else 0.0)
                 for param, field in (("msWidth", "width"), ("msDrill", "drill")))


def routing_drill(width, minimum=0.0):
    """Half the trunk width, rounded up to a 0.05 mm drill, with a 0.30 mm floor.

    This geometric default does not establish the current capacity of a barrel.
    """
    return max(.3, minimum, math.ceil(width * 10 - 1e-9) / 20)


def _drill_for_land(rules, drill, minimum_land, inner):
    """Find the first Auto drill that meets a copper minimum across the stack."""
    from .annular import copper

    if min(copper(rules, "Via", drill, 0, inner).values()) >= minimum_land:
        return drill
    # Restring is monotonic. At the upper bound the hole alone has the requested diameter.
    lo, hi = math.ceil(drill * 20), math.ceil(minimum_land * 20)
    while lo < hi:
        mid = (lo + hi) // 2
        if min(copper(rules, "Via", mid / 20, 0, inner).values()) >= minimum_land:
            hi = mid
        else:
            lo = mid + 1
    return lo / 20


def _obs_near(o: Obstacle, x0, y0, x1, y1) -> bool:
    a, b, c, d = o.bounds
    return not (c < x0 or a > x1 or d < y0 or b > y1)


def _seg_dist(x, y, s):
    x1, y1, x2, y2 = s
    vx, vy = x2 - x1, y2 - y1
    L2 = vx * vx + vy * vy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((x - x1) * vx + (y - y1) * vy) / L2))
    return math.hypot(x - (x1 + t * vx), y - (y1 + t * vy))


def _candidate_blockers(obstacles, window, layers, checkpoint, vias):
    groups = {}
    for o in obstacles:
        checkpoint()
        if not _obs_near(o, *window) or not (any(_layer_ok(o, l) for l in layers)
                                            or (vias and o.restrict_layer == 43)):
            continue
        kind = ("keepout" if o.restrict_layer is not None else "hole" if o.is_npth else
                "pad" if o.is_pad else "wire" if o.kind == "seg" else "via")
        key = (kind, o.net or "", o.source_ref or "")
        groups[key] = groups.get(key, 0) + 1
    return tuple({"type": kind, "net": net or None, "reference": ref or None, "count": count}
                 for (kind, net, ref), count in sorted(groups.items()))


SQ2 = math.sqrt(2)


def route(root: ET.Element, net: str, start: tuple[float, float], start_layers: tuple,
          goal: tuple[float, float], goal_layers: tuple, width: float = 0.25, clearance: float | None = None,
          prefer_layer: int | None = None, vias: bool = True, via_drill: float | None = None, via_d: float | None = None,
          step: float = 0.127, turn_cost: float = 0.6, via_cost: float | None = None, layer_cost: float = 0.15,
          max_nodes: int = 2_000_000, join_existing: bool = False, margin_mm: float | None = None,
          soft_cost: float = 4.0, tap_exclude: set | None = None, pour_cost: float = 30.0,
          plane_cost: float = 0.25, cache=None, h_weight: float = 1.0, soft_tags: set | None = None,
          rip_cost: float = 15.0, neck_width: float | None = None, neck_len: float = 1.5, hug: float = DEFAULT_HUG,
          layers: tuple | None = None, via_spans: list | None = None, *,
          budget: RoutingBudget | None = None, max_vias_per_connection: int | None = None,
          clock=None, _progress: SearchProgress | None = None, _prepare=None, min_width_mm=0.0,
          auto_via_diameter: bool = True, wire_clearances: dict | None = None,
          net_clearance: dict | None = None, profiles=None, min_drill_mm=0.0, min_diameter_mm=0.0) -> Route:
    """Route `net` from pad centre `start` (on any of start_layers) to pad centre `goal`, or
    (join_existing) to whichever is nearer: the goal pad or any trace the net already has, which
    it taps where it meets it (Fusion connects a trace ending part-way along another, verified
    on 2705.1.15). Costs per grid step: 1 (or sqrt 2) of length, a 45-degree turn, an extra cost
    inside through-hole pin fields (soft_cost), inside another net's power pour (pour_cost) or
    ground plane (plane_cost) on that layer. The default via cost is at least eight
    steps or 2.5 mm of travel, whichever is greater.

    A wide trace can neck down within neck_len of a narrow pad when full width lacks
    clearance. The board, class and policy minima still apply to the escape.
    wire_clearances raises individual WirePad, WireSmd or WireVia minima.
    net_clearance supplies additional separation by obstacle net."""
    progress = _progress
    if progress is None and budget is None and max_vias_per_connection is not None:
        budget = RoutingBudget(max_vias_per_connection=max_vias_per_connection)
    if progress is None and budget is not None:
        job = RoutingJob(budget) if clock is None else RoutingJob(budget, clock)
        progress = SearchProgress(job, budget.max_vias_per_connection)
    try:
        if progress is not None:
            if type(max_nodes) is not int or max_nodes <= 0:
                raise ValueError("max_nodes must be a positive integer")
            progress.begin(max_nodes)
            if max_vias_per_connection is not None:
                if type(max_vias_per_connection) is not int or max_vias_per_connection <= 0:
                    raise ValueError("max_vias_per_connection must be a positive integer")
                progress.via_limit = min(progress.via_limit, max_vias_per_connection)
            if _prepare is not None:
                start, start_layers, goal, goal_layers, tap_exclude = _prepare(progress.checkpoint)
        result = _route(root, net, start, start_layers, goal, goal_layers, width, clearance,
                        prefer_layer, vias, via_drill, via_d, step, turn_cost, via_cost, layer_cost,
                        max_nodes, join_existing, margin_mm, soft_cost, tap_exclude, pour_cost, plane_cost,
                        cache, h_weight, soft_tags, rip_cost, neck_width, neck_len, hug, layers, via_spans, progress,
                        min_width_mm=min_width_mm, auto_via_diameter=auto_via_diameter,
                        wire_clearances=wire_clearances, net_clearance=net_clearance, profiles=profiles,
                        min_drill_mm=min_drill_mm, min_diameter_mm=min_diameter_mm)
        if progress is not None:
            progress.checkpoint()
            termination = ("routed" if result.legs and not result.problems else
                           "max_vias" if progress.via_pruned and not result.legs else "no_path")
            result.diagnostics = progress.finish(termination, len(result.vias) if termination == "routed" else None)
        return result
    except (BudgetStop, ValueError, KeyError, OverflowError) as error:
        if progress is None:
            raise
        termination = error.termination if isinstance(error, BudgetStop) else "unsupported_geometry"
        return Route(net, problems=[str(error)], diagnostics=progress.finish(termination))


def _route(root: ET.Element, net: str, start: tuple[float, float], start_layers: tuple,
          goal: tuple[float, float], goal_layers: tuple, width: float = 0.25, clearance: float | None = None,
          prefer_layer: int | None = None, vias: bool = True, via_drill: float | None = None, via_d: float | None = None,
          step: float = 0.127, turn_cost: float = 0.6, via_cost: float | None = None, layer_cost: float = 0.15,
          max_nodes: int = 2_000_000, join_existing: bool = False, margin_mm: float | None = None,
          soft_cost: float = 4.0, tap_exclude: set | None = None, pour_cost: float = 30.0,
          plane_cost: float = 0.25, cache=None, h_weight: float = 1.0, soft_tags: set | None = None,
          rip_cost: float = 15.0, neck_width: float | None = None, neck_len: float = 1.5, hug: float = DEFAULT_HUG,
          layers: tuple | None = None, via_spans: list | None = None, progress: SearchProgress | None = None,
          *, min_width_mm=0.0, auto_via_diameter=True, _fine_origin=None,
          wire_clearances=None, net_clearance=None, profiles=None, min_drill_mm=0.0, min_diameter_mm=0.0) -> Route:
    checkpoint = progress.checkpoint if progress else None
    if checkpoint:
        checkpoint()
    if (not math.isfinite(step) or step <= 0 or
            not all(math.isfinite(v) for v in (*start, *goal)) or
            (margin_mm is not None and (not math.isfinite(margin_mm) or margin_mm < 0))):
        raise ValueError("Invalid routing coordinates, grid step, or window margin")
    stack = copper_layers(root)
    if via_spans is not None and vias:
        if not via_spans:
            vias = False
        elif any(tuple(span) != (stack[0], stack[-1]) for span in via_spans):
            raise ValueError('Unsupported via span/technology; only full-stack through vias can be routed')
    layers = tuple(layers) if layers is not None else stack
    if (not layers or len(set(layers)) != len(layers)
            or any(l not in stack or (progress and type(l) is not int) for l in layers)):
        raise ValueError('Routing layers must be unique configured copper layers')
    if prefer_layer is not None and prefer_layer not in layers:
        raise ValueError('Preferred layer is not allowed for this route')
    if checkpoint:
        layers = tuple(l for l in stack if l in layers)
        progress.layers = layers
        start_layers = tuple(l for l in layers if l in start_layers)
    else:
        start_layers = tuple(l for l in start_layers if l in layers)
    goal_layers = tuple(l for l in goal_layers if l in layers)
    if not start_layers or not goal_layers:
        return Route(net, problems=['Endpoint inaccessible on allowed routing layers'])
    span = math.dist(start, goal)
    shared_grid = _fine_origin is not None or step == .127
    if span > 40 and step < 0.25 and _fine_origin is None:  # long runs: keep the search small
        step = 0.254
    if via_cost is None:
        via_cost = max(8.0, 2.5 / step)
    m = margin_mm if margin_mm is not None else max(6.0, 0.6 * span)
    window = (min(start[0], goal[0]) - m, min(start[1], goal[1]) - m, max(start[0], goal[0]) + m, max(start[1], goal[1]) + m)
    if checkpoint:
        checkpoint()
    obs_all = cache if cache else board_obstacles(root, checkpoint=checkpoint)
    if checkpoint:
        checkpoint()
        progress.step = step
    scope = (net, tuple(sorted((tuple(start), tuple(goal)))))
    obs_all = ([replace(o, trace_holes=()) if o.trace_holes and o.trace_holes_for != scope else o
                for o in obs_all[0]], obs_all[1], obs_all[2])
    from . import annular
    rules = obs_all[1]
    board = root.find('./drawing/board')
    signal = next((s for s in board.findall('./signals/signal') if s.get('name') == net), None)
    net_class = signal.get('class', '0') if signal is not None else '0'
    minimum_width, minimum_drill = route_minimums(board, net_class, rules)
    minimum_width = max(minimum_width, min_width_mm)
    requested_width = width
    width = max(width, minimum_width)
    minimum_drill = max(minimum_drill, min_drill_mm)
    inner = len(stack) > 2
    if via_drill is None:
        via_drill = routing_drill(width, minimum_drill)
        if min_diameter_mm and via_d is None and auto_via_diameter:
            via_drill = _drill_for_land(rules, via_drill, min_diameter_mm, inner)
    if not math.isfinite(via_drill) or via_drill <= 0 or (vias and via_drill < minimum_drill - 1e-6):
        raise ValueError(f'via drill must be positive and at least {minimum_drill:g} mm under the board rules')
    if via_d is not None or not auto_via_diameter:
        minimum_diameter = max(min_diameter_mm, annular.required_diameter(via_drill),
                               annular.copper(rules, 'Via', via_drill, 0, False)['outer'])
        via_d = max(.6, minimum_diameter) if via_d is None else via_d
        if not math.isfinite(via_d) or via_d <= 0 or (vias and via_d < minimum_diameter - 1e-6):
            raise ValueError(f'via diameter must be at least {minimum_diameter:g} mm under the board rules')
    necks, nw = [], neck_width
    for p in (start, goal):
        short = _pad_short_side(obs_all[0], net, p, checkpoint)
        if short and short < width and neck_len > 0:
            necks.append((p[0], p[1], neck_len + short / 2))
            nw = max(minimum_width, min(nw or short, short))
    via_limit = progress.via_limit if progress and vias and len(layers) > 1 else None
    via_states = (via_limit + 1) if via_limit is not None else 1
    diameters = annular.copper(rules, 'Via', via_drill, via_d or 0, inner)
    if vias and min(diameters.values()) < min_diameter_mm - 1e-6:
        raise ValueError(f"via diameter must reach {min_diameter_mm:g} mm on every copper layer")
    via_radii = {layer: diameters['inner' if layer in stack[1:-1] else 'outer'] / 2 for layer in stack}
    effective_diameter = max(diameters.values())
    # Use one lattice across nets. Pads, pre-routed endpoints and taps remain exact.
    origin = start
    if shared_grid:
        from .part_placement import placement_grid
        origin = _fine_origin or placement_grid(root)[1]
    # Avoid a round trip through another layer just to follow a bus.
    common = tuple(l for l in layers if l in start_layers and l in goal_layers)
    G = Grid(root, net, width, clearance, step, origin, layers=layers, via_d=effective_diameter, window=window, cache=obs_all,
             soft_cost=soft_cost, pour_cost=pour_cost, plane_cost=plane_cost, soft_tags=soft_tags, rip_cost=rip_cost,
             necks=necks, neck_width=nw, hug=hug, progress=progress, via_states=via_states,
             via_radii=via_radii, via_drill=via_drill if vias and len(layers) > 1 else None,
             wire_clearances=wire_clearances, net_clearance=net_clearance, profiles=profiles, guide_layers=common)
    si, sj = G.ij(*start)
    gi, gj = G.ij(*goal)
    r = Route(net, via_drill=via_drill, via_diameter=diameters['outer'] if via_d is None else via_d,
              via_extent=(stack[0], stack[-1]),
              via_tented=via_drill < _mm(rules.get('mlViaStopLimit'), 0.0) - 1e-9,
              via_diameter_override=via_d)
    ny, nx = G.ny, G.nx
    if checkpoint:
        checkpoint()
        if not (0 <= si < nx and 0 <= sj < ny and 0 <= gi < nx and 0 <= gj < ny):
            raise ValueError("Routing endpoint is outside the routing grid")
    for (pi, pj) in ((si, sj), (gi, gj)):  # the start/goal pad cells are free even if a neighbour's clearance reaches them
        if 0 <= pi < nx and 0 <= pj < ny:
            for l in G.layers:
                G.blocked[l][pi, pj] = False
    ex = tap_exclude or set()
    key = lambda p: (round(p[0], 3), round(p[1], 3))
    taps = [t for t in (_net_traces(root, net) if join_existing else [])
            if not (G.outside(*t[1]) and G.outside(*t[2]))
            and (key(t[1]), key(t[2])) not in ex and (key(t[2]), key(t[1])) not in ex
            and (t[0], key(t[1]), key(t[2])) not in ex and (t[0], key(t[2]), key(t[1])) not in ex]
    # heuristic: octile distance (in steps) to the nearest target (goal or sampled taps), precomputed
    tgt = [(gi, gj)]
    for l, a, b in taps:
        n_ = max(1, int(math.dist(a, b) / (2 * step)))
        for k in range(n_ + 1):
            if checkpoint and k % 64 == 0:
                checkpoint()
            tgt.append(G.ij(a[0] + (b[0] - a[0]) * k / n_, a[1] + (b[1] - a[1]) * k / n_))
    II, JJ = np.meshgrid(np.arange(nx), np.arange(ny), indexing="ij")
    H = np.full((nx, ny), np.inf)
    targets = set(tgt)
    for ti, tj in (sorted(targets) if checkpoint else targets):
        if checkpoint:
            checkpoint()
        dx, dy = np.abs(II - ti), np.abs(JJ - tj)
        H = np.minimum(H, np.maximum(dx, dy) + (SQ2 - 1) * np.minimum(dx, dy))
    H = (H * h_weight).ravel().tolist()      # weighted A*: > 1 searches far less for a slightly longer path
    # cells where the route may end on one of the net's own traces (same layer)
    tol = step * 0.55
    tapmask = {}
    if taps:
        XX, YY = np.meshgrid(G.X, G.Y, indexing="ij")
        for l in G.layers:
            mm = np.zeros((nx, ny), bool)
            for tl, a, b in taps:
                if checkpoint:
                    checkpoint()
                if tl == l:
                    mm |= _dist_field(Obstacle("seg", None, False, (a[0], a[1], b[0], b[1], 0.0)), XX, YY) <= tol
            tapmask[l] = mm.ravel().tobytes()
    if checkpoint:
        checkpoint()
    G.freeze()
    B, VB, C = G.B, G.VB, G.C
    lidx = {l: k for k, l in enumerate(G.layers)}
    L = list(G.layers)
    gidx = gi * ny + gj
    goal_set = set(goal_layers)
    steps = [(di, dj, di * ny + dj, SQ2 if di and dj else 1.0) for di, dj in DIRS]
    pref_mult = {l: (1 + (layer_cost if prefer_layer and l != prefer_layer else 0)) for l in L}
    args = (nx, ny, B, VB, C, H, L, lidx, start_layers, si * ny + sj, gidx, goal_set, tapmask, steps,
            pref_mult, turn_cost, via_cost, vias, max_nodes)
    # fast pass: one state per cell and layer (the direction lives in the parent); a tight spot it
    # cannot solve gets the exact search with the direction in the state
    found = _search(*args, full=False, progress=progress, via_limit=via_limit, guides=G.guides)
    if _fine_origin is not None and not found[0]:
        return r
    # A slot between grid lines can be completely invisible to the first search.
    # Probe only a narrow window on common layers, before spending the remaining
    # budget on a directional search or accepting a double layer change.
    def refine():
        if not (shared_grid and _fine_origin is None and progress and common and not soft_tags):
            return None
        remaining = progress.attempt_node_end - progress.expanded_nodes
        margin = min(1.5, m)
        cells = math.prod(math.ceil((abs(a - b) + 2 * margin) / .05) + 2 for a, b in zip(start, goal))
        if remaining > 1024 and cells * len(common) * 8 <= MAX_SEARCH_STATES:
            saved = (progress.attempt_node_end, progress.layers, progress.blockers, progress.step,
                     progress.closest_squared, progress.via_pruned)
            progress.attempt_node_end = progress.expanded_nodes + min(50000, remaining // 2)
            progress.closest_squared = None
            finer = None
            try:
                finer = _route(root, net, start, common, goal, common, requested_width, clearance,
                               prefer_layer if prefer_layer in common else None, False, via_drill, via_d,
                               .05, turn_cost, via_cost, layer_cost, max_nodes, join_existing, margin,
                               soft_cost, tap_exclude, pour_cost, plane_cost, obs_all, h_weight,
                               None, rip_cost, neck_width, neck_len, hug, common, (), progress,
                               min_width_mm=min_width_mm, auto_via_diameter=auto_via_diameter,
                               wire_clearances=wire_clearances, net_clearance=net_clearance,
                               profiles=profiles,
                               _fine_origin=_channel_origin(G, common, start, goal, origin, .05))
            except BudgetStop as exc:
                if exc.termination != "node_limit":
                    raise
            finally:
                (progress.attempt_node_end, progress.layers, progress.blockers, progress.step,
                 progress.closest_squared, progress.via_pruned) = saved
            if finer and finer.legs and not finer.problems:
                if not found[0] or finer.length_mm <= (len(found[0]) + 2 * via_cost) * step:
                    progress.closest_squared = 0
                    return finer

    probe_first = not found[0] or any(a[1] != b[1] for a, b in zip(found[0], found[0][1:]))
    if probe_first and (finer := refine()):
        return finer
    if found[0] is None:
        if progress is not None and progress.expanded_nodes >= progress.attempt_node_end:
            raise BudgetStop("node_limit", "Routing attempt node limit reached")
        found = _search(*args, full=True, progress=progress, via_limit=via_limit)
    path, end_tap_cell, n, limited = found
    if path is None:
        detail = " (search limit)" if limited else " (via limit)" if progress and progress.via_pruned else ""
        r.problems.append("no route found" + detail)
        return r
    if checkpoint:
        checkpoint()
    cells = [(idx // ny, idx % ny, L[li]) for idx, li in path]
    legs, cur, cur_l = [], [], cells[0][2]
    for k, (i, j, l) in enumerate(cells):
        if checkpoint and k % 64 == 0:
            checkpoint()
        if l != cur_l:
            legs.append((cur_l, cur))
            r.vias.append(G.xy(i, j))
            cur, cur_l = [], l
        p = G.xy(i, j)
        if not cur or cur[-1] != p:
            cur.append(p)
    legs.append((cur_l, cur))
    legs = [(l, _corners(pts, checkpoint)) for l, pts in legs]
    straight = legs[0][1] if len(legs) == 1 and len(legs[0][1]) == 2 else None
    end_tap = None
    if end_tap_cell is not None:
        x, y = G.xy(*divmod(end_tap_cell, ny))
        l_end = legs[-1][0]
        end_tap = [(a, b) for tl, a, b in taps if tl == l_end and _seg_dist(x, y, (a[0], a[1], b[0], b[1])) <= tol + 1e-6] or None
    l_last, pts = legs[-1]
    legs[-1] = (l_last, _land(pts, end_tap, step) if end_tap else _aim(pts, goal))
    r.joined = "existing trace" if end_tap else "pad"
    if legs[0][1]:
        first_layer, first = legs[0]
        if len(first) >= 3 and first[0] != start:
            first = _aim(first[::-1], start)[::-1]
        else:
            first = [start] + first[1:]
        legs[0] = (first_layer, first)
    if shared_grid and straight and not end_tap:
        # The nearest grid points can lie *behind* the exact pad centres.
        # Enter a straight lane from the inside at 45 degrees at both ends.
        for axis in (0, 1):
            if straight[0][axis] == straight[1][axis]:
                legs = [(l_last, _enter_lane(start, goal, axis, straight[0][axis]))]
                break
    legs = [(l, _smooth(G, l, p)) for l, p in legs]
    legs = [(l, p) for l, p in legs if len(p) >= 2]

    def finish(path):
        r.legs, r.widths = _split_necks(G, path)
        if width != requested_width:
            r.widths = [size or width for size in (r.widths or [None] * len(r.legs))]
        r.length_mm = sum(math.dist(a, b) for _, p in r.legs for a, b in zip(p, p[1:]))
        r.problems = check_route(G, r)

    finish(legs)
    if r.problems and shared_grid and not G.ripable:
        # Keep the endpoints fixed even when the final pad approach loses clearance.
        adjusted = [(layer, _shift_blocked_run(G, layer, pts)) for layer, pts in legs]
        if adjusted != legs:
            finish(adjusted)
        if r.problems and not probe_first and (finer := refine()):
            return finer
    if join_existing and not r.problems:
        retained = _net_traces(root, net)
        for layer, points in r.legs:
            for a, b in zip(points, points[1:]):
                if checkpoint:
                    checkpoint()
                if any(layer == old_layer and overlapping_runs(a, b, c, d) for old_layer, c, d in retained):
                    r.problems.append(f"layer {layer} route overlaps retained same-net copper")
                    break
    # which route_all connections this route crosses (they must be ripped up for it)
    for o in G.ripable:
        if checkpoint:
            checkpoint()
        for l, pts, size in r.pieces(width):
            if not _layer_ok(o, l):
                continue
            for a, b in zip(pts, pts[1:]):
                n_ = max(2, int(math.dist(a, b) / 0.05))
                t = np.linspace(0.0, 1.0, n_ + 1)
                xs, ys = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
                if checkpoint:
                    checkpoint()
                if (_dist_field(o, xs, ys, checkpoint) < size / 2 + G.trace_gap(o) - 1e-6).any():
                    r.conflicts.add(o.tag)
                    break
        for x, y in r.vias:
            if o.distance(x, y) < G.via_radius(o) + G_via_clear(G, o) - 1e-6:
                r.conflicts.add(o.tag)
    return r


def _octi(a, b, tol=1e-4) -> bool:
    dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
    return dx < tol or dy < tol or abs(dx - dy) < tol


def _edge_clear(G, xs, ys, half) -> bool:
    if len(G.outline_polygon) >= 3 and not _in_poly(G.outline_polygon, xs, ys, G.checkpoint).all():
        return False
    for edge in G.outline:
        if G.checkpoint:
            G.checkpoint()
        if segments_intersect((xs[0], ys[0]), (xs[-1], ys[-1]), edge[:2], edge[2:]):
            return False
        obstacle = Obstacle("seg", None, False, (*edge, 0.0))
        if (_dist_field(obstacle, xs, ys) < half + G.edge - 1e-6).any():
            return False
    return True


def _seg_clear(G, l, a, b, *, full_width=False) -> bool:
    n = max(2, int(math.dist(a, b) / 0.05))
    t = np.linspace(0.0, 1.0, n + 1)
    xs, ys = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
    h = G.half if full_width else G.half_at(xs, ys)
    if not _edge_clear(G, xs, ys, h):
        return False
    for o in G.other + G.ripable:
        if G.checkpoint:
            G.checkpoint()
        if _layer_ok(o, l) and (_dist_field(o, xs, ys, G.checkpoint) < h + G.trace_gap(o) - 1e-6).any():
            return False
    return True


def _pad_short_side(obs, net, p, checkpoint=None):
    """Short side of the net's own pad under point p (None when p is not on a pad)."""
    for o in obs:
        if checkpoint:
            checkpoint()
        if o.is_pad and o.net == net and o.distance(*p) <= 1e-6:
            if o.kind == "rect":
                return 2 * min(o.data[2], o.data[3])
            if o.kind == "seg":
                return 2 * o.data[4]
            return 2 * o.data[2]
    return None


def _split_necks(G, legs):
    """Cut the legs where they cross a neck circle: the inside pieces get the neck width."""
    if not G.necks:
        return legs, []
    inside = lambda q: any(math.hypot(q[0] - cx, q[1] - cy) <= r + 1e-6 for cx, cy, r in G.necks)
    out, widths = [], []
    for l, pts in legs:
        cur = [pts[0]]
        cur_in = inside(pts[0])
        for a, b in zip(pts, pts[1:]):
            if G.checkpoint:
                G.checkpoint()
            dx, dy = b[0] - a[0], b[1] - a[1]
            ts = []
            for cx, cy, r in G.necks:
                fx, fy = a[0] - cx, a[1] - cy
                A, B, Cc = dx * dx + dy * dy, 2 * (fx * dx + fy * dy), fx * fx + fy * fy - r * r
                disc = B * B - 4 * A * Cc
                if A > 0 and disc > 0:
                    for t in ((-B - math.sqrt(disc)) / (2 * A), (-B + math.sqrt(disc)) / (2 * A)):
                        if 1e-6 < t < 1 - 1e-6:
                            ts.append(t)
            for t in sorted(ts):
                c = (round(a[0] + dx * t, 4), round(a[1] + dy * t, 4))
                now_in = inside((a[0] + dx * min(1.0, t + 1e-4), a[1] + dy * min(1.0, t + 1e-4)))
                if now_in != cur_in:
                    cur.append(c)
                    out.append((l, cur))
                    widths.append(2 * G.half_n if cur_in else None)
                    cur, cur_in = [c], now_in
            cur.append(b)
        if len(cur) >= 2:
            out.append((l, cur))
            widths.append(2 * G.half_n if cur_in else None)
    # The search may use a narrow escape. Restore full copper wherever the actual
    # path has clearance, then remove the artificial joints at the neck circles.
    merged, sizes = [], []
    for (layer, points), width in zip(out, widths):
        if width and all(_seg_clear(G, layer, a, b, full_width=True) for a, b in zip(points, points[1:])):
            width = None
        if merged and merged[-1][0] == layer and sizes[-1] == width and merged[-1][1][-1] == points[0]:
            merged[-1] = layer, _corners(merged[-1][1] + points[1:], G.checkpoint)
        else:
            merged.append((layer, points))
            sizes.append(width)
    return merged, sizes


def _seg_cost(G, l, a, b) -> float:
    """Extra cost (pin fields, pours, ripable traces) along a segment, from the grid."""
    n = max(1, int(math.dist(a, b) / G.step))
    c = G._cost[l]
    tot = 0.0
    for k in range(n):
        if G.checkpoint and k % 64 == 0:
            G.checkpoint()
        x = a[0] + (b[0] - a[0]) * (k + 0.5) / n
        y = a[1] + (b[1] - a[1]) * (k + 0.5) / n
        i, j = G.ij(x, y)
        if 0 <= i < G.nx and 0 <= j < G.ny:
            tot += c[i, j]
    return tot * math.dist(a, b) / (n * G.step)


def _corner_options(a, b):
    """Corner points joining a to b with one straight and one 45-degree segment (both orders)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    m = min(abs(dx), abs(dy))
    sx, sy = (1 if dx > 0 else -1), (1 if dy > 0 else -1)
    return [(round(a[0] + sx * m, 4), round(a[1] + sy * m, 4)), (round(b[0] - sx * m, 4), round(b[1] - sy * m, 4))]


def _channel_origin(grid, layers, start, goal, origin, step):
    """If a straight channel falls entirely between fine grid lines, sample its centre."""
    for axis in (0, 1):
        if start[axis] != goal[axis]:
            continue
        cross = 1 - axis
        a, b = sorted((start[cross], goal[cross]))
        for layer in layers:
            lo, hi = start[axis] - grid.step, start[axis] + grid.step
            for o in grid.other:
                if grid.checkpoint:
                    grid.checkpoint()
                bounds = o.bounds
                if not _layer_ok(o, layer) or bounds[cross] > b or bounds[cross+2] < a:
                    continue
                margin = grid.half + grid.trace_gap(o)
                if bounds[axis+2] <= start[axis]:
                    lo = max(lo, bounds[axis+2] + margin)
                elif bounds[axis] >= start[axis]:
                    hi = min(hi, bounds[axis] - margin)
            centre = (lo + hi) / 2
            nearest = origin[axis] + round((centre - origin[axis]) / step) * step
            if lo <= hi + 1e-6 and not lo - 1e-6 <= nearest <= hi + 1e-6:
                result = list(origin)
                result[axis] = round(centre, 4)
                return tuple(result)
    return origin


def _enter_lane(start, goal, axis, lane):
    cross = 1 - axis
    sign = 1 if goal[cross] > start[cross] else -1
    inner = []
    for point, direction in ((start, sign), (goal, -sign)):
        delta = abs(point[axis] - lane)
        if delta > 1e-6:
            v = round(point[cross] + direction * delta, 4)
            inner.append((v, lane) if axis else (lane, v))
    return [start, *inner, goal]


def _shift_blocked_run(grid, layer, points):
    """Slide a straight run between its 45-degree approaches onto a clear adjacent lane."""
    for i, (a, b) in enumerate(zip(points, points[1:])):
        if a == b or (a[0] != b[0] and a[1] != b[1]) or _seg_clear(grid, layer, a, b):
            continue
        axis = int(a[1] == b[1])
        cross = 1 - axis
        sign = 1 if b[cross] > a[cross] else -1
        centre = grid.xy(*grid.ij(*a))[axis]
        lanes = [round(centre + d * grid.step, 4) for d in (0, -1, 1, -2, 2)]
        for lane in sorted(lanes, key=lambda v: abs(v - a[axis])):
            delta = lane - a[axis]
            if abs(delta) < 1e-6:
                continue
            path = points[:i]
            for end, neighbor, direction in ((a, i-1, sign), (b, i+2, -sign)):
                terminal = not 0 <= neighbor < len(points)
                if terminal:
                    offset = direction * abs(delta)
                    if end == a:
                        path.append(a)
                else:
                    p = points[neighbor]
                    offset = math.copysign(1, (end[axis]-p[axis]) * (end[cross]-p[cross])) * delta
                shifted = round(end[cross] + offset, 4)
                path.append((shifted, lane) if axis else (lane, shifted))
                if terminal and end == b:
                    path.append(b)
            path.extend(points[i+2:])
            if (all(_gentle(x, y, z) for x, y, z in zip(path, path[1:], path[2:]))
                    and all(_octi(x, y) and _seg_clear(grid, layer, x, y) for x, y in zip(path, path[1:]))):
                return path
    return points


def _gentle(a, b, c):
    """On octilinear segments a positive dot product means straight or a 45° turn."""
    return (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) > 0


def _smooth(G, l, pts):
    """Take out the grid's jogs and staircases: replace runs of corners by one octilinear segment,
    or by two (straight + 45 degrees), where that is clear and costs no more (pin fields, pours)."""
    if len(pts) < 2:
        return pts
    out = [pts[0]]
    i = 0
    n = len(pts)
    costs = [0.0]
    for a, b in zip(pts, pts[1:]):
        costs.append(costs[-1] + _seg_cost(G, l, a, b))
    while i < n - 1:
        for j in range(n - 1, i, -1):
            if G.checkpoint:
                G.checkpoint()
            a, b = pts[i], pts[j]
            if j == i + 1 and _octi(a, b):
                out.append(b)
                i = j
                break
            choices = [[a, b]] if _octi(a, b) else [[a, c, b] for c in _corner_options(a, b)]
            valid = []
            for path in choices:
                context = out[-2:-1] + path + pts[j + 1:j + 2]
                if not all(_gentle(p, q, r) for p, q, r in zip(context, context[1:], context[2:])):
                    continue
                if not all(_octi(p, q) and _seg_clear(G, l, p, q) for p, q in zip(path, path[1:])):
                    continue
                cost = sum(_seg_cost(G, l, p, q) for p, q in zip(path, path[1:]))
                if cost <= costs[j] - costs[i] + 0.5:
                    valid.append((len(_corners(context)), cost, path))
            if valid:
                # Count turns at both joins. The first clear elbow can produce
                # an extra zigzag, or cut a 90° corner into the next segment.
                out.extend(min(valid, key=lambda row: row[:2])[2][1:])
                i = j
                break
        else:
            # No clear off-grid landing. Leave it for the final geometry check.
            i += 1
            out.append(pts[i])
    return _corners(out, G.checkpoint)


def _search(nx, ny, B, VB, C, H, L, lidx, start_layers, sidx, gidx, goal_set, tapmask, steps,
            pref_mult, turn_cost, via_cost, vias, max_nodes, full, progress=None, via_limit=None, guides=None):
    """A* over cells x layers (x 8 directions when full). Returns ([(cell, layer index)], the cell
    where it tapped an existing trace or None, expansions, hit the limit)."""
    S = 8 if full else 1
    nlay = len(L)
    V = (via_limit + 1) if via_limit is not None else 1
    nst = nx * ny * nlay * S * V
    if progress is not None:
        progress.checkpoint()
    INF = 1e18
    best = array("d", [INF]) * nst
    came = array("q", [-1]) * nst
    dirs = None if full else array("b", [-1]) * nst
    open_ = []
    push, pop = heapq.heappush, heapq.heappop
    for l in start_layers:
        if l in lidx:
            if full:
                for d in range(8):
                    st = (((sidx * nlay + lidx[l]) << 3) | d) * V
                    best[st] = 0.0
                    push(open_, (H[sidx], 0.0, st))
            else:
                st = (sidx * nlay + lidx[l]) * V
                best[st] = 0.0
                push(open_, (H[sidx], 0.0, st))
    end, end_tap_cell = None, None
    n = pops = 0
    gi, gj = divmod(gidx, ny)
    while open_:
        if progress is not None:
            if pops % 64 == 0:
                progress.checkpoint()
            pops += 1
        f, g, st = pop(open_)
        if g > best[st] + 1e-9:
            continue
        base_state, via_count = divmod(st, V) if V > 1 else (st, 0)
        if full:
            d = base_state & 7
            rest = base_state >> 3
        else:
            d = dirs[st]
            rest = base_state
        idx, li = divmod(rest, nlay)
        l = L[li]
        if idx == gidx and l in goal_set:
            end = st
            break
        if g > 0 and tapmask and tapmask[l][idx]:
            end, end_tap_cell = st, idx
            break
        if progress is not None:
            if progress.expanded_nodes >= progress.attempt_node_end:
                raise BudgetStop("node_limit", "Routing attempt node limit reached")
            progress.expanded_nodes += 1
        n += 1
        if progress is None and n > max_nodes:
            break
        i, j = divmod(idx, ny)
        if progress is not None:
            distance = (i - gi) ** 2 + (j - gj) ** 2
            if progress.closest_squared is None or distance < progress.closest_squared:
                progress.closest_squared = distance
        Bl, Cl = B[l], C[l]
        guide = guides.get(l) if guides else None
        pm = pref_mult[l]
        for dd in ((-1, 0, 1) if d >= 0 else (0, 1, 2, 3, 4, 5, 6, 7)):
            nd = (d + dd) & 7 if d >= 0 else dd
            di, dj, didx, base = steps[nd]
            ni, nj = i + di, j + dj
            if ni < 0 or nj < 0 or ni >= nx or nj >= ny:
                continue
            nidx = idx + didx
            if Bl[nidx]:
                continue
            if di and dj and (Bl[idx + di * ny] or Bl[idx + dj]):
                continue                           # no squeezing diagonally between two blocked cells
            bend = turn_cost if d >= 0 and dd else 0.0
            # The fast pass retains just one arrival direction at a cell.
            # Let a turn onto a lane compete with a diagonal approach to the
            # same cell before the savings from the parallel run accumulate.
            if bend and guide and guide[idx] and guide[nidx]:
                bend = 0.0
            ng = g + base * pm + bend + Cl[nidx] * base
            ns = ((((nidx * nlay + li) << 3) | nd) if full else nidx * nlay + li) * V + via_count
            if ng < best[ns] - 1e-9:
                best[ns] = ng
                came[ns] = st
                if not full:
                    dirs[ns] = nd
                push(open_, (ng + H[nidx], ng, ns))
        if vias and not VB[idx]:
            for nli in range(nlay):
                if nli != li and not B[L[nli]][idx]:
                    if via_count == via_limit:
                        progress.via_pruned = True
                        continue
                    next_vias = via_count + 1 if via_limit is not None else 0
                    ns = ((((idx * nlay + nli) << 3) | (d & 7)) if full else idx * nlay + nli) * V + next_vias
                    ng = g + via_cost
                    if ng < best[ns] - 1e-9:
                        best[ns] = ng
                        came[ns] = st
                        if not full:
                            dirs[ns] = d
                        push(open_, (ng + H[idx], ng, ns))
    if end is None:
        return None, None, n, n > max_nodes
    path = [end]
    while came[path[-1]] >= 0:
        if progress is not None and len(path) % 64 == 0:
            progress.checkpoint()
        path.append(came[path[-1]])
    path.reverse()
    if progress is not None and end_tap_cell is None:
        progress.closest_squared = 0
    if full:
        return [divmod((st // V) >> 3, nlay) for st in path], end_tap_cell, n, False
    return [divmod(st // V, nlay) for st in path], end_tap_cell, n, False


def _net_traces(root: ET.Element, net: str) -> list:
    out = []
    stack = copper_layers(root)
    for sig in root.iterfind("./drawing/board/signals/signal"):
        if sig.get("name") != net:
            continue
        for w in sig.iterfind("wire"):
            if int(w.get("layer")) in stack and not float(w.get("curve") or 0):
                out.append((int(w.get("layer")), (float(w.get("x1")), float(w.get("y1"))),
                            (float(w.get("x2")), float(w.get("y2")))))
    return out


def _land(pts, segs, step=0):
    """End the last run exactly on one of the traces `segs`: where the run's line crosses one
    (preferred: no jog), else at the nearest point of the first."""
    if isinstance(segs, tuple):
        segs = [segs]
    for seg in segs:
        hit = _cross(pts, seg)
        if hit:
            return hit
    a, b = segs[0]
    p = pts[-1]
    # A parallel approach on a board-wide grid may land just inside an
    # existing run. Join its entry endpoint instead of retracing that stub.
    if step and len(pts) > 1:
        entry = min((a, b), key=lambda pt: math.dist(pts[-2], pt))
        if math.dist(p, entry) <= step and math.dist(pts[-2], entry) > 1e-6:
            return _aim(pts, entry)
    vx, vy = b[0] - a[0], b[1] - a[1]
    L2 = vx * vx + vy * vy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / L2))
    c = (round(a[0] + t * vx, 4), round(a[1] + t * vy, 4))
    return pts if math.dist(c, p) < 1e-6 else pts + [c]


def _cross(pts, seg):
    a, b = seg
    p = pts[-1]
    if len(pts) >= 2:
        q = pts[-2]
        d = (p[0] - q[0], p[1] - q[1])
        e = (b[0] - a[0], b[1] - a[1])
        den = d[0] * e[1] - d[1] * e[0]
        if abs(den) > 1e-9:
            t = ((a[0] - q[0]) * e[1] - (a[1] - q[1]) * e[0]) / den
            u = ((a[0] - q[0]) * d[1] - (a[1] - q[1]) * d[0]) / den
            if t > 0 and -1e-9 <= u <= 1 + 1e-9:
                return pts[:-1] + [(round(q[0] + d[0] * t, 4), round(q[1] + d[1] * t, 4))]
    return None


def _corners(pts, checkpoint=None):
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    for i, (a, b, c) in enumerate(zip(pts, pts[1:], pts[2:])):
        if checkpoint and i % 64 == 0:
            checkpoint()
        d1 = (round(b[0] - a[0], 3), round(b[1] - a[1], 3))
        d2 = (round(c[0] - b[0], 3), round(c[1] - b[1], 3))
        if abs(d1[0] * d2[1] - d1[1] * d2[0]) > 1e-6:
            out.append(b)
    out.append(pts[-1])
    return out


def _aim(pts, goal):
    """Move the last run sideways so it ends exactly on `goal` (keeps its direction)."""
    if len(pts) < 2:
        return pts + [goal]
    a, b = pts[-2], pts[-1]
    if math.dist(b, goal) < 1e-6:
        return pts
    d = (b[0] - a[0], b[1] - a[1])
    L = math.hypot(*d)
    if L < 1e-9:
        return pts[:-1] + [goal]
    d = (d[0] / L, d[1] / L)
    if len(pts) >= 3:
        p = pts[-3]
        e = (a[0] - p[0], a[1] - p[1])
        # intersection of the previous run (through p, direction e) and the line through goal with direction d
        den = e[0] * d[1] - e[1] * d[0]
        if abs(den) > 1e-9:
            t = ((goal[0] - p[0]) * d[1] - (goal[1] - p[1]) * d[0]) / den
            na = (round(p[0] + e[0] * t, 4), round(p[1] + e[1] * t, 4))
            if (na[0] - p[0]) * e[0] + (na[1] - p[1]) * e[1] > 0 and (goal[0] - na[0]) * d[0] + (goal[1] - na[1]) * d[1] > 0:
                return pts[:-2] + [na, goal]
    return pts + [goal]


def check_route(G: Grid, r: Route) -> list[str]:
    """Sample the trace against foreign copper and the edge before serializing the route."""
    for l, pts, width in r.pieces(G.half * 2):
        if not all(_gentle(a, b, c) for a, b, c in zip(pts, pts[1:], pts[2:])):
            return [f"layer {l} has a sharp or reversing turn"]
        for a, b in zip(pts, pts[1:]):
            if G.checkpoint:
                G.checkpoint()
            if not _octi(a, b):
                return [f"layer {l} has no clear horizontal, vertical, or 45-degree landing"]
            n = max(2, int(math.dist(a, b) / 0.05))
            t = np.linspace(0.0, 1.0, n + 1)
            xs, ys = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            if not _edge_clear(G, xs, ys, width / 2):
                return [f"layer {l} trace crosses the board outline or edge clearance"]
            for o in G.other:
                if G.checkpoint:
                    G.checkpoint()
                if not _layer_ok(o, l):
                    continue
                dd = _dist_field(o, xs, ys, G.checkpoint) - width / 2
                k = int(np.argmin(dd))
                if dd[k] < G.trace_gap(o) - 1e-6:
                    return [f"layer {l} near ({xs[k]:.2f}, {ys[k]:.2f}) is {dd[k]:.3f} mm from "
                            f"{o.net or 'a hole/keepout'}"]
    for x, y in r.vias:
        for hole in G.drills:
            if G.checkpoint:
                G.checkpoint()
            if hole.distance(x, y) < -1e-6:
                return [f"via at ({x}, {y}) violates drill spacing"]
        for o in G.other:
            if G.checkpoint:
                G.checkpoint()
            if o.distance(x, y) < G.via_radius(o) + G_via_clear(G, o) - 1e-6:
                return [f"via at ({x}, {y}) too close to {o.net or 'a hole/keepout'}"]
    for a, b in combinations(r.vias, 2):
        if math.dist(a, b) < r.via_drill + G.drill_gap - 1e-6:
            return [f"vias at {a} and {b} violate drill spacing"]
    return []


def pad_locator(root: ET.Element, stack=None):
    """Index a fixed board once for contact lookups during routing."""
    from .footprints import packages, transform
    from .stitch import _f
    board = root.find("./drawing/board")
    elements = {el.get("name"): el for el in board.iterfind("./elements/element")}
    pads = {key: {p.get("name"): p for p in pk if p.tag in ("pad", "smd")}
            for key, pk in packages(board).items()}
    stack = copper_layers(root) if stack is None else stack

    def locate(ref, pad):
        if ref not in elements:
            raise KeyError(f"no part {ref!r} on the board")
        el = elements[ref]
        p = pads.get((el.get("library"), el.get("package")), {}).get(pad)
        if p is None:
            raise KeyError(f"{ref} has no pad {pad!r}")
        xf, _, mirrored = transform(el)
        x, y = xf(_f(p, "x"), _f(p, "y"))
        if p.tag == "pad":
            return x, y, stack
        side = stack[-1] if (int(p.get("layer")) == stack[0]) == mirrored else stack[0]
        return x, y, (side,)

    return locate


def pad_target(root: ET.Element, ref: str, pad: str) -> tuple[float, float, tuple, str | None]:
    """(x, y, copper layers, net) of a part's pad."""
    x, y, layers = pad_locator(root)(ref, pad)
    net = None
    for s in root.iterfind("./drawing/board/signals/signal"):
        if any(c.get("element") == ref and c.get("pad") == pad for c in s.iterfind("contactref")):
            net = s.get("name")
    return x, y, layers, net


def fragment(root: ET.Element, net: str, start: tuple[float, float], start_layers=None,
             include_layers=False, checkpoint=None) -> tuple[set, tuple]:
    """The piece of `net`'s copper that touches `start`: its trace segments (as rounded end pairs)
    and the copper layers present at `start`. Traces join at shared ends and through vias."""
    key = lambda x, y: (round(float(x), 3), round(float(y), 3))
    sig = next((s for s in root.iterfind("./drawing/board/signals/signal") if s.get("name") == net), None)
    stack = copper_layers(root)
    if sig is None:
        return set(), stack
    segs = []
    points = defaultdict(set)
    for wire in sig.iterfind("wire"):
        if checkpoint:
            checkpoint()
        layer = int(wire.get("layer"))
        if layer in stack and not float(wire.get("curve", "0")):
            a, b = (key(wire.get(f"x{i}"), wire.get(f"y{i}")) for i in (1, 2))
            segs.append((a, b, layer))
            points[layer].update((a, b))
    vias = {}
    for v in sig.iterfind('via'):
        if checkpoint:
            checkpoint()
        vias.setdefault(key(v.get('x'), v.get('y')), set()).update(via_layers(root, v, stack=stack))
    locate = pad_locator(root, stack)
    for c in sig.iterfind('contactref'):
        if checkpoint:
            checkpoint()
        x, y, ls = locate(c.get('element'), c.get('pad'))
        if len(ls) > 1: vias.setdefault(key(x, y), set()).update(ls)
    s0 = key(*start)
    for layer in points:
        points[layer].add(s0)
    for point, layers in vias.items():
        for layer in layers:
            points[layer].add(point)
    axes = {layer: (sorted((p[0], p[1]) for p in ends), sorted((p[1], p[0]) for p in ends))
            for layer, ends in points.items()}
    by_point = defaultdict(list)
    by_wire = []
    tolerance = .002
    # A tap can end mid-run. Find possible tap points in the narrower indexed bounding range.
    for i, (a, b, layer) in enumerate(segs):
        if checkpoint:
            checkpoint()
        bounds = []
        for axis, index in enumerate(axes[layer]):
            lo = bisect_left(index, (min(a[axis], b[axis]) - tolerance, -math.inf))
            hi = bisect_right(index, (max(a[axis], b[axis]) + tolerance, math.inf))
            bounds.append((hi - lo, axis, lo, hi))
        _, axis, lo, hi = min(bounds)
        other = 1 - axis
        low, high = sorted((a[other], b[other]))
        hits = []
        index = axes[layer][axis]
        for j in range(lo, hi):
            if checkpoint:
                checkpoint()
            if not low - tolerance <= index[j][1] <= high + tolerance:
                continue
            p = index[j] if axis == 0 else index[j][::-1]
            if p in (a, b) or _seg_dist(*p, (*a, *b)) <= tolerance:
                hits.append(p)
                by_point[p, layer].append(i)
        by_wire.append(hits)

    layers_at = {layer for layer in stack if (s0, layer) in by_point} | set(vias.get(s0, ()))
    if start_layers is not None:
        layers_at &= set(start_layers)
    if layers_at & set(vias.get(s0, ())):
        layers_at |= set(vias[s0])
    seen = {(s0, layer) for layer in layers_at}
    pending = list(sorted(seen))
    out, visited = set(), set()
    while pending:
        if checkpoint:
            checkpoint()
        point = pending.pop()
        for i in by_point.get(point, ()):
            if i in visited:
                continue
            visited.add(i)
            a, b, layer = segs[i]
            out.add((layer, a, b) if include_layers else (a, b))
            for p in by_wire[i]:
                for next_layer in vias[p] if layer in vias.get(p, ()) else (layer,):
                    node = p, next_layer
                    if node not in seen:
                        seen.add(node)
                        pending.append(node)
    return out, tuple(sorted(layers_at)) or stack

