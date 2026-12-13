"""End-to-end MCP tests with actual stack preparation and a simulated Fusion bridge."""
import asyncio
import contextlib
import json
from importlib.util import find_spec
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from mcp.server.mcpserver.exceptions import ToolError
from fusion_mcp import server as S
from fusion_mcp.session import Session
from test_move_parts import FakeFusion
from test_pour_clearance import ring, v2
from test_route_pair import board
from test_stackup_plan import FOUR, ROLES


class TestBridge(FakeFusion):
    def __init__(self, root, folder):
        super().__init__(root)
        self.widen = False
        self.extra_copper = False
        self.shift_negative = 0
        self.lock = self
        self.guard = None
        self.modified = False
        self.file_id = 'board-001'
        self.native = Path(folder) / "native.brd"
        self.rules = ET.fromstring('<designrules/>')
        self.rules.append(ET.parse(FOUR).find('layerstackup'))
        self.fill = v2([ring(-4,-4,29,19,'polygonoutlinesegments')], layer=2)
        self.fill.find('./drawing/board').append(self.rules)

    def hold(self, reason):
        return contextlib.nullcontext()

    def _document(self, editor):
        return dict(super()._document(editor), saved=True, modified=self.modified,
                    data_file_id=self.file_id, version=4)

    def call(self, op, args=None, **kwargs):
        if op == 'design_rules':
            self.guard = args
            self.native.write_bytes(ET.tostring(self.fill))
            return dict(xml=ET.tostring(self.rules).decode(), path=str(self.native), modified="now")
        if op == 'layers':
            return dict(layers=[dict(name=n.get('name'), number=int(n.get('layer')))
                                for n in self.rules.findall(".//layerdef[@type='Signal']")])
        if op == 'run' and 'WIRE ' in args['commands']:
            self.ran.append(args['commands'])
            self.undo.append(self.xml)
            root = ET.fromstring(self.xml)
            for net, width, path in re.findall(r"WIRE '([^']+)' ([.\d]+) ([^;]*);", args['commands']):
                signal = root.find(f".//signal[@name='{net}']")
                pts = re.findall(r"\(([-.\d]+) ([-.\d]+)\)", path)
                if net == 'DN' and self.shift_negative:
                    pts = [(x, str(float(y) + self.shift_negative)) for x, y in pts]
                for a,b in zip(pts,pts[1:]):
                    ET.SubElement(signal, 'wire', width='0.5' if self.widen else width, layer='1',
                                  x1=a[0], y1=a[1], x2=b[0], y2=b[1])
                if self.extra_copper:
                    ET.SubElement(signal, 'wire', width=width, layer='1', x1='3', y1='.25', x2='3', y2='1')
            self.xml = ET.tostring(root)
            return {'raw':'', 'dialogs':[]}
        return super().call(op, args, **kwargs)


class ToolTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        root = board(extra_signals='<signal name="GND"/>')
        for name, value in [('msWidth','0.12mm'), ('layerSetup','(1*2*15*16)')]:
            ET.SubElement(root.find('.//designrules'), 'param', name=name, value=value)
        self.bridge = TestBridge(root, folder)
        self.addCleanup(shutil.rmtree, self.bridge.dir)
        self.session = Session(self.bridge)
        self.enterContext(patch.object(S, 'session', self.session))
        self.source = Path(folder) / FOUR.name
        self.source.write_bytes(FOUR.read_bytes())
        self.plan = S.prepare_layer_stack(str(self.source), ROLES, 'Two return planes for the pair',
                                          'https://jlcpcb.com/impedance', folder)
        self.p = self.plan['plan_file']
        self.args = dict(plan_file=self.p, nets=['DP','DN'], target_ohm=90)

    def test_match_uses_pinned_physical_profile_and_fabrication_limits(self):
        result = S.match_impedance(**self.args, min_gap_mm=.18)
        self.assertEqual(result['status'], 'matched')
        self.assertEqual(result['section']['dielectric_mm'], .2104)
        self.assertEqual(result['source_sha256'], self.plan['source_sha256'])
        self.assertEqual(result['min_width_mm'], .12)
        self.assertGreaterEqual(result['gap_mm'], .18)
        self.assertEqual(self.bridge.guard, dict(expected_document_id=self.bridge.design+':board',
                                                 target_document_id=self.bridge.design+':board'))
        self.assertFalse(self.bridge.ran)

    def test_bottom_and_explicit_reference_net(self):
        args = dict(self.args, layer='bottom')
        result = asyncio.run(S.mcp.call_tool('match_impedance', args)).structured_content
        self.assertEqual(result['section']['references'][0][0], 15)
        self.assertEqual(result['layer'], 16)
        with self.assertRaisesRegex(ToolError, 'layer'):
            S.match_impedance(**self.args, layer='any')
        root = ET.fromstring(self.bridge.xml)
        root.find(".//signal[@name='GND']").set('name', 'VSS')
        self.bridge.xml = ET.tostring(root)
        with self.assertRaisesRegex(ToolError, 'GND'):
            S.match_impedance(**args)

    def test_multiple_physical_stacks_are_ambiguous(self):
        source = ET.parse(FOUR).getroot()
        source.append(ET.parse(FOUR).find('layerstackup'))
        self.source.write_bytes(ET.tostring(source))
        with self.assertRaisesRegex(ToolError, 'stack'):
            S.prepare_layer_stack(str(self.source), ROLES, 'Four layers',
                                  'https://jlcpcb.com/impedance', str(self.source.parent))

    def test_incomplete_or_ambiguous_layer_map_blocks_matching(self):
        root = ET.fromstring(self.bridge.xml)
        param = root.find(".//param[@name='layerSetup']")
        for setup in ('', '(1*2*2*15*16)', '(1*2*15*19)', '(1*2*16)'):
            param.set('value', setup)
            self.bridge.xml = ET.tostring(root)
            with self.subTest(setup=setup), self.assertRaisesRegex(ToolError, 'layer'):
                S.match_impedance(**self.args)
            self.assertNotEqual(S.check_layer_stack(self.p)['status'], 'pass')

    def test_native_global_and_class_rules_cannot_be_weakened(self):
        rules = ET.SubElement(self.bridge.rules, 'rules')
        ET.SubElement(rules,'rule', type='Minimum Copper Width', value='0.5mm', enabled='yes')
        self.assertEqual(S.match_impedance(**self.args)['status'], 'no_match')
        result = S.route_impedance(**self.args, dry_run=False)
        self.assertEqual(result['match']['min_width_mm'], .5)
        self.assertFalse(self.bridge.ran)
        rules[0].set('enabled','no')
        ET.SubElement(rules,'rule', type='Minimum Copper Width', onescope='classes=9',value='1mm')
        ET.SubElement(rules,'rule', type='Minimum Copper Width', onescope='classes=0',value='300um')
        ET.SubElement(rules,'rule', type='Copper Clearance', onescope='is_wire_polygon',
                      otherscope='is_wire_polygon', value='10mil', samesignal='no')
        ET.SubElement(rules,'rule', type='Copper Clearance', value='1mm', samesignal='yes')
        match = S.match_impedance(**self.args, min_gap_mm=.1)
        self.assertEqual(match['min_width_mm'], .3)
        self.assertEqual(match['min_gap_mm'], .254)
        self.assertGreaterEqual(match['width_mm'], .3)
        self.assertGreaterEqual(match['gap_mm'], .254)

    def test_source_edru_limits_survive_stack_only_import(self):
        edru = ET.Element('eagle')
        rules = ET.SubElement(edru,'designrules')
        rules.append(ET.parse(FOUR).find('layerstackup'))
        ET.SubElement(rules,'param', name='msWidth', value='0.5mm')
        path = self.source.with_suffix('.edru')
        path.write_bytes(ET.tostring(edru))
        plan = S.prepare_layer_stack(str(path), ROLES, 'Keep supplied copper limits',
                                     'https://jlcpcb.com/impedance', str(path.parent))
        self.assertNotEqual(plan['plan_file'], self.p)
        result = S.match_impedance(**dict(self.args,plan_file=plan['plan_file']))
        self.assertEqual(result['min_width_mm'], .5)
        self.assertEqual(result['status'],'no_match')

    def test_missing_stack_evidence_and_wrong_board_block_calculation(self):
        self.bridge.modified = True
        with self.assertRaisesRegex(ToolError, 'sav|modified'):
            S.match_impedance(**self.args)
        self.bridge.modified = False
        self.bridge.file_id = 'another'
        with self.assertRaisesRegex(ToolError, 'board'):
            S.match_impedance(**self.args)
        self.bridge.file_id = 'board-001'
        self.source.write_bytes(self.source.read_bytes()+b' ')
        with self.assertRaisesRegex(ToolError, 'source|changed'):
            S.match_impedance(**self.args)
        self.source.write_bytes(FOUR.read_bytes())
        self.bridge.rules.find(".//layerdef[@type='Prepreg']/material").set('thickness', '.3mm')
        with self.assertRaisesRegex(ToolError, 'stack|thickness'):
            S.match_impedance(**self.args)
        self.assertFalse(self.bridge.ran)

    def test_wrong_source_same_layer_count_and_modified_preset_do_not_pass(self):
        plan = json.loads(Path(self.p).read_text())
        for field,value in [('source_url',''),('source_sha256','0'*64),('source_file',''),
                            ('sha256','x'), ('layer_roles',[{'role':'signal'}]*4)]:
            Path(self.p).write_text(json.dumps(dict(plan, **{field:value})))
            with self.subTest(field=field), self.assertRaises(ToolError):
                S.match_impedance(**self.args)

    def test_mcp_schema_and_no_match_never_routes(self):
        tools = {t.name:t for t in asyncio.run(S.mcp.list_tools())}
        self.assertTrue('route_impedance' in tools)
        for name in ('match_impedance','check_trace_impedance'):
            self.assertTrue(tools[name].annotations.read_only_hint)
            self.assertIn('plan_file', tools[name].input_schema['required'])
        self.assertFalse(tools['route_impedance'].annotations.read_only_hint)
        self.assertTrue(tools['route_impedance'].input_schema['properties']['dry_run']['default'])
        result = S.route_impedance(**dict(self.args, target_ohm=300), dry_run=False)
        self.assertFalse(result['written'])
        self.assertEqual(result['status'], 'no_match')
        self.assertFalse(self.bridge.ran)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_audit_applies_native_width_and_gap_limits_separately_from_ohms(self):
        root = ET.fromstring(self.bridge.xml)
        for name, y in [('DP','.25'), ('DN','-.25')]:
            signal = root.find(f".//signal[@name='{name}']")
            ET.SubElement(signal, 'wire', layer='1', width='.295', x1='0', x2='20', y1=y, y2=y)
        self.bridge.xml = ET.tostring(root)
        rules = ET.SubElement(self.bridge.rules, 'rules')
        ET.SubElement(rules, 'rule', type='Minimum Copper Width', value='0.30mm')
        ET.SubElement(rules, 'rule', type='Copper Clearance', value='0.22mm')
        result = S.check_trace_impedance(**self.args)
        self.assertEqual(result['status'], 'issues')
        for row in result['segments']:
            self.assertCountEqual(row['issues'], ['below_minimum_width', 'below_minimum_gap'])

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_detailed_check_uses_measured_fill_and_reports_short_neck(self):
        root = ET.fromstring(self.bridge.xml)
        net = root.find(".//signal[@name='DP']")
        for x1,x2,w in [(0,19.9,.36),(19.9,20,.15)]:
            ET.SubElement(net, 'wire', layer='1', width=str(w), x1=str(x1), x2=str(x2), y1='.25', y2='.25')
        self.bridge.xml = ET.tostring(root)
        result = S.check_trace_impedance(self.p, ['DP'], 50)
        self.assertEqual(result['segments'][0]['references'][0]['status'], 'covered')
        self.assertIn('neck_down', result['segments'][1]['issues'])
        self.assertFalse(self.bridge.ran)

    def test_pair_sizing_favors_legal_pad_pitch_over_sub_milliohm_precision(self):
        result = S.match_impedance(**self.args)
        self.assertAlmostEqual(result['width_mm']+result['gap_mm'], .5, delta=.02)
        self.assertLess(abs(result['deviation_pct']), .5)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_wire_to_smd_clearance_blocks_preview_and_write_without_changing_pair_gap(self):
        root = ET.fromstring(self.bridge.xml)
        ET.SubElement(root.find('.//elements'), 'element', name='X1', library='L', package='SMD1',
                      x='10', y='1')
        other = ET.SubElement(root.find('.//signals'), 'signal', name='OBS')
        ET.SubElement(other, 'contactref', element='X1', pad='1')
        self.bridge.xml = ET.tostring(root)
        args = dict(self.args, centreline_mm=[[1, 0], [19, 0]])
        rule = ET.SubElement(self.bridge.rules, 'rule', type='Copper Clearance',
                             onescope='is_wire_polygon', otherscope='is_smd', value='0.8mm')
        preview = S.route_impedance(**args)
        self.assertEqual(preview['match']['min_gap_mm'], .12)
        self.assertEqual(preview['status'], 'blocked')
        self.assertIn('OBS', [c['with'] for c in preview['plan']['conflicts']])
        rule.attrib.update(onescope='is_smd', otherscope='is_wire_polygon')
        self.assertFalse(S.route_impedance(**args, dry_run=False)['written'])
        self.assertFalse(S.route_impedance(self.p, ['DP'], 50, from_pad='P1.1', to_pad='P2.1',
                                           dry_run=False)['written'])
        self.assertFalse(self.bridge.ran)
        for attrs in (dict(enabled='no'), dict(enabled='yes', samesignal='yes'),
                      dict(samesignal='no', onescope='is_pad')):
            rule.attrib.update(attrs)
            self.assertEqual(S.route_impedance(**args)['status'], 'preview')

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_cross_class_and_object_rules_apply_to_obstacles_only(self):
        root = ET.fromstring(self.bridge.xml)
        classes = root.find('.//classes')
        ET.SubElement(classes, 'class', number='0', name='default')
        ET.SubElement(classes, 'class', number='3', name='power')
        ground = root.find(".//signal[@name='GND']")
        ground.set('class', '3')
        ET.SubElement(ground, 'via', x='10', y='1.35', drill='.3', diameter='.6', extent='1-16')
        self.bridge.xml = ET.tostring(root)
        args = dict(self.args, centreline_mm=[[1, 0], [19, 0]])
        rule = ET.SubElement(self.bridge.rules, 'rule', type='Copper Clearance',
                             onescope='classes=0', otherscope='is_via', value='0.8mm')
        self.assertEqual(S.match_impedance(**self.args)['min_gap_mm'], .12)
        rule.set('otherscope', 'classes=3')
        self.assertEqual(S.match_impedance(**self.args)['min_gap_mm'], .12)
        pair = S.route_impedance(**args)
        self.assertIn('GND', [c['with'] for c in pair['plan']['conflicts']])
        one = S.route_impedance(self.p, ['DP'], 50, from_pad='P1.1', to_pad='P2.1')
        self.assertGreater(one['length_mm']['DP'], 20)
        rule.set('samesignal', 'yes')
        self.assertEqual(S.route_impedance(**args)['status'], 'preview')
        self.assertFalse(self.bridge.ran)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_wire_to_via_rule_keeps_pad_gap_and_routes_single_around_barrel(self):
        args = dict(self.args, centreline_mm=[[1, 0], [19, 0]])
        ET.SubElement(self.bridge.rules, 'rule', type='Copper Clearance',
                      onescope='is_via', otherscope='is_wire_polygon', value='800um')
        self.assertEqual(S.route_impedance(**args)['status'], 'preview')
        root = ET.fromstring(self.bridge.xml)
        ground = root.find(".//signal[@name='GND']")
        ET.SubElement(ground, 'via', x='10', y='1.35', drill='.3', diameter='.6', extent='1-16')
        self.bridge.xml = ET.tostring(root)
        pair = S.route_impedance(**args, dry_run=False)
        self.assertEqual(pair['status'], 'blocked')
        self.assertIn('GND', [c['with'] for c in pair['plan']['conflicts']])
        one = S.route_impedance(self.p, ['DP'], 50, from_pad='P1.1', to_pad='P2.1')
        self.assertEqual(one['status'], 'preview')
        self.assertGreater(one['length_mm']['DP'], 20)
        self.assertFalse(self.bridge.ran)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_pair_preview_then_verified_write_with_real_solved_geometry(self):
        args = dict(self.args, centreline_mm=[[1,0],[19,0]])
        preview = S.route_impedance(**args)
        self.assertEqual(preview['status'], 'preview', preview)
        self.assertFalse(preview['written'])
        self.assertFalse(self.bridge.ran)
        result = S.route_impedance(**args, dry_run=False)
        self.assertTrue(result['written'])
        self.assertEqual(result['match'], preview['match'])
        self.assertEqual(len(self.bridge.ran), 1)
        self.assertIn("LAYER 'Top'", self.bridge.ran[0])
        for signal in self.session.snapshot(schematic=False).board().signals.values():
            if signal.name in self.args['nets']:
                self.assertTrue(signal.wires)
                self.assertEqual({w.width for w in signal.wires}, {result['match']['width_mm']})

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_fanout_must_respect_fab_gap_even_inside_ohm_tolerance(self):
        root = ET.fromstring(self.bridge.xml)
        for pad in root.iter('smd'):
            pad.attrib.update(dx='.12', dy='.12')
        self.bridge.xml = ET.tostring(root)
        result = S.route_impedance(**self.args, centreline_mm=[[1,0],[19,0]],
                                   min_gap_mm=.23, tolerance_pct=40, dry_run=False)
        self.assertFalse(self.bridge.ran)
        self.assertEqual(result['status'], 'blocked')
        conflict = result['plan']['conflicts'][0]
        self.assertEqual((conflict['net'], conflict['with']), ('DP', 'DN'))
        self.assertAlmostEqual(conflict['short_by_mm'], .04)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_readback_cannot_cross_minimum_gap_within_path_tolerance(self):
        root = ET.fromstring(self.bridge.xml)
        for pad in root.iter('smd'):
            pad.attrib.update(dx='.2', dy='.2')
        self.bridge.xml = ET.tostring(root)
        self.bridge.shift_negative = .0005
        before = self.bridge.xml
        with self.assertRaisesRegex(ToolError, 'gap|impedance'):
            S.route_impedance(**self.args, centreline_mm=[[1,0],[19,0]],
                              min_gap_mm=.205, dry_run=False)
        self.assertIn('UNDO;', self.bridge.ran[-1])
        self.assertEqual(self.bridge.xml, before)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_single_route_extra_branch_is_undone_then_correct_route_passes(self):
        self.bridge.extra_copper = True
        before = self.bridge.xml
        call = dict(plan_file=self.p, nets=['DP'], target_ohm=50, from_pad='P1.1', to_pad='P2.1',
                    dry_run=False)
        with self.assertRaisesRegex(ToolError, 'unexpected|mismatch'):
            S.route_impedance(**call)
        self.assertIn('UNDO;', self.bridge.ran[-1])
        self.assertEqual(self.bridge.xml, before)
        self.bridge.extra_copper = False
        self.assertTrue(S.route_impedance(**call)['written'])
        self.assertEqual(S.check_trace_impedance(self.p, ['DP'], 50)['status'], 'within_estimate')

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_single_route_wrong_readback_is_undone(self):
        self.bridge.widen = True
        before = self.bridge.xml
        with self.assertRaisesRegex(ToolError, 'width|read.back'):
            S.route_impedance(self.p,['DP'],50,from_pad='P1.1',to_pad='P2.1',dry_run=False)
        self.assertIn('UNDO;', self.bridge.ran[-1])
        self.assertEqual(self.bridge.xml, before)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_no_write_across_reference_gap_or_with_missing_fill(self):
        for fill in ([], [ring(-1,-1,8,1,'polygonoutlinesegments')]):
            self.bridge.fill = v2(fill, layer=2)
            self.bridge.fill.find('./drawing/board').append(self.bridge.rules)
            result = S.route_impedance(self.p,['DP'],50,from_pad='P1.1',to_pad='P2.1',dry_run=False)
            self.assertEqual(result['status'],'blocked')
            self.assertFalse(result['written'])
            self.assertNotEqual(result['audit']['status'], 'within_estimate')
        self.assertFalse(self.bridge.ran)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_fill_drift_after_routing_plan_never_writes(self):
        original = self.bridge.call
        def switch(op, *a, **kw):
            if op == 'layers':
                self.bridge.fill.find('.//polygonoutlinesegments/vertex').set('x', '17')
            return original(op, *a, **kw)
        with patch.object(self.bridge, 'call', side_effect=switch), self.assertRaisesRegex(ToolError, 'changed'):
            S.route_impedance(self.p, ['DP'], 50, from_pad='P1.1', to_pad='P2.1', dry_run=False)
        self.assertFalse(self.bridge.ran)

    @unittest.skipUnless(find_spec('shapely'), "requires power extra")
    def test_stack_drift_after_routing_plan_never_writes(self):
        original = self.bridge.call
        def switch(op, *a, **kw):
            if op == 'layers':
                self.source.write_bytes(self.source.read_bytes()+b' ')
            return original(op, *a, **kw)
        with patch.object(self.bridge, 'call', side_effect=switch), self.assertRaisesRegex(ToolError, 'changed'):
            S.route_impedance(self.p,['DP'],50,from_pad='P1.1',to_pad='P2.1',dry_run=False)
        self.assertFalse(self.bridge.ran)
