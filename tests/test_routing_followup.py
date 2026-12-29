import xml.etree.ElementTree as ET
from unittest.mock import patch

import unittest

from fusion_offline import bus, cluster_place, current, design, footprints, impedance, placement, route_all, router, stitch
from fusion_offline.eagle import UnverifiedGeometry
from fusion_offline.routing_budget import RoutingBudget
import test_offline
from test_restrict_rectangles import board as restrict_board
from test_routing_budgets import crossing


def straight_route(root, **options):
    return router.route(root, "S", (5, 10), (1,), (35, 10), (1,), vias=False, **options)


def set_outline(root, points):
    plain = root.find(".//plain")
    for wire in plain.findall("wire[@layer='20']"):
        plain.remove(wire)
    for a, b in zip(points, points[1:] + points[:1]):
        ET.SubElement(plain, "wire", x1=str(a[0]), y1=str(a[1]), x2=str(b[0]), y2=str(b[1]), layer="20")


def cluster(root):
    return cluster_place.solve(root, [{"anchor": "U1", "members": ["R1"]}], {"VCC"})


class RoutingFollowupTest(unittest.TestCase):
    def test_bus_rejects_interior_lane_crossing(self):
        root, _ = crossing()
        path = [(5, 5), (30, 5), (30, 15), (10, 15), (10, 8)]
        result = bus.plan_bus(root, ["S", "X"], path, 4, .25, 1, {n: [path[0], path[-1]] for n in ("S", "X")})
        assert any("too close (pitch)" in issue for issue in result["problems"])


    def test_milling_refused_in_both_route_modes(self):
        root, _ = crossing()
        ET.SubElement(root.find(".//plain"), "wire", x1="20", y1="8", x2="20", y2="12", width="1", layer="46")
        with self.assertRaisesRegex(UnverifiedGeometry, "Milling"):
            straight_route(root)
        routed = straight_route(root, budget=RoutingBudget())
        assert not routed.legs and "Milling" in routed.problems[0]


    def test_mirrored_package_restrict_circle_is_transformed(self):
        root = restrict_board('<circle x="2" y="3" radius="1" width="0" layer="41"/>', package=True)
        obstacle, = stitch.board_obstacles(root)[0]
        assert obstacle.layers == {16}
        assert obstacle.source_ref == "U1"
        assert obstacle.bounds == (12, 11, 14, 13)


    def test_unbounded_grid_rejects_oversize_before_numpy_allocation(self):
        root, _ = crossing()
        with patch.object(router.np, "arange", side_effect=AssertionError("oversized grid reached NumPy")):
            with self.assertRaisesRegex(ValueError, "state space"):
                straight_route(root, step=.001)


    def test_unbudgeted_route_accepts_unordered_outline_edges(self):
        root, _ = crossing()
        plain = root.find(".//plain")
        edges = plain.findall("wire")
        plain.remove(edges[1])
        plain.insert(2, edges[1])
        routed = straight_route(root)
        assert routed.legs and not routed.problems



    def test_cluster_uses_real_outline(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        contour = [(0, 0), (40, 0), (40, 30), (0, 30), (0, 18), (17, 18), (17, 12), (0, 12)]
        set_outline(root, contour)
        plan = cluster(root)
        if "R1" in plan.moves:
            part = cluster_place.read_parts(cluster_place.applied(root, plan))[0]["R1"]
            left, bottom, right, top = part.board_box()
            assert all(stitch._inside_poly(contour, x, y) for x in (left, right) for y in (bottom, top))
        else:
            assert plan.misses


    def test_cluster_orients_mirrored_part_toward_anchor(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        root.find(".//element[@name='R1']").set("rot", "MR0")
        part = cluster_place.read_parts(cluster_place.applied(root, cluster(root)))[0]["R1"]
        assert part.to_board(*part.pads["1"][:2])[0] < part.to_board(*part.pads["2"][:2])[0]

    def test_placement_avoids_an_internal_cutout_even_when_the_box_contains_it(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        points = [(15.3, 15.9), (15.5, 15.9), (15.5, 16.1), (15.3, 16.1)]
        for a, b in zip(points, points[1:] + points[:1]):
            ET.SubElement(root.find(".//plain"), "wire", layer="20", x1=str(a[0]), y1=str(a[1]),
                          x2=str(b[0]), y2=str(b[1]), width="0")
        plan = cluster(root)
        self.assertIn("R1", plan.moves)
        part = cluster_place.read_parts(cluster_place.applied(root, plan))[0]["R1"]
        model = placement.load(root)
        row, = placement.suggest(model, fixed=("U1",), radius=20, step=1)["suggestions"]
        for left, bottom, right, top in (part.board_box(), model.parts["R1"].box(*row["to"])):
            self.assertTrue(right < 15.3 or left > 15.5 or top < 15.9 or bottom > 16.1)

    def test_both_placement_tools_refuse_unmodeled_milling(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        ET.SubElement(root.find(".//plain"), "wire", layer="46", x1="15", y1="15", x2="15", y2="17", width="1")
        with self.assertRaises(UnverifiedGeometry):
            cluster(root)
        model = placement.load(root)
        self.assertGreater(placement.score(model)["ratsnest_mm"], 0)
        with self.assertRaises(UnverifiedGeometry):
            placement.suggest(model)

    def test_disconnected_outlines_are_not_treated_as_a_board_with_cutouts(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        points = [(42, 8), (48, 8), (48, 10), (42, 10)]
        for a, b in zip(points, points[1:] + points[:1]):
            ET.SubElement(root.find(".//plain"), "wire", layer="20", x1=str(a[0]), y1=str(a[1]),
                          x2=str(b[0]), y2=str(b[1]), width="0")
        with self.assertRaises(UnverifiedGeometry):
            cluster(root)
        with self.assertRaises(UnverifiedGeometry):
            placement.suggest(placement.load(root))


    def test_suggest_does_not_rescore_unaffected_net_trees(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        model = placement.load(root)
        model.nets["FIXED"] = [("U1", "2"), ("U1", "3")]
        fixed_points = [model.parts[part].pad_xy(pad) for part, pad in model.nets["FIXED"]]
        original = placement._mst
        with patch.object(placement, "_mst", wraps=original) as mst:
            suggestions = placement.suggest(model, fixed=("U1",), radius=8, step=1)
        assert suggestions["suggestions"]
        assert sum(call.args[0] == fixed_points for call in mst.call_args_list) == 1
        for row in suggestions["suggestions"]:
            expected = placement.score(model, override={row["ref"]: row["to"]})
            assert row["ratsnest_after"] == expected["ratsnest_mm"]
            assert row["crossings_after"] == expected["crossings"]
            assert row["score_gain"] == round(suggestions["current"]["score"] - expected["score"], 3)


    def test_suggest_respects_concave_outline(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        contour = [(0, 0), (40, 0), (40, 30), (0, 30), (0, 18), (17, 18), (17, 12), (0, 12)]
        set_outline(root, contour)
        model = placement.load(root)
        row, = placement.suggest(model, fixed=("U1",), radius=20, step=1)["suggestions"]
        left, bottom, right, top = model.parts["R1"].box(*row["to"])
        assert all(stitch._inside_poly(contour, x, y) for x in (left, right) for y in (bottom, top))


    def test_unsupported_outline_preserves_read_only_placement_scoring(self):
        root = ET.fromstring(test_offline.ClusterPlaceTest.BOARD)
        root.find(".//plain/wire").set("curve", "10")
        model = placement.load(root)
        self.assertGreater(placement.score(model)["ratsnest_mm"], 0)
        with self.assertRaisesRegex(UnverifiedGeometry, "outline"):
            placement.suggest(model)

    def test_courtyard_region_detects_edge_only_intersections(self):
        rect = lambda x0, y0, x1, y1: [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        a = footprints.Courtyard("A", "top", [rect(-5, 0, 5, 1)])
        b = footprints.Courtyard("B", "top", [rect(-4, .5, 4, 1.5)])
        issues = footprints.courtyard_conflicts({"A": a, "B": b}, region=(-1, -2, 1, 2))
        assert len(issues) == 1 and issues[0]["status"] == "overlap"

    def test_courtyard_region_skips_distant_polygons_before_axis_checks(self):
        poly = [(10, 10), (20, 10), (20, 15), (10, 15)]
        cys = {ref: footprints.Courtyard(ref, "top", [poly]) for ref in ("A", "B", "C")}
        with patch.object(footprints, "separation", wraps=footprints.separation) as compare:
            self.assertEqual(footprints.courtyard_conflicts(cys, region=(0, 0, 3, 4)), [])
        compare.assert_not_called()


    def test_current_width_verdict_uses_unrounded_values(self):
        root, _ = crossing()
        ET.SubElement(root.find(".//signal[@name='S']"), "wire", x1="1", x2="30", y1="5", y2="5", layer="1", width=".0996")
        copper = {1: {"name": "top", "outer": True, "copper_mm": .035}}
        result, = current.check(root, {"S": {"a": .4517920891856516}}, copper)
        assert result["ok"] is False


    def test_impedance_prefers_pitch_within_scoring_band(self):
        section = impedance.Section("microstrip", .31, .035, 4.1, [])
        target = section.ohms(.2, .15)
        result = impedance.solve(section, target, True, min_width_mm=.1, max_width_mm=.6,
                                 min_gap_mm=.15, max_gap_mm=.15, grid_mm=.001, pad_pitch_mm=.351)
        assert result["width_mm"] == .201


    def test_fragment_does_not_reparse_full_board_for_each_via(self):
        root, _ = crossing()
        signal = root.find(".//signal[@name='S']")
        for index in range(12):
            ET.SubElement(signal, "via", x=str(index + 1), y="10", drill=".3", extent="1-16")
        with patch.object(design, "parse_board_design", wraps=design.parse_board_design) as parse:
            router.fragment(root, "S", (1, 10), (1,))
        assert parse.call_count == 1

    def test_routed_contacts_share_one_board_parse(self):
        root, _ = crossing()
        with patch.object(design, "parse_board_design", wraps=design.parse_board_design) as parse:
            route_all.canonicalize_routed_signals(root, ["S"])
        self.assertEqual(parse.call_count, 1)
