"""Layer-specific intersections of pads and swept traces with other copper."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import pairwise
import math

from ..annular import copper as annular_copper
from ..eagle import Pad, UnverifiedGeometry
from ..footprints import packages, transform
from ..pairs import _seg_dist
from ..stitch import _inside_poly


@dataclass
class _Copper:
    net: str | None
    label: str
    core: list       # Polygon, segment or point, expanded by radius.
    radius: float
    center: tuple
    drill: float
    outer_radius: float  # Conservative upper bound when the contour is uncertain.
    is_via: bool = False
    slot: bool = False
    bounds: tuple = field(init=False)

    def __post_init__(self):
        xs, ys = zip(*self.core)
        r = self.outer_radius
        if (not all(math.isfinite(value) for value in (*xs, *ys, *self.center, self.radius, r, self.drill))
                or not 0 <= self.radius <= r or self.drill < 0):
            raise ValueError(f"{self.label}: invalid copper dimensions")
        self.bounds = min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r

    def inside_bore(self, points, radius):
        if not self.drill:
            return False
        axis = self.core if self.slot else (self.center, self.center)
        return max(_seg_dist(p, p, *axis) for p in points) + radius < self.drill / 2 - 1e-9

    def contact(self, a, b, half):
        # A trace wholly within the open bore does not touch its annulus.
        if self.inside_bore((a, b), half):
            return "clear"
        if len(self.core) >= 3 and _inside_poly(self.core, *a):
            distance = 0
        else:
            distance = min(_seg_dist(a, b, p, q) for p, q in pairwise([*self.core, self.core[0]]))
        if distance <= self.radius + half + 1e-9:
            return "touch"
        if distance <= self.outer_radius + half + 1e-9:
            return "unverified"
        return "clear"


def _rectangle(hw, hh):
    return [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]


def smd_layer(pad, stack, mirrored):
    layer = int(pad.attrib["layer"])
    if layer not in (stack[0], stack[-1]):
        raise ValueError(f"{pad.attrib['name']}: unsupported SMD layer {layer}")
    return stack[-1] if (layer == stack[0]) == mirrored else stack[0]


def _sections(node, rules, stack, mirrored):
    """Yield copper layer, local core, expansion radius and its upper bound."""
    if node.tag == "smd":
        layer = smd_layer(node, stack, mirrored)
        hw, hh = (float(node.attrib[key]) / 2 for key in ("dx", "dy"))
        rounding = float(node.get("roundness", "0"))
        if not (0 < hw and 0 < hh and 0 <= rounding <= 100):
            raise ValueError("Invalid SMD size or roundness")
        r = min(hw, hh) * rounding / 100
        yield layer, _rectangle(hw - r, hh - r), r, r
        return

    kind = "Pad" if node.tag == "pad" else "Via"
    shape = node.get("shape", "round").lower()
    if kind == "Pad":
        Pad.from_xml(node).require_supported_geometry(node.get("name"), rules=rules)
    layers = stack
    if kind == "Via":
        first, last = map(int, node.attrib["extent"].split("-"))
        if first not in stack or last not in stack or first >= last:
            raise UnverifiedGeometry(f"Unsupported via extent {first}-{last}")
        layers = [layer for layer in stack if first <= layer <= last]
    sizes = annular_copper(rules, kind, float(node.attrib["drill"]), float(node.get("diameter", 0)),
                           inner=len(stack) > 2)
    for layer in layers:
        side = "top" if layer == stack[0] else "bottom" if layer == stack[-1] else "inner"
        r = sizes["outer" if kind == "Via" and side != "inner" else side] / 2
        if shape == "round":
            yield layer, [(0, 0)], r, r
        elif shape == "slot" and kind == "Pad":
            half = (float(node.attrib["slotLength"]) - float(node.attrib["drill"])) / 2
            yield layer, [(-half, 0), (half, 0)], r, r
        elif shape == "square":
            yield layer, _rectangle(r, r), 0, 0
        elif shape in ("long", "offset") and kind == "Pad":
            rule = "psElongationLong" if shape == "long" else "psElongationOffset"
            half = r * float(rules.get(rule, 100)) / 100
            offset = half if shape == "offset" else 0
            yield layer, [(offset - half, 0), (offset + half, 0)], r, r
        elif shape == "octagon":
            # Bound both vertex- and flat-based diameters without assuming a corner orientation.
            factor = math.cos(math.pi / 8)
            yield layer, [(0, 0)], r * factor, r / factor
        else:
            raise UnverifiedGeometry(f"Unsupported {kind} shape {shape}")


def _objects(board, design, stack):
    owners = {contact: net for net, signal in design.signals.items() for contact in signal.contacts}
    footprints = packages(board)
    for element in board.findall("./elements/element"):
        ref = element.attrib["name"]
        xf, _, mirrored = transform(element)
        package = footprints[element.attrib["library"], element.attrib["package"]]
        for node in package:
            if node.tag not in ("smd", "pad"):
                continue
            part_pad = ref, node.attrib["name"]
            local, _, _ = transform(node)
            center = xf(*local(0, 0))
            for layer, core, radius, outer in _sections(node, design.rules, stack, mirrored):
                points = [xf(*local(x, y)) for x, y in core]
                yield layer, _Copper(owners.get(part_pad), ".".join(part_pad), points, radius, center,
                                     float(node.get("drill", 0)), outer, slot=node.get("shape", "").lower() == "slot")
    for signal in board.findall("./signals/signal"):
        vias = [(via, [via]) for via in signal.findall("via")]
        vias.extend((stitch.find("template/via"), stitch.findall("vias/pos")) for stitch in signal.findall("viastitch"))
        for via, positions in vias:
            for layer, core, radius, outer in _sections(via, design.rules, stack, False):
                for position in positions:
                    x, y = (float(position.attrib[key]) for key in ("x", "y"))
                    yield layer, _Copper(signal.attrib["name"], f"via at ({x:g}, {y:g})",
                                         [(x + dx, y + dy) for dx, dy in core], radius, (x, y),
                                         float(via.attrib["drill"]), outer, is_via=True)


def _copper_contacts(items, layer):
    ordered = sorted(items, key=lambda item: item.bounds[0])
    uncertain = None
    for index, pad in enumerate(ordered):
        _, bottom, right, top = pad.bounds
        for next_index in range(index + 1, len(ordered)):
            other = ordered[next_index]
            left, other_bottom, _, other_top = other.bounds
            if left > right + 1e-9:
                break
            # Via-to-via overlap has its own finding in the validation report.
            if ((pad.is_via and other.is_via) or pad.net == other.net
                    or other_bottom > top + 1e-9 or bottom > other_top + 1e-9):
                continue
            if any(bore.inside_bore(shape.core, shape.outer_radius) for bore, shape in ((pad, other), (other, pad))):
                continue
            contained = any(len(shape.core) >= 3 and _inside_poly(shape.core, *point.core[0])
                            for shape, point in ((pad, other), (other, pad)))
            distance = 0 if contained else min(
                _seg_dist(a, b, c, d) for a, b in pairwise([*pad.core, pad.core[0]])
                for c, d in pairwise([*other.core, other.core[0]])
            )
            detail = (f"{pad.net or 'unassigned'} {pad.label} and {other.net or 'unassigned'} "
                      f"{other.label} on layer {layer}")
            if distance <= pad.radius + other.radius + 1e-9:
                raise ValueError(f"Copper contact between {detail}")
            if distance <= pad.outer_radius + other.outer_radius + 1e-9:
                uncertain = f"Unverified copper contact between {detail}"
    return uncertain


def check_copper_contacts(board, design, stack, traces_by_layer):
    objects = defaultdict(list)
    for layer, copper in _objects(board, design, stack):
        objects[layer].append(copper)
    uncertain = None
    for layer, items in objects.items():
        uncertain = _copper_contacts(items, layer) or uncertain
    for layer, traces in traces_by_layer.items():
        ordered = sorted(objects[layer], key=lambda item: item.bounds[0])
        lefts = [item.bounds[0] for item in ordered]
        largest = max((item.bounds[2] - item.bounds[0] for item in ordered), default=0)
        for left, right, name, a, b, half in traces:
            start = bisect_left(lefts, left - largest - 1e-9)
            end = bisect_right(lefts, right + 1e-9)
            for index in range(start, end):
                item = ordered[index]
                _, bottom, xmax, top = item.bounds
                if (name == item.net or xmax < left - 1e-9 or bottom > max(a[1], b[1]) + half + 1e-9
                        or top < min(a[1], b[1]) - half - 1e-9):
                    continue
                status = item.contact(a, b, half)
                if status != "clear":
                    detail = f"{name} trace and {item.net or 'unassigned'} {item.label} on layer {layer}"
                    if status == "touch":
                        raise ValueError(f"Copper contact between {detail}")
                    uncertain = f"Unverified copper contact between {detail}"
    if uncertain:
        raise UnverifiedGeometry(uncertain)
