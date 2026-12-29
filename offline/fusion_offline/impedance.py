"""Controlled-impedance sizing on an explicit physical stack, using the SI estimates."""
from __future__ import annotations

import math
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from . import si, stackup


def positive(value, field):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{field} must be finite and positive")
    return value


def validate_target(target_ohm, tolerance_pct):
    positive(target_ohm, "target_ohm")
    if positive(tolerance_pct, "tolerance_pct") >= 100:
        raise ValueError("tolerance_pct must be below 100")


@dataclass
class Section:
    geometry: str
    dielectric_mm: float
    copper_mm: float
    er: float
    references: list[tuple[int, str]]

    def ohms(self, width, gap=None):
        args = self.dielectric_mm, self.copper_mm, self.er
        if self.geometry == "microstrip":
            return si.microstrip_z0(width, *args) if gap is None else si.diff_microstrip(width, gap, *args)
        return si.stripline_z0(width, *args) if gap is None else si.diff_stripline(width, gap, *args)

    def in_range(self, width):
        return self.geometry != "microstrip" or .1 - 1e-9 <= width / self.dielectric_mm <= 2 + 1e-9


def export_layers(board):
    """Do not accept BoardDesign's two-layer fallback or silently deduplicate a bad setup."""
    declared = re.findall(r"\d+", board.rules.get("layerSetup", ""))
    layers = board.copper_layers
    if (len(declared) != len(layers) or layers != sorted(set(layers)) or
            layers[0] != 1 or 19 in layers):
        raise ValueError("Missing or ambiguous export copper layer mapping")
    return layers


class Stack:
    """Map EAGLE copper numbers to physical positions, keeping native IDs separate."""
    def __init__(self, xml, roles, layers):
        self.profile = stackup.validate_stackup(xml)
        self.native = self.profile["copper_layers"]
        if (len(layers) != len(self.native) or list(layers) != sorted(set(layers))
                or layers[0] != 1 or any(type(i) is not int or i == 19 for i in layers)):
            raise ValueError("Copper layer map does not match the physical stack")
        stackup.validate_layer_roles(roles, len(layers))
        self.layers = list(layers)
        self.roles = roles
        self.depth = {}
        z = 0
        for i, layer in enumerate(self.profile["layers"]):
            t = layer["thickness_mm"]
            if i % 2 == 0:
                self.depth[layers[i//2]] = z + t/2
            z += t

    def section(self, layer):
        if layer not in self.layers:
            raise ValueError("Choose a specific copper layer for impedance matching")
        i = self.layers.index(layer)
        role = self.roles[i]
        if role["role"] not in ("signal", "mixed"):
            raise ValueError(f"Layer {layer} has no signal role")
        neighbours = [j for j in (i-1, i+1) if 0 <= j < len(self.layers)]
        if sorted(role.get("references", [])) != [j+1 for j in neighbours]:
            raise ValueError(f"Define the adjacent reference plane(s) for layer {layer} in prepare_layer_stack")
        refs = [(self.layers[j], self.roles[j]["net"]) for j in neighbours]
        layers = self.profile["layers"]
        t = layers[2*i]["thickness_mm"]
        dielectrics = [layers[i+j] for j in neighbours]
        er, h = dielectrics[0]["er"], dielectrics[0]["thickness_mm"]
        if len(neighbours) == 1:
            return Section("microstrip", h, t, er, refs)
        other = dielectrics[1]
        if not math.isclose(h, other["thickness_mm"]) or not math.isclose(er, other["er"]):
            raise ValueError("Only symmetric stripline is supported. Use the manufacturer's solver for this layer")
        return Section("stripline", 2*h + t, t, er, refs)


def solve(section, target_ohm, pair, *, min_width_mm, min_gap_mm, max_width_mm=3.0,
          max_gap_mm=1.0, grid_mm=.005, tolerance_pct=5.0, pad_pitch_mm=None):
    """Search the fabrication grid. Impedance decreases monotonically with width at each gap."""
    validate_target(target_ohm, tolerance_pct)
    for key, value in (("min_width_mm", min_width_mm), ("min_gap_mm", min_gap_mm),
                       ("max_width_mm", max_width_mm), ("max_gap_mm", max_gap_mm), ("grid_mm", grid_mm)):
        positive(value, key)
    if grid_mm < .001 or max(max_width_mm, max_gap_mm) > 10:
        raise ValueError("Use a grid of at least 0.001 mm and upper bounds of at most 10 mm")
    lower, upper = min_width_mm, max_width_mm
    if section.geometry == "microstrip":
        lower = max(lower, .1 * section.dielectric_mm)
        upper = min(upper, 2 * section.dielectric_mm)
    lo = math.ceil(lower/grid_mm - 1e-9)
    hi = math.floor(upper/grid_mm + 1e-9)
    gaps = range(math.ceil(min_gap_mm/grid_mm - 1e-9), math.floor(max_gap_mm/grid_mm + 1e-9)+1)
    best = None
    # Sub-percent differences are smaller than the accuracy of the model. Prefer
    # less fan-out within this band, without relaxing a tighter requested tolerance.
    band = target_ohm * min(.5, tolerance_pct) / 100 if pair else 0
    for index in (gaps if pair else (None,)):
        gap = round(index * grid_mm, 9) if pair else None
        left, right = lo, hi
        candidates = set()
        while left <= right:
            mid = (left + right) // 2
            candidates.add(mid)
            if section.ohms(round(mid * grid_mm, 9), gap) > target_ohm:
                left = mid + 1
            else:
                right = mid - 1
        if pair:
            choices = range(lo, hi + 1)

            def negative_impedance(grid_index):
                return -section.ohms(round(grid_index * grid_mm, 9), gap)

            first = lo + bisect_left(choices, -target_ohm - band, key=negative_impedance)
            last = lo + bisect_right(choices, -target_ohm + band, key=negative_impedance) - 1
            if first <= last:
                ideal = ((pad_pitch_mm or 0) - gap) / grid_mm
                candidates.update(min(last, max(first, i)) for i in (math.floor(ideal), math.ceil(ideal)))
        for mid in candidates:
            width = round(mid * grid_mm, 9)
            z = section.ohms(width, gap)
            if z > 0 and math.isfinite(z):
                error = abs(z-target_ohm)
                fanout = abs(width + gap - (pad_pitch_mm or 0)) if pair else 0
                key = (max(0, error-band), round(fanout, 9), error, gap, width, z)
                if best is None or key < best:
                    best = key
    result = dict(target_ohm=target_ohm, tolerance_pct=tolerance_pct, differential=pair,
                  method="IPC-2141 estimate", grid_mm=grid_mm, min_width_mm=min_width_mm,
                  min_gap_mm=min_gap_mm, max_width_mm=max_width_mm, max_gap_mm=max_gap_mm)
    if best is None:
        return dict(result, status="no_match", reason="No legal geometry in the supported model range")
    _, _, error, gap, width, z = best
    geometry = dict(width_mm=width, gap_mm=gap, estimated_ohm=round(z, 5),
                    deviation_pct=round((z-target_ohm)*100/target_ohm, 5))
    if error > target_ohm*tolerance_pct/100:
        return dict(result, status="no_match", reason="Closest legal geometry is outside tolerance",
                    closest=geometry)
    return dict(result, status="matched", **geometry)
