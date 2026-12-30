"""Regression checks for native document selection and post-dispatch verification."""
import contextlib
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from fusion_mcp import server as S
from fusion_mcp.bridge import BridgeOpError
from fusion_mcp.session import Session, Snapshot, WriteFailed, WriteUncertain
from test_move_parts import FakeFusion, parts_root


FIX = Path(__file__).parent / "fixtures"


class GuardedOperationsTest(unittest.TestCase):
    def test_paired_read_never_falls_back_to_an_unrelated_tab(self):
        session = Session(Mock())
        active = {"kind": "board", "document_id": "B"}
        session.context = lambda editor=None: {"active_document": active,
                                             "target_document": active if editor == "board" else None}
        for guard in ({}, dict(expected_document_id="B", editor="board", target_document_id="B")):
            with self.subTest(guard=guard):
                session.export = Mock(return_value=b"board")
                snap = session.snapshot(**guard)
                self.assertIsNone(snap.sch_xml)
                session.export.assert_called_once_with("board", expected_document_id="B", target_document_id="B")

    def test_pinned_board_also_guards_its_linked_schematic(self):
        session = Session(Mock())
        active = {"kind": "board", "document_id": "B"}
        session.context = lambda editor=None: {"active_document": active,
                                             "target_document": {"document_id": "S"}}
        session.export = Mock(return_value=b"xml")
        session.snapshot(expected_document_id="B", editor="board", target_document_id="B")
        session.export.assert_any_call("schematic", expected_document_id="B", target_document_id="S")

    def test_paired_exports_cannot_mix_tabs(self):
        session = Session(Mock())
        current = ["A"]

        def context(editor=None):
            return {"active_document": dict(kind="board", document_id=current[0]),
                    "target_document": dict(document_id=current[0] + "-sch" if editor == "schematic" else current[0])}

        def export(kind, expected_document_id=None, **kwargs):
            if expected_document_id and current[0] != expected_document_id:
                raise BridgeOpError("wrong_document", "changed")
            current[0] = "B"
            return b"xml"

        session.context, session.export = context, export
        with self.assertRaisesRegex((BridgeOpError, WriteFailed), "changed"):
            session.snapshot()

    def test_verifier_exception_after_dispatch_preserves_uncertain_state(self):
        for error in (KeyError("R1"), ET.ParseError("bad XML"), ValueError("invalid via"),
                      TypeError("missing XML"), AttributeError("missing signal")):
            fake = FakeFusion(parts_root())
            session = Session(fake)
            with self.subTest(error=error), self.assertRaisesRegex(WriteUncertain, "verify"):
                session.verified_write("board", "MOVE 'R1' (6 5);", Mock(side_effect=error), schematic=False)
            self.assertTrue(any("MOVE" in c for c in fake.ran))
            self.assertFalse(any("UNDO" in c for c in fake.ran))

    def test_lost_board_after_dispatch_is_uncertain_before_verification(self):
        fake = FakeFusion(parts_root())
        session = Session(fake)
        before = Snapshot(board_xml=fake.xml)
        verify = Mock(return_value=(True, "done"))
        with (patch.object(session, "snapshot", side_effect=[before, Snapshot()]),
              self.assertRaisesRegex(WriteUncertain, "MOVE.*board")):
            session.verified_write("board", "MOVE 'R1' (6 5);", verify, schematic=False)
        verify.assert_not_called()
        self.assertEqual(len(fake.ran), 1)

    def test_with_grid_preserves_quoted_whitespace(self):
        value = "VALUE 'R1' '10  k';"
        self.assertEqual(Session.with_grid("GRID MM;  " + value), "GRID MM 0.0001; " + value + " GRID LAST;")

    def test_library_refresh_guards_each_native_operation(self):
        from hashlib import sha256
        from tempfile import TemporaryDirectory
        session = Mock()
        session.bridge.lock.hold.return_value = contextlib.nullcontext()
        session.activate_target.return_value = {"document_id": "reviewed"}
        session.edit_target.side_effect = lambda kind, *args: ({}, {"document_id": "reviewed" if kind == "board" else "sch"})
        session.assembly_variant.return_value = ""
        session.with_grid = Session.with_grid
        session.run.side_effect = lambda *a, **kw: Session.run(session, *a, **kw)
        session.snapshot.return_value = Snapshot((FIX / 'mini.brd').read_bytes(), (FIX / 'mini.sch').read_bytes())
        session.context.return_value = {"active_document": {"document_id": "reviewed"}}
        calls = []

        def call(op, args=None, **kwargs):
            calls.append((op, args))
            if op == "layers":
                return {"layers": [dict(name='tOrigins', number=23, visible=True)]}
            if op == "elements3d":
                return {"elements": []}
            return {}

        session.bridge.call.side_effect = call
        with patch.object(S, "session", session), TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "verified.lbr"
            path.write_bytes(b"<eagle><drawing>" + ET.tostring(ET.parse(FIX / "mini.brd").find(".//library"))
                             + b"</drawing></eagle>")
            pin = {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()}
            self.assertTrue(S.update_from_libraries.__wrapped__(["R1"], {"R1": pin})["ok"])
        self.assertTrue({"update_libraries", "run"} <= {op for op, _ in calls})
        for op, args in calls:
            self.assertEqual((args or {}).get("expected_document_id"), "reviewed", op)
        for call in session.snapshot.call_args_list:
            self.assertEqual(call.kwargs.get("expected_document_id"), "reviewed")

    def test_grid_import_rejects_switched_schematic_before_add_or_connect(self):
        session = Mock()
        session.bridge.lock.hold.return_value = contextlib.nullcontext()
        session.activate_target.return_value = {"document_id": "original"}
        session.edit_target.return_value = ({"document_id": "other"}, {"document_id": "other"})
        snap = Snapshot(sch_xml=(FIX / "mini.sch").read_bytes(), document_id="original")
        session.snapshot.return_value = snap
        session.edit_snapshot.return_value = Snapshot(sch_xml=snap.sch_xml, document_id="other",
                                                      target_document_id="other")
        for ref in ("R1", "R99"):
            nl = dict(parts={ref: dict(pads=["1", "2"], footprint="PK")},
                      nets={"N": [(ref, "1"), (ref, "2")]})
            with (self.subTest(ref=ref), patch.object(S, "session", session),
                  patch("fusion_offline.kicad_pcb.read_netlist", return_value=nl),
                  patch.object(S, "add_part"), patch.object(S, "connect_pins")):
                with self.assertRaisesRegex(WriteFailed, "changed"):
                    S.import_netlist_from_kicad.__wrapped__(str(FIX / "mini.brd"), {"PK": "D@L"},
                                                           style="grid", dry_run=False)
            session.verified_write.assert_not_called()


