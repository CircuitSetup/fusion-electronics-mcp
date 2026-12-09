"""Physical copper and contacts for a single net in a power-rail solve."""

from collections import defaultdict
from dataclasses import dataclass
import math

import shapely as S
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box

from . import annular, footprints, pour_clearance
from .design import parse_board_design, via_span
from .eagle import Pad, UnverifiedGeometry
from .pairs import flatten
from .stackup import parse_stackup


@dataclass
class Barrel:
    at: tuple
    landings: dict
    area_mm2: float


def _disk(x, y, diameter):
    if not math.isfinite(diameter) or diameter <= 0:
        raise UnverifiedGeometry("Copper diameter or hole size is missing or invalid")
    return Point(x, y).buffer(diameter / 2, quad_segs=16)


def _pad_shape(node, x, y, angle, mirror, diameter=None):
    if diameter is None:
        dx, dy = float(node.attrib["dx"]), float(node.attrib["dy"])
        rounding = float(node.get("roundness", "0"))
        if not min(dx, dy) > 0 or not 0 <= rounding <= 100:
            raise UnverifiedGeometry("Unsupported SMD pad dimensions or roundness")
        radius = min(dx, dy) * rounding / 200
        shape = box(-dx / 2 + radius, -dy / 2 + radius, dx / 2 - radius, dy / 2 - radius)
        if radius:
            shape = shape.buffer(radius, quad_segs=16)
    else:
        style = node.get("shape", "round").lower()
        r = diameter / 2
        if style == "square":
            shape = box(-r, -r, r, r)
        elif style == "octagon":
            shape = Polygon([(r * math.cos(i * math.pi / 4), r * math.sin(i * math.pi / 4))
                             for i in range(8)])
        elif style in ("long", "offset"):
            shape = LineString([(-r if style == "long" else 0, 0),
                                (r if style == "long" else 2 * r, 0)]).buffer(r, quad_segs=16)
        elif style == "round":
            shape = _disk(0, 0, diameter)
        else:
            raise UnverifiedGeometry(f"Unsupported pad shape {style}")
    shape = affinity.rotate(shape, angle, origin=(0, 0))
    if mirror:
        shape = affinity.scale(shape, xfact=-1, origin=(0, 0))
    return affinity.translate(shape, x, y)


def _outline(board):
    lines = []
    for node in board.findall("./plain/*[@layer='20']"):
        if node.tag == "wire":
            start = float(node.attrib["x1"]), float(node.attrib["y1"])
            end = float(node.attrib["x2"]), float(node.attrib["y2"])
            curve = float(node.get("curve", "0"))
            points = flatten([start, (*end, curve)]) if curve else [start, end]
            points[-1] = end
            lines.append(LineString(points))
        elif node.tag == "circle":
            lines.append(_disk(float(node.attrib["x"]), float(node.attrib["y"]),
                               2 * float(node.attrib["radius"])).boundary)
        else:
            raise UnverifiedGeometry("Unsupported board outline or cutout geometry")
    if not lines:
        return None
    edges = S.union_all(lines)
    profile = S.build_area(edges)
    if profile.is_empty or not profile.is_valid or edges.difference(profile.boundary).length > 1e-8:
        raise UnverifiedGeometry("Board outline or cutouts are open or ambiguous")
    return profile


