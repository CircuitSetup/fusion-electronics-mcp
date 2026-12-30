"""Check a CAM output (gerbers + drills, zip or folder) against the design.

The RS-274X / Excellon parsers, layer classification and drill matching are
ported from Groundplane's fabhub gerbercheck (same authors, MIT here). The
check itself is new: instead of comparing two gerber sets, it compares the
CAM output with the board export the gerbers should represent:
- the layer set is complete (copper count = stackup, mask, silk, paste where
  the board has SMD pads, outline, drill);
- the outline's size is the board's;
- every drilled hole of the design (pads, vias, holes) is in the drill files,
  diameter and position, and nothing extra is;
- plated SLOT pads have matching straight cuts and plating or copper evidence;
- every SMD pad has paste and a mask opening over it (flash, stroke or
  region: Fusion strokes rounded pads); flash counts are reported too.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import product

from .compiler.paths import normalize_artifact_path
from .design import parse_board_design, via_span
from .eagle import parse_rot, Pad as LibraryPad, UnverifiedGeometry, population, selected_variant
from .stitch import _inside_poly, outline_contours, polygon_points, segments_intersect


@dataclass
class GerberStats:
    path: str = ""
    unit: str = "mm"
    flashes: int = 0
    draws: int = 0
    apertures: int = 0
    artwork: bool = False
    bbox: tuple[float, float, float, float] | None = None   # minx, miny, maxx, maxy

    @property
    def size(self) -> tuple[float, float] | None:
        if not self.bbox:
            return None
        return (round(self.bbox[2] - self.bbox[0], 3), round(self.bbox[3] - self.bbox[1], 3))


_FS_RE = re.compile(r"%FS(?P<zeros>[LT]?)A?X(?P<xi>\d)(?P<xd>\d)Y(?P<yi>\d)(?P<yd>\d)\*%")
_COORD_RE = re.compile(r"(?:X(?P<x>-?\d+))?(?:Y(?P<y>-?\d+))?(?:I-?\d+)?(?:J-?\d+)?"
                       r"D(?P<op>0?[123])\*")


def copper_artwork(text: str) -> bool:
    """Require a dark flash, draw or filled contour in a complete Gerber file."""
    if not (_FS_RE.search(text) and ("%MOMM*%" in text or "%MOIN*%" in text) and text.rstrip().endswith("M02*")):
        return False
    try:
        return _gerber_ops(text, "copper", artwork_only=True)
    except ValueError:
        return False


def parse_gerber(path: str) -> GerberStats:
    st = GerberStats(path=path)
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    st.artwork = copper_artwork(text)

    m = _FS_RE.search(text)
    int_digits, dec_digits, trailing_omit = 3, 4, False
    if m:
        int_digits, dec_digits = int(m.group("xi")), int(m.group("xd"))
        trailing_omit = m.group("zeros") == "T"
    st.unit = "in" if "%MOIN*%" in text else "mm"
    scale = 10.0 ** dec_digits
    st.apertures = len(re.findall(r"%ADD\d+", text))

    def coord(raw: str) -> float:
        if trailing_omit:
            neg = raw.startswith("-")
            digits = raw.lstrip("-").ljust(int_digits + dec_digits, "0")
            v = int(digits)
            return (-v if neg else v) / scale
        return int(raw) / scale

    x = y = 0.0
    minx = miny = math.inf
    maxx = maxy = -math.inf

    def commit(px: float, py: float) -> None:
        nonlocal minx, miny, maxx, maxy
        minx, miny = min(minx, px), min(miny, py)
        maxx, maxy = max(maxx, px), max(maxy, py)

    for cm in _COORD_RE.finditer(text):
        px, py = x, y
        if cm.group("x") is not None:
            x = coord(cm.group("x"))
        if cm.group("y") is not None:
            y = coord(cm.group("y"))
        op = cm.group("op").lstrip("0")
        if op == "1":
            st.draws += 1
            commit(px, py)   # a stroke covers its start point too
            commit(x, y)
        elif op == "3":
            st.flashes += 1
            commit(x, y)
    if minx is not math.inf:
        st.bbox = (minx, miny, maxx, maxy)
    if st.unit == "in" and st.bbox:
        st.bbox = tuple(v * 25.4 for v in st.bbox)  # normalize to mm
    return st


# ---------------------------------------------------------------------------
# Excellon parsing


Point = tuple[float, float]
Span = tuple[int, int]


def copper_id(n: int) -> int:
    """Match bottom-side layer IDs across EAGLE, legacy Fusion and native CAM."""
    for bottom, first in ((16, 9), (64, 57), (304, 257)):
        if first <= n <= bottom:
            return n - bottom
    return n


THROUGH = (1, 0)


@dataclass
class Slot:
    width: float
    start: Point
    end: Point
    source: str
    plated: bool | None = None

    def same_path(self, other, tol):
        return any(math.dist(self.start, a) <= tol and math.dist(self.end, b) <= tol
                   for a, b in ((other.start, other.end), (other.end, other.start)))

    @property
    def length(self):
        return math.dist(self.start, self.end) + self.width


@dataclass
class DrillFile:
    path: str = ""
    holes: list[tuple[float, float, float]] = field(default_factory=list)   # (dia, x, y)
    slots: list[Slot] = field(default_factory=list)
    # Keep the public (diameter, x, y) triples used by clearance and placement.
    specs: list[tuple[str | None, Span | None]] = field(default_factory=list)
    owners: list[str] = field(default_factory=list)

    def add_hole(self, diameter, x, y, kind, span=THROUGH, owner=""):
        if not 0 < diameter < math.inf or not math.isfinite(x) or not math.isfinite(y):
            raise UnverifiedGeometry(f"Invalid drill diameter or coordinates for {owner or self.path}")
        self.holes.append((diameter, x, y))
        self.specs.append((kind, span))
        self.owners.append(owner)

    @property
    def histogram(self) -> dict[float, int]:
        h: dict[float, int] = {}
        for d, _, _ in self.holes:
            h[d] = h.get(d, 0) + 1
        return dict(sorted(h.items()))


_TOOL_DEF_RE = re.compile(r"^T(\d+)C([\d.]+)")
_TOOL_SEL_RE = re.compile(r"^T(\d+)\s*$")
_XY_RE = re.compile(r"(?:X([+-]?[\d.]+))?(?:Y([+-]?[\d.]+))?")
_FMT_RE = re.compile(r"^(?:METRIC|INCH)\s*,\s*[LT]Z\s*,\s*(0+)\.(0+)")


def parse_excellon(path: str) -> DrillFile:
    with open(path, encoding="utf-8", errors="replace") as f:
        return read_excellon(f, path)


def read_excellon(lines, path: str, *, hit_lines=None) -> DrillFile:
    df = DrillFile(path=path)
    tools: dict[int, float] = {}
    cur = 0.0
    unit_scale = None
    dec_digits = 0    # for decimal-point-less coordinate styles (e.g. EAGLE METRIC,TZ,000.000)
    digits = 0
    started = finished = fmat2 = unit_confirmed = False
    in_header = True
    name = os.path.basename(path)
    match = re.search(r"(?:^|[._ -])drills?[_-](\d+)[_-](\d+)(?=[._ -]|$)", name, re.I)
    span = (copper_id(int(match[1])), copper_id(int(match[2]))) if match else None

    def unsupported(reason):
        raise UnverifiedGeometry(f"Unverified Excellon geometry in {name}: {reason}")

    def point(code, previous=None):
        match = _XY_RE.fullmatch(code)
        if not code or not match or (previous is None and None in match.groups()):
            unsupported(f"incomplete coordinates {code!r}")

        def val(raw, axis):
            if raw is None:
                return previous[axis]
            if "." not in raw and dec_digits:
                # Excellon LZ keeps leading zeros, TZ keeps trailing zeros.
                raw = raw.ljust(digits + int(raw.startswith(("-", "+"))), "0")
                return int(raw) * unit_scale / 10 ** dec_digits
            return float(raw) * unit_scale

        try:
            return val(match[1], 0), val(match[2], 1)
        except ValueError:
            unsupported(f"invalid coordinates {code!r}")

    def slot(a, b):
        if not (0 < cur < math.inf and 0 < math.dist(a, b) < math.inf):
            unsupported("invalid slot width or endpoints")
        df.slots.append(Slot(cur, a, b, name, plated))

    plated = None
    if re.search(r"(?:^|[._ -])(?:NPTH|NON[-_ ]?PLATED|UNPLATED)(?=[._ -]|$)", name, re.I):
        plated = False
    elif re.search(r"(?:^|[._ -])(?:PTH|PLATED)(?=[._ -]|$)", name, re.I):
        plated = True
    position = start = end = center = None
    cutting = False
    for index, line in enumerate(lines):
        if m := re.search(r";.*(?:TYPE=|FileFunction,)(NON[-_ ]?PLATED|PLATED|NPTH|PTH)\b", line, re.I):
            declared = m[1].upper() in ("PTH", "PLATED")
            if plated is not None and declared != plated:
                unsupported("conflicting plating declarations")
            plated = declared
        line = line.split(";", 1)[0].strip().upper()
        if not line:
            continue
        if not started:
            if line != "M48":
                unsupported("missing M48 header")
            started = True
            continue
        if finished:
            unsupported("commands after M30")
        if line in ("G90", "ICI,OFF") and start is None:
            continue
        if in_header:
            if line == "FMAT,2" and not fmat2 and unit_scale is None:
                fmat2 = True
                continue
            fmt = _FMT_RE.fullmatch(line)
            if fmt or re.fullmatch(r"(?:METRIC|INCH)(?:,[LT]Z)?|M7[12]", line):
                if unit_scale is not None:
                    unsupported("multiple unit declarations")
                unit_scale = 25.4 if line.startswith(("INCH", "M72")) else 1.0
                if fmt:
                    dec_digits = len(fmt[2])
                    digits = len(fmt[1]) + dec_digits if "LZ" in line else 0
            elif unit_scale is None:
                unsupported("missing units")
            elif line in ("%", "M95"):
                in_header = False
            elif m := _TOOL_DEF_RE.fullmatch(line):
                tool, diameter = int(m[1]), float(m[2]) * unit_scale
                if not tool or tool in tools or not 0 < diameter < math.inf:
                    unsupported(f"invalid or duplicate tool {line}")
                tools[tool] = diameter
            else:
                unsupported(f"unexpected header command {line}")
            continue
        # Fusion repeats the metric mode after the header, before selecting a tool.
        if line == "M71" and unit_scale == 1.0 and not unit_confirmed and not cur and position is None and start is None:
            unit_confirmed = True
            continue
        if start is not None:
            if line == "M15" and not cutting:
                cutting = True
            elif cutting and end is None and (m := re.fullmatch(r"G0?1([XY].*)", line)):
                end = point(m[1], start)
            elif line == "M16" and end is not None:
                slot(start, end)
                # Fusion follows a routed slot with its center, before returning to G05.
                center = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
                position, start, end, cutting = end, None, None, False
            else:
                unsupported(f"unsupported or incomplete slot route at {line}")
            continue
        if center is not None:
            if line.startswith(("X", "Y")) and "G85" not in line and math.dist(point(line, position), center) < 0.001:
                position, center = center, None
                continue
            center = None
        if m := _TOOL_SEL_RE.fullmatch(line):
            tool = int(m[1])
            if tool and tool not in tools:
                unsupported(f"undefined tool {line}")
            cur = tools.get(tool, 0.0)
        elif line == "M30":
            finished = True
        elif "G85" in line:
            a, b = line.split("G85", 1)
            origin = point(a, position)
            position = point(b, origin)
            slot(origin, position)
        elif m := re.fullmatch(r"G0?0([XY].*)", line):
            start = point(m[1], position)
        elif line.startswith(("X", "Y")):
            position = point(line, position)
            if not 0 < cur < math.inf or not all(map(math.isfinite, position)):
                unsupported("invalid drill tool or coordinates")
            df.add_hole(cur, *position, {True: "PTH", False: "NPTH", None: None}[plated], span)
            if hit_lines is not None:
                hit_lines.append(index)
        elif line not in ("G05", "G5"):
            unsupported(line)
    if start is not None:
        unsupported("incomplete slot route")
    if not finished:
        unsupported("incomplete program, missing M30")
    return df



def match_drills(golden: DrillFile, made: DrillFile, tol: float = 0.02) -> dict:
    """Consume each compatible hit once, including hits across bucket boundaries."""
    def bucket(d, x, y):
        step = max(2 * tol, 1e-9)
        return math.floor(d / .02), math.floor(x / step), math.floor(y / step)

    def compatible(i, j):
        if not golden.specs or not made.specs:
            return True
        kind, span = golden.specs[i]
        actual, extent = made.specs[j]
        return ((actual is None or (kind == "NPTH") == (actual == "NPTH"))
                and span == (extent or THROUGH))

    pool = defaultdict(set)
    for j, hole in enumerate(made.holes):
        pool[bucket(*hole)].add(j)
    left_g = []
    for i, (d, x, y) in enumerate(golden.holes):
        cells = product(*(range(n - 1, n + 2) for n in bucket(d, x, y)))
        hit = min((j for cell in cells for j in pool.get(cell, ())
                   for d2, x2, y2 in [made.holes[j]]
                   if abs(d2 - d) <= min(.01, tol) and abs(x2 - x) <= tol and abs(y2 - y) <= tol and compatible(i, j)),
                  default=None)
        if hit is None:
            left_g.append((d, x, y))
        else:
            pool[bucket(*made.holes[hit])].remove(hit)
    left_m = [made.holes[j] for j in sorted(j for cell in pool.values() for j in cell)]
    return {"matched": len(golden.holes) - len(left_g), "golden_total": len(golden.holes),
            "made_total": len(made.holes), "unmatched_golden": left_g, "unmatched_made": left_m,
            "flipped_y": False}



def _is_bottom(n: str, tok: str) -> bool:
    """True when a lower-cased fab filename names the bottom side. Handles the
    full word ('bottom'), Fusion's abbreviation ('_bot'), the kicad 'b_<layer>'
    prefix, and Protel bottom extensions (.gbs/.gbp/.gbo)."""
    return ("bottom" in n or "_bot" in n or "b_" + tok in n
            or n.endswith(("gbs", "gbp", "gbo")))


def classify(filename: str) -> tuple[str, str] | None:
    """(kind, side) for a single fab file, across the naming conventions in use
    here: Fusion's descriptive CAM ('copper_top_l1.gbr', 'soldermask_bottom.gbr'),
    Fusion's numbered/abbreviated CAM ('copper_l1.gbr', 'Soldermask_Bot.gbr',
    'Legend_Top.gbr', 'Paste_Bot.gbr', 'Profile_NP.gbr'), and kicad-cli
    ('board-F_Cu.gtl', 'board-B_Mask.gbs', 'board.drl').

    Copper named by layer number alone carries no side, so each such file tags
    ('copper','inner') here; classify_files() resolves the true top/bottom across
    the whole set. Explicit inner copper tags ('copper','inner') too, and the set
    comparator pairs those by sorted order. None = not a fab layer (.gbrjob etc)."""
    n = filename.lower()
    if n.endswith((".xln", ".drl", ".drd", ".rou")):
        return ("drill", "")
    if ("profile" in n or "edge_cuts" in n or "boardoutline" in n or n.endswith((".gm1", ".gml", ".gko"))
            or re.search(r"(?:^|[._ -])(?:mill(?:ing)?|rout(?:es?|ing)?)(?:$|[._ -])", n)):
        return ("profile", "")
    if "drill" in n:
        return ("drill", "")
    for kind, hints in (("silk", ("silk", "legend", ".gto", ".gbo")), ("mask", ("mask", ".gts", ".gbs")),
                        ("paste", ("paste", ".gtp", ".gbp"))):
        if any(h in n for h in hints):
            return (kind, "bottom" if _is_bottom(n, kind) else "top")
    if n.endswith(("toplayer.ger", "bottomlayer.ger")):
        return ("copper", "bottom" if "bottomlayer" in n else "top")
    if "copper" in n or "internalplane" in n or "_cu" in n or n.endswith((".gtl", ".gbl", ".g1", ".g2", ".g3", ".g4")):
        if "top" in n or "f_cu" in n or n.endswith(".gtl"):
            return ("copper", "top")
        if "bottom" in n or "b_cu" in n or "_bot" in n or n.endswith(".gbl"):
            return ("copper", "bottom")
        return ("copper", "inner")
    return None


def classify_files(paths: list[str]) -> list[tuple[str, tuple[str, str] | None]]:
    """classify() every path, then resolve numbered copper across the whole set.

    A CAM job that names copper by layer number only ('copper_l1.gbr' ...
    'copper_l8.gbr') gives classify() no side to read, so it tags each one
    ('copper','inner'). When a set has such copper and NOT ONE file names a copper
    side, the lowest layer number becomes top, the highest bottom, the rest inner.
    Sets that already name a side (copper_top_l1, *_Cu, .gtl/.gbl) are returned
    exactly as classify() tagged them, so the descriptive and kicad conventions
    are untouched."""
    tagged = [(p, classify(os.path.basename(p))) for p in paths]
    coppers = [k for _, k in tagged if k and k[0] == "copper"]
    if len(coppers) >= 2 and not any(side in ("top", "bottom") for _, side in coppers):
        nums: dict[str, int] = {}
        for p, k in tagged:
            if k and k[0] == "copper":
                m = re.search(r"_l(\d+)", os.path.basename(p).lower())
                if m:
                    nums[p] = int(m.group(1))
        if len(nums) == len(coppers) and len(set(nums.values())) == len(nums):
            lo, hi = min(nums.values()), max(nums.values())
            side_of = {p: ("top" if v == lo else "bottom" if v == hi else "inner")
                       for p, v in nums.items()}
            tagged = [(p, ("copper", side_of[p]) if p in side_of else k)
                      for p, k in tagged]
    return tagged




# ---------------------------------------------------------------------------
# check against the design


def _f(el, k, d=0.0):
    v = el.get(k)
    return float(v) if v not in (None, "") else d


def _xf(px, py, x, y, angle, mirror):
    a = math.radians(angle)
    rx, ry = px * math.cos(a) - py * math.sin(a), px * math.sin(a) + py * math.cos(a)
    if mirror:
        rx = -rx
    return x + rx, y + ry


def design_holes(root: ET.Element, *, checkpoint=None, include_slots=True, design=None) -> tuple[DrillFile, dict]:
    """Every drilled hole of the board export (pad drills, via drills, package
    and board holes), plus pad counts per side for the report."""
    board = root.find("./drawing/board")
    df = DrillFile(path="design")
    counts = {"smd_top": 0, "smd_bottom": 0, "tht_pads": 0, "vias": 0, "holes": 0}
    pkgs = {(lib.get("name"), pk.get("name")): pk for lib in board.iterfind("./libraries/library")
            for pk in lib.iterfind("./packages/package")}
    if len(pkgs) != len(board.findall("libraries/library/packages/package")):
        raise UnverifiedGeometry("Ambiguous board package definitions")

    def xy(node):
        point = tuple(float(node.get(axis, "nan")) for axis in ("x", "y"))
        if not all(map(math.isfinite, point)):
            raise UnverifiedGeometry(f"Invalid {node.tag} coordinates for {node.get('name', 'drill')}")
        return point

    signals = board.findall("./signals/signal")
    if len({signal.get("name") for signal in signals}) != len(signals):
        raise UnverifiedGeometry("Ambiguous board signal names")
    for via in board.iterfind("./signals/signal/via"):
        xy(via)
    for el in board.iterfind("./elements/element"):
        if checkpoint:
            checkpoint()
        pk = pkgs.get((el.get("library"), el.get("package")))
        if pk is None:
            raise UnverifiedGeometry(f"Missing package for {el.get('name')}")
        ang, mir = parse_rot(el.get("rot"))
        ex, ey = xy(el)
        for p in pk.iterfind("pad"):
            xy(p)
            pad = LibraryPad.from_xml(p)
            pad.require_supported_geometry(el.get("name"), drill_only=True)
            if pad.shape == "slot":
                if not include_slots:
                    raise UnverifiedGeometry(f"Unverified SLOT excluded for {el.get('name')}.{pad.name}")
                ends = [_xf(*point, ex, ey, ang, mir) for point in pad.slot_ends()]
                df.slots.append(Slot(pad.drill, *ends, f"{el.get('name')}.{pad.name}", True))
            else:
                df.add_hole(pad.drill, *_xf(pad.x, pad.y, ex, ey, ang, mir), "PTH",
                            owner=f"{el.get('name')}.{pad.name}")
            counts["tht_pads"] += 1
        for index, h in enumerate(pk.iterfind("hole"), 1):
            x, y = _xf(*xy(h), ex, ey, ang, mir)
            df.add_hole(_f(h, "drill"), x, y, "NPTH", owner=f"{el.get('name')}.hole{index}")
            counts["holes"] += 1
        for s in pk.iterfind("smd"):
            top = (s.get("layer") == "1") != mir
            counts["smd_top" if top else "smd_bottom"] += 1
    if design is None and board.find("./signals/signal/viastitch") is not None:
        design = parse_board_design(root)
    if design is not None:
        stack = design.copper_layers
        for signal in design.signals.values():
            for via in signal.physical_vias(stack):
                if checkpoint:
                    checkpoint()
                layers = via_span(stack, via.extent)
                df.add_hole(via.drill, via.x, via.y, "VIA", (copper_id(layers[0]), copper_id(layers[-1])), signal.name)
                counts["vias"] += 1
    else:
        for s in board.iterfind("./signals/signal"):
            for v in s.iterfind("via"):
                if checkpoint:
                    checkpoint()
                df.add_hole(_f(v, "drill"), _f(v, "x"), _f(v, "y"), "VIA")
                counts["vias"] += 1
    for index, h in enumerate(board.iterfind("./plain/hole"), 1):
        df.add_hole(_f(h, "drill"), *xy(h), "NPTH", owner=f"board.hole{index}")
        counts["holes"] += 1
    return df, counts


def required_copper(root, stack, holes, counts):
    """Layers with positive evidence of source copper. Unused planes may be blank."""
    if counts["tht_pads"]:
        return set(stack)
    used = {int(node.get("layer")) for node in root.iterfind("./drawing/board/signals/signal/*[@layer]")
            if node.tag in ("wire", "polygon", "polygonshape", "polygonpour") and node.get("pour") != "cutout"}
    if counts["smd_top"]:
        used.add(stack[0])
    if counts["smd_bottom"]:
        used.add(stack[-1])
    ids = [copper_id(n) for n in stack]
    for kind, span in set(holes.specs):
        if kind == "VIA":
            used.update(stack[ids.index(span[0]):ids.index(span[1]) + 1])
    return used.intersection(stack)


def _arc(a, b, centre, sweep):
    """Sample a profile arc to 1 µm sagitta, keeping both exact join points."""
    radius = math.dist(a, centre)
    if (not 0 < radius < math.inf or abs(radius - math.dist(b, centre)) > .002
            or not 0 < abs(sweep) <= math.tau):
        raise UnverifiedGeometry("invalid profile arc centre or sweep")
    step = 2 * math.acos(max(.99, 1 - .001 / radius))
    if not step or abs(sweep) > 4096 * step:
        raise UnverifiedGeometry("profile arc exceeds subdivision limit")
    n = max(2, math.ceil(abs(sweep) / step))
    x, y = centre
    start = math.atan2(a[1] - y, a[0] - x)
    return [a, *((x + radius * math.cos(start + k*sweep/n), y + radius * math.sin(start + k*sweep/n))
                 for k in range(1, n)), b]


def _source_contours(nodes, xf):
    from .si import arc_centre
    edges = []
    for node in nodes:
        if node.tag == "wire":
            a, b = ((float(node.attrib[f"x{i}"]), float(node.attrib[f"y{i}"])) for i in (1, 2))
            curve = _f(node, "curve")
            if a == b or not abs(curve) < 360:
                raise UnverifiedGeometry("invalid design outline wire")
            points = _arc(a, b, arc_centre(*a, *b, curve)[:2], math.radians(curve)) if curve else [a, b]
        elif node.tag == "circle":
            x, y, radius = (float(node.attrib[k]) for k in ("x", "y", "radius"))
            if radius <= 0:
                raise UnverifiedGeometry("invalid design outline circle")
            points = _arc((x + radius, y), (x + radius, y), (x, y), math.tau)
        elif node.tag == "rectangle":
            x1, y1, x2, y2 = (float(node.attrib[k]) for k in ("x1", "y1", "x2", "y2"))
            centre = (x1 + x2) / 2, (y1 + y2) / 2
            angle, mirror = parse_rot(node.get("rot"))
            points = [_xf(x - centre[0], y - centre[1], *centre, angle, mirror)
                      for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1))]
        else:
            raise UnverifiedGeometry(f"unsupported design outline geometry ({node.tag})")
        # Transform the sampled local arc so a mirror reverses its handedness too.
        world = [xf(*p) for p in points]
        edges.extend((*a, *b) for a, b in zip(world, world[1:]))
    return outline_contours(edges) if edges else []


def _size(contours):
    x, y = zip(*(point for contour in contours for point in contour))
    if not all(map(math.isfinite, (*x, *y))):
        raise UnverifiedGeometry("non-finite profile coordinates")
    return round(max(x) - min(x), 3), round(max(y) - min(y), 3)


def _source_outline(board: ET.Element):
    from .footprints import packages, transform
    pkgs = packages(board)
    contours = _source_contours(board.findall("./plain/*[@layer='20']"), lambda x, y: (x, y))
    if not contours or min(size := _size(contours)) <= 0:
        raise UnverifiedGeometry("the design has no measurable Dimension outline")
    contours.extend(_source_contours(board.findall("./plain/*[@layer='46']"), lambda x, y: (x, y)))
    for element in board.findall("elements/element"):
        package = pkgs.get((element.get("library"), element.get("package")))
        if package is None:
            raise UnverifiedGeometry(f"missing package for {element.get('name')}")
        xf, _, _ = transform(element)
        for layer in ("20", "46"):
            contours.extend(_source_contours(package.findall(f"*[@layer='{layer}']"), xf))
    return size, contours


MAX_CAM_MEMBERS = 1024
MAX_CAM_MEMBER_BYTES = 64 * 1024 * 1024
MAX_CAM_BYTES = 256 * 1024 * 1024


def cam_files(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Check the whole directory before decompressing any fabrication files."""
    entries = archive.infolist()
    if (len(entries) > MAX_CAM_MEMBERS or any(f.file_size > MAX_CAM_MEMBER_BYTES for f in entries)
            or sum(f.file_size for f in entries) > MAX_CAM_BYTES):
        raise ValueError("CAM ZIP exceeds member count or expanded size limit")
    names = set()
    for entry in entries:
        name = entry.filename.removesuffix("/")
        if normalize_artifact_path(name) != name or name.casefold() in names:
            raise ValueError(f"Unsafe or duplicate CAM ZIP member: {name!r}")
        names.add(name.casefold())
    return [f for f in entries if not f.is_dir()]