class ExactCopperRemovalTest(unittest.TestCase):
    def setUp(self):
        self.root = ET.parse(FIX / 'mini.brd').getroot()
        self.sig = self.root.find(".//signal[@name='D_N']")
        for y in (4, 6):
            pg = ET.SubElement(self.sig, "polygon", layer="1", width=".1")
            for x, v in [(3, y), (12, y), (12, y + 2), (3, y + 2)]:
                ET.SubElement(pg, "vertex", x=str(x), y=str(v))
        self.before = Snapshot(board_xml=ET.tostring(self.root), document_id="pcb")
        self.enterContext(patch.object(S, "_snap", return_value=self.before))
        self.enterContext(patch.object(S, "_write_layer", return_value="Top"))
        self.pick = self.enterContext(patch.object(S, "_verified_pick_write", side_effect=self.apply))

    def apply(self, snap, layers, command, verify):
        after = Snapshot(board_xml=ET.tostring(self.root))
        ok, detail = verify(snap, after)
        if not ok:
            raise WriteFailed(detail)
        return after, detail

    def test_shared_outline_refused_before_pick(self):
        with self.assertRaisesRegex((ValueError, WriteFailed), "ambiguous"):
            S.delete_copper.__wrapped__("D_N", pours=[[7, 6]])
        self.pick.assert_not_called()

    def test_wrong_polygon_does_not_satisfy_count(self):
        self.sig.remove(self.sig.findall("polygon")[1])
        with self.assertRaises(WriteFailed):
            S.delete_copper.__wrapped__("D_N", pours=[[7, 4]])

    def test_correct_polygon_and_via_accepted(self):
        self.sig.remove(self.sig.find("polygon"))
        self.assertTrue(S.delete_copper.__wrapped__("D_N", pours=[[7, 4]])["ok"])
        self.before.board_xml = ET.tostring(self.root)
        self.sig.remove(self.sig.find("via"))
        self.assertTrue(S.delete_copper.__wrapped__("D_N", vias=[[11.3, 2.4]])["ok"])

    def test_via_removal_detects_unrelated_trace_change(self):
        self.sig.remove(self.sig.find("via"))
        self.root.find(".//signal[@name='D_P']/wire").set("width", ".05")
        with self.assertRaises(WriteFailed):
            S.delete_copper.__wrapped__("D_N", vias=[[11.3, 2.4]])


