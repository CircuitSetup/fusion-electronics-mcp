import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from fusion_offline import router as R, route_all as RA
from fusion_mcp import server as S
import test_offline


class RouterViaTest(unittest.TestCase):
    def test_datasheet_minima_do_not_force_fixed_diameter_or_a_smaller_drill(self):
        from fusion_mcp.design_requirements import route_options
        from test_design_requirements import req
        policy = req("routing", net="S", min_width_mm=1, min_drill_mm=.4, min_diameter_mm=.8)
        width, options = route_options(({"requirements": [policy]},), "S", .2)
        _, route = self.route(width=width, **options)
        self.assertEqual(route.via_drill, .5)
        self.assertIsNone(route.via_diameter_override)
        self.assertGreaterEqual(route.via_diameter, .8)

    def test_minimum_land_increases_auto_drill_on_tighter_inner_layer(self):
        root = ET.fromstring(test_offline.RouterTest.BOARD)
        for name, value in (("layerSetup", "(1*2*15*16)"), ("rlMinViaOuter", ".2mm"),
                            ("rlMaxViaInner", ".1mm")):
            ET.SubElement(root.find(".//designrules"), "param", name=name, value=value)
        route = R.route(root, "S", (5.03, 10.07), (1,), (35.11, 10.02), (16,),
                        step=.254, min_diameter_mm=.7)
        self.assertFalse(route.problems)
        self.assertEqual(len(route.vias), 1)
        self.assertEqual(route.via_drill, .5)
        self.assertIsNone(route.via_diameter_override)
        self.assertEqual(route.via_diameter, .9)

    def test_fanout_drill_uses_class_width_and_auto_land(self):
        from fusion_offline.stitch import plan_fanout
        root = ET.fromstring(test_offline.RouterTest.BOARD)
        classes = ET.SubElement(root.find(".//board"), "classes")
        ET.SubElement(classes, "class", number="0", name="power", width="1")
        plan = plan_fanout(root, "A", "1", "S")
        self.assertEqual(plan["drill"], .5)
        self.assertEqual(plan["diameter"], .75)

    def test_effective_width_sizes_auto_drill_but_explicit_drill_wins(self):
        for kwargs, expected in [({"width": .8}, .4), ({"min_width_mm": .91}, .5),
                                 ({"width": .9, "via_drill": .35}, .35)]:
            with self.subTest(kwargs=kwargs):
                root, route = self.route(**kwargs)
                self.assertEqual(route.via_drill, expected)
                RA._commit(root, RA.Conn("test", "S", (), (), (), ()), route)
                self.assertEqual([float(v.get("drill")) for v in root.findall(".//via")], [expected] * 2)
                self.assertFalse(root.findall(".//via[@diameter]"))

    def test_native_auto_command_and_readback_use_restring(self):
        from fusion_mcp.session import Snapshot
        root, route = self.route()
        with patch.object(S, "_native_layer", side_effect=lambda l: 16 if l == "bottom" else 1), \
                patch.object(S, "_only_layers", return_value=("DISPLAY NONE 18;", "DISPLAY ALL;")):
            commands = " ".join(S._route_vias("S", route))
        self.assertIn("VIA 'S' auto round", commands)
        RA._commit(root, RA.Conn("test", "S", (), (), (), ()), route)
        self.assertFalse(S._verify_route(Snapshot(board_xml=ET.tostring(root)), "S", route, .25))
        root.find(".//via").set("alwaysstop", "yes")
        self.assertIn("mask", str(S._verify_route(Snapshot(board_xml=ET.tostring(root)), "S", route, .25)))
        root.find(".//via").attrib.pop("alwaysstop")
        root.find(".//via").set("diameter", str(route.via_diameter))
        self.assertTrue(S._verify_route(Snapshot(board_xml=ET.tostring(root)), "S", route, .25))

    def route(self, net_class_drill=None, min_outer="8mil", limit="32mil", **kwargs):
        root = ET.fromstring(test_offline.RouterTest.BOARD.replace('y1="2" x2="20" y2="18"', 'y1="-1" x2="20" y2="21"'))
        rules = root.find('.//designrules')
        for name, value in [('msDrill', '0.35mm'), ('rlMinViaOuter', min_outer), ('mlViaStopLimit', limit)]:
            ET.SubElement(rules, 'param', name=name, value=value)
        if net_class_drill is not None:
            classes = ET.SubElement(root.find('.//board'), 'classes')
            ET.SubElement(classes, 'class', number='1', name='power', drill=str(net_class_drill))
            root.find(".//signal[@name='S']").set('class', '1')
        route = R.route(root, 'S', (5.03, 10.07), (1,), (35.11, 10.02), (1,), step=.254, **kwargs)
        self.assertFalse(route.problems)
        return root, route

    def test_board_rules_size_planned_and_written_vias(self):
        root, route = self.route()
        self.assertEqual(len(route.vias), 2)
        self.assertEqual(route.via_drill, .35)
        self.assertAlmostEqual(route.via_diameter, .7564)
        self.assertTrue(route.via_tented)
        self.assertFalse(self.route(limit="0.35mm")[1].via_tented)
        RA._commit(root, RA.Conn('test', 'S', (), (), (), ()), route)
        self.assertEqual([(float(via.get('drill')), via.get('diameter')) for via in root.findall('.//via')],
                         [(.35, None), (.35, None)])

    def test_auto_uses_the_rule_derived_outline(self):
        root, route = self.route(min_outer="0mm")
        self.assertEqual(len(route.vias), 2)
        self.assertEqual(route.via_diameter, .525)
        RA._commit(root, RA.Conn('test', 'S', (), (), (), ()), route)
        self.assertEqual([via.get('diameter') for via in root.findall('.//via')], [None, None])

    def test_native_preview_matches_the_fixed_via_commands(self):
        root, route = self.route(min_outer="0mm", auto_via_diameter=False)
        RA._commit(root, RA.Conn('test', 'S', (), (), (), ()), route)
        self.assertEqual([via.get('diameter') for via in root.findall('.//via')], ['0.7', '0.7'])
        with patch.object(S, '_only_layers', return_value=('DISPLAY NONE 18;', 'DISPLAY ALL;')), \
                patch.object(S, '_native_layer', side_effect=lambda l: 304 if l == 'bottom' else 1):
            commands = ' '.join(S._route_vias('S', route))
        self.assertIn('CHANGE DRILL 0.35;', commands)
        self.assertIn("VIA 'S' 0.7", commands)
        self.assertEqual(commands.count('CHANGE STOP OFF (C>'), 2)
        self.assertTrue(commands.endswith('DISPLAY ALL;'))

    def test_explicit_via_diameter_is_written(self):
        root, route = self.route(via_d=.9)
        RA._commit(root, RA.Conn('test', 'S', (), (), (), ()), route)
        self.assertEqual([via.get('diameter') for via in root.findall('.//via')], ['0.9', '0.9'])

    def test_explicit_undersized_vias_are_rejected(self):
        for kwargs in [dict(via_drill=.3), dict(via_d=.6), dict(via_d=float('nan'))]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'via'):
                self.route(**kwargs)

    def test_net_class_drill_minimum_is_respected(self):
        _, route = self.route(net_class_drill=.6)
        self.assertEqual(route.via_drill, .6)
        self.assertAlmostEqual(route.via_diameter, 1.0064)
        with self.assertRaisesRegex(ValueError, 'via drill'):
            self.route(net_class_drill=.6, via_drill=.35)
