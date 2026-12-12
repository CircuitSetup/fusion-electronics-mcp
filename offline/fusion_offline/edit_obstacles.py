"""Identify straight runs newly obstructed by edits to physical board geometry."""

import math
from dataclasses import dataclass
from itertools import pairwise
import xml.etree.ElementTree as ET

from .annular import copper as annular_copper
from .design import parse_board_design, transform
from .eagle import UnverifiedGeometry
from .net_classes import _mm
from .pairs import _seg_dist
from .placement_check import _Grid
from .router import _layer_ok
from .stitch import Obstacle, board_obstacles
from .compiler.validate import _area_hits, _inside_outline, _outline, _trace_inside
from .compiler.trace_contacts import _objects


class _Spatial:
    """Bound grid work for unusually long traces, large pours and broad queries."""
    def __init__(self, rows):
        self.rows = list(rows)
        self.grid = _Grid(cell=2.0)
        self.large = []
        for item, bounds in self.rows:
            if self._cells(bounds) > 4096:
                self.large.append(item)
            else:
                self.grid.add(item, bounds)

    def _cells(self, bounds, pad=0):
        return math.prod(math.floor((bounds[i + 2] + pad) / self.grid.cell)
                         - math.floor((bounds[i] - pad) / self.grid.cell) + 1 for i in (0, 1))

    def near(self, bounds, pad):
        if self._cells(bounds, pad) > 4096:
            return (item for item, _ in self.rows)
        return (*self.grid.near(bounds, pad), *self.large)


@dataclass
class _Context:
    obstacles: list
    rules: dict
    outline: tuple
    design: object
    smds: set
    obstacle_index: _Spatial
    copper_indexes: dict
    lengths: dict
    class_gaps: dict
    net_classes: dict
    maximum_gap: float
    shape_keys: frozenset
    signature: tuple


def _key(node):
    return node.tag, tuple(sorted(node.attrib.items()))


def _hit(a, b, half, obstacle):
    if obstacle.kind == "seg":
        x, y, xx, yy, radius = obstacle.data
        return _seg_dist(a, b, (x, y), (xx, yy)) < half + radius - 1e-6
    if obstacle.kind == "rect":
        x, y, hw, hh, angle = obstacle.data
        corners = tuple(transform(px, py, x, y, angle, False)
                        for px, py in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)))
        obstacle = Obstacle("polygon", obstacle.net, obstacle.is_pad, (0, 0, corners, 0))
    return _area_hits((a, b), max(0, half - 1e-6), obstacle, closed=False)


def _context(root):
    obstacles, rules, _ = board_obstacles(root)
    board = root.find("./drawing/board")
    design = parse_board_design(root)
    copper = list(_objects(board, design, design.copper_layers))
    package_smds = {(library.get("name"), package.get("name")): {p.get("name") for p in package.findall("smd")}
                    for library in board.findall("./libraries/library") for package in library.findall("./packages/package")}
    smds = {f"{e.get('name')}.{pad}" for e in board.findall("./elements/element")
            for pad in package_smds.get((e.get("library"), e.get("package")), ())}
    outline = _outline(board)
    classes = {key: cls for cls in design.classes.values() for key in (cls.name, str(cls.number))}
    net_classes = {net: classes[signal.net_class].number for net, signal in design.signals.items()
                   if signal.net_class in classes}
    class_gaps = {(a.number, b.number): max(a.clearances.get(str(b.number), 0), b.clearances.get(str(a.number), 0))
                  for a in design.classes.values() for b in design.classes.values()}
    lengths = {key: _mm(rules.get(key)) or 0 for key in (
        "mdWireWire", "mdWirePad", "mdWireSmd", "mdWireVia", "mdPadVia", "mdSmdVia", "mdViaVia", "mdCopperDimension")}
    if "mdSmdVia" not in rules:
        lengths["mdSmdVia"] = lengths["mdPadVia"]
    if "mdWireSmd" not in rules:
        lengths["mdWireSmd"] = lengths["mdWirePad"]
    maximum_gap = max((*lengths.values(), *class_gaps.values()), default=0)
    shape_keys = frozenset(repr(obstacle) for obstacle in obstacles)
    obstacle_index = _Spatial((o, o.bounds) for o in obstacles
                              if not (o.is_via or o.is_pad and not o.is_npth and not o.restrict_layer))
    copper_indexes = {layer: _Spatial((item, item.bounds) for copper_layer, item in copper if copper_layer == layer)
                      for layer in design.copper_layers}
    signature = (shape_keys, tuple(repr(item) for item in copper), tuple(sorted(rules.items())),
                 repr(design.classes), tuple(sorted(net_classes.items())), tuple(outline))
    return _Context(obstacles, rules, outline, design, smds, obstacle_index, copper_indexes,
                    lengths, class_gaps, net_classes, maximum_gap, shape_keys, signature)


