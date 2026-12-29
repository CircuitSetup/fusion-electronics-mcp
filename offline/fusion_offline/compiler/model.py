"""Version-1 design validation, normalization, and pinned source loading."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import xml.etree.ElementTree as ET
from sys import float_info
from types import MappingProxyType
from typing import Any
from xml.parsers import expat

from ..routing_budget import ROUTING_BUDGET_DEFAULTS, ROUTING_BUDGET_MAXIMUMS
from ..part_placement import next_reference, reference
from . import SPEC_VERSION
from .canonical import canonical_digest, canonical_json_bytes, normalize_mm
from .paths import read_pinned_file

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.$@+!~-]+")
_INVALID_XML_TEXT = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _object(value, field, required="", optional=""):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    needed = set(required.split())
    unknown = value.keys() - needed - set(optional.split())
    if unknown:
        raise ValueError(f"{field} has unknown fields {sorted(unknown, key=str)}")
    if missing := needed - value.keys():
        raise ValueError(f"{field} is missing fields {sorted(missing)}")


def _list(value, field, minimum=0):
    if not isinstance(value, list) or len(value) < minimum:
        raise ValueError(f"{field} must be an array with at least {minimum} entries")
    return value


def _identifier(value, field, *, empty=False):
    if not isinstance(value, str) or not (_IDENTIFIER.fullmatch(value) or (empty and value == "")):
        raise ValueError(f"{field} must be a supported EAGLE identifier")


def _text(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if _INVALID_XML_TEXT.search(value):
        raise ValueError(f"{field} contains a character outside XML 1.0")


def _number(value, field, *, integer=False):
    if (type(value) not in (int, float) or (integer and type(value) is not int)
            or not -float_info.max <= value <= float_info.max):
        raise ValueError(f"{field} must be a finite {'integer' if integer else 'number'}")


def _boolean(value, field):
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")


def _unique(key, seen, field):
    if key in seen:
        raise ValueError(f"duplicate {field} {key!r}")
    seen.add(key)


def _asset(asset, field, *, library=False):
    _object(asset, field, "name path sha256" if library else "path sha256")
    path = asset["path"]
    if (not isinstance(path, str) or "\x00" in path
            or path.replace("\\", "/").startswith("//")
            or not (PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute())):
        raise ValueError(f"{field}.path must be an absolute local path")
    sha = asset["sha256"]
    if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", sha):
        raise ValueError(f"{field}.sha256 must be a 64-hex SHA-256")


def _xy(row):
    for axis in ("x", "y"):
        _number(row[axis], axis)


def _layer(value):
    _number(value, "layer", integer=True)
    if not 1 <= value <= 304:
        raise ValueError("layer must be a copper export layer ID (1 through 304)")


def _layers(value):
    seen = set()
    for layer in _list(value, "layers", 1):
        _layer(layer)
        _unique(layer, seen, "layer")


def _vertices(value, field, minimum):
    vertices = _list(value, field, minimum)
    if vertices and len(vertices) < 3:
        raise ValueError(f"{field} requires at least three vertices")
    for point in vertices:
        if not isinstance(point, list) or len(point) != 2:
            raise ValueError(f"{field} vertices must be [x, y]")
        _number(point[0], f"{field}.x")
        _number(point[1], f"{field}.y")


def _placement(row, *, separate=False):
    _object(row, "placement", "x y rotation side fixed" + (" ref" if separate else ""),
            "allow_outside off_grid optimize_placement")
    _xy(row)
    _number(row["rotation"], "board rotation")
    if not 0 <= row["rotation"] < 360:
        raise ValueError("board rotation must be in [0, 360)")
    if row["side"] not in ("top", "bottom"):
        raise ValueError("placement side must be top or bottom")
    _boolean(row["fixed"], "fixed")
    if "allow_outside" in row:
        _boolean(row["allow_outside"], "allow_outside")
    if "off_grid" in row:
        _boolean(row["off_grid"], "off_grid")
    if "optimize_placement" in row:
        _boolean(row["optimize_placement"], "optimize_placement")


def _sheets(schematic):
    _object(schematic, "schematic", "sheets")
    sheets = set()
    for row in _list(schematic["sheets"], "sheets"):
        _object(row, "sheet", "number", "description")
        number = row["number"]
        _number(number, "sheet number", integer=True)
        if number < 1:
            raise ValueError("sheet number must be positive")
        if "description" in row:
            _text(row["description"], "sheet description")
        _unique(number, sheets, "sheet")
    return sheets


def _parts(rows, libraries, sheets):
    parts, references = {}, set()
    for part in _list(rows, "parts"):
        _object(part, "part", "ref library deviceset device technology value attributes units board")
        for field in ("library", "deviceset", "device", "technology"):
            _identifier(part[field], field, empty=field in ("device", "technology"))
        ref = part["ref"]
        if ref is not None:
            _unique(reference(ref).casefold(), references, "ref")
        if part["library"] not in libraries:
            raise ValueError(f"unknown library {part['library']!r} for part {ref}")
        _text(part["value"], "value")
        attributes = part["attributes"]
        if not isinstance(attributes, dict):
            raise ValueError("attributes must be an object")
        for name, value in attributes.items():
            _identifier(name, "attribute name")
            _text(value, "attribute value")
        gates, gate_names = {}, set()
        for unit in _list(part["units"], "units", 1):
            _object(unit, "unit", "gate sheet x y rotation")
            _identifier(unit["gate"], "gate")
            _unique(unit["gate"].casefold(), gate_names, "gate")
            _number(unit["sheet"], "sheet", integer=True)
            if unit["sheet"] not in sheets:
                raise ValueError(f"unit refers to undeclared sheet {unit['sheet']}")
            _xy(unit)
            _number(unit["rotation"], "schematic rotation")
            if unit["rotation"] not in (0, 90, 180, 270):
                raise ValueError("schematic rotation must be 0, 90, 180, or 270")
            gates[unit["gate"]] = unit["sheet"]
        if ref is not None:
            parts[ref] = gates
        if part["board"] is not None:
            _placement(part["board"])
    return parts


def _board(board, parts, physical):
    _object(board, "board", "outline holes keepouts placements net_classes pours", "copper_layers")
    if "copper_layers" in board:
        layers = board["copper_layers"]
        _layers(layers)
        if len(layers) < 2 or layers != sorted(layers):
            raise ValueError("copper_layers must have at least two IDs in stack order")
    _vertices(board["outline"], "outline", 0)
    for hole in _list(board["holes"], "holes"):
        _object(hole, "hole", "x y drill")
        _xy(hole)
        _number(hole["drill"], "hole drill")
        if hole["drill"] <= 0:
            raise ValueError("hole drill must be positive")
    for keepout in _list(board["keepouts"], "keepouts"):
        _object(keepout, "keepout", "vertices layers")
        _vertices(keepout["vertices"], "keepout vertices", 3)
        _layers(keepout["layers"])
    for row in _list(board["placements"], "placements"):
        _placement(row, separate=True)
        _identifier(row["ref"], "placement ref")
        if row["ref"] not in parts:
            raise ValueError(f"placement refers to undeclared part {row['ref']}")
        _unique(row["ref"], physical, "placement")
    class_names, class_numbers = set(), set()
    for row in _list(board["net_classes"], "net_classes"):
        _object(row, "net class", "number name width drill", "clearances")
        _identifier(row["name"], "net class name")
        _number(row["number"], "net class number", integer=True)
        _unique(row["name"].casefold(), class_names, "net class name")
        _unique(row["number"], class_numbers, "net class number")
        if not 0 <= row["number"] <= 15:
            raise ValueError("net class number must be 0 through 15")
        for field in ("width", "drill"):
            _number(row[field], f"net class {field}")
            if row[field] < 0:
                raise ValueError(f"net class {field} must be nonnegative")
        clearances = row.get("clearances", {})
        if not isinstance(clearances, dict):
            raise ValueError("net class clearances must be an object")
        for name, value in clearances.items():
            _identifier(name, "clearance class name")
            _number(value, "class clearance")
            if value < 0:
                raise ValueError("class clearance must be nonnegative")


def _net_geometry(net):
    for wire in _list(net.get("wires", []), "wires"):
        _object(wire, "wire", "x1 y1 x2 y2 layer width")
        _layer(wire["layer"])
        for field in ("x1", "y1", "x2", "y2", "width"):
            _number(wire[field], f"wire {field}")
        if wire["width"] <= 0:
            raise ValueError("wire width must be positive")
    for via in _list(net.get("vias", []), "vias"):
        _object(via, "via", "x y drill extent", "diameter")
        _xy(via)
        extent = via["extent"]
        match = re.fullmatch(r"([1-9][0-9]{0,2})-([1-9][0-9]{0,2})", extent) if isinstance(extent, str) else None
        if match is None or not 1 <= int(match[1]) < int(match[2]) <= 304:
            raise ValueError("via extent must be two increasing copper export layer IDs")
        _number(via["drill"], "via drill")
        _number(via.get("diameter", 0), "via diameter")
        if via["drill"] <= 0 or via.get("diameter", 0) < 0:
            raise ValueError("via drill must be positive and diameter must be nonnegative")


def _nets(rows, parts, physical):
    nets, names, assigned_pins = {}, set(), set()
    board_nets = set()
    for net in _list(rows, "nets"):
        _object(net, "net", "name class pins schematic_style route", "port wires vias")
        name = net["name"]
        _identifier(name, "net name")
        _unique(name.casefold(), names, "net name")
        _identifier(net["class"], "net class")
        _boolean(net["route"], "route")
        if net["schematic_style"] not in ("wired", "labels"):
            raise ValueError("schematic_style must be wired or labels")
        if "port" in net and net["port"] not in ("inter-block", "inter-sheet"):
            raise ValueError("port must be inter-block or inter-sheet")
        has_physical_pin = False
        pin_sheets = set()
        for pin in _list(net["pins"], "pins", 1):
            _object(pin, "pin", "part gate pin")
            for field in ("part", "gate", "pin"):
                _identifier(pin[field], field)
            ref, gate = pin["part"], pin["gate"]
            if ref not in parts:
                raise ValueError(f"pin refers to undeclared part {ref}")
            if gate not in parts[ref]:
                raise ValueError(f"pin refers to unplaced gate {ref}.{gate}")
            _unique((ref, gate, pin["pin"].casefold()), assigned_pins, "pin")
            has_physical_pin |= ref in physical
            pin_sheets.add(parts[ref][gate])
        if net["route"] and not has_physical_pin:
            raise ValueError(f"routed net {name} needs physical contacts")
        if has_physical_pin:
            board_nets.add(name)
        if net["schematic_style"] == "labels" and (
            "port" not in net or (net["port"] == "inter-sheet" and len(pin_sheets) < 2)
        ):
            raise ValueError("labels require an explicit inter-block or inter-sheet port")
        _net_geometry(net)
        nets[name] = net
    return nets, board_nets


def _pours(rows, nets):
    for pour in _list(rows, "pours"):
        _object(pour, "pour", "net layer vertices width", "isolate rank thermals orphans")
        _identifier(pour["net"], "pour net")
        if pour["net"] not in nets:
            raise ValueError(f"pour refers to undeclared net {pour['net']}")
        _layer(pour["layer"])
        _vertices(pour["vertices"], "pour vertices", 3)
        _number(pour["width"], "pour width")
        _number(pour.get("isolate", 0), "pour isolate")
        if pour["width"] <= 0 or pour.get("isolate", 0) < 0:
            raise ValueError("pour width must be positive and isolate must be nonnegative")
        if "rank" in pour:
            _number(pour["rank"], "pour rank", integer=True)
            if not 1 <= pour["rank"] <= 6:
                raise ValueError("pour rank must be 1 through 6")
        for field in ("thermals", "orphans"):
            if field in pour:
                _boolean(pour[field], field)


def _matched_pairs(rows, board_nets):
    declared = set()
    for row in _list(rows, "matched_pairs"):
        if len(_list(row, "matched_pairs entry", 2)) != 2:
            raise ValueError("matched_pairs entries must be [positive_net, negative_net]")
        positive, negative = row
        for name in row:
            _identifier(name, "matched pair net")
            if name not in board_nets:
                raise ValueError(f"matched pair net {name} needs physical board contacts")
        folded = positive.casefold()
        if len(folded) <= 2 or not folded.endswith("_p") or negative.casefold() != folded[:-2] + "_n":
            raise ValueError("matched_pairs entries must use a common stem and ordered _P/_N suffixes")
        _unique((positive, negative), declared, "matched pair")

    by_name = {name.casefold(): name for name in board_nets}
    unintended = []
    for folded, positive in sorted(by_name.items()):
        if len(folded) > 2 and folded.endswith("_p"):
            negative = by_name.get(folded[:-2] + "_n")
            if negative is not None and (positive, negative) not in declared:
                unintended.append(f"{positive}/{negative}")
    if unintended:
        raise ValueError(
            f"Unintended Fusion automatic pairs: {', '.join(unintended)}. "
            "Declare intentional pairs in routing.matched_pairs or use _POS/_NEG for analog polarity."
        )


def _routing(routing, nets, *, board_nets):
    _object(routing, "routing", "selected_nets protected_nets policies budget",
            "require_fully_routed matched_pairs require_current_evidence")
    _matched_pairs(routing.get("matched_pairs", []), board_nets)
    if "require_fully_routed" in routing:
        _boolean(routing["require_fully_routed"], "require_fully_routed")
    if "require_current_evidence" in routing:
        _boolean(routing["require_current_evidence"], "require_current_evidence")
    listed = set()
    for field in ("selected_nets", "protected_nets"):
        for name in _list(routing[field], field):
            _identifier(name, field)
            if name not in nets:
                raise ValueError(f"{field} refers to undeclared net {name}")
            _unique(name, listed, "selected or protected net")
            if field == "selected_nets" and not nets[name]["route"]:
                raise ValueError(f"selected net {name} must allow routing")
    policies = routing["policies"]
    if not isinstance(policies, dict):
        raise ValueError("policies must be an object")
    for name, policy in policies.items():
        _identifier(name, "policy net")
        if name not in nets:
            raise ValueError(f"policy refers to undeclared net {name}")
        _object(policy, "policy", "", "allowed_layers max_vias_per_connection via_spans min_width_mm current "
                "route_group sensitive")
        if "route_group" in policy:
            _identifier(policy["route_group"], "route_group")
        if "sensitive" in policy:
            _boolean(policy["sensitive"], "sensitive")
        if "current" in policy:
            _current_evidence(name, policy["current"], nets[name].get("pins"))
        if "allowed_layers" in policy:
            _layers(policy["allowed_layers"])
        if "min_width_mm" in policy:
            _number(policy["min_width_mm"], "min_width_mm")
            if policy["min_width_mm"] <= 0:
                raise ValueError("min_width_mm must be positive")
        if "max_vias_per_connection" in policy:
            _budget_value("max_vias_per_connection", policy["max_vias_per_connection"])
        if "via_spans" in policy:
            spans = _list(policy["via_spans"], "via_spans")
            if len(spans) > 1:
                raise ValueError("via_spans must be empty or contain one increasing layer pair")
            for span in spans:
                _layers(span)
                if len(span) != 2 or span[0] >= span[1]:
                    raise ValueError("via_spans must be empty or contain one increasing layer pair")
    if routing.get("require_current_evidence"):
        missing = sorted(name for name in routing["selected_nets"] if "current" not in policies.get(name, {}))
        if missing:
            raise ValueError("missing current evidence for routing nets: " + ", ".join(missing))
    budget = routing["budget"]
    _object(budget, "budget", "", " ".join(ROUTING_BUDGET_MAXIMUMS))
    for field, value in budget.items():
        _budget_value(field, value)


def _current_evidence(net, current, pins):
    _object(current, f"{net} current", "expected_a basis sources", "delta_t_c")
    _number(current["expected_a"], f"{net} expected_a")
    delta_t = current.get("delta_t_c", 10)
    _number(delta_t, f"{net} delta_t_c")
    if current["expected_a"] < 0 or delta_t <= 0:
        raise ValueError(f"{net}: expected current must be nonnegative and temperature rise positive")
    _text(current["basis"], f"{net} current basis")
    if not current["basis"].strip():
        raise ValueError(f"{net}: describe how the expected current was calculated")
    connected = {pin["part"] for pin in pins} if pins is not None else None
    for source in _list(current["sources"], f"{net} current sources", 1):
        _object(source, f"{net} current source", "part datasheet section")
        _identifier(source["part"], f"{net} current source part")
        if connected is not None and source["part"] not in connected:
            raise ValueError(f"{net}: current source part {source['part']} does not connect to the net")
        for key in ("datasheet", "section"):
            _text(source[key], f"{net} current {key}")
            if not source[key].strip():
                raise ValueError(f"{net}: current source requires a datasheet and section")


def _budget_value(field, value):
    maximum = ROUTING_BUDGET_MAXIMUMS[field]
    _number(value, field, integer=not field.startswith("max_seconds_"))
    if not 0 < value <= maximum:
        raise ValueError(f"{field} must be positive and at most {maximum}")


def parse_design_spec(data: object) -> dict:
    """Check the JSON shape. Pinned asset and exact physical-pad checks follow."""
    _object(data, "design", "version name units templates libraries parts schematic board nets routing",
            "align_50mil")
    if "align_50mil" in data:
        _boolean(data["align_50mil"], "align_50mil")
    if type(data["version"]) is not int or data["version"] != SPEC_VERSION:
        raise ValueError("version must be 1")
    if data["units"] != "mm":
        raise ValueError("units must be mm")
    _identifier(data["name"], "design name")
    _object(data["templates"], "templates", "schematic board")
    for kind, asset in data["templates"].items():
        _asset(asset, f"templates.{kind}")
    libraries, library_names = set(), set()
    for library in _list(data["libraries"], "libraries"):
        _asset(library, "library", library=True)
        _identifier(library["name"], "library name")
        _unique(library["name"].casefold(), library_names, "library name")
        libraries.add(library["name"])
    sheets = _sheets(data["schematic"])
    parts = _parts(data["parts"], libraries, sheets)
    physical = {part["ref"] for part in data["parts"] if part["board"] is not None}
    _board(data["board"], parts, physical)
    nets, board_nets = _nets(data["nets"], parts, physical)
    _pours(data["board"]["pours"], nets)
    _routing(data["routing"], nets, board_nets=board_nets)
    return data


_MAX_SPEC_BYTES = 4 * 1024 * 1024
_MAX_XML_BYTES = 32 * 1024 * 1024
_MAX_TOTAL_XML_BYTES = 128 * 1024 * 1024
_MM_FIELDS = frozenset("x y x1 y1 x2 y2 width drill diameter isolate".split())
_SORT_KEYS = {
    "parts": ("ref",),
    "units": ("gate",),
    "nets": ("name",),
    "pins": ("part", "gate", "pin"),
    "sheets": ("number",),
    "placements": ("ref",),
    "net_classes": ("number",),
}
_SORTED_VALUES = frozenset(("selected_nets", "protected_nets", "allowed_layers", "layers", "matched_pairs"))
_VERTICES = frozenset(("outline", "vertices"))


@dataclass(frozen=True)
class PinnedAsset:
    path: str
    sha256: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class PinnedLibrary(PinnedAsset):
    name: str


@dataclass(frozen=True)
class DesignSpec:
    version: int
    name: str
    units: str
    templates: Mapping[str, PinnedAsset]
    libraries: tuple[PinnedLibrary, ...]
    parts: tuple[Mapping[str, Any], ...]
    schematic: Mapping[str, Any]
    board: Mapping[str, Any]
    nets: tuple[Mapping[str, Any], ...]
    routing: Mapping[str, Any]
    align_50mil: bool = False

    def to_canonical(self) -> dict[str, object]:
        """Use asset pins and names as identity independent of their local paths."""
        return {
            **({"align_50mil": True} if self.align_50mil else {}),
            "version": self.version,
            "name": self.name,
            "units": self.units,
            "templates": {
                kind: {"sha256": asset.sha256} for kind, asset in self.templates.items()
            },
            "libraries": [
                {"name": asset.name, "sha256": asset.sha256} for asset in self.libraries
            ],
            "parts": self.parts,
            "schematic": self.schematic,
            "board": self.board,
            "nets": self.nets,
            "routing": self.routing,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self)


def _freeze(value, field_name=""):
    if isinstance(value, dict):
        # Attribute names and policy net names are data, not schema fields.
        if field_name in ("attributes", "clearances", "policies"):
            return MappingProxyType({
                key: normalize_mm(item) if field_name == "clearances" else _freeze(item)
                for key, item in sorted(value.items())
            })
        return MappingProxyType({
            key: _freeze(item, key) for key, item in sorted(value.items())
        })
    if isinstance(value, list):
        if field_name in _VERTICES:
            return tuple(tuple(normalize_mm(axis) for axis in point) for point in value)
        if fields := _SORT_KEYS.get(field_name):
            value = sorted(value, key=lambda row: tuple(row[key] for key in fields))
        elif field_name in _SORTED_VALUES:
            value = sorted(value)
        frozen = tuple(_freeze(item) for item in value)
        if field_name in ("holes", "keepouts", "pours"):
            return tuple(sorted(frozen, key=canonical_json_bytes))
        return frozen
    if field_name in _MM_FIELDS:
        rounded = normalize_mm(value)
        if field_name in ("width", "drill", "diameter") and value > 0 and not rounded:
            raise ValueError(f"{field_name} rounds to zero at 0.0001 mm precision")
        return rounded
    if field_name == "rotation" or field_name.startswith("max_seconds_"):
        return float(value) or 0.0
    return value


def _align_placements_50mil(data):
    grid = Decimal("1.27")

    def snap(row):
        moved = False
        for axis in ("x", "y"):
            steps = (Decimal(str(row[axis])) / grid).to_integral_value(rounding=ROUND_HALF_UP)
            coordinate = normalize_mm(float(steps * grid))
            moved |= normalize_mm(row[axis]) != coordinate
            row[axis] = coordinate
        return moved

    overridden = {placement["ref"] for placement in data["board"]["placements"]}
    board_moved = False
    for part in data["parts"]:
        for unit in part["units"]:
            snap(unit)
        if part["board"] is not None and not part["board"].get("off_grid"):
            moved = snap(part["board"])
            board_moved |= moved and part["ref"] not in overridden
    for placement in data["board"]["placements"]:
        if not placement.get("off_grid"):
            board_moved |= snap(placement)
    if board_moved and any(net.get("wires") or net.get("vias") for net in data["nets"]):
        raise ValueError("50 mil alignment would move board placements with explicit preroutes")


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _validate_source_xml(data: bytes, path: str) -> None:
    def xml_decl(_version, encoding, _standalone):
        if encoding is not None and encoding.lower() != "utf-8":
            raise ValueError(f"source XML must declare UTF-8: {path}")

    def doctype(name, system, public, internal):
        # Preserve the ordinary EAGLE doctype without resolving its external DTD.
        if name != "eagle" or system not in (None, "eagle.dtd") or public or internal:
            raise ValueError(f"source XML entity declarations or external DTDs are unsupported: {path}")

    def skipped_entity(name, _is_parameter):
        raise ValueError(f"source XML entity reference {name!r} is unsupported: {path}")

    parser = expat.ParserCreate("UTF-8")
    parser.XmlDeclHandler = xml_decl
    parser.StartDoctypeDeclHandler = doctype
    parser.SkippedEntityHandler = skipped_entity
    try:
        parser.Parse(data.decode("utf-8"), True)
    except (expat.ExpatError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid UTF-8 source XML {path}: {exc}") from exc


def load_design_spec(path: str, expected_sha256: str) -> DesignSpec:
    """Load a pinned JSON design and verify all local XML source bytes."""
    raw = read_pinned_file(path, expected_sha256, _MAX_SPEC_BYTES)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("design must be a UTF-8 JSON document") from exc
    parse_design_spec(data)
    align_50mil = data.get("align_50mil", False)
    if align_50mil:
        _align_placements_50mil(data)
    remaining = _MAX_TOTAL_XML_BYTES

    from .native import NATIVE_FORMATS, read_fusion_xml

    def load_asset(row, kind=None):
        nonlocal remaining
        source, pin = row["path"], row["sha256"].lower()
        payload = read_pinned_file(source, pin, min(_MAX_XML_BYTES, remaining))
        native = kind is not None and source.lower().endswith(NATIVE_FORMATS[kind])
        xml = read_fusion_xml(payload, kind) if native else payload
        if max(len(payload), len(xml)) > min(_MAX_XML_BYTES, remaining):
            raise ValueError(f"template XML exceeds the compiler input limit: {source}")
        _validate_source_xml(xml, source)
        remaining -= max(len(payload), len(xml))
        return source, pin, payload

    templates = MappingProxyType({
        kind: PinnedAsset(*load_asset(row, kind)) for kind, row in sorted(data["templates"].items())
    })
    if sum(templates[kind].path.lower().endswith(extension) for kind, extension in NATIVE_FORMATS.items()) == 1:
        raise ValueError("use both Fusion templates (.fsch and .fbrd) or both EAGLE XML templates")
    libraries = tuple(
        PinnedLibrary(*load_asset(row), name=row["name"])
        for row in sorted(data["libraries"], key=lambda row: row["name"])
    )
    if any(part["ref"] is None for part in data["parts"]):
        definitions = {asset.name: ET.fromstring(asset.data) for asset in libraries}
        occupied = {part["ref"] for part in data["parts"] if part["ref"] is not None}
        for part in data["parts"]:
            if part["ref"] is not None:
                continue
            deviceset = next((ds for ds in definitions[part["library"]].findall(".//deviceset")
                              if ds.get("name") == part["deviceset"]), None)
            if deviceset is None:
                raise ValueError(f"Unknown deviceset {part['deviceset']!r} for automatic reference designator")
            part["ref"] = next_reference(deviceset.get("prefix") or "U", occupied)
            occupied.add(part["ref"])
    return DesignSpec(
        version=data["version"], name=data["name"], units=data["units"],
        templates=templates, libraries=libraries,
        parts=_freeze(data["parts"], "parts"), schematic=_freeze(data["schematic"]),
        board=_freeze(data["board"]), nets=_freeze(data["nets"], "nets"),
        routing=_freeze(data["routing"]),
        align_50mil=align_50mil,
    )
