import hashlib
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from fusion_mcp import design_requirements, pin_evidence
from fusion_mcp.session import Snapshot
from fusion_offline.pin_evidence import content_hash
from test_design_requirements import fixture, req


class LandPatternTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        (self.directory / 'pin-evidence').mkdir()
        self.path = self.directory / 'pin-evidence' / 'buck.json'
        self.pdf = self.path.with_name('drawing.pdf')
        self.pdf.write_bytes(b'synthetic manufacturer document')
        self.board, self.spec, self.sources = fixture()
        self.spec['requirements'] = [req('distance', pads=['U1.VIN', 'C1.1'], net='VIN', max_mm=3)]
        self.spec['devices']['U1'].update(pin_evidence_path='pin-evidence/buck.json', part_path='buck.json')
        (self.directory / 'buck.json').write_text(json.dumps(self.part()))
        self.evidence = {
            'part_id': 'buck', 'mpn': 'TEST-BUCK', 'package': 'QFN', 'source': 'drawing.pdf',
            'revision': 'A', 'pages': [1], 'sha256': hashlib.sha256(self.pdf.read_bytes()).hexdigest(),
            'pins': [{'pad': pad, 'gate': 'G$1', 'pin': pad, 'direction': 'pas',
                      'datasheet_name': pad, 'intent': intent, 'pages': [1], 'uncertain': False}
                     for pad, intent in [('VIN', 'supply'), ('EP', 'exposed_pad')]],
            'land_pattern': {'pages': [2], 'anchor_pad': 'VIN', 'pads': {
                'VIN': {'kind': 'smd', 'x_mm': 0, 'y_mm': 0, 'width_mm': [0.55, 0.65], 'height_mm': 0.6},
                'EP': {'kind': 'smd', 'x_mm': 2, 'y_mm': 0, 'width_mm': 1, 'height_mm': 1},
            }},
        }

    @staticmethod
    def part():
        return {'id': 'buck', 'deviceset': 'BUCK', 'device': '', 'attributes': {'MPN': 'TEST-BUCK'},
                'symbol': {'pins': [{'name': pad, 'pad': pad} for pad in ('VIN', 'EP')]},
                'package': {'name': 'QFN', 'smds': [{'name': 'VIN'}, {'name': 'EP'}]}}

    def save_review(self):
        self.evidence['reviews'] = [{'status': 'approved', 'reviewer': 'Test reviewer', 'reviewed_at': '2026-12-08',
                                     'content_sha256': content_hash(self.evidence)}]
        self.path.write_text(json.dumps(self.evidence))

    def schematic(self):
        schematic = ET.parse(Path(__file__).parent / 'fixtures' / 'mini.sch').getroot()
        deviceset = schematic.find(".//deviceset[@name='LDO']")
        deviceset.set('name', 'BUCK')
        device = deviceset.find('./devices/device')
        device.set('package', 'QFN')
        connects = device.find('connects')
        connects.clear()
        symbol = schematic.find(".//symbol[@name='REG']")
        for pin in list(symbol):
            symbol.remove(pin)
        for pad, x in [('VIN', '0'), ('EP', '5')]:
            ET.SubElement(symbol, 'pin', name=pad, x=x, y='0', direction='pas')
            ET.SubElement(connects, 'connect', gate='G$1', pin=pad, pad=pad)
        placed = schematic.find(".//parts/part[@name='U1']")
        placed.set('deviceset', 'BUCK')
        ET.SubElement(placed, 'attribute', name='MPN', value='TEST-BUCK')
        return schematic

    def bound_findings(self):
        session = SimpleNamespace(snapshot=lambda **kwargs: Snapshot())
        result = design_requirements.report(session, self.board, (self.spec, self.sources, self.directory))
        rows = {row['id']: row for row in result['findings']}
        self.assertIn('land_pattern:U1', rows.keys())
        return {(f['rule_id'], tuple(f['refs'])): f for f in rows['land_pattern:U1']['observed']}

    def test_bound_report_compares_actual_pad_dimensions_and_pitch(self):
        package = self.board.find(".//package[@name='QFN']")
        package.find("smd[@name='VIN']").set('x', '1')
        package.find("smd[@name='EP']").attrib.update(x='3.25', dx='0.8')
        self.save_review()
        findings = self.bound_findings()
        self.assertEqual(findings['land_pattern.width_mm', ('U1', 'VIN')]['status'], 'pass')
        self.assertEqual(findings['land_pattern.width_mm', ('U1', 'EP')]['status'], 'fail')
        pitch = findings['land_pattern.x_mm', ('U1', 'EP')]
        self.assertEqual((pitch['status'], pitch['observed'], pitch['expected']), ('fail', 2.25, 2))
        self.assertEqual(pitch['evidence'][0]['pages'], [2])
        self.assertEqual(findings['land_pattern.mask', ('U1',)]['status'], 'unknown')

    def test_bound_report_rejects_wrong_board_mpn_and_stale_drawing(self):
        self.save_review()
        attribute = self.board.find(".//element[@name='U1']/attribute[@name='MPN']")
        attribute.set('value', 'TEST-BUCK-OTHER')
        result = self.bound_findings()
        self.assertEqual(result['land_pattern.identity', ('U1',)]['status'], 'fail')
        self.assertNotIn(('land_pattern.width_mm', ('U1', 'VIN')), result)
        attribute.set('value', 'TEST-BUCK')
        self.pdf.write_bytes(b'a different drawing')
        self.assertEqual(self.bound_findings()['land_pattern.source', ('U1',)]['status'], 'fail')

    def test_bound_report_flags_missing_drill_and_extra_pad(self):
        self.evidence['land_pattern']['pads']['EP'] = {
            'kind': 'pad', 'x_mm': 2, 'y_mm': 0, 'diameter_mm': 1, 'drill_mm': 0.4,
        }
        self.save_review()
        package = self.board.find(".//package[@name='QFN']")
        package.remove(package.find("smd[@name='EP']"))
        ET.SubElement(package, 'pad', name='EP', x='2', y='0', diameter='1')
        ET.SubElement(package, 'smd', name='EXTRA', x='3', y='0', dx='1', dy='1')
        result = self.bound_findings()
        self.assertEqual(result['land_pattern.drill_mm', ('U1', 'EP')]['status'], 'unknown')
        self.assertEqual(result['land_pattern.pad', ('U1', 'EXTRA')]['status'], 'fail')

    def test_custom_pattern_detects_smd_on_wrong_copper_side(self):
        self.save_review()
        self.board.find(".//element[@name='U1']").set('rot', 'MR0')
        pad = self.board.find(".//package[@name='QFN']/smd[@name='EP']")
        pad.set('layer', '16')
        finding = self.bound_findings().get(('land_pattern.layer', ('U1', 'EP')), {})
        self.assertEqual((finding.get('status'), finding.get('observed'), finding.get('expected')), ('fail', 16, 1))
        pad.set('layer', '1')
        self.assertEqual(self.bound_findings()['land_pattern.layer', ('U1', 'EP')]['status'], 'pass')

    def test_bound_requirements_without_a_land_pattern_still_pass(self):
        del self.evidence['land_pattern']
        self.save_review()
        session = SimpleNamespace(snapshot=lambda **kwargs: Snapshot(sch_xml=ET.tostring(self.schematic())))
        result = design_requirements.report(session, self.board, (self.spec, self.sources, self.directory))
        self.assertEqual(result['status'], 'pass')
        self.assertNotIn('land_pattern:U1', {row['id'] for row in result['findings']})

    def test_pin_check_reports_footprint_from_linked_board(self):
        self.save_review()
        schematic = self.schematic()
        placed = schematic.find(".//parts/part[@name='U1']")
        other = ET.SubElement(schematic.find('.//parts'), 'part', {**placed.attrib, 'name': 'U2'})
        ET.SubElement(other, 'attribute', name='MPN', value='OTHER-BUCK')
        board_part = self.board.find(".//element[@name='U1']")
        other_board_part = ET.SubElement(self.board.find('.//elements'), 'element', {**board_part.attrib, 'name': 'U2'})
        ET.SubElement(other_board_part, 'attribute', name='MPN', value='OTHER-BUCK')
        session = SimpleNamespace(bridge=SimpleNamespace(lock=SimpleNamespace(hold=lambda *_: nullcontext())),
                                  context=lambda: {'active_document': {'kind': 'schematic', 'document_id': 'sch'}},
                                  snapshot=lambda: Snapshot(sch_xml=ET.tostring(schematic), board_xml=ET.tostring(self.board)))
        library = SimpleNamespace(directory=self.directory / 'parts', parts=['buck'],
                                  get=lambda _: SimpleNamespace(data=self.part()))
        result = pin_evidence.check(session, library)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['land_pattern']['status'], 'incomplete')
        findings = result['findings'] + result['land_pattern']['findings']
        self.assertTrue(any(f['rule_id'] == 'land_pattern.width_mm' and f['refs'] == ['U1', 'EP']
                            and f['status'] == 'pass' for f in findings))
        self.assertFalse(any(f['refs'] and f['refs'][0] == 'U2' for f in findings))

    def test_stored_ic_package_checks_footprint_without_datasheet(self):
        self.spec['devices']['U1'] = {'mpn': 'TPS7A0228PDBVR', 'package': 'SOT23-5',
                                     'land_pattern_profile': {'id': 'ti-dbv0005a', 'package_source': 'TI orderable package table'}}
        part = self.board.find(".//element[@name='U1']")
        part.set('package', 'SOT23-5')
        part.find('attribute').set('value', 'TPS7A0228PDBVR')
        package = self.board.find(".//package[@name='QFN']")
        package.clear()
        package.set('name', 'SOT23-5')
        for name, x, y in [('1', 0, 0), ('2', 0.95, 0), ('3', 1.90, 0), ('4', 1.90, 2.6), ('5', 0, 2.6)]:
            ET.SubElement(package, 'smd', name=name, x=str(x), y=str(y), dx='0.6', dy='1.1', layer='1', roundness='17')
        self.pdf.unlink()
        result = self.bound_findings()
        self.assertEqual(result['land_pattern.width_mm', ('U1', '4')]['status'], 'pass')
        self.assertEqual(result['land_pattern.x_mm', ('U1', '5')]['observed'], 2.6)
        self.assertEqual(result['land_pattern.y_mm', ('U1', '3')]['status'], 'pass')
        radius = result['land_pattern.corner_radius_mm', ('U1', '4')]
        self.assertEqual((radius['status'], radius['observed'], radius['expected']), ('pass', 0.051, 0.05))
        package.find("smd[@name='4']").set('roundness', '16')
        self.assertEqual(self.bound_findings()['land_pattern.corner_radius_mm', ('U1', '4')]['status'], 'fail')
        package.find("smd[@name='5']").set('y', '2.8')
        self.assertEqual(self.bound_findings()['land_pattern.x_mm', ('U1', '5')]['status'], 'fail')

    def test_explicit_corner_radius_limits_are_not_widened(self):
        self.evidence['land_pattern']['pads']['VIN']['corner_radius_mm'] = [0.0495, 0.0505]
        self.save_review()
        self.board.find(".//package[@name='QFN']/smd[@name='VIN']").set('roundness', '17')
        radius = self.bound_findings()['land_pattern.corner_radius_mm', ('U1', 'VIN')]
        self.assertEqual((radius['status'], radius['observed']), ('fail', 0.051))

    def test_nominal_corner_radius_above_the_geometric_limit_fails(self):
        self.evidence['land_pattern']['pads']['VIN']['corner_radius_mm'] = 0.301
        self.save_review()
        self.board.find(".//package[@name='QFN']/smd[@name='VIN']").set('roundness', '100')
        radius = self.bound_findings()['land_pattern.corner_radius_mm', ('U1', 'VIN')]
        self.assertEqual((radius['status'], radius['observed']), ('fail', 0.3))

    def test_stored_passive_profile_checks_actual_gap_independently_of_pitch(self):
        self.spec['devices']['U1'] = {'mpn': 'C1608X7R1H104K080AA', 'package': 'CAP_0603',
                                     'land_pattern_profile': {'id': 'tdk-mlcc-0603-reflow', 'package_source': 'TDK exact MPN listing'}}
        part = self.board.find(".//element[@name='U1']")
        part.set('package', 'CAP_0603')
        part.find('attribute').set('value', 'C1608X7R1H104K080AA')
        package = self.board.find(".//package[@name='QFN']")
        package.set('name', 'CAP_0603')
        package.find("smd[@name='VIN']").attrib.update(name='1', dx='0.8', dy='0.7')
        package.find("smd[@name='EP']").attrib.update(name='2', dx='0.8', dy='0.7', x='1.3')
        result = self.bound_findings()
        self.assertEqual(result['land_pattern.width_mm', ('U1', '1')]['status'], 'pass')
        self.assertEqual(result['land_pattern.gap_mm', ('U1',)]['status'], 'fail')
        package.find("smd[@name='2']").set('x', '1.4')
        self.assertEqual(self.bound_findings()['land_pattern.gap_mm', ('U1',)]['status'], 'pass')

    def test_bundled_profile_requires_an_explicit_part_package_source(self):
        device = self.spec['devices']['U1']
        device.pop('pin_evidence_path')
        device['land_pattern_profile'] = {'id': 'ti-dbv0005a'}
        result = self.bound_findings()
        self.assertEqual(result['land_pattern.profile', ('U1',)]['status'], 'unknown')
        self.assertNotIn(('land_pattern.pad', ('U1', '1')), result)

    def test_separate_package_drawing_is_hash_checked(self):
        drawing = self.path.with_name('package.pdf')
        drawing.write_bytes(b'separate manufacturer package drawing')
        self.evidence['land_pattern'].update(source=drawing.name, revision='Package drawing rev B',
                                             sha256=hashlib.sha256(drawing.read_bytes()).hexdigest())
        self.save_review()
        finding = self.bound_findings()['land_pattern.width_mm', ('U1', 'VIN')]
        self.assertEqual((finding['status'], finding['evidence'][0]['source']), ('pass', drawing.name))
        drawing.write_bytes(b'replaced drawing')
        self.assertEqual(self.bound_findings()['land_pattern.source', ('U1',)]['status'], 'fail')