class CopperDimensionsTest(unittest.TestCase):
    def setUp(self):
        self.session = self.enterContext(patch.object(S, "session"))
        self.before = Snapshot(board_xml=(FIX / "mini.brd").read_bytes())
        self.root = ET.fromstring(self.before.board_xml)
        self.session.edit_snapshot.return_value = self.before
        self.session.verified_write.side_effect = self.check

    def check(self, editor, commands, verify, **kwargs):
        after = Snapshot(board_xml=ET.tostring(self.root))
        ok, detail = verify(self.before, after)
        if not ok:
            raise WriteFailed(detail)
        return after, detail

    def test_added_via_must_match_drill_and_be_new(self):
        sig = self.root.find(".//signal[@name='D_N']")
        via = ET.SubElement(sig, "via", x="6", y="3", drill=".25", extent="1-16")
        with self.assertRaises(WriteFailed):
            S.add_via.__wrapped__("D_N", 6, 3, .3)
        with self.assertRaises(WriteFailed):
            S.add_via.__wrapped__("D_N", 11.3, 2.4, .3)
        via.set("drill", ".3")
        self.assertTrue(S.add_via.__wrapped__("D_N", 6, 3, .3)["ok"])

    def test_bus_rejects_narrower_wire(self):
        lanes = [dict(net="D_P", points=[(1., 2.), (11., 2.)])]
        with (patch("fusion_offline.bus.plan_bus", return_value=dict(lanes=lanes, problems=[])),
              patch("fusion_offline.render.render"), patch.object(S, "_route_write_map", return_value={1: "Top"})):
            with self.assertRaises(WriteFailed):
                S.lay_bus.__wrapped__(["D_P"], lanes[0]["points"], layer="top", width_mm=.3, dry_run=False)

    def test_pair_verifies_segment_specific_neck_width(self):
        def side(net, y, width):
            return dict(net=net, traces=[dict(layer=1, points=[[1., y], [11., y]], width=width)],
                        vias=[], length_mm=10)
        plan = dict(ok=True, p=side("D_P", 2., .2), n=side("D_N", 2.4, .25), skew_mm=0)
        with (patch("fusion_offline.pairs.plan_pair", return_value=plan),
              patch.object(S, "_class_clearances", return_value={}),
              patch.object(S, "_write_layer", return_value="Top"),
              patch.object(S, "_layer_depths", return_value=({}, "test"))):
            with self.assertRaises(WriteFailed):
                S.route_pair.__wrapped__("D_P", "D_N", [[1., 2.2], [11., 2.2]], .3, .1)
            plan["n"]["traces"][0]["width"] = .2
            self.assertTrue(S.route_pair.__wrapped__("D_P", "D_N", [[1., 2.2], [11., 2.2]], .3, .1)["written"])
