"""Electrical width selection for repairs on existing offline boards."""
import unittest
import xml.etree.ElementTree as ET

from fusion_offline.current import edit_trace_width


def board(*, copper=True, inner=False, wires=""):
    setup = "(1*2*16)" if inner else "(1*16)"
    thickness = '<param name="mtCopper" value="' + ' '.join(["0.035mm"] * 16) + '"/>' if copper else ""
    return ET.fromstring(f'''<eagle><drawing><layers>
      <layer number="1" name="Top"/><layer number="2" name="Inner"/>
      <layer number="16" name="Bottom"/></layers><board><plain/><libraries/>
      <designrules><param name="layerSetup" value="{setup}"/>
      <param name="msWidth" value="0.15mm"/>{thickness}</designrules>
      <classes><class number="0" name="default" width="0"/>
      <class number="1" name="power" width="0.4"/></classes><elements/>
      <signals><signal name="VCC"><contactref element="U1" pad="1"/>{wires}</signal>
      </signals></board></drawing></eagle>''')


def evidence():
    return {"expected_a": 1, "basis": "U1 worst-case load",
            "sources": [{"part": "U1", "datasheet": "fixture datasheet", "section": "Supply current"}]}


class EditWidthsTest(unittest.TestCase):
    def test_removed_trunk_survives_remaining_narrow_pad_escape(self):
        root = board(wires='<wire x1="8" y1="0" x2="8.3" y2="0" width="0.15" layer="1"/>')
        self.assertEqual(edit_trace_width(root, "VCC", {}, previous_width=0.8), 0.8)

    def test_existing_signal_width_is_preserved_below_default(self):
        root = board(wires='<wire x1="0" y1="0" x2="8" y2="0" width="0.2" layer="1"/>')
        self.assertEqual(edit_trace_width(root, "VCC", {}), 0.2)

    def test_existing_trunk_survives_narrow_pad_escape(self):
        root = board(wires='''<wire x1="0" y1="0" x2="8" y2="0" width="0.8" layer="1"/>
          <wire x1="8" y1="0" x2="8.3" y2="0" width="0.15" layer="1"/>
          <wire x1="0" y1="0" x2="8" y2="0" width="2" layer="19"/>''')
        self.assertEqual(edit_trace_width(root, "VCC", {}), 0.8)

    def test_class_rule_and_explicit_minimum(self):
        root = board()
        root.find(".//signal").set("class", "1")
        self.assertEqual(edit_trace_width(root, "VCC", {}), 0.4)
        self.assertEqual(edit_trace_width(root, "VCC", {"min_width_mm": 0.6}), 0.6)
        root.find(".//param[@name='msWidth']").set("value", "0.7mm")
        self.assertEqual(edit_trace_width(root, "VCC", {}), 0.7)

    def test_current_uses_most_demanding_permitted_layer(self):
        root = board(inner=True)
        top = edit_trace_width(root, "VCC", {"allowed_layers": [1], "current": evidence()})
        all_layers = edit_trace_width(root, "VCC", {"current": evidence()})
        self.assertEqual(top, 0.387)
        self.assertGreater(all_layers, top * 2)

    def test_unknown_copper_and_missing_evidence_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "copper thickness"):
            edit_trace_width(board(copper=False), "VCC", {"current": evidence()})
        current = evidence()
        current["sources"] = []
        with self.assertRaises(ValueError):
            edit_trace_width(board(), "VCC", {"current": current})
        current = evidence()
        current["sources"][0]["part"] = "U2"
        with self.assertRaisesRegex(ValueError, "does not connect"):
            edit_trace_width(board(), "VCC", {"current": current})

    def test_invalid_net_layers_and_width_are_rejected(self):
        for net, policy in (("missing", {}), ("VCC", {"allowed_layers": [3]}),
                            ("VCC", {"allowed_layers": []}), ("VCC", {"min_width_mm": float("nan")}),
                            ("VCC", {"min_width_mm": -1})):
            with self.subTest(net=net, policy=policy), self.assertRaises(ValueError):
                edit_trace_width(board(), net, policy)

    def test_current_only_tightens_existing_width_and_input_is_unchanged(self):
        root = board(wires='<wire x1="0" y1="0" x2="8" y2="0" width="0.9" layer="1"/>')
        before = ET.tostring(root)
        self.assertEqual(edit_trace_width(root, "VCC", {"current": evidence()}), 0.9)
        self.assertEqual(ET.tostring(root), before)