def check(path: str, root: ET.Element, copper_layers: int, tol_mm: float = 0.05) -> dict:
    if zipfile.is_zipfile(path):
        with tempfile.TemporaryDirectory(prefix="fusion-mcp-gerbers-") as tmp, zipfile.ZipFile(path) as z:
            files = cam_files(z)
            ignored = []
            for member in files:
                name = os.path.basename(member.filename)
                if classify(name):
                    z.extract(member, tmp)
                else:
                    ignored.append(name)
            result = check(tmp, root, copper_layers, tol_mm)
            result["ignored_files"] = sorted(ignored)
            return result
    if not os.path.isdir(path):
        raise ValueError(f"{path} is neither a folder nor a zip file")
    tagged = classify_files([os.path.join(dp, f) for dp, _, fs in os.walk(path) for f in fs])
    layers: dict[tuple[str, str], list[str]] = {}
    for p, k in tagged:
        if p.lower().endswith(".rou"):
            with open(p, "rb") as stream:
                if b"%FS" in stream.read(4096):
                    k = ("profile", "")
        if k:
            layers.setdefault(k, []).append(p)
    ignored = sorted(os.path.basename(p) for p, k in tagged if not k)
    problems: list[str] = []
    info: dict = {}
    board = root.find("./drawing/board")
    outline, source_problem = None, None
    try:
        outline, contours = _source_outline(board)
    except (KeyError, ValueError) as exc:
        source_problem = str(exc)
    try:
        design = parse_board_design(root)
        holes, counts = design_holes(root, include_slots=True, design=design)
    except ValueError as exc:
        return {"ok": False, "status": "unverified", "problems": [str(exc)], "ignored_files": ignored}
    has_bottom_silk = any(t.get("layer") == "22" for t in board.iterfind("./plain/text"))

    copper = {s: layers.get(("copper", s), []) for s in ("top", "inner", "bottom")}
    n_cu = sum(len(v) for v in copper.values())
    info["copper_files"] = {s: sorted(os.path.basename(p) for p in v) for s, v in copper.items()}
    if n_cu != copper_layers:
        problems.append(f"{n_cu} copper layers in the CAM output, the stackup has {copper_layers}")
    for s in ("top", "bottom"):
        if len(copper[s]) != 1:
            problems.append(f"expected one {s} copper file, found {len(copper[s])}")
        nm = len(layers.get(("mask", s), []))
        if nm != 1:
            problems.append(f"expected one {s} solder mask file, found {nm}")
    if not layers.get(("silk", "top")):
        problems.append("no top silkscreen file")
    if has_bottom_silk and not layers.get(("silk", "bottom")):
        problems.append("the board has bottom silkscreen text but there is no bottom silkscreen file")

    prof = layers.get(("profile", ""), [])
    profile = []
    if not prof:
        problems.append("missing board outline (profile) file")
    else:
        info["outline_mm"], info["design_outline_mm"] = None, outline
        try:
            for file in prof:
                rows = _profile(file)
                if not rows:
                    problems.append(f"board outline (profile) {os.path.basename(file)} has no drawable geometry")
                profile.extend((os.path.basename(file), contour) for contour in rows)
            size = _size([c for _, c in profile]) if profile else None
            info["outline_mm"] = size
        except ValueError as exc:
            info["status"] = "unverified"
            problems.append(f"Cannot measure board outline (profile): {exc}")
        else:
            if size is None or not min(size):
                problems.append("board outline (profile) has no drawable geometry spanning both axes")
            elif source_problem:
                info["status"] = "unverified"
                problems.append(f"Cannot compare the CAM profile against the design: {source_problem}")
            elif any(not dim - 0.3 <= cam <= dim + 0.3 for cam, dim in zip(size, outline)):
                problems.append(f"outline is {size} mm, the board is {outline} mm")

    flashes = {}
    stack = design.copper_layers
    required = required_copper(root, stack, holes, counts)
    inner = {}
    for path in copper["inner"]:
        if number := re.search(r"_l(\d+)", os.path.basename(path), re.I):
            index = int(number[1])
            layer = next((n for n in stack[1:-1] if copper_id(n) == copper_id(index)), None)
            if layer is None and 1 < index < len(stack):
                layer = stack[index - 1]  # sequential CAM numbering
            if layer is None or layer in inner.values():
                problems.append(f"Unexpected or duplicate inner copper layer in {os.path.basename(path)}")
            else:
                inner[path] = layer
    unidentified = set(stack[1:-1]).difference(inner.values())
    for s in ("top", "inner", "bottom"):
        for p in copper[s] + layers.get(("mask", s), []) + layers.get(("paste", s), []):
            st = parse_gerber(p)
            flashes[os.path.basename(p)] = st.flashes
            if p in copper[s] and not st.artwork:
                expected = {stack[0]} if s == "top" else {stack[-1]}
                if s == "inner":
                    expected = {inner[p]} if p in inner else unidentified
                if expected & required:
                    info["status"] = "unverified"
                    problems.append(f"{os.path.basename(p)} has no verifiable copper artwork on a populated layer")
            if st.size and outline and (st.size[0] > outline[0] + 0.3 or st.size[1] > outline[1] + 0.3):
                problems.append(f"{os.path.basename(p)} is {st.size} mm, larger than the board {outline} mm")
    info["flashes"] = flashes
    # Stencil population never removes copper, mask or plated holes.
    for side, top in (("top", True), ("bottom", False)):
        for kind in ("paste", "mask"):
            files = layers.get((kind, side), [])
            try:
                pads = smd_pads(root, top, kind=kind)
                if len(files) > 1:
                    raise UnverifiedGeometry(f"Ambiguous {side} {kind} artwork")
                if kind == "paste" and files:
                    excluded = smd_pads(root, top, excluded=True)
                    if excluded:
                        present = {name for name, _ in excluded} - set(uncovered_pads(files[0], excluded, excluded=True))
                        if present:
                            problems.append(f"Unexpected {side} paste on DNP parts: {sorted(present)[:8]}")
                if not files:
                    if pads and kind == "paste":
                        problems.append(f"{len(pads)} {side} SMD pads but no {side} paste file")
                    continue
                miss = uncovered_pads(files[0], pads)
                if not pads:
                    continue
            except ValueError as exc:
                info["status"] = "unverified"
                problems.append(str(exc))
                continue
            info[f"{kind}_{side}_pads_covered"] = f"{len(pads) - len(miss)} of {len(pads)}"
            if miss:
                problems.append(f"{len(miss)} {side} SMD pads have no {kind} over them: {miss[:8]}")

    try:
        info["via_masks"] = _via_masks(design, layers, problems)
    except ValueError as exc:
        info["status"] = "unverified"
        problems.append(str(exc))

    drills = layers.get(("drill", ""), [])
    made = DrillFile(path="cam")
    drilled_by = {}
    try:
        for p in drills:
            parsed = parse_excellon(p)
            for (_, x, y), (_, span) in zip(parsed.holes, parsed.specs):
                key = (round(x, 3), round(y, 3), span or THROUGH)
                previous = drilled_by.get(key)
                if previous:
                    if previous == p:
                        problems.append(f"Ambiguous drill hits at {key[:2]} mm in {os.path.basename(p)}")
                    else:
                        problems.append(f"Repeated drill machining at {(x, y)} in {os.path.basename(previous)} "
                                        f"and {os.path.basename(p)}")
                drilled_by[key] = p
            made.holes.extend(parsed.holes)
            made.specs.extend(parsed.specs)
            made.slots.extend(parsed.slots)
    except ValueError as exc:
        return {"ok": False, "status": "unverified", "problems": problems + [str(exc)],
                "ignored_files": ignored, **info}
    info["drill_files"] = sorted(os.path.basename(p) for p in drills)
    if profile and not source_problem:
        _check_profiles(contours, profile, holes, made, info, problems)
    if not drills:
        problems.append("no drill file")
    else:
        hd = {round(d, 2): n for d, n in holes.histogram.items()}
        hm = {round(d, 2): n for d, n in made.histogram.items()}
        info["drill_histogram_design"], info["drill_histogram_cam"] = hd, hm
        if hd != hm:
            problems.append(f"drill sizes/counts differ: design {hd}, CAM {hm}")
        m = match_drills(holes, made, tol=tol_mm)
        info["drills_matched"] = f"{m['matched']} of {m['golden_total']} design holes ({m['made_total']} in CAM)"
        if m["unmatched_golden"]:
            problems.append(f"{len(m['unmatched_golden'])} design holes missing, moved or with incorrect plating/span, e.g. "
                            f"{[(d, round(x, 2), round(y, 2)) for d, x, y in m['unmatched_golden'][:4]]} "
                            "(board coordinates in mm)")
        if m["unmatched_made"]:
            problems.append(f"{len(m['unmatched_made'])} holes in the drill files that the design does not have")
    if holes.slots or made.slots:
        _check_slots(holes.slots, made.slots, copper, tol_mm, info, problems)
    info["design_counts"] = counts
    return {"ok": not problems, "problems": problems, "ignored_files": ignored, **info}