def _clearance(context, net, other_net, rule):
    pair = context.net_classes.get(net), context.net_classes.get(other_net)
    return max(context.lengths[rule], context.class_gaps.get(pair, 0))


def _curve_near_changes(wire, old_context, context, changed_obstacles):
    """The arc's enclosing rectangle bounds the unsupported geometry conservatively."""
    if (old_context.rules != context.rules or old_context.design.classes != context.design.classes
            or old_context.net_classes != context.net_classes):
        return True
    a, b = [tuple(float(wire.get(f"{axis}{end}")) for axis in "xy") for end in (1, 2)]
    curve = abs(math.radians(float(wire.get("curve"))))
    if curve >= 2 * math.pi:
        return True
    sag = math.dist(a, b) / (2 * math.sin(curve / 2)) * (1 - math.cos(curve / 2))
    margin = sag + float(wire.get("width")) / 2 + context.maximum_gap
    box = (min(a[0], b[0]) - margin, min(a[1], b[1]) - margin,
           max(a[0], b[0]) + margin, max(a[1], b[1]) + margin)
    for obstacle in changed_obstacles.near(box, 0):
        if not _layer_ok(obstacle, int(wire.get("layer"))):
            continue
        left, bottom, right, top = obstacle.bounds
        if left <= box[2] and right >= box[0] and bottom <= box[3] and top >= box[1]:
            return True
    if old_context.outline != context.outline:
        left, bottom, right, top = box
        corners = ((left, bottom), (right, bottom), (right, top), (left, top))
        return not all(_trace_inside(context.outline, p, q) for p, q in pairwise((*corners, corners[0])))
    return False


def _vias(signal, model):
    yield from signal.findall("via")
    for stitch in model.native_stitches:
        for x, y in stitch.positions:
            yield ET.Element("via", x=str(x), y=str(y), drill=str(stitch.template.drill),
                             diameter=str(stitch.template.diameter), extent=stitch.template.extent,
                             native_stitch="yes")


def _conflicts(context, net, a, b, half, layer, *, via=False):
    outline = context.outline
    errors = set()
    gap = context.lengths["mdCopperDimension"]
    inside = _inside_outline(outline, a) if a == b else _trace_inside(outline, a, b)
    if not inside or any(
            _seg_dist(a, b, c, d) < half + gap - 1e-6
            for c, d in pairwise((*outline, outline[0]))):
        errors.add(("edge", tuple(outline), gap))
    bounds = min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])
    for obstacle in context.obstacle_index.near(bounds, half + context.maximum_gap):
        layer_ok = (via and obstacle.restrict_layer == 43) or _layer_ok(obstacle, layer)
        if obstacle.net == net or not layer_ok or (obstacle.restrict_layer == 43 and not via):
            continue
        if via:
            rule = "mdPadVia" if obstacle.is_pad else "mdViaVia" if obstacle.is_via else "mdWireVia"
        else:
            rule = "mdWirePad" if obstacle.is_pad else "mdWireVia" if obstacle.is_via else "mdWireWire"
        clearance = 0.0 if obstacle.restrict_layer else _clearance(context, net, obstacle.net, rule)
        radius = half + clearance
        left, bottom, right, top = obstacle.bounds
        if (max(a[0], b[0]) + radius < left or min(a[0], b[0]) - radius > right
                or max(a[1], b[1]) + radius < bottom or min(a[1], b[1]) - radius > top):
            continue
        if _hit(a, b, radius, obstacle):
            errors.add((obstacle.kind, obstacle.net, repr(obstacle.data), clearance))
    copper_index = context.copper_indexes.get(layer)
    for item in copper_index.near(bounds, half + context.maximum_gap) if copper_index else ():
        if item.net == net:
            continue
        is_via = item.label.startswith("via at")
        if via:
            rule = "mdViaVia" if is_via else "mdSmdVia" if item.label in context.smds else "mdPadVia"
        else:
            rule = "mdWireVia" if is_via else "mdWireSmd" if item.label in context.smds else "mdWirePad"
        clearance = _clearance(context, net, item.net, rule)
        radius = half + clearance
        left, bottom, right, top = item.bounds
        if (max(a[0], b[0]) + radius < left or min(a[0], b[0]) - radius > right
                or max(a[1], b[1]) + radius < bottom or min(a[1], b[1]) - radius > top):
            continue
        status = item.contact(a, b, max(0, radius - 1e-6))
        if status == "unverified":
            raise UnverifiedGeometry(f"{net}: unverified clearance beside {item.label} on layer {layer}")
        if status == "touch":
            errors.add(("copper", item.net, item.label, repr(item.core), item.radius, clearance))
    return errors


