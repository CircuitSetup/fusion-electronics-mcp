import csv
import io
from pathlib import Path
import unittest

from fusion_mcp import server
from fusion_mcp.session import Snapshot
from fusion_offline import bompnp as B


class ManufacturingExportTest(unittest.TestCase):
    def setUp(self):
        self.snap = Snapshot(board_xml=(Path(__file__).parent / 'fixtures/mini.brd').read_bytes())
        self.board = self.snap.fab()
        self.r1, self.r2, self.r10 = self.board.elements

    def test_distinct_and_missing_procurement_identities_are_separate(self):
        self.r2.attrs = {'LCSC': ' C99999 ', 'MPN': 'Precision'}
        self.r10.value = self.r1.value
        rows = B.generate(self.board).bom
        self.assertEqual([(r.designators, r.jlcpcb, r.mp) for r in rows],
                         [(['R1'], 'C25744', ''), (['R2'], 'C99999', 'Precision'), (['R10'], '', '')])
        self.r2.attrs = {'JLCPCB': 'C25744', 'MP': 'Precision'}
        self.assertEqual(len(B.generate(self.board).bom), 3)
        self.r1.attrs['MPN'] = 'Precision'
        self.assertEqual(B.generate(self.board).bom[0].designators, ['R1', 'R2'])

    def test_mixed_numeric_leading_designators_sort_naturally(self):
        self.r10.name = '3V3'
        self.assertEqual([r.designator for r in B.generate(self.board).pnp], ['3V3', 'R1', 'R2'])

    def test_multiline_values_and_quoted_references_round_trip(self):
        self.r1.attrs['MP'] = 'A\nB'
        self.r1.name = 'R,"one"'
        result = B.generate(self.board)
        for fn, count in ((B.bom_csv, 7), (B.pnp_csv, 5)):
            parsed = list(csv.reader(io.StringIO(fn(result))))
            self.assertEqual(len(parsed), 4)
            self.assertTrue(all(len(r) == count for r in parsed))
            row, = [r for r in parsed if self.r1.name in r]
            if fn is B.bom_csv:
                self.assertEqual(row[-1], 'A\nB')

    def test_marker_suppresses_correction_and_requires_review(self):
        d = dict(trustworthy=True, needs_correction=True, rotation=90, dx_mm=1, dy_mm=0)
        result = server._jlc_from_snapshot(self.snap, {'R1': {'derived': d}})
        self.assertEqual(result.pnp[0].rotation, '0')
        self.assertNotIn('R1', result.orientation['applied'])
        self.assertIn('R1', result.orientation['needs_review'])
        self.snap.board_xml = self.snap.board_xml.replace(b'<attribute name="JLCPCB"',
            b'<attribute name="JLC-ROTATION" value="90"/><attribute name="JLCPCB"')
        result = server._jlc_from_snapshot(self.snap, {})
        self.assertNotIn('R2', result.orientation['from_library'])
        self.assertIn('R2', result.orientation['needs_review'])

    def test_excluded_csv_round_trips_crlf_and_does_not_claim_offsets(self):
        name = 'TP1,"x"\r\nextra'
        self.snap.board_xml = self.snap.board_xml.replace(
            b'<element name="R1"', b'<element name="TP1,&quot;x&quot;&#13;&#10;extra"'
        ).replace(b'<attribute name="JLCPCB"', b'<attribute name="JLC-ROTATION" value="90"/><attribute name="JLCPCB"', 1)
        result = server._jlc_from_snapshot(self.snap, {})
        self.assertNotIn(name, result.orientation['from_library'])
        for writer in (B.bom_excluded_csv, B.pnp_excluded_csv):
            header, row = csv.reader(io.StringIO(writer(result), newline=''))
            self.assertEqual(len(header), len(row))
            self.assertEqual(row[0], name)

    def test_blank_library_offsets_do_not_hide_marker_suppression(self):
        self.snap.board_xml = self.snap.board_xml.replace(b'<attribute name="JLCPCB"',
            b'<attribute name="JLC-ROTATION" value=" "/><attribute name="JLCPCB"')
        d = dict(trustworthy=True, needs_correction=True, rotation=90, dx_mm=1, dy_mm=0)
        result = server._jlc_from_snapshot(self.snap, {'R1': {'derived': d}})
        self.assertNotIn('R1', result.orientation['from_library'])
        self.assertIn('R1', result.orientation['needs_review'])
