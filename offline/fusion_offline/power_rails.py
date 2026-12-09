"""Steady-state DC sheet conduction and plated barrel resistance."""

from dataclasses import dataclass
from itertools import pairwise
import math
from numbers import Real

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import spsolve
import shapely as S

from .eagle import UnverifiedGeometry
from .power_copper import CopperBoard


RHO_20_OHM_MM = 1.724e-5
COPPER_TEMP_COEFF = 0.00393
MAX_GRID_CELLS = 250_000
MAX_BARREL_TERMS = 2_000_000
TILE_CELLS = 16
MESH_TOLERANCE = 0.10


def _positive(value, label):
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be positive and finite")
    return float(value)


def _contact(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2 or not all(
            isinstance(item, str) and item for item in value):
        raise ValueError("Each terminal must be [component reference, pad name]")
    return tuple(value)


def _solution_parts(shape):
    """Keep disconnected copper as separate polygons, even at a point contact."""
    if shape.geom_type == "Polygon" and not shape.is_empty:
        yield shape
    elif hasattr(shape, "geoms"):
        for part in shape.geoms:
            yield from _solution_parts(part)


@dataclass
class Sheet:
    points: np.ndarray
    nodes: np.ndarray
    triangles: np.ndarray
    area: np.ndarray
    gradient: np.ndarray
    tree: S.STRtree
    part_sizes: list[int]

    def port(self, shape):
        """Area-weighted linear shape functions on the copper under the contact."""
        indices = self.tree.query(shape, predicate="intersects")
        pieces = S.intersection(self.triangles[indices], shape, grid_size=1e-8)
        areas = S.area(pieces)
        keep = areas > 1e-14
        indices, areas = indices[keep], areas[keep]
        if not len(indices):
            raise UnverifiedGeometry("A terminal or barrel has no modeled copper contact")
        nodes = self.nodes[indices]
        offset = S.get_coordinates(S.centroid(pieces[keep])) - self.points[nodes[:, 0]]
        weights = np.einsum("tij,tj->ti", self.gradient[indices], offset)
        weights[:, 0] += 1
        weights *= (areas / areas.sum())[:, None]
        ids, inverse = np.unique(nodes.ravel(), return_inverse=True)
        return ids, np.bincount(inverse, weights.ravel())


def _mesh(shape, step, remaining):
    """Clip and triangulate each cell so slots and narrow necks retain their geometry."""
    points, nodes, triangles, part_sizes = [], [], [], []
    count = 0
    for piece in _solution_parts(shape):
        x0, y0, x1, y1 = piece.bounds
        nx, ny = math.ceil((x1 - x0) / step), math.ceil((y1 - y0) / step)
        tiles_x, tiles_y = math.ceil(nx / TILE_CELLS), math.ceil(ny / TILE_CELLS)
        if tiles_x * tiles_y > MAX_GRID_CELLS:
            raise UnverifiedGeometry("Copper mesh spans too many tiles; increase mesh_mm")
        tx = np.tile(np.arange(tiles_x), tiles_y) * TILE_CELLS
        ty = np.repeat(np.arange(tiles_y), tiles_x) * TILE_CELLS
        start_x, start_y = x0 + tx * step, y0 + ty * step
        tile = S.box(start_x, start_y, start_x + TILE_CELLS * step, start_y + TILE_CELLS * step)
        S.prepare(piece)
        touched = S.intersects(piece, tile)
        batches = []
        for i, j in zip(tx[touched], ty[touched]):
            ix, iy = np.meshgrid(np.arange(i, min(i + TILE_CELLS, nx)), np.arange(j, min(j + TILE_CELLS, ny)))
            x, y = x0 + ix.ravel() * step, y0 + iy.ravel() * step
            cells = S.box(x, y, x + step, y + step)
            clipped = S.intersection(cells[S.intersects(piece, cells)], piece, grid_size=1e-8)
            parts = S.get_parts(S.get_parts(clipped))
            polys = parts[S.get_type_id(parts) == 3]
            remaining -= len(polys)
            if remaining < 0:
                raise UnverifiedGeometry("Copper mesh exceeds the cell budget; increase mesh_mm")
            batches.append(S.get_parts(S.constrained_delaunay_triangles(polys)))
        tri = np.concatenate(batches) if batches else np.empty(0, dtype=object)
        if not len(tri) or not math.isclose(float(S.area(tri).sum()), piece.area, rel_tol=1e-6, abs_tol=1e-10):
            raise UnverifiedGeometry("Mesh could not preserve the filled copper area")
        vertices = S.get_coordinates(S.get_exterior_ring(tri)).reshape(-1, 4, 2)[:, :3]
        coords, inverse = np.unique(vertices.reshape(-1, 2), axis=0, return_inverse=True)
        points.append(coords)
        nodes.append(inverse.reshape(-1, 3) + count)
        triangles.append(tri)
        part_sizes.append(len(tri))
        count += len(coords)
    if not triangles:
        raise UnverifiedGeometry("A copper layer has no conducting area")
    points, nodes, triangles = np.concatenate(points), np.concatenate(nodes), np.concatenate(triangles)
    xy = points[nodes]
    # Rotated opposite edges give the three linear basis gradients.
    edges = np.roll(xy, -1, axis=1) - np.roll(xy, -2, axis=1)
    twice_area = edges[:, 0, 0] * edges[:, 1, 1] - edges[:, 0, 1] * edges[:, 1, 0]
    if np.any(np.abs(twice_area) < 1e-16):
        raise UnverifiedGeometry("Degenerate copper mesh")
    gradient = np.stack((edges[:, :, 1], -edges[:, :, 0]), axis=2) / twice_area[:, None, None]
    return Sheet(points, nodes, triangles, np.abs(twice_area) / 2, gradient, S.STRtree(triangles), part_sizes), remaining


def _check_terminal_pitch(geometry, contacts, step):
    _, pads, _ = geometry
    for pad in contacts:
        corners = S.get_coordinates(S.oriented_envelope(pads[pad][1]))
        width = np.linalg.norm(np.diff(corners, axis=0), axis=1).min()
        if step > width + 1e-8:
            raise UnverifiedGeometry(f"Decrease mesh_mm to refine terminal {pad} (width {width:.4g} mm)")


def _solve(board, name, geometry, source, loads, rho, step):
    shapes, pads, barrels = geometry
    rows, cols, data = [], [], []

    def stamp(nodes, values):
        length = nodes.shape[-1]
        rows.append(np.repeat(nodes, length, axis=-1).ravel())
        cols.append(np.tile(nodes, (1, length)).ravel())
        data.append(values.ravel())

    sheets, size, remaining = {}, 0, MAX_GRID_CELLS
    for layer, shape in shapes.items():
        sheet, remaining = _mesh(shape, step, remaining)
        thickness = board.thickness[layer]
        local = np.einsum("tik,tjk->tij", sheet.gradient, sheet.gradient)
        stamp(sheet.nodes + size, local * (sheet.area * thickness / rho)[:, None, None])
        sheets[layer] = sheet, size
        size += len(sheet.points)

    def port(layer, shape):
        sheet, offset = sheets[layer]
        ids, weights = sheet.port(shape)
        return ids + offset, weights

    via_segments, barrel_terms = [], 0
    for barrel in barrels:
        landings = [(layer, *port(layer, shape)) for layer, shape in barrel.landings.items()]
        for (layer_a, ids_a, weights_a), (layer_b, ids_b, weights_b) in pairwise(landings):
            z = board.depths[layer_b] - board.depths[layer_a]
            conductance = barrel.area_mm2 / (rho * z)
            ids = np.r_[ids_a, ids_b]
            weights = np.r_[weights_a, -weights_b]
            barrel_terms += len(ids) ** 2
            if barrel_terms > MAX_BARREL_TERMS:
                raise UnverifiedGeometry("Plated contacts exceed the mesh budget; increase mesh_mm")
            stamp(ids[None, :], conductance * np.outer(weights, weights))
            via_segments.append((barrel, layer_a, layer_b, ids, weights, conductance))
    matrix = coo_matrix((np.concatenate(data), (np.concatenate(rows), np.concatenate(cols))),
                        shape=(size, size)).tocsr()
    matrix.eliminate_zeros()
    _, components = connected_components(matrix, directed=False)
    src_ids, src_weights = port(*pads[source])
    component = components[src_ids[0]]
    if any(components[i] != component for i in src_ids):
        raise UnverifiedGeometry(f"{name}: source contact spans disconnected copper")
    rhs = np.zeros(size)
    rhs[src_ids] += sum(loads.values()) * src_weights
    targets = {}
    for pad, amps in loads.items():
        ids, weights = port(*pads[pad])
        if any(components[i] != component for i in ids):
            raise UnverifiedGeometry(f"{name}: load {pad} is disconnected from source")
        rhs[ids] -= amps * weights
        targets[pad] = ids, weights
    active = components == component
    free = active.copy()
    free[src_ids[0]] = False
    volts = np.zeros(size)
    volts[free] = spsolve(matrix[free][:, free], rhs[free])
    if not np.all(np.isfinite(volts)) or np.max(np.abs((matrix @ volts - rhs)[active])) > sum(loads.values()) * 1e-5:
        raise UnverifiedGeometry(f"{name}: solver could not balance terminal current")
    volts[active] -= volts[src_ids] @ src_weights
    layers, refinement = [], []
    for layer, (sheet, offset) in sheets.items():
        ids = sheet.nodes + offset
        # Removing each triangle's common voltage improves the gradient for small elements.
        v = volts[ids] - volts[ids[:, :1]]
        density = np.linalg.norm(np.einsum("ti,tij->tj", v, sheet.gradient), axis=1) / rho
        starts = np.cumsum([0, *sheet.part_sizes[:-1]])
        refinement.extend(zip(sheet.part_sizes, np.maximum.reduceat(density, starts)))
        hottest = int(np.argmax(density))
        live_v = volts[ids[active[ids]]]
        layers.append({"layer": layer, "name": board.design.layers.get(layer, str(layer)),
                       "copper_mm": board.thickness[layer], "triangles": len(ids),
                       "floating_triangles": int(np.count_nonzero(~active[ids[:, 0]])),
                       "drop_range_mv": [-float(live_v.max()) * 1000, -float(live_v.min()) * 1000]
                       if live_v.size else None,
                       "peak_density": {"a_mm2": float(density[hottest]), "layer": layer,
                                        "at_mm": sheet.points[sheet.nodes[hottest]].mean(axis=0).tolist()}})
    segments = []
    for barrel, a, b, ids, weights, conductance in via_segments:
        diff = abs(float(volts[ids] @ weights))
        current = diff * conductance
        segments.append({"at_mm": list(barrel.at), "layers": [a, b], "cross_section_mm2": barrel.area_mm2,
                         "current_a": current, "drop_mv": diff * 1000, "density_a_mm2": current / barrel.area_mm2})
    drops = {pad: -float(volts[ids] @ weights) * 1000 for pad, (ids, weights) in targets.items()}
    peak = max([r["peak_density"] for r in layers] + [
        {"a_mm2": b["density_a_mm2"], "layers": b["layers"], "at_mm": b["at_mm"]} for b in segments
    ], key=lambda row: row["a_mm2"])
    metrics = [p["peak_density"]["a_mm2"] for p in layers] + [b["density_a_mm2"] for b in segments]
    return {"net": name, "source": list(source), "current_a": sum(loads.values()),
            "layers": layers, "barrels": segments, "peak_density": peak,
            "loss_w": float(rhs @ volts), "drops": drops}, metrics, refinement


def check(root, source, loads, *, return_source=None, stack=None, mesh_mm=0.2,
          via_plating_um=None, temperature_c=20, max_drop_mv=None, max_density_a_mm2=None):
    """Calculate pad-to-pad DC drop and volume current density for a load case."""
    step = _positive(mesh_mm, "mesh_mm")
    if step < 0.0002:
        raise ValueError("mesh_mm must be at least 0.0002 mm")
    plating = None if via_plating_um is None else _positive(via_plating_um, "via_plating_um") / 1000
    max_drop = None if max_drop_mv is None else _positive(max_drop_mv, "max_drop_mv")
    max_density = None if max_density_a_mm2 is None else _positive(max_density_a_mm2, "max_density_a_mm2")
    if (isinstance(temperature_c, bool) or not isinstance(temperature_c, Real)
            or not math.isfinite(temperature_c) or not -55 <= temperature_c <= 200):
        raise ValueError("temperature_c must be between -55 and 200")
    rho = RHO_20_OHM_MM * (1 + COPPER_TEMP_COEFF * (temperature_c - 20))
    source = _contact(source)
    returns = _contact(return_source) if return_source is not None else None
    if not loads:
        raise ValueError("Specify at least one load pad and its current_a")
    cases, forward, reverse = [], {}, {}
    for load in loads:
        pad = _contact(load.get("pad"))
        amps = _positive(load.get("current_a"), "current_a")
        ground = _contact(load.get("return_pad")) if returns else None
        if not returns and load.get("return_pad") is not None:
            raise ValueError("Supply return_source when using return_pad")
        if pad == source or (returns is not None and ground == returns):
            raise ValueError("A source pad cannot also be a load pad")
        cases.append((pad, ground, amps))
        forward[pad] = forward.get(pad, 0) + amps
        if ground:
            reverse[ground] = reverse.get(ground, 0) + amps
    if not math.isfinite(sum(forward.values())):
        raise ValueError("Total load current must be finite")

    try:
        board = CopperBoard(root, stack)
        if len(board.owners[source]) != 1:
            raise ValueError(f"Source pad {source} must belong to exactly one board net")
        net = next(iter(board.owners[source]))
        if any(board.owners[p] != {net} for p in forward):
            raise ValueError(f"Every load pad must belong to source net {net!r}")
        ground_net = None
        if returns:
            if len(board.owners[returns]) != 1:
                raise ValueError(f"Return source pad {returns} must belong to exactly one board net")
            ground_net = next(iter(board.owners[returns]))
            if ground_net == net or any(board.owners[p] != {ground_net} for p in reverse):
                raise ValueError("Return pads must share a distinct return net")
        geometry = board.net(net, plating, step / 2)
        _check_terminal_pitch(geometry, [source, *forward], step)
        return_geometry = board.net(ground_net, plating, step / 2) if returns else None
        if returns:
            _check_terminal_pitch(return_geometry, [returns, *reverse], step)
        estimates = []
        for pitch in (step, step / 2):
            rail, metrics, refinement = _solve(board, net, geometry, source, forward, rho, pitch)
            ret = None
            if returns:
                ret, density, return_refinement = _solve(board, ground_net, return_geometry, returns, reverse, rho, pitch)
                metrics += density
                refinement += return_refinement
            drops, return_drops = rail.pop("drops"), ret.pop("drops") if ret else {}
            rows = [{"pad": list(pad), "current_a": amps, "drop_mv": drops[pad], **(
                {"return_pad": list(ground), "return_drop_mv": return_drops[ground],
                 "loop_drop_mv": drops[pad] + return_drops[ground]} if ground else {})}
                for pad, ground, amps in cases]
            measured_drops = [row.get("loop_drop_mv", row["drop_mv"]) for row in rows]
            peak = max([row["peak_density"] for row in (rail, ret) if row], key=lambda p: p["a_mm2"])
            estimates.append((rail, ret, rows, peak, measured_drops, metrics, refinement))
    except (UnverifiedGeometry, S.GEOSException) as ex:
        return {"status": "unverified", "ok": None, "reason": str(ex)}

    _, _, _, coarse_peak, coarse_drops, coarse_metrics, coarse_refinement = estimates[0]
    rail, ret, rows, peak, fine_drops, fine_metrics, fine_refinement = estimates[1]
    refined = all(fine_count > coarse_count or max(coarse_j, fine_j) <= 1e-6
                  for (coarse_count, coarse_j), (fine_count, fine_j)
                  in zip(coarse_refinement, fine_refinement, strict=True))
    pairs = zip(coarse_drops + coarse_metrics, fine_drops + fine_metrics, strict=True)
    converged = refined and all(math.isclose(a, b, rel_tol=MESH_TOLERANCE, abs_tol=1e-6) for a, b in pairs)
    drops = [max(coarse_drops), max(fine_drops)]
    densities = [coarse_peak["a_mm2"], peak["a_mm2"]]
    decisions = [(min(values) > limit, max(values) <= limit) for limit, values in
                 ((max_drop, drops), (max_density, densities)) if limit is not None]
    status, ok, reason = "estimated", None, None
    if not refined:
        status, reason = "unverified", "Decrease mesh_mm to refine all current-carrying copper"
    elif not converged:
        status, reason = "unverified", "Voltage drop or current density changed by more than the mesh tolerance"
    elif any(not fail and not passed for fail, passed in decisions):
        reason = "The two mesh estimates straddle an acceptance limit"
        status = "unverified"
    elif any(fail for fail, _ in decisions):
        status, ok = "fail", False
    elif len(decisions) == 2:
        status, ok = "pass", True
    return {"status": status, "ok": ok, "converged": converged, "rail": rail, "return": ret,
            "loads": rows, "peak_density": peak, "max_drop_mv": drops[1],
            **({"reason": reason} if reason else {}),
            "coarse": {"max_drop_mv": drops[0], "peak_density_a_mm2": densities[0]},
            "limits": {"max_drop_mv": max_drop, "max_density_a_mm2": max_density},
            "assumptions": {"mesh_mm": [step, step / 2], "mesh_rel_tolerance": MESH_TOLERANCE,
                            "temperature_c": temperature_c, "resistivity_ohm_mm": rho,
                            "via_plating_um": via_plating_um,
                            "stackup": board.stack.source or board.stack.name if board.stack else "board mtCopper",
                            "drop_scope": "supply and return copper" if ret else "supply copper",
                            "model": "DC sheet conduction, distributed pad and barrel contacts"}}
