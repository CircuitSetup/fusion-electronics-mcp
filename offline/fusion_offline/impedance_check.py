"""Local transmission-line estimates and return-path checks on measured Fusion copper."""
from __future__ import annotations

from collections import defaultdict
import math

from . import design, impedance, pairs, pour_clearance, si


def _shapes():
    try:
        import shapely as sh
    except ImportError:
        raise ValueError("Install the server's [power] extra for trace and reference plane checks") from None
    return sh


def _path(w):
    start, end = (w.x1, w.y1), (w.x2, w.y2)
    if not w.curve:
        return [start, end]
    return pairs.flatten([start, (*end, w.curve)], step=.02)


class Planes:
    """Only native polygonfilldetails can supply evidence. Never substitute a pour outline."""
    def __init__(self, stack, native, reference_nets):
        self.sh = _shapes()
        self.cache = {}
        self.fills = defaultdict(list)
        if native is not None:
            invalid = set()
            for signal in native.iter("signal"):
                for pour in signal.iterfind("polygonpour"):
                    for shape in pour.findall("./polygonfilldetails//polygonshape"):
                        if (len(shape.findall("./polygonoutlinesegments/vertex")) < 3 or
                                any(len(hole.findall("vertex")) < 3 for hole in shape.iter("polygonholesegments"))):
                            invalid.add((int(shape.get("layer") or pour.get("layer")), signal.get("name")))
            measured = [f for f in pour_clearance.fills(native)
                        if f['net'] in reference_nets and (f['layer'], f['net']) not in invalid]
            for fill in pour_clearance.remap(measured, stack.native, stack.layers):
                self.fills[fill['layer'], fill['net']].append(fill)

    def _plane(self, key):
        if key not in self.cache:
            polygons = []
            for fill in self.fills[key]:
                outer, *holes = fill['rings']
                shape = self.sh.Polygon(outer, holes)
                if fill.get('curved') or not shape.is_valid:
                    polygons = []
                    break
                polygons.append(shape)
            self.cache[key] = self.sh.union_all(polygons) if polygons else None
            if polygons:
                self.sh.prepare(self.cache[key])
        return self.cache[key]

    def check(self, section, line, width):
        ribbon = line.buffer(width / 2)
        out = []
        for layer, net in section.references:
            plane = self._plane((layer, net))
            result = dict(layer=layer, net=net)
            if plane is None:
                result['status'] = 'reference_unverified'
            elif not plane.covers(ribbon):
                result['status'] = 'reference_gap'
                p = ribbon.difference(plane).representative_point()
                if not p.is_empty:
                    result['gap_at_mm'] = [round(p.x, 5), round(p.y, 5)]
            else:
                result['status'] = 'covered'
            out.append(result)
        return out


def _transitions(board, stack, signal, wires, radius):
    """Estimate barrel/stub lengths using copper midplanes. A nearby via is only a candidate."""
    rows = []
    endpoints = defaultdict(set)
    for w in wires:
        for xy in ((w.x1, w.y1), (w.x2, w.y2)):
            endpoints[xy].add(w.layer)
    for v in signal.physical_vias(stack.layers):
        span = design.via_span(stack.layers, v.extent)
        used = sorted({w.layer for w in wires if si._seg_point_dist(v.x, v.y, w) <= .001})
        endpoints.pop((v.x, v.y), None)
        issues = ['via_impedance_unverified']
        barrel = stack.depth[span[-1]] - stack.depth[span[0]]
        row = dict(net=signal.name, at_mm=[v.x, v.y], layers=used, extent=v.extent,
                   drill_mm=v.drill, diameter_mm=v.diameter or None, barrel_mm=round(barrel, 5),
                   issues=issues)
        rows.append(row)
        if len(used) < 2 or not set(used).issubset(span):
            issues.append('via_connection_unverified')
            continue
        stub = barrel - (stack.depth[used[-1]] - stack.depth[used[0]])
        row['stub_mm'] = round(stub, 5)
        if stub > 1e-5:
            issues.append('via_stub')
        try:
            refs = [stack.section(layer).references for layer in used]
        except ValueError:
            issues.append('reference_unverified')
            continue
        planes = sorted({p for group in refs for p in group})
        row['references'] = [list(p) for p in planes]
        if all(group == refs[0] for group in refs):
            continue
        issues.append('reference_change')
        names = {name for _, name in planes}
        if len(names) != 1:
            issues.append('reference_net_change')
            continue
        ref = board.signals.get(planes[0][1])
        layers = {layer for layer, _ in planes}
        distance = min((math.hypot(v.x-r.x, v.y-r.y) for r in ref.physical_vias(stack.layers)
                        if layers.issubset(design.via_span(stack.layers, r.extent))), default=None) if ref else None
        row['return_via_distance_mm'] = round(distance, 5) if distance is not None else None
        if distance is None or distance > radius:
            issues.append('missing_return_via')
    for xy, layers in endpoints.items():
        if len(layers) > 1:
            # A through-hole component pad may connect these. Do not infer a via from XY alone.
            rows.append(dict(net=signal.name, at_mm=list(xy), layers=sorted(layers),
                             issues=['missing_layer_connection']))
    return rows


