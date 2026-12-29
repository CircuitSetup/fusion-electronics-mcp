"""Regression coverage for KiCad input shared by previews and imports."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fusion_mcp import server as S
from fusion_mcp.session import Snapshot, WriteFailed
from fusion_offline import kicad_pcb as K


def kicad_board(items):
    return f'''(kicad_pcb (version 20240108)
      (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))
      {items}
    )'''


def board_snapshot(copper=""):
    return Snapshot(board_xml=f'''<eagle><drawing><layers>
      <layer number="1" name="Top"/><layer number="2" name="Inner1"/>
      <layer number="15" name="Inner2"/><layer number="16" name="Bottom"/>
      </layers><board><designrules><param name="layerSetup" value="(1*2*15*16)"/></designrules>
      <signals><signal name="SIG">{copper}</signal></signals></board></drawing></eagle>'''.encode())


class KiCadBoardImportTest(unittest.TestCase):
    def source(self, items):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "source.kicad_pcb"
        path.write_text(kicad_board(items), encoding="utf-8")
        return str(path)

    def test_legacy_footprint_text_supplies_reference_and_value(self):
        text = kicad_board('''(net 1 "SIG")
          (footprint "R_0402" (layer "F.Cu") (at 5 6)
            (fp_text reference "R1") (fp_text value "100k")
            (pad "1" smd rect (at 0 0) (net 1 "SIG")))''')
        self.assertIn("R1", K.read_placement(text)["parts"])
        self.assertEqual(K.read_netlist(text)["parts"]["R1"]["value"], "100k")
        self.assertEqual(K.read_netlist(text)["nets"], {"SIG": [("R1", "1")]})
        self.assertEqual(K.read_pads(text)["R1"]["pads"], {"1": (5.0, 14.0)})

    def test_source_net_collisions_fail_before_schematic_or_routing_dispatch(self):
        props = '''(net 1 "Net-(U1-A/B)") (net 2 "Net-(U1-A_B)")
          (footprint "R" (layer "F.Cu") (at 1 1) (property "Reference" "R1")
            (pad "1" smd rect (at 0 0) (net 1 "Net-(U1-A/B)"))
            (pad "2" smd rect (at 1 0) (net 2 "Net-(U1-A_B)")))
          (segment (start 1 1) (end 3 1) (width 0.2) (layer "F.Cu") (net 1))
          (segment (start 1 2) (end 3 2) (width 0.2) (layer "F.Cu") (net 2))'''
        path = self.source(props)
        with patch.object(S, "session") as fusion:
            for style in ("blocks", "grid"):
                with self.subTest(style=style), self.assertRaisesRegex(S.ToolError, "net.*collid"):
                    S.import_netlist_from_kicad(path, {"R1": "RES@LIB"}, style=style, dry_run=True)
            with self.assertRaisesRegex(S.ToolError, "net.*collid"):
                S.import_routing_from_kicad(path, nets=["Net-(U1-A/B)"])
            self.assertEqual(fusion.mock_calls, [])

    def test_inner_track_maps_to_the_physical_inner_layer(self):
        text = kicad_board('''(net 1 "SIG")
          (segment (start 1 1) (end 3 1) (width 0.2) (layer "In1.Cu") (net 1))''')
        self.assertEqual(K.read_routing(text)["segments"][0][1], "inner1")

    def test_outline_arc_bounds_include_cardinal_extrema(self):
        text = '''(kicad_pcb
          (gr_arc (start 0.70710678 -0.70710678) (mid 0.70710678 0.70710678)
            (end -0.70710678 0.70710678) (layer "Edge.Cuts"))
          (gr_line (start -0.70710678 0.70710678) (end 0.70710678 -0.70710678) (layer "Edge.Cuts"))
          (footprint "R" (layer "F.Cu") (at 0 0) (property "Reference" "R1")
            (pad "1" smd rect (at 0 0)))
          (segment (start 0 0) (end 0.1 0.1) (width 0.2) (layer "F.Cu") (net "SIG")))'''
        self.assertEqual(K.read_placement(text)["board_mm"], [1.7071, 1.7071])
        self.assertEqual(K.read_pads(text)["R1"]["pads"]["1"], (0.7071, 1))
        self.assertEqual(K.read_routing(text)["segments"][0][3], (0.7071, 1))

    def test_shallow_track_retains_sweep_before_coordinate_rounding(self):
        rows = K.read_routing(kicad_board('''(net 1 "SIG")
          (arc (start 2 5) (mid 4 5.00001) (end 6 5) (width 0.2) (layer "F.Cu") (net 1))'''))
        self.assertAlmostEqual(rows["arcs"][0][-1], .001, places=3)

    def test_blind_via_never_becomes_a_through_via(self):
        path = self.source('''(net 1 "SIG")
          (via blind (at 4 4) (size 0.5) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 1))''')
        with (patch.object(S, "_snap", return_value=board_snapshot()) as snapshot,
              patch.object(S, "session") as fusion):
            with self.assertRaisesRegex(S.ToolError, "through via"):
                S.import_routing_from_kicad(path)
            snapshot.assert_not_called()
            fusion.verified_write.assert_not_called()

    def test_routing_readback_checks_arcs_width_and_via_geometry(self):
        path = self.source('''(net 1 "SIG")
          (segment (start 2 5) (end 6 5) (width 0.2) (layer "F.Cu") (net 1))
          (arc (start 4 2) (mid 5 3) (end 6 2) (width 0.2) (layer "F.Cu") (net 1))
          (via (at 4 5) (size 0.5) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))''')
        before = board_snapshot()
        line = '<wire x1="2" y1="15" x2="6" y2="15" width="0.2" layer="1"/>'
        arc = '<wire x1="4" y1="18" x2="6" y2="18" width="0.2" layer="1" curve="180"/>'
        via = '<via x="4" y="15" diameter="0.5" drill="0.3" extent="1-16"/>'
        with (patch.object(S, "_snap", return_value=before),
              patch.object(S, "_write_layer", return_value="Top"),
              patch.object(S, "_native_layer", side_effect=lambda layer: 304 if layer == "bottom" else 1),
              patch.object(S, "_read_layer", return_value=1),
              patch.object(S, "session") as fusion):
            for copper in (line + via, line.replace('width="0.2"', 'width="0.1"') + arc + via,
                           line + arc + via.replace('x="4"', 'x="5"'),
                           line + arc + via.replace('extent="1-16"', 'extent="1-2"'),
                           line + arc + via.replace('diameter="0.5"', 'diameter="0.4"'),
                           line + arc + via):
                after = board_snapshot(copper)
                def verify_write(editor, script, verify, **options):
                    ok, detail = verify(before, after)
                    if not ok:
                        raise WriteFailed(detail)
                    return after, detail
                fusion.verified_write.side_effect = verify_write
                with self.subTest(copper=copper):
                    if copper == line + arc + via:
                        self.assertTrue(S.import_routing_from_kicad(path)["ok"])
                    else:
                        with self.assertRaises(S.ToolError):
                            S.import_routing_from_kicad(path)


if __name__ == "__main__":
    unittest.main()
