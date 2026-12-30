"""Offline library edits, drawing checks and the public MCP handoff."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from mcp.server.mcpserver.exceptions import ToolError

from fusion_mcp import server
from fusion_offline.pin_evidence import content_hash


SOURCE = Path(__file__).parent / 'fixtures/compiler/minimal/project.lbr'
RESIZE = [{'pad': '1', 'dx': .45, 'dy': .55, 'x': -.425},
          {'pad': '2', 'dx': .45, 'dy': .55, 'x': .425}]


class FootprintTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / 'workspace'
        self.enterContext(patch('fusion_mcp.candidate_compiler.data_dir', return_value=str(self.workspace)))
        self.enterContext(patch.object(server.session, 'bridge', object()))
        self.source = self.root / 'source.lbr'
        self.raw = SOURCE.read_bytes().replace(
            b'<package name="RES_0805">', b'<package name="RES_0805" urn="example:pkg"><!-- preserve -->'
        ).replace(b'<symbols>', b'<packages3d><package3d name="RES" urn="example:model"><packageinstances>'
                  b'<packageinstance name="RES_0805"/></packageinstances></package3d></packages3d><symbols>')
        self.source.write_bytes(self.raw)
        self.pin = sha256(self.raw).hexdigest()
        self.pdf = self.root / 'drawing.pdf'
        self.pdf.write_bytes(b'synthetic drawing fixture')
        self.path = self.root / 'evidence.json'
        self.evidence = {
            'version': 1, 'part_id': 'test', 'mpn': 'TEST-123', 'package': 'RES_0805',
            'source': 'drawing.pdf', 'sha256': sha256(self.pdf.read_bytes()).hexdigest(),
            'revision': 'A', 'pages': [1],
            'pins': [self.pin_row(n, 'P$' + n) for n in '12'],
            'land_pattern': {'pages': [2], 'anchor_pad': '1', 'pads': {
                '1': self.smd(0, 0, .45, .55), '2': self.smd(.85, 0, .45, .55)}}}
        self.save()

    @staticmethod
    def pin_row(pad, pin, direction='pas', intent='signal'):
        return {'gate': 'G$1', 'pin': pin, 'pad': pad, 'datasheet_name': pin.split('@')[0],
                'intent': intent, 'direction': direction, 'pages': [1], 'uncertain': False,
                'domain': None, 'net': None, 'alternate_function': None}

    @staticmethod
    def smd(x, y, dx, dy):
        return {'kind': 'smd', 'x_mm': x, 'y_mm': y, 'width_mm': dx, 'height_mm': dy}

    def save(self, reviewed=True):
        self.evidence['reviews'] = ([{'reviewer': 'Test fixture', 'reviewed_at': '2026-01-01',
                                      'status': 'approved', 'content_sha256': content_hash(self.evidence)}]
                                    if reviewed else [])
        self.path.write_text(json.dumps(self.evidence), encoding='utf-8')

    def edit(self, changes=RESIZE, **options):
        return server.edit_footprint(str(self.source), self.pin, 'RES_0805', changes,
                                     str(self.path), **options)

    def export(self, result, directory='result'):
        return server.export_footprint(result['plan'], result['candidate_sha256'], directory)

    def test_plated_slots_require_verified_length_width_diameter_and_axis(self):
        self.evidence.update(package='HEADER3', pins=[self.pin_row(n, n) for n in '123'])
        changes, rows = [], {}
        for n, y, width, length, dia, rot in [('1', 0, .6, 1.4, 1, 90), ('2', 3, .6, 1.7, 1, 90),
                                               ('3', 6, 1.4, 2.8, 2, 0)]:
            changes.append(dict(pad=n, shape='slot', y=y, drill=width, slotLength=length, diameter=dia, rot=rot))
            rows[n] = dict(kind='pad', shape='slot', x_mm=0, y_mm=y, drill_mm=width, diameter_mm=dia,
                           slot_length_mm=length, rotation_deg=rot)
        self.evidence['land_pattern']['pads'] = rows
        self.save()
        def edit():
            return server.edit_footprint(str(self.source), self.pin, 'HEADER3', changes, str(self.path))
        report = edit()
        self.assertTrue(report['exportable'], report)
        self.export(report)
        changes[1]['rot'] = 0
        self.assertFalse(edit()['exportable'])
        changes[1]['rot'] = 90
        changes[1]['slotLength'] = 1.4
        self.assertFalse(edit()['exportable'])
        changes[1]['slotLength'] = .6
        with self.assertRaisesRegex(ToolError, 'SLOT'):
            edit()

    def test_edit_reopens_as_a_library_with_only_the_requested_pads_changed(self):
        runner = self.enterContext(asyncio.Runner())
        info = runner.run(server.mcp.call_tool('inspect_footprint', {
            'source_lbr_path': str(self.source), 'package': 'RES_0805'})).structured_content
        self.assertEqual(info['source_sha256'], self.pin)
        self.assertEqual(info['devices'][0]['deviceset'], 'RESISTOR')
        self.assertEqual(info['pads'][0]['dx'], .9)
        result = self.edit()
        self.assertTrue(result['exportable'])
        self.assertIn('land_pattern.mask', result['manual_checks'])
        self.assertFalse(self.workspace.exists())
        exported = self.export(result)
        raw = Path(exported['library_path']).read_bytes()
        self.assertIn(b'<!DOCTYPE eagle SYSTEM "eagle.dtd">', raw)
        self.assertIn(b'<!-- preserve -->', raw)
        self.assertEqual(sha256(raw).hexdigest(), result['candidate_sha256'])
        before = ET.fromstring(self.raw)
        after = ET.fromstring(raw)
        for side, x in (('1', '-0.425'), ('2', '0.425')):
            node = before.find(f'.//package[@name="RES_0805"]/smd[@name="{side}"]')
            node.attrib.update(x=x, dx='0.45', dy='0.55')
        self.assertEqual(ET.tostring(before), ET.tostring(after))
        self.assertEqual(self.source.read_bytes(), self.raw)
        self.assertTrue(Path(exported['preview_path']).exists())
        self.assertTrue(json.loads(Path(exported['report_path']).read_bytes())['exportable'])
        with self.assertRaises(ToolError):
            self.export(result)
        self.assertEqual(Path(exported['library_path']).read_bytes(), raw)

    def test_draft_preview_has_real_dimensions_and_an_old_copper_overlay(self):
        result = server.edit_footprint(str(self.source), self.pin, 'RES_0805', RESIZE)
        self.assertFalse(result['exportable'])
        view = server.preview_footprint(result['plan'])
        svg = ET.fromstring(view['svg'])
        self.assertIsNotNone(svg.find('.//*[@id="original"]'))
        labels = ' '.join(svg.itertext())
        for label in ('0.85', '0.4', '0.45', '0.55', '1.3', 'mm'):
            self.assertIn(label, labels)
        self.assertEqual(view['dimensions']['gap_mm'], .4)
        self.assertEqual(view['dimensions']['pitch_mm'], .85)
        with self.assertRaises(ToolError):
            self.export(result)
        self.assertFalse(self.workspace.exists())

    def test_repaired_geometry_can_be_previewed_and_exported(self):
        raw = self.raw.replace(b'dx="0.9"', b'dx="0"', 1)
        self.source.write_bytes(raw)
        self.pin = sha256(raw).hexdigest()
        with self.assertRaises(ToolError):
            self.edit([])
        result = self.edit()
        self.assertTrue(result['exportable'])
        view = server.preview_footprint(result['plan'])
        self.assertIn('Original pads unavailable', view['svg'])
        self.assertIn('Original pads unavailable', Path(self.export(result)['preview_path']).read_text(encoding='utf-8'))

    def test_preview_fits_arc_sweep_instead_of_full_circle(self):
        for angle, height in ((.001, 1.65), (-180, 2.65), (270, 1 + 2**.5)):
            wire = dict(add='wire', layer=51, width=.05, x1=-1, y1=1, x2=1, y2=1, curve=angle)
            view = server.preview_footprint(self.edit([*RESIZE, wire])['plan'])
            group = ET.fromstring(view['svg']).find('{*}g')
            scale = float(group.get('transform').split('scale(')[1].rstrip(')'))
            with self.subTest(angle=angle):
                self.assertAlmostEqual(scale, 430 / height)

    def test_zero_width_milling_lines_are_visible(self):
        change = dict(add='wire', layer=46, width=0, x1=-1, y1=2, x2=1, y2=2)
        view = server.preview_footprint(self.edit([*RESIZE, change])['plan'])
        wire = ET.fromstring(view['svg']).find('.//*[@data-layer="46"]')
        self.assertGreater(float(wire.get('stroke-width')), 0)
        self.assertIn('land_pattern.mounting_holes', view['manual_checks'])

    def test_raster_preview_keeps_milling_and_shallow_arcs_within_their_bounds(self):
        import pymupdf
        changes = [*RESIZE, dict(add='wire', layer=51, width=.05, x1=-1, y1=1, x2=1, y2=1, curve=.001),
                   dict(add='wire', layer=46, width=0, x1=-1, y1=-1, x2=1, y2=-1)]
        view = server.preview_footprint(self.edit(changes)['plan'])
        with pymupdf.open('svg', view['svg'].encode()) as doc:
            image = doc[0].get_pixmap()
        background = image.pixel(10, 10)
        # The arc and milling centreline span x=315..745 at y=115 and y=545.
        for point in [(25, 110), (530, 505)]:
            with self.subTest(point=point):
                self.assertEqual(image.pixel(*point), background)
        for y in (115, 545):
            self.assertNotEqual(image.pixel(530, y), background)

    def test_explicit_rotation_checks_local_oblique_sizes_and_preserves_orthogonal_axes(self):
        pad = self.evidence['land_pattern']['pads']['1']
        changes = [dict(RESIZE[0], rot=45), RESIZE[1]]
        self.assertFalse(self.edit(changes)['exportable'])
        pad['rotation_deg'] = 45
        self.save()
        self.assertTrue(self.edit(changes)['exportable'])
        changes[0]['rot'] = 90
        self.assertFalse(self.edit(changes)['exportable'])
        pad.update(rotation_deg=90, width_mm=.55, height_mm=.45)
        self.save()
        self.assertTrue(self.edit(changes)['exportable'])

    def test_rounded_corners_distinguish_a_diagonal_gap_from_overlap(self):
        changes = [dict(pad='1', x=0, y=0, dx=1, dy=1, roundness=80),
                   dict(pad='2', x=.9, y=.9, dx=1, dy=1, roundness=80)]
        self.evidence['land_pattern']['pads'] = {
            '1': self.smd(0, 0, 1, 1), '2': self.smd(.9, .9, 1, 1)}
        self.save()
        result = self.edit(changes)
        self.assertTrue(result['exportable'])
        self.assertAlmostEqual(result['dimensions']['gap_mm'], .189949, places=5)
        changes[1].update(x=.75, y=.75)
        self.assertIn('pad_overlap', {f['rule_id'] for f in self.edit(changes)['findings']})

    def test_variant_keeps_source_identity_and_never_clones_managed_links(self):
        self.evidence['package'] = 'R_SMALL'
        self.save()
        result = self.edit(variant={'deviceset': 'RESISTOR', 'device': '', 'new_device': 'SMALL',
                                    'new_package': 'R_SMALL'})
        tree = ET.parse(self.export(result)['library_path'])
        original = tree.find('.//package[@name="RES_0805"]')
        self.assertEqual(original.get('urn'), 'example:pkg')
        self.assertEqual(original.find('smd').get('dx'), '0.9')
        self.assertIsNone(tree.find('.//package[@name="R_SMALL"]').get('urn'))
        self.assertEqual(tree.find('.//device[@name="SMALL"]').get('package'), 'R_SMALL')
        self.assertEqual(len(tree.findall('.//device[@name="SMALL"]/connects/connect')), 2)
        self.assertEqual(len(tree.findall('.//packageinstance')), 1)

    def test_outdated_source_or_changed_proposal_cannot_be_exported(self):
        result = self.edit()
        result['plan']['changes'] = [dict(RESIZE[0], x=-.5), RESIZE[1]]
        with self.assertRaises(ToolError):
            self.export(result)
        self.source.write_bytes(self.raw + b' ')
        with self.assertRaisesRegex(ToolError, 'SHA-256'):
            self.edit()
        self.assertFalse(self.workspace.exists())

    def test_wrong_drawing_and_incomplete_pinout_block_export(self):
        for mutate in ('dimensions', 'missing', 'uncertain', 'stale', 'review', 'direction', 'package'):
            with self.subTest(mutate=mutate):
                ev = json.loads(self.path.read_bytes())
                if mutate == 'dimensions':
                    ev['land_pattern']['pads']['2']['width_mm'] = .46
                if mutate == 'missing':
                    ev['pins'].pop()
                if mutate == 'uncertain':
                    ev['pins'][0]['uncertain'] = True
                if mutate == 'stale':
                    ev['sha256'] = '0' * 64
                if mutate == 'direction':
                    ev['pins'][1]['direction'] = 'nc'
                if mutate == 'package':
                    ev['package'] = 'OTHER'
                original, self.evidence = self.evidence, ev
                self.save(mutate != 'review')
                result = self.edit()
                self.assertFalse(server.validate_footprint(result['plan'])['exportable'])
                with self.assertRaises(ToolError):
                    self.export(result)
                self.evidence = original
                self.save()
        self.assertFalse(self.workspace.exists())

    def test_rechecks_local_sources_and_review_after_preview(self):
        result = self.edit()
        self.pdf.write_bytes(b'changed')
        with self.assertRaises(ToolError):
            self.export(result)
        self.assertFalse(self.workspace.exists())

    def test_overlap_and_invalid_or_destructive_edits_never_publish(self):
        result = self.edit([{'pad': '1', 'x': .95}])
        self.assertIn('pad_overlap', {f['rule_id'] for f in result['findings'] if f['status'] == 'fail'})
        for change in ({'pad': '1', 'dx': 0}, {'pad': '2', 'dy': float('nan')},
                       {'pad': '1', 'roundness': 12.5}, {'add': 'hole', 'x': 1, 'y': 2},
                       {'pad': '1', 'name': '2'}, {'pad': '9', 'x': 1},
                       {'pad': '1', 'remove': True}, {'pad': '2', 'x': True},
                       {'pad': '1', 'foo': 1}, {'index': -1, 'x': 0}):
            with self.subTest(change=change), self.assertRaises(ToolError):
                self.edit([change])
        with self.assertRaises(ToolError):
            self.export(self.edit(), '../escape')
        self.assertFalse((self.root / 'escape').exists())

    def generate(self, family, dimensions, prefix='U', **options):
        return server.create_footprint(family, dimensions, str(self.path), 'TEST', prefix, **options)

    def qfn(self):
        self.evidence.update(package='QFN8_EP', pins=[
            self.pin_row('1', 'IN', 'in'), self.pin_row('2', 'GND@2', 'pwr', 'supply'),
            self.pin_row('3', 'NC', 'nc', 'nc'), self.pin_row('4', 'DNC', 'nc', 'dnc'),
            self.pin_row('5', 'UNUSED', 'in'), self.pin_row('6', 'GND@6', 'pwr', 'supply'),
            self.pin_row('7', 'OUT', 'out'), self.pin_row('8', 'VCC', 'pwr', 'supply'),
            self.pin_row('EP', 'GND@EP', 'pwr', 'exposed_pad')])
        self.evidence['land_pattern']['pads'] = {
            '1': self.smd(0, 0, 1, .4), '2': self.smd(0, -1, 1, .4),
            '3': self.smd(1.5, -2.5, .4, 1), '4': self.smd(2.5, -2.5, .4, 1),
            '5': self.smd(4, -1, 1, .4), '6': self.smd(4, 0, 1, .4),
            '7': self.smd(2.5, 1.5, .4, 1), '8': self.smd(1.5, 1.5, .4, 1),
            'EP': self.smd(2, -.5, 2, 2)}
        self.save()
        return dict(pins_x=2, pins_y=2, pitch=1, span_x=4, span_y=4, length=1, width=.4,
                    exposed={'name': 'EP', 'dx': 2, 'dy': 2,
                             'paste': {'columns': 2, 'rows': 2, 'dx': .7, 'dy': .7, 'gap': .2}},
                    courtyard=[6, 6], body=[4, 4], pin1=[-2.4, 1.4, .15])

    def test_qfn_export_includes_repeated_unused_nc_dnc_and_exposed_pins(self):
        result = self.generate('qfn', self.qfn())
        tree = ET.parse(self.export(result)['library_path'])
        self.assertEqual({p.get('name'): p.get('direction') for p in tree.findall('.//symbol/pin')},
                         {'IN': 'in', 'GND@2': 'pwr', 'NC': 'nc', 'DNC': 'nc', 'UNUSED': 'in',
                          'GND@6': 'pwr', 'OUT': 'out', 'VCC': 'pwr', 'GND@EP': 'pwr'})
        self.assertEqual({c.get('pad'): c.get('pin') for c in tree.findall('.//connect')},
                         dict(zip([*'12345678', 'EP'],
                                  ['IN', 'GND@2', 'NC', 'DNC', 'UNUSED', 'GND@6', 'OUT', 'VCC', 'GND@EP'])))
        self.assertEqual(tree.find('.//smd[@name="EP"]').get('cream'), 'no')
        self.assertEqual(len(tree.findall('.//rectangle[@layer="31"]')), 4)
        self.assertEqual(len(tree.findall('.//wire[@layer="39"]')), 4)
        self.assertEqual(len(tree.findall('.//wire[@layer="51"]')), 4)
        self.assertIsNotNone(tree.find('.//circle[@layer="21"]'))
        self.assertEqual(tree.find('.//attribute[@name="MPN"]').get('value'), 'TEST-123')
        self.assertNotIn('original', server.preview_footprint(result['plan'])['svg'])

    def test_missing_or_merged_pin_is_never_synthesized_from_used_nets(self):
        for fault in ('missing_nc', 'merged', 'missing_ep', 'wrong_direction', 'bad_paste', 'bad_count'):
            with self.subTest(fault=fault):
                dims = self.qfn()
                if fault == 'missing_nc':
                    self.evidence['pins'].pop(2)
                if fault == 'merged':
                    self.evidence['pins'][5]['pin'] = 'GND@2'
                if fault == 'missing_ep':
                    del dims['exposed']
                if fault == 'wrong_direction':
                    self.evidence['pins'][2]['direction'] = 'in'
                if fault == 'bad_paste':
                    dims['exposed']['paste']['dx'] = 1
                if fault == 'bad_count':
                    dims['pins_x'] = 1.5
                self.save()
                with self.assertRaises(ToolError):
                    self.export(self.generate('qfn', dims))
        self.assertFalse(self.workspace.exists())

    def test_parametric_passive_uses_standard_art_and_independent_drawing(self):
        result = self.generate('passive', dict(dx=.45, dy=.55, gap=.4), 'R')
        tree = ET.parse(self.export(result)['library_path'])
        self.assertEqual(tree.find('.//smd[@name="1"]').get('x'), '-0.425')
        self.assertEqual(tree.find('.//smd[@name="2"]').get('x'), '0.425')
        self.assertEqual(tree.find('.//symbol/pin').get('visible'), 'off')
        wrong = self.generate('passive', dict(dx=.45, dy=.55, gap=.5), 'R')
        self.assertFalse(wrong['exportable'])
        self.assertIn('land_pattern.x_mm', {f['rule_id'] for f in wrong['findings'] if f['status'] == 'fail'})

    def test_soic_and_sot_have_counterclockwise_rows_and_correct_spacing(self):
        for family, pts in [('soic', [(0, 0), (0, -1), (0, -2), (4, -2), (4, -1), (4, 0)]),
                            ('sot', [(0, 0), (0, -1), (0, -2), (4, -2), (4, 0)]),
                            ('sot', [(0, 0), (0, -2), (4, -1)])]:
            with self.subTest(family=family, pts=pts):
                self.evidence.update(package=family.upper(), pins=[
                    self.pin_row(str(n), f'P{n}') for n in range(1, len(pts)+1)])
                self.evidence['land_pattern']['pads'] = {
                    str(n): self.smd(x, y, 1, .5) for n, (x, y) in enumerate(pts, 1)}
                self.save()
                result = self.generate(family, dict(pins=len(pts), pitch=1, span_x=4, length=1, width=.5))
                self.assertTrue(result['exportable'])
                self.assertEqual(len(result['pads']), len(pts))

    def test_qfp_uses_independent_horizontal_and_vertical_spans(self):
        dims = self.qfn()
        del dims['exposed']
        self.evidence['pins'].pop()
        self.evidence['package'] = 'QFP8'
        table = self.evidence['land_pattern']['pads']
        del table['EP']
        for n in '34':
            table[n]['y_mm'] = -3.5
        for n in '78':
            table[n]['y_mm'] = 2.5
        dims.update(span_y=6, courtyard=[6, 8])
        self.save()
        self.assertTrue(self.generate('qfp', dims)['exportable'])

    def test_incomplete_connector_dimensions_and_missing_packages_report_input_errors(self):
        for values in [dict(drill=1), dict(rows=2, dx=1, dy=1), dict(dx=1)]:
            with self.subTest(values=values), self.assertRaisesRegex(ToolError, 'finite'):
                self.generate('connector', dict({'rows': 1, 'columns': 2, 'pitch': 2}, **values))
        with self.assertRaisesRegex(ToolError, 'package'):
            server.inspect_footprint(str(self.source), 'UNKNOWN')

    def test_connector_numbering_drills_and_non_electrical_hole(self):
        self.evidence.update(package='HEADER', pins=[self.pin_row(n, 'P' + n) for n in '1234'])
        self.evidence['land_pattern']['pads'] = {
            n: dict(kind='pad', x_mm=x, y_mm=y, diameter_mm=1.8, drill_mm=1,
                    shape='square' if n == '1' else 'round')
            for n, x, y in [('1', 0, 0), ('2', 0, -2), ('3', 2.54, 0), ('4', 2.54, -2)]}
        self.save()
        dims = dict(columns=2, rows=2, pitch=2.54, row_pitch=2, drill=1, diameter=1.8,
                    names=['1', '3', '2', '4'], square_first=True)
        result = self.generate('connector', dims, 'J', changes=[dict(add='hole', drill=.8, x=5, y=0)])
        tree = ET.parse(self.export(result)['library_path'])
        self.assertEqual(len(tree.findall('.//symbol/pin')), 4)
        self.assertEqual(len(tree.findall('.//hole')), 1)
        self.assertEqual(tree.find('.//pad[@name="2"]').get('y'), '-1')
        self.assertIn('land_pattern.mounting_holes', result['manual_checks'])

    def test_reviewed_profile_and_pinout_both_required(self):
        del self.evidence['land_pattern']
        self.evidence['land_pattern_profile'] = {'id': 'tdk-mlcc-0402-reflow', 'package_source': 'drawing.pdf p1'}
        self.save()
        good = self.generate('passive', dict(dx=.45, dy=.55, gap=.4), 'C')
        self.assertTrue(good['exportable'])
        self.assertFalse(self.generate('passive', dict(dx=.45, dy=.55, gap=.8), 'C')['exportable'])
        self.save(reviewed=False)
        self.assertFalse(server.validate_footprint(good['plan'])['exportable'])
        with self.assertRaises(ToolError):
            self.export(good)

    def test_unmapped_source_can_build_a_separate_complete_device(self):
        self.raw = self.raw.replace(b'<connect gate="G$1" pin="P$2" pad="2"/>', b'')
        self.source.write_bytes(self.raw)
        self.pin = sha256(self.raw).hexdigest()
        self.assertFalse(self.edit()['exportable'])
        self.evidence['package'] = 'NEW_PKG'
        self.save()
        result = self.edit(new_part={'deviceset': 'NEW_RES', 'prefix': 'R'})
        root = ET.parse(self.export(result)['library_path'])
        self.assertEqual(len(root.findall('.//deviceset[@name="RESISTOR"]//connect')), 1)
        self.assertEqual(len(root.findall('.//deviceset[@name="NEW_RES"]//connect')), 2)
        self.assertIsNone(root.find('.//package[@name="NEW_PKG"]').get('urn'))
        self.assertEqual(root.find('.//package[@name="RES_0805"]/smd').get('dx'), '0.9')

    def test_real_mcp_plan_round_trip_keeps_complete_multi_gate_pinout(self):
        dims = self.qfn()
        self.evidence['pins'][-1]['gate'] = 'POWER'
        self.save()
        runner = self.enterContext(asyncio.Runner())

        def call(name, **args):
            response = runner.run(server.mcp.call_tool(name, args))
            self.assertFalse(response.is_error)
            return json.loads(json.dumps(response.structured_content))

        result = call('create_footprint', family='qfn', dimensions=dims, evidence_path=str(self.path),
                      deviceset='BUCK', prefix='U')
        plan = result['plan']
        preview = call('preview_footprint', plan=plan, output_directory='inspect')
        self.assertTrue(Path(preview['preview_path']).is_file())
        self.assertFalse(list((self.workspace / 'inspect').glob('*.lbr')))
        report = call('validate_footprint', plan=plan)
        exported = call('export_footprint', plan=plan, expected_candidate_sha256=report['candidate_sha256'],
                        output_directory='complete')
        xml = ET.parse(exported['library_path'])
        self.assertEqual(xml.find('.//connect[@pad="EP"]').get('gate'), 'POWER')
        self.assertEqual(len(xml.findall('.//gate')), 2)
        self.assertEqual(len(xml.findall('.//pin')), 9)
        self.assertIn('pin_evidence_schema_path', server.get_datasheet_workflow())
        self.assertEqual(report['datasheet']['mpn'], 'TEST-123')
        self.assertEqual(report['datasheet']['pages'], [1])

    def test_geometry_changes_keep_the_preview_and_library_consistent(self):
        changes = [*RESIZE, dict(add='circle', x=-1, y=1, radius=.1, width=0, layer=21),
                   dict(add='polygon', vertices=[[-1, 2], [1, 2], [0, 3]], width=.05, layer=41)]
        result = self.edit(changes)
        exported = self.export(result)
        self.source = Path(exported['library_path'])
        self.pin = result['candidate_sha256']
        circle = next(o for o in result['objects'] if o['kind'] == 'circle')
        polygon = next(o for o in result['objects'] if o['kind'] == 'polygon')
        changed = self.edit([{'index': circle['index'], 'remove': True},
                             {'index': polygon['index'], 'vertices': [[0, 2], [1, 2], [0, 3]]}])
        self.assertFalse([obj for obj in changed['objects'] if obj['kind'] == 'circle'])
        self.assertEqual(changed['objects'][-1]['vertices'][0]['x'], '0')
        with self.assertRaises(ToolError):
            self.edit([dict(add='wire', layer=21, x1=-1, x2=-1, y1=0, y2=0, width=.1)])
        with self.assertRaises(ToolError):
            self.edit([dict(add='wire', layer=21, x1=-1, x2=-1, y1=0, y2=1, curve=360, width=.1)])

    def test_exposed_pad_requires_correct_intent_and_paste_windows(self):
        dims = self.qfn()
        self.evidence['pins'][-1]['intent'] = 'signal'
        self.save()
        with self.assertRaises(ToolError):
            self.export(self.generate('qfn', dims))
        dims = self.qfn()
        with self.assertRaises(ToolError):
            self.export(self.generate('qfn', dims, changes=[{'pad': 'EP', 'cream': 'yes'}]))
        with self.assertRaises(ToolError):
            self.generate('qfn', dims, changes=[dict(add='rectangle', layer=31, x1=-1, y1=-1, x2=1, y2=1)])

    def test_out_of_bounds_arcs_and_malformed_original_polygons_are_rejected(self):
        with self.assertRaises(ToolError):
            self.edit([dict(add='wire', layer=51, x1=0, y1=0, x2=2, y2=0, width=0, curve=359.999999)])
        for vertex in (b'x="0" y="0" curve="nan"', b'x="0"', b'x="0" y="0" curve="360"'):
            raw = self.raw.replace(b'<!-- preserve -->', b'<polygon layer="51" width="0"><vertex ' + vertex +
                                  b'/><vertex x="2" y="0"/><vertex x="0" y="2"/></polygon>')
            self.source.write_bytes(raw)
            self.pin = sha256(raw).hexdigest()
            with self.subTest(vertex=vertex), self.assertRaises(ToolError):
                self.edit()

    def test_unreviewed_drawing_can_be_measured_but_never_approved_by_a_preview(self):
        self.save(reviewed=False)
        result = self.edit([dict(RESIZE[0], dx=.47), RESIZE[1]])
        self.assertFalse(result['exportable'])
        self.assertIn('land_pattern.width_mm', [f['rule_id'] for f in result['findings'] if f['status'] == 'fail'])
        self.assertEqual(json.loads(self.path.read_bytes())['reviews'], [])

    def test_compiler_keeps_all_generated_terminals_without_assigning_spurious_nets(self):
        from fusion_offline.compiler.compile import compile_candidate
        from test_compiler_schema import minimal_design
        self.evidence.update(package='HEADER6', mpn='TEST-HEADER6', pins=[
            self.pin_row(n, n) for n in '123'] + [
            self.pin_row('4', 'NC', 'nc', 'nc'), self.pin_row('5', 'DNC', 'nc', 'dnc'),
            self.pin_row('6', 'SPARE', 'in')])
        self.evidence['land_pattern']['pads'] = {
            n: dict(kind='pad', x_mm=0, y_mm=y, shape='round', drill_mm=1, diameter_mm=1.8)
            for n, y in zip('123456', (0, -2.54, -5.08, -7.62, -10.16, -12.7))}
        self.save()
        dims = dict(columns=1, rows=6, pitch=2.54, row_pitch=2.54, drill=1, diameter=1.8)
        exported = self.export(self.generate('connector', dims, 'J'))
        data = minimal_design()
        data['libraries'].append(dict(name='GENERATED', path=exported['library_path'],
                                      sha256=exported['candidate_sha256']))
        header = next(row for row in data['parts'] if row['ref'] == 'J1')
        header.update(library='GENERATED', deviceset='TEST', attributes={'MPN': 'TEST-HEADER6'})
        path = self.root / 'design.json'
        raw = json.dumps(data).encode()
        path.write_bytes(raw)
        candidate = compile_candidate(path, sha256(raw).hexdigest(), self.root / 'candidate')
        sch = ET.fromstring(candidate.read_artifact('schematic'))
        brd = ET.fromstring(candidate.read_artifact('board'))
        for pad, pin, direction in [('4', 'NC', 'nc'), ('5', 'DNC', 'nc'), ('6', 'SPARE', 'in')]:
            self.assertIsNotNone(sch.find(f".//symbol[@name='TEST']/pin[@name='{pin}'][@direction='{direction}']"))
            self.assertIsNotNone(sch.find(f".//connect[@pin='{pin}'][@pad='{pad}']"))
            self.assertIsNone(sch.find(f".//pinref[@part='J1'][@pin='{pin}']"))
            self.assertIsNotNone(brd.find(f".//package[@name='HEADER6']/pad[@name='{pad}']"))
        self.assertEqual({c.get('pad') for c in brd.findall(".//contactref[@element='J1']")}, set('123'))

    def test_ambiguous_or_unmodeled_library_geometry_is_never_published(self):
        for old, new in [(b'<smd name="2" x="0.95"', b'<smd name="1" x="0.95"'),
                         (b'<package name="LED_0805">', b'<package name="res_0805">'),
                         (b'<!-- preserve -->', b'<rectangle x1="-1" y1="0" x2="1" y2="1" layer="1"/>'),
                         (b'<!DOCTYPE eagle SYSTEM "eagle.dtd">', b'<!DOCTYPE eagle SYSTEM "untrusted.dtd">')]:
            with self.subTest(new=new):
                raw = self.raw.replace(old, new)
                self.source.write_bytes(raw)
                self.pin = sha256(raw).hexdigest()
                with self.assertRaises(ToolError):
                    self.export(self.edit())
        self.assertFalse(self.workspace.exists())

    def test_changed_pin_table_requires_a_new_plan_even_with_identical_geometry(self):
        proposal = self.edit()
        self.evidence['mpn'] = 'OTHER'
        self.save()
        with self.assertRaises(ToolError):
            self.export(proposal)
        del proposal['plan']['evidence_sha256']
        with self.assertRaises(ToolError):
            self.export(proposal)
        self.assertFalse(self.workspace.exists())

    def test_explicit_gap_and_separate_drawing_digest_cannot_be_ignored(self):
        self.evidence['land_pattern']['gap_mm'] = [.45, .50]
        self.save()
        self.assertFalse(self.edit()['exportable'])
        self.evidence['land_pattern']['gap_mm'] = .4
        self.save()
        self.assertTrue(self.edit()['exportable'])
        self.evidence['land_pattern']['sha256'] = '0' * 64
        self.save()
        with self.assertRaises(ToolError):
            self.edit()

    def test_overlapping_locating_holes_and_open_courtyards_block_export(self):
        hole = dict(add='hole', x=2, y=2, drill=1)
        self.assertTrue(self.edit([*RESIZE, hole, dict(hole, x=3.1)])['exportable'])
        self.assertFalse(self.edit([*RESIZE, hole, dict(hole, x=2.9)])['exportable'])
        wire = dict(add='wire', x1=-1, y1=1, x2=1, y2=1, width=.05, layer=39)
        self.assertFalse(self.edit([*RESIZE, wire])['exportable'])

    def test_drill_or_silk_over_copper_and_undersized_courtyard_block_export(self):
        for change in [dict(add='hole', x=-.425, y=0, drill=.1),
                       dict(add='circle', layer=21, x=.425, y=0, radius=.15, width=0)]:
            with self.subTest(change=change):
                self.assertFalse(self.edit([*RESIZE, change])['exportable'])
        dims = self.qfn()
        dims['courtyard'] = [4, 4]
        self.assertFalse(self.generate('qfn', dims)['exportable'])

    def test_bad_evidence_inputs_do_not_count_as_an_engineering_review(self):
        for key, value in [('revision', ' '), ('mpn', ' '), ('pages', [0]), ('version', 9)]:
            with self.subTest(key=key):
                previous = self.evidence[key]
                self.evidence[key] = value
                self.save()
                with self.assertRaises(ToolError):
                    self.export(self.edit())
                self.evidence[key] = previous
        for key, value in [('uncertain', None), ('datasheet_name', ' '), ('intent', 'dnc')]:
            with self.subTest(key=key):
                previous = self.evidence['pins'][1][key]
                self.evidence['pins'][1][key] = value
                self.save()
                with self.assertRaises(ToolError):
                    self.export(self.edit())
                self.evidence['pins'][1][key] = previous

    def test_separate_drawing_and_source_mpn_are_checked_independently(self):
        pic = self.root / 'drawing-2.pdf'
        pic.write_bytes(b'other document')
        self.evidence['land_pattern'].update(source=pic.name, revision='B', sha256=sha256(pic.read_bytes()).hexdigest())
        self.save()
        result = self.edit()
        self.assertTrue(result['exportable'])
        pic.write_bytes(b'changed')
        self.assertFalse(server.validate_footprint(result['plan'])['exportable'])
        pic.write_bytes(b'other document')
        updated = self.raw.replace(b'<technology name=""/>',
                                   b'<technology name=""><attribute name="MP" value="OTHER"/></technology>')
        self.source.write_bytes(updated)
        self.pin = sha256(updated).hexdigest()
        self.assertFalse(self.edit()['exportable'])