# ---------------------------------------------------------------------------
# per-pad coverage (paste, mask)


_COMMAND_RE = re.compile(r"%[^%]*%|[^*%]+\*")
_INTERPOLATION_RE = re.compile(r"G(0?[123])(?=[XYIJD]|$)")
_OP_RE = re.compile(r"(?:X([+-]?\d+))?(?:Y([+-]?\d+))?(I[+-]?\d+)?(J[+-]?\d+)?D(0?[123])")


def gerber_ops(path: str, *, pad_strokes=None) -> tuple[list[Point], list[tuple[Point, Point]], list[list[list[Point]]]]:
    """Read flash centers, straight draw segments and filled regions in mm.

    Each region contains its closed contours. Each contour is filled independently,
    with a cut-in path within a contour defining a hole.
    """
    with open(path, encoding="utf-8", errors="replace") as f:
        return _gerber_ops(f.read(), path, pad_strokes=pad_strokes)


def _gerber_ops(text, path, *, pad_strokes=None, artwork_only=False, mask_shapes=None, profile=False):
    fmt = _FS_RE.search(text)
    trailing_omit = fmt is not None and fmt.group("zeros") == "T"
    unit = 25.4 if "%MOIN*%" in text else 1.0

    def coord(raw, axis):
        dec = int(fmt.group(axis + "d")) if fmt else 4
        if trailing_omit:
            digits = raw.lstrip("+-").ljust(int(fmt.group(axis + "i")) + dec, "0")
            raw = "-" + digits if raw.startswith("-") else digits
        return int(raw) * unit / 10 ** dec

    def unsupported(reason):
        raise UnverifiedGeometry(f"Unverified Gerber geometry in {os.path.basename(path)}: {reason}")

    if (not fmt or len(_FS_RE.findall(text)) != 1
            or text.count("%MOIN*%") + text.count("%MOMM*%") != 1
            or text.count("M02*") != 1 or not text.rstrip().endswith("M02*")):
        unsupported("incomplete or ambiguous artwork")

    def finish_contour(contour, region):
        if not contour:
            return
        if (contour[0] != contour[-1] or len(set(contour)) < 3
                or not math.fsum(a[0] * b[1] - a[1] * b[0] for a, b in zip(contour, contour[1:]))):
            unsupported("open or degenerate region contour")
        region.append(contour)

    flashes, draws, regions = [], [], []
    position = (None, None)
    region, contour = None, []
    interpolation = 1
    multi_quadrant = False
    aperture, apertures = None, {}
    dark, visible_artwork = True, False
    for token in _COMMAND_RE.finditer(text):
        command = token.group().strip()
        if command.startswith("%"):
            if mask_shapes is not None:
                if m := re.fullmatch(r"%ADD(\d+)([CRO]),([\d.]+)(?:X([\d.]+))?\*%", command):
                    width, height = float(m[3]) * unit, float(m[4] or m[3]) * unit
                    if ((m[2] == "C") == bool(m[4]) or not 0 < min(width, height) <= max(width, height) < math.inf
                            or int(m[1]) in apertures):
                        unsupported("invalid or duplicate mask/paste aperture")
                    apertures[int(m[1])] = (m[2], width / 2, height / 2)
                elif command.startswith("%AD"):
                    unsupported("unsupported mask/paste aperture")
                if command.startswith(("%LM", "%LR", "%LS")) and command not in ("%LMN*%", "%LR0*%", "%LS1*%"):
                    unsupported("transformed mask aperture")
            if pad_strokes is not None or artwork_only:
                if m := re.fullmatch(r"%ADD(\d+)C,([\d.]+)\*%", command):
                    apertures[int(m[1])] = float(m[2]) * unit
                elif artwork_only and (m := re.match(r"%ADD(\d+)[A-Za-z_.$]", command)):
                    apertures[int(m[1])] = True
                if command in ("%LPC*%", "%LPD*%"):
                    dark = command == "%LPD*%"
                    if not dark and pad_strokes is not None:
                        pad_strokes.clear()  # earlier strokes could be erased
                    continue
            if command.startswith(("%LPC*", "%IPNEG*")):
                unsupported("clear or negative polarity")
            if command.startswith(("%SRX", "%AB", "%AS", "%MI", "%OF", "%SF", "%IR")):
                unsupported("repeated, blocked or transformed artwork")
            if command.startswith("%FS") and not _FS_RE.fullmatch(command):
                unsupported("coordinate format")
            continue
        command = command[:-1].strip()
        if command == "M02":
            break
        if command.startswith("G04"):
            continue
        if command in ("G74", "G75"):
            multi_quadrant = command == "G75"
            continue
        if command == "G36":
            if region is not None:
                unsupported("nested region")
            region, contour = [], []
            continue
        if command == "G37":
            if region is None or not contour:
                unsupported("empty or unpaired region")
            finish_contour(contour, region)
            if artwork_only:
                visible_artwork = dark
            regions.append(region)
            region = None
            continue
        mode = _INTERPOLATION_RE.match(command)
        if mode:
            interpolation = int(mode.group(1))
            command = command[mode.end():]
        op = _OP_RE.fullmatch(command)
        if not op:
            if m := re.fullmatch(r"(?:G54)?D(\d+)", command):
                aperture = apertures.get(int(m[1]))
                continue
            if command and command != "G90":
                unsupported(f"unsupported command {command}")
            continue
        x, y, i, j, operation = op.groups()
        operation = int(operation)
        previous = position
        position = (coord(x, "x") if x is not None else previous[0],
                    coord(y, "y") if y is not None else previous[1])
        if None in position or (operation == 1 and None in previous):
            unsupported("incomplete artwork coordinates")
        if artwork_only:
            if region is None:
                if aperture and (operation == 3 or operation == 1 and (previous != position or i or j)):
                    # A clear feature may erase all preceding copper.
                    visible_artwork = dark
                continue
        if operation == 1 and (interpolation != 1 or i is not None or j is not None):
            if profile and multi_quadrant and interpolation in (2, 3) and (i or j):
                cx = previous[0] + (coord(i[1:], "x") if i else 0)
                cy = previous[1] + (coord(j[1:], "y") if j else 0)
                start, end = (math.atan2(y-cy, x-cx) for x, y in (previous, position))
                sign = 1 if interpolation == 3 else -1
                sweep = math.tau if previous == position else (sign * (end-start)) % math.tau
                points = _arc(previous, position, (cx, cy), sign * sweep)
                if region is None:
                    draws.extend(zip(points, points[1:]))
                elif contour:
                    contour.extend(points[1:])
                else:
                    unsupported("arc before region start")
                continue
            unsupported("curved draw or region contour")
        if mask_shapes is not None and region is None and operation in (1, 3):
            if not aperture or (operation == 1 and aperture[0] != "C"):
                unsupported("unknown mask flash or non-circular stroke")
            shape, rx, ry = aperture
            if shape == "O":
                x, y = position
                dx, dy = max(0, rx - ry), max(0, ry - rx)
                r = min(rx, ry)
                mask_shapes.append(((x - dx, y - dy), (x + dx, y + dy), "C", r, r))
            else:
                mask_shapes.append((previous if operation == 1 else position, position, *aperture))
        if region is not None:
            if operation == 2:
                finish_contour(contour, region)
                contour = [position]
            elif operation == 1 and contour:
                contour.append(position)
            else:
                unsupported("invalid operation in a region contour")
        elif operation == 3:
            flashes.append(position)
        elif operation == 1:
            draws.append((previous, position))
            if pad_strokes is not None and dark and aperture:
                pad_strokes.append(Slot(aperture, previous, position, os.path.basename(path)))
    if region is not None:
        unsupported("unterminated region")
    if artwork_only:
        return visible_artwork
    return flashes, draws, regions


