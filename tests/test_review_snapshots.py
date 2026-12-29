from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from fusion_mcp import design_requirements as DR, project_review


FIX = Path(__file__).parent / 'fixtures'


class ReviewSnapshotTest(unittest.TestCase):
    def test_comparison_includes_standalone_board_geometry_and_schematic_placement(self):
        def view(x, y):
            board = ET.parse(FIX / "mini.brd").getroot()
            sch = ET.parse(FIX / "mini.sch").getroot()
            ET.SubElement(board.find(".//board/plain"), "hole", x=str(x), y="3", drill="1")
            sch.find(".//instance").set("y", str(y))
            design = SimpleNamespace(root=board, files={"board": ET.tostring(board), "schematic": ET.tostring(sch)})
            return SimpleNamespace(design=design, summary={}, sites={})

        original = view(5, 4)
        self.assertFalse(project_review.changes(original, view(5, 4)))
        self.assertTrue(project_review.changes(original, view(7, 4)))
        self.assertTrue(project_review.changes(original, view(5, 8)))

    def test_pin_evidence_reuses_one_schematic_per_report_even_when_unlinked(self):
        device = dict(mpn="part", package="pkg", pin_evidence_path="mini.brd", part_path="compiler/minimal/design.json")
        spec = dict(devices={"U1": device, "U2": device}, requirements=[])
        session = Mock()
        with (patch.object(DR.R, "check", side_effect=lambda *a: dict(findings=[], status="pass")),
              patch.object(DR.pin_evidence, "load", return_value=(device, None)),
              patch.object(DR.json, "loads", return_value={"id": "part"}),
              patch.object(DR.PE, "validate_pin_evidence", side_effect=lambda *a: []),
              patch.object(DR.PE, "compare_pin_evidence", return_value=[]),
              patch.object(DR.D, "parse_schematic_design", wraps=DR.D.parse_schematic_design) as parse):
            for xml in ((FIX / "mini.sch").read_bytes(), None):
                session.snapshot.reset_mock()
                parse.reset_mock()
                session.snapshot.return_value.sch_xml = xml
                DR.report(session, None, (spec, {}, FIX), expected_document_id="pcb")
                session.snapshot.assert_called_once_with(board=False, expected_document_id="pcb")
                self.assertEqual(parse.call_count, int(xml is not None))