class CopperBoard:
    def __init__(self, root, stack=None):
        self.design = parse_board_design(root)
        self.board = root.find("./drawing/board")
        self.profile = _outline(self.board)
        if self.board.find("./plain/*[@layer='46']") is not None:
            raise UnverifiedGeometry("Unsupported geometry on the Milling layer")
        self.signals = {node.attrib["name"]: node for node in self.board.findall("./signals/signal")}
        self.stack = stack if stack is not None else parse_stackup(root, source="board XML")
        self.layers = self.design.copper_layers
        if self.stack and len(self.stack.copper) != len(self.layers):
            raise UnverifiedGeometry("The physical stackup does not match the board copper layer count")
        self.thickness = dict(zip(self.layers, (l.thickness_mm for l in self.stack.copper))) if self.stack else {
            row["layer"]: row["copper_mm"] for row in self.design.stackup()["copper_layers"]
        }
        self.depths = {}
        if self.stack:
            depth = 0.0
            copper = iter(self.layers)
            for row in self.stack.layers:
                if row.kind not in ("Signal", "Prepreg", "Core"):
                    continue
                if row.thickness_mm is None or not math.isfinite(row.thickness_mm) or row.thickness_mm <= 0:
                    break
                if row.kind == "Signal":
                    self.depths[next(copper)] = depth + row.thickness_mm / 2
                depth += row.thickness_mm
        self.pads = {}
        self.drills = defaultdict(list)
        machined_holes = []
        self.slots = []
        self.extra_copper = set()
        packages = footprints.packages(self.board)
        owners = defaultdict(set)
        for signal in self.design.signals.values():
            for key in signal.contacts:
                owners[key].add(signal.name)
        self.owners = owners
        layer_ids = {str(layer) for layer in self.layers}
        self.plain_copper = any(n.get("layer") in layer_ids for n in self.board.findall("./plain/*"))
        for el in self.board.findall("./elements/element"):
            ref = el.attrib["name"]
            pkg = packages.get((el.get("library"), el.get("package")))
            if pkg is None:
                continue
            xf, angle, mirror = footprints.transform(el)
            for node in pkg:
                if node.get("layer") in ("20", "46"):
                    raise UnverifiedGeometry(f"Unsupported package outline or milling on {ref}")
                if node.tag in ("smd", "pad", "hole"):
                    x, y = xf(float(node.get("x", "0")), float(node.get("y", "0")))
                    if node.tag != "hole":
                        key = ref, node.attrib["name"]
                        side = self.layers[-1 if mirror else 0]
                        if node.tag == "smd":
                            side = int(node.attrib["layer"])
                            if mirror and side in (self.layers[0], self.layers[-1]):
                                side = self.layers[-1] if side == self.layers[0] else self.layers[0]
                        rotation = angle + footprints.parse_rot(node.get("rot"))[0]
                        self.pads[key] = node, x, y, rotation, mirror, side
                    if node.tag in ("pad", "hole"):
                        if node.tag == "pad":
                            library_pad = Pad.from_xml(node)
                            try:
                                library_pad.require_supported_geometry(ref)
                            except UnverifiedGeometry:
                                if library_pad.slot_length is None or library_pad.slot_length <= 0:
                                    raise
                                # Enclose all possible slot orientations without modeling the slot itself.
                                extent = max(library_pad.diameter, 2 * (library_pad.slot_length + library_pad.drill))
                                self.slots.append(((ref, node.attrib["name"]), _disk(x, y, extent)))
                                continue
                        hole = self._drill(x, y, float(node.attrib["drill"]), self.layers)
                        if node.tag == "hole":
                            machined_holes.append(hole)
                elif node.get("layer") in layer_ids:
                    self.extra_copper.add(ref)
        for node in self.board.findall("./plain/hole"):
            machined_holes.append(self._drill(float(node.attrib["x"]), float(node.attrib["y"]),
                                              float(node.attrib["drill"]), self.layers))
        self.machined_holes = S.union_all(machined_holes)
        self.vias = {name: list(signal.physical_vias(self.layers)) for name, signal in self.design.signals.items()}
        for vias in self.vias.values():
            for v in vias:
                self._drill(v.x, v.y, v.drill, via_span(self.layers, v.extent))
        self.drills = {layer: S.union_all(holes) for layer, holes in self.drills.items()}

    def _drill(self, x, y, diameter, layers):
        hole = _disk(x, y, diameter)
        for layer in layers:
            self.drills[layer].append(hole)
        return hole

    def net(self, name, plating_mm, step):
        signal = self.design.signals[name]
        node = self.signals[name]
        copper, ports, barrels = defaultdict(list), {}, []
        if self.plain_copper or any(ref in self.extra_copper for ref, _ in signal.contacts):
            raise UnverifiedGeometry(f"{name}: unsupported additional board or package copper")
        if any(p.get("pour", "solid") != "cutout" for p in node.findall("polygon")):
            raise UnverifiedGeometry(f"{name}: pour outline has no native filled copper; supply the filled Fusion board")
        expected_shapes = 0
        for pour in node.findall("polygonpour"):
            if pour.get("pour") == "cutout":
                continue
            shapes = pour.findall("./polygonfilldetails//polygonshape")
            if not shapes or any(len(shape.findall("./polygonoutlinesegments/vertex")) < 3 or any(
                len(hole.findall("vertex")) < 3 for hole in shape.iter("polygonholesegments")
            ) for shape in shapes):
                raise UnverifiedGeometry(f"{name}: missing native pour fill")
            expected_shapes += len(shapes)
        fills = pour_clearance.fills(node)
        if len(fills) != expected_shapes or any(fill.get("curved") for fill in fills):
            raise UnverifiedGeometry(f"{name}: unsupported filled copper contours")
        for fill in fills:
            outer, *holes = fill["rings"]
            copper[fill["layer"]].append(Polygon(outer, holes))
        for wire, wire_xml in zip(signal.wires, node.findall("wire"), strict=True):
            if wire.layer == 19:
                continue
            if wire.layer not in self.layers or not math.isfinite(wire.width) or wire.width <= 0:
                raise UnverifiedGeometry(f"{name}: unsupported trace layer or width")
            cap = wire_xml.get("cap", "round") if wire.curve else "round"
            if cap not in ("round", "flat") or wire_xml.get("style", "continuous") != "continuous":
                raise UnverifiedGeometry(f"{name}: unsupported trace cap or style")
            a, b = (wire.x1, wire.y1), (wire.x2, wire.y2)
            if a == b:
                raise UnverifiedGeometry(f"{name}: zero-length trace at {a}")
            line = flatten([a, (*b, wire.curve)], min(step / 4, 0.025)) if wire.curve else [a, b]
            copper[wire.layer].append(LineString(line).buffer(wire.width / 2, cap_style=cap, quad_segs=16))

        for key in signal.contacts:
            if key not in self.pads or self.owners[key] != {name}:
                raise UnverifiedGeometry(f"{name}: unresolved pad {key}")
            pad, x, y, angle, mirror, side = self.pads[key]
            if pad.tag == "smd":
                shape = _pad_shape(pad, x, y, angle, mirror)
                copper[side].append(shape)
                ports[key] = side, shape
            else:
                rules = self.design.rules
                style = pad.get("shape", "round").lower()
                if (any(rules.get(k, "-1") != "-1" for k in ("psTop", "psBottom", "psFirst"))
                        or (style in ("long", "offset")
                            and float(rules.get("psElongation" + style.title(), "100")) != 100)):
                    raise UnverifiedGeometry(f"{name}: unsupported plated pad shape override at {key}")
                drill = float(pad.attrib["drill"])
                sizes = annular.copper(rules, "Pad", drill, float(pad.get("diameter", "0")),
                                        len(self.layers) > 2)
                landings = {layer: _pad_shape(pad, x, y, angle, mirror, sizes[group])
                            for layer, group in zip(self.layers, ["top"] + ["inner"] * (len(self.layers) - 2)
                                                    + ["bottom"])}
                ports[key] = side, landings[side]
                self._barrel(copper, barrels, landings, x, y, drill, plating_mm)
        if any(v.get("shape", "round") != "round" for v in
               node.findall("via") + node.findall("./viastitch/template/via")):
            raise UnverifiedGeometry(f"{name}: unsupported non-round via landings")
        for via in self.vias[name]:
            landings = {layer: _disk(via.x, via.y, diameter) for layer, diameter in
                        annular.via_copper(self.design.rules, via, self.layers).items()}
            self._barrel(copper, barrels, landings, via.x, via.y, via.drill, plating_mm)

        shapes = {}
        for layer, pieces in copper.items():
            if layer not in self.layers:
                raise UnverifiedGeometry(f"{name}: copper uses unmapped layer {layer}")
            if not self.thickness.get(layer) or self.thickness[layer] <= 0:
                raise UnverifiedGeometry(f"{name}: copper thickness is missing for layer {layer}")
            if not all(p.is_valid and p.area > 0 for p in pieces):
                raise UnverifiedGeometry(f"{name}: invalid copper contour on layer {layer}")
            shape = S.union_all(pieces)
            for key, envelope in self.slots:
                if key in signal.contacts or shape.intersects(envelope):
                    raise UnverifiedGeometry(f"{name}: unsupported plated slot geometry at {key}")
            if layer in self.drills:
                shape = shape.difference(self.drills[layer])
            if self.profile is not None:
                shape = shape.intersection(self.profile)
            shapes[layer] = shape
        return shapes, ports, barrels

    def _barrel(self, copper, barrels, landings, x, y, drill, plating):
        hole = _disk(x, y, drill)
        if ((self.profile is not None and not self.profile.covers(hole))
                or hole.intersects(self.machined_holes)):
            raise UnverifiedGeometry(f"Plated barrel at {(x, y)} intersects a board edge, cutout or non-plated hole")
        if plating is None:
            raise UnverifiedGeometry("Specify via_plating_um for plated vias and through-hole pads")
        if plating * 2 >= drill:
            raise UnverifiedGeometry(f"Barrel plating is at least half the drill at {(x, y)}")
        if any(layer not in self.depths for layer in landings):
            raise UnverifiedGeometry("A physical stackup with dielectric thicknesses is required for plated barrels")
        for layer, shape in landings.items():
            copper[layer].append(shape)
        area = math.pi * plating * (drill - plating)
        barrels.append(Barrel((x, y), landings, area))