def _via_masks(design, layers, problems):
    """Sample positive mask artwork at barrel centres, independently of Properties and rule intent."""
    from .pairs import _seg_dist
    from .solder_mask import via_mask

    def covers(point, a, b, kind, rx, ry):
        x, y = a
        if kind == "R":
            return abs(point[0] - x) <= rx and abs(point[1] - y) <= ry
        return _seg_dist(point, point, a, b) <= min(rx, ry)

    stack = design.copper_layers
    vias = [dict(net=net, **via_mask(via, design.rules)) for net, sig in design.signals.items()
            for via in sig.physical_vias(stack)]
    if not vias:
        return []
    for side, layer in (("top", stack[0]), ("bottom", stack[-1])):
        files = layers.get(("mask", side), [])
        if len(files) != 1:
            continue
        shapes = []
        with open(files[0], encoding="utf-8", errors="replace") as f:
            _, _, regions = _gerber_ops(f.read(), files[0], mask_shapes=shapes)
        for item in vias:
            if layer not in via_span(stack, item["extent"]):
                continue
            point = item["x_mm"], item["y_mm"]
            opened = (any(covers(point, *shape) for shape in shapes)
                      or any(_inside_poly(contour, *point) for region in regions for contour in region))
            if item["open_at_center"] is None:
                item["open_at_center"] = {}
            item["open_at_center"][side] = opened
            if opened and item["mode"] == "tented":
                problems.append(f"Explicitly tented via {item['net']} at {point} has a {side} mask opening")
            elif opened and item["rule_open"] is False:
                problems.append(f"Via {item['net']} at {point} has a {side} mask opening below mlViaStopLimit")
    return vias