def obstructed_runs(source_root, edited_root, *, nets=None):
    """Return edited wire nodes with newly introduced physical clearance violations.

    Compare individual obstacles against the saved board so unrelated pre-existing
    findings do not cause copper to be rewritten. Vias and curved/locked runs that
    need repair are refused because this operation only reconnects straight runs.
    """
    old_context, context = _context(source_root), _context(edited_root)
    changed_geometry = old_context.signature != context.signature
    if not changed_geometry:
        return {}
    old_design, design = old_context.design, context.design
    changed_obstacles = _Spatial((o, o.bounds) for o in context.obstacles if repr(o) not in old_context.shape_keys)
    old_signals = {signal.get("name"): signal for signal in source_root.findall("./drawing/board/signals/signal")}
    result = {}
    for signal in edited_root.findall("./drawing/board/signals/signal"):
        net = signal.get("name")
        if nets is not None and net not in nets:
            continue
        old = old_signals.get(net)
        old_nodes = {_key(node): node for node in old} if old is not None else {}
        if old is not None:
            old_nodes.update({_key(node): node for node in _vias(old, old_design.signals[net])})
        for wire in signal.findall("wire"):
            if wire.get("layer") == "19":
                continue
            if float(wire.get("curve", "0")) and changed_geometry and _curve_near_changes(wire, old_context, context, changed_obstacles):
                raise UnverifiedGeometry(f"{net}: curved copper needs native clearance verification after physical edits")
            if float(wire.get("curve", "0")):
                continue
            a, b = [tuple(float(wire.get(f"{axis}{end}")) for axis in "xy") for end in (1, 2)]
            half, layer = float(wire.get("width")) / 2, int(wire.get("layer"))
            if not all(math.isfinite(v) for v in (*a, *b, half)) or half <= 0:
                raise ValueError(f"{net}: invalid trace geometry during obstacle repair")
            prior = _conflicts(old_context, net, a, b, half, layer) if _key(wire) in old_nodes else set()
            conflicts = _conflicts(context, net, a, b, half, layer) - prior
            if not conflicts:
                continue
            if float(wire.get("curve", "0")) or wire.get("locked", "no").lower() != "no" or len(wire):
                raise UnverifiedGeometry(f"{net}: obstructed curved, locked or structured trace requires explicit repair")
            result.setdefault(net, []).append(wire)
        for via in _vias(signal, design.signals[net]):
            x, y = float(via.get("x")), float(via.get("y"))
            stack = design.copper_layers
            extent = tuple(int(value) for value in via.get("extent", "").split("-"))
            if len(extent) != 2 or any(layer not in stack for layer in extent) or extent[0] >= extent[1]:
                raise UnverifiedGeometry(f"{net}: unsupported via span during obstacle repair")
            layers = stack[stack.index(extent[0]):stack.index(extent[1]) + 1]
            touches_inner = any(layer in stack[1:-1] for layer in layers)
            diameters = annular_copper(context.rules, "Via", float(via.get("drill")),
                                       float(via.get("diameter", "0")), inner=touches_inner)
            old_diameters = annular_copper(old_context.rules, "Via", float(via.get("drill")),
                                           float(via.get("diameter", "0")), inner=touches_inner)
            for layer in layers:
                side = "outer" if layer in (design.copper_layers[0], design.copper_layers[-1]) else "inner"
                radius = diameters[side] / 2
                prior = (_conflicts(old_context, net, (x, y), (x, y), old_diameters[side] / 2, layer, via=True)
                         if _key(via) in old_nodes else set())
                if _conflicts(context, net, (x, y), (x, y), radius, layer, via=True) - prior:
                    raise UnverifiedGeometry(f"{net}: obstructed via requires explicit relocation")
    return result
