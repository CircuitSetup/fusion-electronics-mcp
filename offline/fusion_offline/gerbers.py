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
from dataclasses import dataclass, field

from .design import _native_via_stitch
from .eagle import parse_rot, Pad as LibraryPad, UnverifiedGeometry
from .stitch import _inside_poly, segments_intersect


@dataclass
class GerberStats:
    path: str = ""
    unit: str = "mm"
    flashes: int = 0
    draws: int = 0
    apertures: int = 0
    bbox: tuple[float, float, float, float] | None = None   # minx, miny, maxx, maxy

    @property
    def size(self) -> tuple[float, float] | None:
        if not self.bbox:
            return None
        return (round(self.bbox[2] - self.bbox[0], 3), round(self.bbox[3] - self.bbox[1], 3))


_FS_RE = re.compile(r"%FS(?P<zeros>[LT]?)A?X(?P<xi>\d)(?P<xd>\d)Y(?P<yi>\d)(?P<yd>\d)\*%")
_COORD_RE = re.compile(r"(?:X(?P<x>-?\d+))?(?:Y(?P<y>-?\d+))?(?:I-?\d+)?(?:J-?\d+)?"
                       r"D(?P<op>0?[123])\*")


def parse_gerber(path: str) -> GerberStats:
    st = GerberStats(path=path)
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()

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
    df = DrillFile(path=path)
    tools: dict[int, float] = {}
    cur = 0.0
    unit_scale = 1.0
    dec_digits = 0    # for decimal-point-less coordinate styles (e.g. EAGLE METRIC,TZ,000.000)
    digits = 0
    in_header = True
    name = os.path.basename(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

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
    for line in lines:
        if m := re.search(r";.*(?:TYPE=|FileFunction,)(NON[- ]?PLATED|PLATED|NPTH|PTH)\b", line, re.I):
            declared = m[1].upper() in ("PTH", "PLATED")
            if plated is not None and declared != plated:
                unsupported("conflicting plating declarations")
            plated = declared
        line = line.split(";", 1)[0].strip().upper()
        if not line:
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
        if line.startswith(("INCH", "M72")):
            unit_scale = 25.4
        elif line.startswith(("METRIC", "M71")):
            unit_scale = 1.0
        m = _FMT_RE.match(line)
        if m:
            dec_digits = len(m.group(2))
            digits = len(m.group(1)) + dec_digits if "LZ" in line else 0
        if line == "%" or line.startswith("M95"):
            in_header = False
            continue
        m = _TOOL_DEF_RE.match(line)
        if m:
            tools[int(m[1])] = float(m[2]) * unit_scale
            continue
        m = _TOOL_SEL_RE.match(line)
        if m and not in_header:
            cur = tools.get(int(m[1]), 0.0)
            continue
        if line in ("M30", "M00"):
            break
        if "G85" in line:
            a, b = line.split("G85", 1)
            origin = point(a, position)
            position = point(b, origin)
            slot(origin, position)
        elif m := re.fullmatch(r"G0?0([XY].*)", line):
            start = point(m[1], position)
        elif line.startswith(("X", "Y")):
            position = point(line, position)
            df.holes.append((round(cur, 4), *position))
        elif line not in ("G05", "G5", "G90", "M71", "M72", "M48", "ICI,OFF") and (
                line.startswith(("G", "M15", "M16", "ICI,ON")) or (not in_header and re.search(r"[XY]", line))):
            unsupported(line)
    if start is not None:
        unsupported("incomplete slot route")
    return df



def match_drills(golden: DrillFile, made: DrillFile, tol: float = 0.02) -> dict:
    """Pair holes of equal diameter within tolerance in the board coordinate system."""
    pool = list(made.holes)
    left_g = []
    for d, x, y in golden.holes:
        hit = next((i for i, (d2, x2, y2) in enumerate(pool)
                    if abs(d2 - d) <= 0.01 and abs(x2 - x) <= tol and abs(y2 - y) <= tol),
                   None)
        if hit is None:
            left_g.append((d, x, y))
        else:
            pool.pop(hit)
    return {"matched": len(golden.holes) - len(left_g), "golden_total": len(golden.holes),
            "made_total": len(made.holes), "unmatched_golden": left_g, "unmatched_made": pool,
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
    if n.endswith((".xln", ".drl", ".drd", ".rou")) or "drill" in n:
        return ("drill", "")
    if "profile" in n or "edge_cuts" in n or "boardoutline" in n or n.endswith((".gm1", ".gml")):
        return ("profile", "")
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


def design_holes(root: ET.Element, *, checkpoint=None, include_slots=False) -> tuple[DrillFile, dict]:
    """Every drilled hole of the board export (pad drills, via drills, package
    and board holes), plus pad counts per side for the report."""
    board = root.find("./drawing/board")
    df = DrillFile(path="design")
    counts = {"smd_top": 0, "smd_bottom": 0, "tht_pads": 0, "vias": 0, "holes": 0}
    pkgs = {(lib.get("name"), pk.get("name")): pk for lib in board.iterfind("./libraries/library")
            for pk in lib.iterfind("./packages/package")}
    for el in board.iterfind("./elements/element"):
        if checkpoint:
            checkpoint()
        pk = pkgs.get((el.get("library"), el.get("package")))
        if pk is None:
            continue
        ang, mir = parse_rot(el.get("rot"))
        ex, ey = _f(el, "x"), _f(el, "y")
        for p in pk.iterfind("pad"):
            pad = LibraryPad.from_xml(p)
            if include_slots and pad.shape == "slot" and pad.slot_length is not None and (
                    0 < pad.drill < pad.slot_length < math.inf):
                # slotLength includes both round ends. Transform the tool centers with the part.
                half = (pad.slot_length - pad.drill) / 2
                ends = [_xf(*_xf(d, 0, pad.x, pad.y, pad.rot, False), ex, ey, ang, mir)
                        for d in (-half, half)]
                df.slots.append(Slot(pad.drill, *ends, f"{el.get('name')}.{pad.name}", True))
            else:
                pad.require_supported_geometry(el.get("name"))
                df.holes.append((round(pad.drill, 4), *_xf(pad.x, pad.y, ex, ey, ang, mir)))
            counts["tht_pads"] += 1
        for h in pk.iterfind("hole"):
            x, y = _xf(_f(h, "x"), _f(h, "y"), ex, ey, ang, mir)
            df.holes.append((round(_f(h, "drill"), 4), x, y))
            counts["holes"] += 1
        for s in pk.iterfind("smd"):
            top = (s.get("layer") == "1") != mir
            counts["smd_top" if top else "smd_bottom"] += 1
    for s in board.iterfind("./signals/signal"):
        for v in s.iterfind("via"):
            if checkpoint:
                checkpoint()
            df.holes.append((round(_f(v, "drill"), 4), _f(v, "x"), _f(v, "y")))
            counts["vias"] += 1
        for stitch in s.iterfind("viastitch"):
            native = _native_via_stitch(stitch)
            for x, y in native.positions:
                if checkpoint:
                    checkpoint()
                df.holes.append((round(native.template.drill, 4), x, y))
                counts["vias"] += 1
    for h in board.iterfind("./plain/hole"):
        df.holes.append((round(_f(h, "drill"), 4), _f(h, "x"), _f(h, "y")))
        counts["holes"] += 1
    return df, counts


def _source_outline_size(board: ET.Element) -> tuple[float, float]:
    points = []
    for node in board.findall("./plain/*[@layer='20']"):
        if node.tag == "wire" and not _f(node, "curve"):
            points.extend((_f(node, f"x{i}"), _f(node, f"y{i}")) for i in (1, 2))
        elif node.tag == "circle" and (radius := _f(node, "radius")) > 0:
            x, y = _f(node, "x"), _f(node, "y")
            points.extend(((x - radius, y - radius), (x + radius, y + radius)))
        elif node.tag == "rectangle":
            x1, y1, x2, y2 = (_f(node, name) for name in ("x1", "y1", "x2", "y2"))
            centre = (x1 + x2) / 2, (y1 + y2) / 2
            angle, mirror = parse_rot(node.get("rot"))
            points.extend(_xf(x - centre[0], y - centre[1], *centre, angle, mirror)
                          for x in (x1, x2) for y in (y1, y2))
        else:
            raise UnverifiedGeometry(f"unsupported design outline geometry ({node.tag})")
    if points and all(math.isfinite(axis) for point in points for axis in point):
        xs, ys = zip(*points)
        size = (round(max(xs) - min(xs), 3), round(max(ys) - min(ys), 3))
        if min(size) > 0:
            return size
    raise UnverifiedGeometry("the design has no measurable Dimension outline")


def check(path: str, root: ET.Element, copper_layers: int, tol_mm: float = 0.05) -> dict:
    if zipfile.is_zipfile(path):
        with tempfile.TemporaryDirectory(prefix="fusion-mcp-gerbers-") as tmp, zipfile.ZipFile(path) as z:
            z.extractall(tmp)
            return check(tmp, root, copper_layers, tol_mm)
    if not os.path.isdir(path):
        raise ValueError(f"{path} is neither a folder nor a zip file")
    tagged = classify_files([os.path.join(dp, f) for dp, _, fs in os.walk(path) for f in fs])
    layers: dict[tuple[str, str], list[str]] = {}
    for p, k in tagged:
        if k:
            layers.setdefault(k, []).append(p)
    ignored = sorted(os.path.basename(p) for p, k in tagged if not k)
    problems: list[str] = []
    info: dict = {}
    board = root.find("./drawing/board")
    outline, source_problem = None, None
    try:
        outline = _source_outline_size(board)
    except (ValueError, UnverifiedGeometry) as exc:
        source_problem = str(exc)
    try:
        holes, counts = design_holes(root, include_slots=True)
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
    if not prof:
        problems.append("no board outline (profile) file")
    else:
        info["outline_mm"], info["design_outline_mm"] = None, outline
        try:
            size = info["outline_mm"] = _profile_size(prof[0])
        except UnverifiedGeometry as exc:
            info["status"] = "unverified"
            problems.append(f"Cannot measure board outline (profile): {exc}")
        else:
            if size is None or not min(size):
                problems.append("board outline (profile) has no drawable geometry spanning both axes")
            elif source_problem:
                info["status"] = "unverified"
                problems.append(f"Cannot compare the CAM profile against the design: {source_problem}")
            elif any(not design - 0.3 <= cam <= design + 0.3 for cam, design in zip(size, outline)):
                problems.append(f"outline is {size} mm, the board is {outline} mm")

    flashes = {}
    for s in ("top", "bottom"):
        for p in copper[s] + layers.get(("mask", s), []) + layers.get(("paste", s), []):
            st = parse_gerber(p)
            flashes[os.path.basename(p)] = st.flashes
            if st.size and outline and (st.size[0] > outline[0] + 0.3 or st.size[1] > outline[1] + 0.3):
                problems.append(f"{os.path.basename(p)} is {st.size} mm, larger than the board {outline} mm")
    info["flashes"] = flashes
    # every SMD pad needs paste and a mask opening over it (flash, stroke or region)
    for side, top in (("top", True), ("bottom", False)):
        for kind in ("paste", "mask"):
            pads = smd_pads(root, top, kind=kind)
            if not pads:
                continue
            files = layers.get((kind, side), [])
            if not files:
                if kind == "paste":
                    problems.append(f"{len(pads)} {side} SMD pads but no {side} paste file")
                continue
            try:
                miss = uncovered_pads(files[0], pads)
            except UnverifiedGeometry as exc:
                info["status"] = "unverified"
                problems.append(str(exc))
                continue
            info[f"{kind}_{side}_pads_covered"] = f"{len(pads) - len(miss)} of {len(pads)}"
            if miss:
                problems.append(f"{len(miss)} {side} SMD pads have no {kind} over them: {miss[:8]}")

    drills = layers.get(("drill", ""), [])
    made = DrillFile(path="cam")
    try:
        for p in drills:
            parsed = parse_excellon(p)
            made.holes.extend(parsed.holes)
            made.slots.extend(parsed.slots)
    except ValueError as exc:
        return {"ok": False, "status": "unverified", "problems": problems + [str(exc)],
                "ignored_files": ignored, **info}
    info["drill_files"] = sorted(os.path.basename(p) for p in drills)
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
            problems.append(f"{len(m['unmatched_golden'])} design holes missing or moved in the drill files, e.g. "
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
        text = f.read()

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

    def finish_contour(contour, region):
        if not contour:
            return
        if (contour[0] != contour[-1] or len(set(contour)) < 3
                or not math.fsum(a[0] * b[1] - a[1] * b[0] for a, b in zip(contour, contour[1:]))):
            unsupported("open or degenerate region contour")
        region.append(contour)

    flashes, draws, regions = [], [], []
    position = (0.0, 0.0)
    region, contour = None, []
    interpolation = 1
    aperture, circles = None, {}
    dark = True
    for token in _COMMAND_RE.finditer(text):
        command = token.group().strip()
        if command.startswith("%"):
            if pad_strokes is not None:
                if m := re.fullmatch(r"%ADD(\d+)C,([\d.]+)\*%", command):
                    circles[int(m[1])] = float(m[2]) * unit
                if command in ("%LPC*%", "%LPD*%"):
                    dark = command == "%LPD*%"
                    if not dark:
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
        if command == "G36":
            if region is not None:
                unsupported("nested region")
            region, contour = [], []
            continue
        if command == "G37":
            if region is None or not contour:
                unsupported("empty or unpaired region")
            finish_contour(contour, region)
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
                aperture = circles.get(int(m[1]))
                continue
            if re.search(r"[XYIJD][+-]?\d+", command):
                unsupported(f"coordinate command {command}")
            continue
        x, y, i, j, operation = op.groups()
        operation = int(operation)
        previous = position
        position = (coord(x, "x") if x is not None else previous[0],
                    coord(y, "y") if y is not None else previous[1])
        if operation == 1 and (interpolation != 1 or i is not None or j is not None):
            unsupported("curved draw or region contour")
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
    return flashes, draws, regions


def _check_slots(expected, cuts, copper, tol, info, problems):
    pool = list(cuts)
    missing, nonplated, combined = [], [], []
    for pad in expected:
        match = next((s for s in pool if abs(s.width - pad.width) <= 0.01 and pad.same_path(s, tol)
                      and abs(s.length - pad.length) <= tol), None)
        if match is None:
            missing.append(f"{pad.source} ({pad.width:g} x {pad.length:g} mm)")
            continue
        pool.remove(match)
        if match.plated is False:
            nonplated.append(pad.source)
        elif match.plated is None:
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


def _profile_size(path: str) -> tuple[float, float] | None:
    _, draws, regions = gerber_ops(path)
    points = [point for a, b in draws if a != b for point in (a, b)]
    points.extend(point for region in regions for contour in region for point in contour)
    if not points:
        return None
    x, y = zip(*points)
    return round(max(x) - min(x), 3), round(max(y) - min(y), 3)


def _seg_hits_box(x1, y1, x2, y2, box) -> bool:
    bx0, by0, bx1, by1 = box
    for i in range(11):
        px, py = x1 + (x2 - x1) * i / 10, y1 + (y2 - y1) * i / 10
        if bx0 <= px <= bx1 and by0 <= py <= by1:
            return True
    return False


def smd_pads(root: ET.Element, top: bool = True, *, kind="paste") -> list[tuple[str, list[Point]]]:
    """The central 60% of each SMD pad requiring this stencil or mask opening."""
    board = root.find("./drawing/board")
    pkgs = {(lib.get("name"), pk.get("name")): pk for lib in board.iterfind("./libraries/library")
            for pk in lib.iterfind("./packages/package")}
    out = []
    for el in board.iterfind("./elements/element"):
        pk = pkgs.get((el.get("library"), el.get("package")))
        if pk is None:
            continue
        ang, mir = parse_rot(el.get("rot"))
        for s in pk.iterfind("smd"):
            if ((s.get("layer") == "1") != mir) != top:
                continue
            if kind == "paste" and (s.get("cream") == "no" or s.get("solderPaste") == "off"):
                continue
            if kind == "mask" and (s.get("stop") == "no" or s.get("solderMask") == "off"):
                continue
            cx, cy = _xf(_f(s, "x"), _f(s, "y"), _f(el, "x"), _f(el, "y"), ang, mir)
            prot, _ = parse_rot(s.get("rot"))
            dx, dy = _f(s, "dx") * 0.3, _f(s, "dy") * 0.3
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


def uncovered_pads(path: str, pads) -> list[str]:
    flashes, draws, regions = gerber_ops(path)
    contours = [(contour, _bounds(contour)) for region in regions for contour in region]
    miss = []
    for name, corners in pads:
        bx0, by0, bx1, by1 = box = _bounds(corners)
        if any(bx0 <= x <= bx1 and by0 <= y <= by1 for x, y in flashes):
            continue
        if any(_seg_hits_box(*a, *b, box) for a, b in draws):
            continue
        if any(x0 <= bx1 and bx0 <= x1 and y0 <= by1 and by0 <= y1 and _contour_hits_pad(contour, corners)
               for contour, (x0, y0, x1, y1) in contours):
            continue
        miss.append(name)
    return miss