def _check_slots(expected, cuts, copper, tol, info, problems):
    pool = list(cuts)
    for i, cut in enumerate(cuts):
        previous = next((other for other in cuts[:i] if cut.same_path(other, .002)), None)
        if previous:
            problems.append(f"Repeated slot machining at {cut.start} in {previous.source} and {cut.source}")
    missing, combined = [], []
    nonplated = [s.source for s in cuts if s.plated is False]
    for pad in expected:
        match = next((s for s in pool if abs(s.width - pad.width) <= min(.01, tol) and pad.same_path(s, tol)
                      and abs(s.length - pad.length) <= tol), None)
        if match is None:
            missing.append(f"{pad.source} ({pad.width:g} x {pad.length:g} mm)")
            continue
        pool.remove(match)
        if match.plated is None:
            combined.append(pad)
    info["slots_matched"] = f"{len(expected) - len(missing)} of {len(expected)} design slots ({len(cuts)} in CAM)"
    if missing:
        problems.append(f"{len(missing)} missing or mismatched plated slots: {missing[:8]}")
    if pool:
        problems.append(f"{len(pool)} extra slots in CAM, e.g. {pool[0].source} at {pool[0].start} mm")
    if nonplated:
        problems.append(f"Plated slots in non-plated drills: {nonplated[:8]}")
    if combined:
        info["combined_drill_slots"] = len(combined)
        for side in ("top", "bottom"):
            strokes = []
            if len(copper[side]) == 1:
                try:
                    gerber_ops(copper[side][0], pad_strokes=strokes)
                except UnverifiedGeometry as exc:
                    strokes.clear()
                    problems.append(str(exc))
            unknown = [pad.source for pad in combined
                       if not any(s.width > pad.width and s.same_path(pad, tol) for s in strokes)]
            if unknown:
                info["status"] = "unverified"
                problems.append(f"Cannot verify plated slots in combined drills, no matching {side} copper "
                                f"pad stroke for {unknown[:8]}")


