"""Control the physical stack, fabrication limits and measured copper independently."""
import math
import unittest
import xml.etree.ElementTree as ET
from importlib.util import find_spec

from fusion_offline.design import BoardDesign, Signal, Via, Wire
from test_pour_clearance import ring, v2
from test_stackup_plan import FOUR, ROLES


class ImpedanceTest(unittest.TestCase):
    def setUp(self):
        from fusion_offline import impedance as Z
        self.Z = Z
        self.stack = Z.Stack(FOUR.read_bytes(), ROLES, [1, 2, 15, 16])

    def test_material_from_each_side_and_physical_reference_numbering(self):
        top, bottom = self.stack.section(1), self.stack.section(16)
        self.assertEqual((top.er, top.dielectric_mm, top.copper_mm), (4.4, .2104, .035))
        self.assertEqual(top.references, [(2, 'GND')])
        self.assertEqual(bottom.references, [(15, 'GND')])
        with self.assertRaisesRegex(ValueError, 'signal'):
            self.stack.section(2)

    def test_single_and_differential_targets_on_fabrication_grid(self):
        section = self.stack.section(1)
        for target, pair in [(50, False), (90, True), (100, True)]:
            match = self.Z.solve(section, target, pair, min_width_mm=.1, min_gap_mm=.15,
                                 grid_mm=.005, tolerance_pct=2)
            self.assertEqual(match['status'], 'matched')
            w, g = match['width_mm'], match['gap_mm']
            self.assertGreaterEqual(w, .1)
            self.assertAlmostEqual(w/.005, round(w/.005))
            expected = 87/math.sqrt(5.81) * math.log(5.98*.2104/(.8*w+.035))
            if pair:
                self.assertGreaterEqual(g, .15)
                self.assertAlmostEqual(g/.005, round(g/.005))
                expected *= 2*(1-.48*math.exp(-.96*g/.2104))
            else:
                self.assertIsNone(g)
            self.assertAlmostEqual(match['estimated_ohm'], expected, places=3)
            self.assertLessEqual(abs(expected/target - 1), .02)

    def test_no_silent_relaxation_or_rounded_tolerance(self):
        for target in (20, 55, 150):
            result = self.Z.solve(self.stack.section(1), target, False, min_width_mm=.25,
                                  max_width_mm=.25, min_gap_mm=.1, tolerance_pct=.001)
            self.assertEqual(result['status'], 'no_match')
            self.assertNotIn('width_mm', result)
        for key, value in [('target_ohm', 0), ('grid_mm', 0), ('grid_mm', 1e-12),
                           ('max_gap_mm', float('inf')), ('min_width_mm', -1),
                           ('tolerance_pct', float('nan')), ('min_gap_mm', 0)]:
            args = dict(target_ohm=90, min_width_mm=.1, min_gap_mm=.1)
            args[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.Z.solve(self.stack.section(1), pair=True, **args)

    def test_ambiguous_reference_or_stack_is_never_guessed(self):
        for refs in ([], [2, 2], [3]):
            roles = [dict(ROLES[0], references=refs), *ROLES[1:]]
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                self.Z.Stack(FOUR.read_bytes(), roles, [1,2,15,16]).section(1)
        for layers in ([1,16], [1,15,2,16], [1,2,2,16]):
            with self.assertRaises(ValueError):
                self.Z.Stack(FOUR.read_bytes(), ROLES, layers)

    def test_stripline_requires_symmetric_adjacent_planes(self):
        root = ET.parse(FOUR).getroot()
        roles = [ROLES[1], dict(role='signal', references=[1,3]), *ROLES[2:]]
        with self.assertRaisesRegex(ValueError, 'symmetric'):
            self.Z.Stack(root, roles, [1,2,15,16]).section(2)
        core = root.find(".//layerdef[@type='Core']/material")
        core.set('thickness', '0.2104mm')
        core.set('dielectric_constant_1g', '4.4')
        section = self.Z.Stack(root, roles, [1,2,15,16]).section(2)
        self.assertEqual(section.geometry, 'stripline')
        self.assertAlmostEqual(section.dielectric_mm, .436)
        self.assertEqual(self.Z.solve(section, 50, False, min_width_mm=.1, min_gap_mm=.1)['status'], 'matched')


@unittest.skipUnless(find_spec("shapely"), "install the power extra for native copper checks")
class TraceAuditTest(unittest.TestCase):
    def setUp(self):
        from fusion_offline import impedance, impedance_check
        self.audit = impedance_check.audit
        self.stack = impedance.Stack(FOUR.read_bytes(), ROLES, [1,2,15,16])
        self.line = Signal('S', '0', wires=[Wire(0,0,10,0,.36,1)])
        self.ground = Signal('GND', '0')
        self.board = BoardDesign('', {}, {'S': self.line, 'GND': self.ground}, {}, {}, [])
        self.outer = ring(-1,-1,11,1,'polygonoutlinesegments')
        self.fill = v2([self.outer], layer=2)

    def check(self):
        return self.audit(self.board, self.stack, self.fill, ['S'], 50, 5)

    def test_missing_or_unsuitable_fill_never_clears_reference_check(self):
        self.assertEqual(self.check()['status'], 'within_estimate')
        for fill in (None, v2([], layer=2), v2([self.outer], layer=303)):
            self.fill = fill
            result = self.check()
            self.assertEqual(result['status'], 'unverified')
            self.assertIn('reference_unverified', result['segments'][0]['issues'])

    def test_narrow_hole_under_trace_edge_and_short_neck(self):
        self.fill = v2([self.outer+ring(1.01,.10,1.015,.22,'polygonholesegments')], layer=2)
        self.line.wires.append(Wire(10,0,10.08,0,.12,1))
        result = self.check()
        self.assertEqual(result['status'], 'issues')
        first, neck = result['segments']
        self.assertIn('reference_gap', first['issues'])
        self.assertIn('neck_down', neck['issues'])
        self.assertIn('out_of_tolerance', neck['issues'])
        self.assertGreater(neck['max_ohm'], 70)
        self.assertAlmostEqual(neck['length_mm'], .08)

    def test_malformed_plane_hole_is_unverified(self):
        self.fill = v2([self.outer+'<polygonholesegments><vertex x="4" y="0"/></polygonholesegments>'],layer=2)
        self.assertEqual(self.check()['status'], 'unverified')

    def test_saved_fill_of_a_missing_net_does_not_establish_a_reference(self):
        self.board.signals.pop('GND')
        self.assertEqual(self.check()['status'], 'unverified')
        self.assertIn('reference_unverified', self.check()['segments'][0]['issues'])

    def test_layer_change_via_stub_and_nearby_return_candidate(self):
        self.line.wires = [Wire(0,0,5,0,.36,1), Wire(5,0,10,0,.36,16)]
        self.line.vias.append(Via(5,0,.3,'1-16',.6))
        t = self.check()['transitions'][0]
        self.assertEqual(t['layers'], [1,16])
        self.assertEqual(t['stub_mm'], 0)
        self.assertGreater(t['barrel_mm'], 1.4)
        self.assertIn('missing_return_via', t['issues'])
        self.assertEqual(t['references'], [[2,'GND'], [15,'GND']])
        self.ground.vias.append(Via(5,.75,.3,'1-16',.6))
        t = self.check()['transitions'][0]
        self.assertAlmostEqual(t['return_via_distance_mm'], .75)
        self.assertNotIn('missing_return_via', t['issues'])
        self.assertIn('via_impedance_unverified', t['issues'])
        self.line.vias.clear()
        self.assertIn('missing_layer_connection', self.check()['transitions'][0]['issues'])

    def test_through_via_to_inner_routing_has_unused_stub(self):
        self.line.wires.append(Wire(10,0,10,.8,.2,2))
        self.line.vias.append(Via(10,0,.3,'1-16',.6))
        result = self.check()
        self.assertGreater(result['transitions'][0]['stub_mm'], 1)
        self.assertIn('via_stub', result['transitions'][0]['issues'])
        self.assertIn('unsupported_section', result['segments'][1]['issues'])

    def test_pair_checks_both_sides_including_short_fanout(self):
        self.line.wires = [Wire(0,0,10,0,.28,1)]
        self.board.signals['N'] = Signal('N', '0', wires=[Wire(0,.48,9,.48,.28,1), Wire(9,.48,10,.8,.28,1)])
        result = self.audit(self.board, self.stack, self.fill, ['S','N'], 90, 5)
        self.assertEqual(len(result['segments']), 3)
        self.assertAlmostEqual(result['segments'][0]['min_gap_mm'], .2, places=3)
        self.assertIn('out_of_tolerance', result['segments'][-1]['issues'])
        self.assertIn('out_of_tolerance', result['segments'][0]['issues'])
        self.board.signals['N'].wires.clear()
        result = self.audit(self.board, self.stack, self.fill, ['S','N'], 90, 5)
        self.assertIn('missing_partner', result['segments'][0]['issues'])
        self.assertNotEqual(result['status'], 'within_estimate')
