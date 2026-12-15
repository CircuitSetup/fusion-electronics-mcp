"""Canonical representations used in compiler and artifact identities."""

from collections.abc import Mapping
from hashlib import sha256
import json
import re
from sys import float_info
import xml.etree.ElementTree as ET


def _json_default(value: object) -> object:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "to_canonical"):
        return value.to_canonical()
    raise TypeError(f"{type(value).__name__} is not a canonical JSON value")


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=_json_default,
    ).encode("utf-8")


def canonical_digest(value: object) -> str:
    return sha256(canonical_json_bytes(value)).hexdigest()


def normalize_mm(value: int | float) -> float:
    if type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
        raise ValueError("millimetres must be a finite number")
    return round(float(value), 4) or 0.0


def ensure_grid(root, *, force_50mil=False):
    """Establish the editing grid before layout so preview and saved coordinates agree."""
    drawing = root.find("drawing")
    grid = drawing.find("grid")
    if grid is None:
        grid = ET.Element("grid", style="lines", display="no", altdistance="0.01",
                          altunitdist="inch", altunit="inch", distance="0.25", unitdist="mm", unit="mm", multiple="1")
        drawing.insert(int(drawing.find("settings") is not None), grid)
        force_50mil |= drawing.find("schematic") is not None
    if force_50mil:
        grid.attrib.update(distance="50", unitdist="mil", unit="mil", multiple="1")
        for key in ("originx", "originy"):
            grid.attrib.pop(key, None)


def eagle_xml_bytes(root: ET.Element, template_xml: bytes, *, align_50mil: bool = False) -> bytes:
    """Serialize UTF-8 EAGLE XML with the pinned template's original prolog."""
    if align_50mil:
        ensure_grid(root, force_50mil=True)
    prolog = re.match(
        rb"(?:\xef\xbb\xbf)?(?:\s+|<\?.*?\?>|<!--.*?-->|<!DOCTYPE\s+eagle\b[^>]*>)*",
        template_xml, flags=re.DOTALL,
    )[0]
    body = ET.tostring(root, encoding="utf-8").replace(b"\r", b"&#13;")
    return prolog + body + b"\n"