def _profile(path: str):
    with open(path, encoding="utf-8", errors="replace") as f:
        flashes, draws, regions = _gerber_ops(f.read(), path, profile=True)
    edges = [(*a, *b) for a, b in draws if a != b]
    edges.extend((*a, *b) for region in regions for contour in region for a, b in zip(contour, contour[1:]))
    if edges and flashes:
        raise UnverifiedGeometry("unverified flashes on a routed profile")
    return outline_contours(edges) if edges else []


def _same_contour(a, b, tol):
    """Compare both directions, allowing subdivided strokes."""
    from .pour_clearance import _seg_dist
    if a == b:
        return True
    if any(abs(x-y) > tol for x, y in zip(_bounds(a), _bounds(b))):
        return False
    for source, target in ((a, b), (b, a)):
        edges = list(zip(target, target[1:] + target[:1]))
        for start, end in zip(source, source[1:] + source[:1]):
            midpoint = (start[0]+end[0])/2, (start[1]+end[1])/2
            for p in (start, midpoint):
                if not any(_seg_dist(p, u, v) <= tol for u, v in edges):
                    return False
    return True


def _bore(contour, holes):
    """A circular tool path must match the entire bore, including its diameter."""
    if len(contour) < 12:
        return None
    for diameter, x, y in holes:
        r = diameter / 2
        if (all(abs(math.hypot(u-x, v-y) - r) <= .003 for u, v in contour)
                and all(abs(math.hypot((a[0]+b[0])/2-x, (a[1]+b[1])/2-y) - r) <= .004
                        for a, b in zip(contour, contour[1:] + contour[:1]))
                and _inside_poly(contour, x, y)):
            return (diameter, x, y)