def _gap_range(sh, line, width, partner):
    """Sample both ends and the run. Also capture the exact closest approach on the flattened path."""
    import numpy as np
    tree, widths = partner
    samples = sh.line_interpolate_point(line, np.linspace(0, 1, 1 + math.ceil(line.length/.1)), normalized=True)
    indices, distances = tree.query_nearest(samples, return_distance=True)
    nearest, minimum = tree.query_nearest(line, return_distance=True)
    same_width = all(math.isclose(widths[i], width, abs_tol=1e-6) for i in set(indices[1]) | set(nearest))
    return min(minimum)-width/2, max(distances)-width/2, same_width


def audit(board, stack, native, nets, target_ohm, tolerance_pct, return_via_radius_mm=1.0,
          *, min_gap_mm=0.0, min_width_mm=0.0):
    """Screen every segment of one net or an explicitly selected differential pair."""
    impedance.validate_target(target_ohm, tolerance_pct)
    impedance.positive(return_via_radius_mm, "return_via_radius_mm")
    planes = Planes(stack, native, set(board.signals).difference(nets))
    sh = planes.sh
    segments, transitions, incomplete = [], [], []
    lines = defaultdict(list)
    widths = defaultdict(set)
    partners = {}
    for name in nets:
        signal = board.signals[name]
        wires = [w for w in signal.wires if w.layer != 19 and w.length > 0]
        if not wires or len(wires) != len(signal.wires):
            incomplete.append(name)
        for w in wires:
            impedance.positive(w.width, "routed width")
            lines[name, w.layer].append((w, sh.LineString(_path(w))))
            for point in ((w.x1, w.y1), (w.x2, w.y2)):
                widths[name, w.layer, point].add(w.width)
        transitions.extend(_transitions(board, stack, signal, wires, return_via_radius_mm))
    if len(nets) == 2:
        for key, runs in lines.items():
            tree = sh.STRtree([line.buffer(w.width/2) for w, line in runs])
            partners[key] = tree, [w.width for w, _ in runs]
    for (name, layer), runs in lines.items():
        for w, line in runs:
            issues = []
            ends = [(w.x1, w.y1), (w.x2, w.y2)]
            row = dict(net=name, layer=layer, endpoints_mm=ends, length_mm=round(w.length, 5),
                       width_mm=w.width, issues=issues)
            segments.append(row)
            if w.width < min_width_mm - 1e-6:
                issues.append('below_minimum_width')
            if any(max(widths[name, layer, xy]) > w.width + 1e-6 for xy in ends):
                issues.append('neck_down')
            try:
                section = stack.section(layer)
            except ValueError as exc:
                issues.append('unsupported_section')
                row['reason'] = str(exc)
                continue
            row['references'] = planes.check(section, line, w.width)
            issues.extend(sorted({r['status'] for r in row['references'] if r['status'] != 'covered'}))
            if not section.in_range(w.width):
                issues.append('outside_model_range')
                continue
            gaps = [None]
            if len(nets) == 2:
                other = nets[1] if name == nets[0] else nets[0]
                if (other, layer) not in partners:
                    issues.append('missing_partner')
                    continue
                lo, hi, equal = _gap_range(sh, line, w.width, partners[other, layer])
                row.update(min_gap_mm=round(float(lo), 5), max_gap_mm=round(float(hi), 5))
                if lo <= 0:
                    issues.append('overlapping_pair')
                    continue
                if lo < min_gap_mm - 1e-6:
                    issues.append('below_minimum_gap')
                if not equal:
                    issues.append('unequal_widths')
                    continue
                gaps = [lo, hi]
            values = [section.ohms(w.width, g) for g in gaps]
            if min(values) <= 0:
                issues.append('outside_model_range')
                continue
            row.update(min_ohm=round(min(values), 4), max_ohm=round(max(values), 4))
            if any(abs(v-target_ohm) > target_ohm*tolerance_pct/100 for v in values):
                issues.append('out_of_tolerance')
    issues = {issue for r in segments+transitions for issue in r['issues']}
    defects = {'reference_gap', 'out_of_tolerance', 'overlapping_pair', 'neck_down',
               'below_minimum_width', 'below_minimum_gap', 'via_stub', 'missing_return_via',
               'reference_net_change'}
    status = 'issues' if issues & defects else 'unverified' if issues or incomplete else 'within_estimate'
    return dict(status=status, segments=segments, transitions=transitions, incomplete_nets=incomplete,
                min_width_mm=min_width_mm or None, min_gap_mm=min_gap_mm or None,
                target_ohm=target_ohm, tolerance_pct=tolerance_pct, return_via_radius_mm=return_via_radius_mm,
                method='IPC-2141 estimates, sampled pair gaps, saved native fill. Via impedance and electrical '
                       'return continuity require separate verification.')
