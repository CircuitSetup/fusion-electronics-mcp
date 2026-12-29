"""Multi-item inspection reads one fresh, guarded Fusion pair for each request."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from fusion_mcp import server
from fusion_mcp.bridge import BridgeOpError
from fusion_mcp.session import Session
from fusion_offline import design, eagle


class InspectionBridge:
    def __init__(self, directory):
        self.root = directory
        fixtures = Path(__file__).parent / "fixtures"
        self.files = {kind: (fixtures / name).read_bytes()
                      for kind, name in (("board", "mini.brd"), ("schematic", "mini.sch"))}
        self.lock = self
        self.held = False
        self.active = "board-1"
        self.editor = "board"
        self.exports = []
        self.switch_after = None

    @contextmanager
    def hold(self, reason):
        self.held = True
        try:
            yield
        finally:
            self.held = False

    def call(self, op, args=None, **kwargs):
        if op == "context":
            active = dict(kind=self.editor, document_id=self.active)
            kind = (args or {}).get("target_editor")
            target = active if kind == self.editor else dict(kind=kind, document_id=f"{kind}-1")
            return dict(active_document=active, target_document=target if kind else None)
        if op != "export":
            raise AssertionError(op)
        kind = args["kind"]
        expected = args.get("expected_document_id")
        self.exports.append((kind, expected, self.held))
        if expected and expected != self.active:
            raise BridgeOpError("wrong_document", "Switched during read")
        if args.get("target_document_id") != (self.active if kind == self.editor else f"{kind}-1"):
            raise AssertionError(f"Unpinned {kind} export")
        if self.switch_after == kind:
            self.active = "different"
        if kind not in self.files:
            raise BridgeOpError("not_linked", "No linked document")
        path = self.root / kind
        path.write_bytes(self.files[kind])
        return dict(path=str(path))


class LiveInspectionTest(unittest.TestCase):
    def setUp(self):
        self.bridge = InspectionBridge(Path(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(server, "session", Session(self.bridge)))

    def test_one_guarded_pair_and_one_parse_per_view(self):
        refs = ["R2", "R1", "U1", "R10"]
        nets = ["D_P", "VOUT"]
        expected_parts = [server.get_part(ref) for ref in refs]
        expected_nets = [server.get_net(net) for net in nets]
        self.bridge.exports.clear()
        with (patch.object(design, "parse_schematic_design", wraps=design.parse_schematic_design) as sch,
              patch.object(design, "parse_board_design", wraps=design.parse_board_design) as board,
              patch.object(eagle, "parse_board", wraps=eagle.parse_board) as fab):
            result = server.inspect_parts_and_nets(refs + ["missing", "R1"], nets + ["unknown", "D_P"])
        self.assertEqual((sch.call_count, board.call_count, fab.call_count), (1, 1, 1))
        self.assertEqual(self.bridge.exports, [("board", "board-1", True), ("schematic", "board-1", True)])
        self.assertEqual(result["document_id"], "board-1")
        self.assertEqual(result["parts"], expected_parts)
        self.assertEqual(result["nets"], expected_nets)
        self.assertEqual(result["missing_parts"], ["missing"])
        self.assertEqual(result["missing_nets"], ["unknown"])
        self.assertIn("VOUT", [p["net"] for p in result["parts"][1]["schematic"]["pins"]])
        self.assertEqual(result["nets"][1]["schematic"]["sheets"], [1, 2])
        self.assertFalse(self.bridge.held)

    def test_real_mcp_schema_and_fresh_partial_results(self):
        with asyncio.Runner() as loop:
            tools = {t.name: t for t in loop.run(server.mcp.list_tools())}
            self.assertTrue(tools["inspect_parts_and_nets"].annotations.read_only_hint)
            del self.bridge.files["schematic"]
            result = loop.run(server.mcp.call_tool("inspect_parts_and_nets",
                              {"refs": ["R1"], "expected_document_id": "board-1"})).structured_content
            self.assertNotIn("schematic", result["parts"][0])
            self.assertEqual(result["parts"][0]["board"]["x_mm"], 5)
            self.bridge.files["board"] = self.bridge.files["board"].replace(b'x="5" y="5"', b'x="7" y="5"')
            updated = server.inspect_parts_and_nets(refs=["R1"])
            self.assertEqual(updated["parts"][0]["board"]["x_mm"], 7)
            self.assertEqual(len(self.bridge.exports), 4)

    def test_wrong_document_and_non_electronics_editor_never_export(self):
        with self.assertRaisesRegex(ToolError, "document"):
            server.inspect_parts_and_nets(refs=["R1"], expected_document_id="stale")
        self.bridge.editor = "other"
        with self.assertRaisesRegex(ToolError, "activate|Activate"):
            server.inspect_parts_and_nets(nets=["D_P"])
        self.assertEqual(self.bridge.exports, [])

    def test_unlinked_board_still_returns_schematic_pins(self):
        self.bridge.editor = "schematic"
        del self.bridge.files["board"]
        result = server.inspect_parts_and_nets(refs=["R1"], nets=["VOUT"])
        self.assertFalse(result["board_available"])
        self.assertTrue(result["schematic_available"])
        self.assertNotIn("board", result["parts"][0])
        self.assertEqual(len(result["nets"][0]["schematic"]["pins"]), 3)

    def test_ambiguous_pin_does_not_get_a_guessed_net(self):
        pin = b'<instance part="R1" gate="G$1" x="0" y="0" rot="R90"/>'
        self.bridge.files["schematic"] = self.bridge.files["schematic"].replace(pin, pin + pin)
        with self.assertRaisesRegex(ToolError, "Ambiguous pin"):
            server.inspect_parts_and_nets(refs=["R1"])
        with self.assertRaisesRegex(ToolError, "Ambiguous pin"):
            server.inspect_parts_and_nets(nets=["VOUT"])

    def test_tab_switch_during_either_export_never_returns_a_mixed_pair(self):
        for kind in ("board", "schematic"):
            self.bridge.active = "board-1"
            self.bridge.switch_after = kind
            with self.subTest(kind=kind), self.assertRaisesRegex(ToolError, "wrong_document"):
                server.inspect_parts_and_nets(nets=["VOUT"])
            self.assertFalse(self.bridge.held)

    def test_invalid_input_and_single_item_errors(self):
        for refs, nets in (([], []), ([" "], None), (["R1"], [""]), (None, ["n"] * 101)):
            with self.subTest(refs=refs), self.assertRaises(ToolError):
                server.inspect_parts_and_nets(refs, nets)
        self.assertFalse(self.bridge.exports)
        with self.assertRaisesRegex(ToolError, "no part"):
            server.get_part("absent")
        with self.assertRaisesRegex(ToolError, "no net"):
            server.get_net("absent")