def _check_profiles(source, profile, holes, made, info, problems):
    npth = [hole for hole, (kind, _) in zip(holes.holes, holes.specs) if kind == "NPTH"]
    # A nominal NPTH drawn on the outline is still machined exactly once by the drill.
    expected = [source[0], *(c for c in source[1:] if not _bore(c, npth))]
    info["source_npth_circles"] = len(source) - len(expected)
    info["design_contours"], info["cam_contours"] = len(expected), len(profile)
    remaining = list(profile)
    for i, (name, contour) in enumerate(profile):
        if bore := _bore(contour, made.holes):
            problems.append(f"Repeated machining in {name} and drill at {bore[1:]} (diameter {bore[0]} mm)")
        for other, previous in profile[:i]:
            if _same_contour(contour, previous, .003):
                problems.append(f"Repeated profile machining in {other} and {name}")
                break
    for i, contour in enumerate(expected):
        matches = [j for j, (_, actual) in enumerate(remaining)
                   if _same_contour(contour, actual, .3000001 if i == 0 else .01)]
        if len(matches) != 1:
            break
        remaining.pop(matches[0])
    else:
        if not remaining:
            return
    problems.append("CAM profile does not match the board outline and cutouts")


def paste_polygon(window):
    """Compare only untransformed, solid windows with no extra stroke or cutouts."""
    allowed = {"layer", "width"} if window.tag == "polygon" else {"layer"}
    if set(window.attrib) - allowed or float(window.get("width", "0")) != 0:
        raise UnverifiedGeometry("Unsupported paste polygon attributes")
    try:
        return polygon_points(window)
    except (KeyError, ValueError) as error:
        raise UnverifiedGeometry(f"Invalid paste polygon: {error}") from None


def smd_pads(root: ET.Element, top: bool = True, *, kind="paste", excluded=False) -> list[tuple[str, list[Point]]]:
    """Check the central 60% for coverage, the entire land for DNP and all custom windows."""
    from .footprints import _rect_corners, transform
    board = root.find("./drawing/board")
    variant = selected_variant(board)
    pkgs = {(lib.get("name"), pk.get("name")): pk for lib in board.iterfind("./libraries/library")
            for pk in lib.iterfind("./packages/package")}
    out = []
    for el in board.iterfind("./elements/element"):
        pk = pkgs.get((el.get("library"), el.get("package")))
        if pk is None:
            continue
        ang, mir = parse_rot(el.get("rot"))
        if kind == "paste":
            if population(el, variant) == excluded:
                continue
            xf, _, _ = transform(el)
            layer = "31" if top != mir else "32"
            for index, window in enumerate(pk.findall(f"*[@layer='{layer}']"), 1):
                if window.tag == "rectangle":
                    points = _rect_corners(window)
                elif window.tag in ("polygon", "polygonshape"):
                    points = paste_polygon(window)
                else:
                    raise UnverifiedGeometry(f"Unsupported custom paste window on {el.get('name')}")
                if len(set(points)) < 3:
                    raise UnverifiedGeometry(f"Invalid custom paste window on {el.get('name')}")
                out.append((f"{el.get('name')}.window{index}", [xf(*point) for point in points]))
        for s in pk.iterfind("smd"):
            if ((s.get("layer") == "1") != mir) != top:
                continue
            if kind == "paste" and not excluded and (s.get("cream") == "no" or s.get("solderPaste") == "off"):
                continue
            if kind == "mask" and (s.get("stop") == "no" or s.get("solderMask") == "off"):
                continue
            cx, cy = _xf(_f(s, "x"), _f(s, "y"), _f(el, "x"), _f(el, "y"), ang, mir)
            prot, _ = parse_rot(s.get("rot"))
            half = .5 if excluded else .3
            dx, dy = _f(s, "dx") * half, _f(s, "dy") * half
            corners = [_xf(x, y, cx, cy, ang + prot, mir)
                       for x, y in ((-dx, -dy), (dx, -dy), (dx, dy), (-dx, dy))]
            out.append((f"{el.get('name')}.{s.get('name')}", corners))
    return out


def _contour_hits_pad(contour: list[Point], corners: list[Point]) -> bool:
    # Even-odd containment cancels the two traversals of a hole's cut-in.
    if _inside_poly(contour, *corners[0]) or _inside_poly(corners, *contour[0]):
        return True
    pad_edges = list(zip(corners, corners[1:] + corners[:1]))
    return any(segments_intersect(a, b, c, d)
               for a, b in zip(contour, contour[1:])
               for c, d in pad_edges)


def _bounds(points: list[Point]) -> tuple[float, float, float, float]:
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def _aperture_hits_pad(corners, a, b, kind, rx, ry):
    from .pairs import _seg_dist
    if kind == "R":
        x, y = a
        rect = [(x-rx, y-ry), (x+rx, y-ry), (x+rx, y+ry), (x-rx, y+ry)]
        return _contour_hits_pad(rect + rect[:1], corners)
    return _inside_poly(corners, *a) or any(_seg_dist(a, b, c, d) <= rx
                                            for c, d in zip(corners, corners[1:] + corners[:1]))


def uncovered_pads(path: str, pads, *, excluded=False) -> list[str]:
    shapes = []
    with open(path, encoding="utf-8", errors="replace") as f:
        flashes, draws, regions = _gerber_ops(f.read(), path, mask_shapes=shapes)
    contours = [(contour, _bounds(contour)) for region in regions for contour in region]
    miss = []
    for name, corners in pads:
        bx0, by0, bx1, by1 = _bounds(corners)
        if excluded and any(_aperture_hits_pad(corners, *shape) for shape in shapes):
            continue
        if any(bx0 <= x <= bx1 and by0 <= y <= by1 and _inside_poly(corners, x, y) for x, y in flashes):
            continue
        if any(min(a[0], b[0]) <= bx1 and max(a[0], b[0]) >= bx0 and
               min(a[1], b[1]) <= by1 and max(a[1], b[1]) >= by0 and
               (_inside_poly(corners, *a) or any(segments_intersect(a, b, c, d)
                                                 for c, d in zip(corners, corners[1:] + corners[:1])))
               for a, b in draws):
            continue
        if any(x0 <= bx1 and bx0 <= x1 and y0 <= by1 and by0 <= y1 and _contour_hits_pad(contour, corners)
               for contour, (x0, y0, x1, y1) in contours):
            continue
        miss.append(name)
    return miss
