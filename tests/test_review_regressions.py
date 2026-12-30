import contextlib
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from fusion_mcp import server as S
from fusion_mcp import autoroute as AR
from fusion_mcp.session import WriteFailed
from test_library_variants import plug_part, LIB_XML
from fusion_mcp.library import deviceset_info
import xml.etree.ElementTree as ET


class ReviewRegressions(unittest.TestCase):
    def test_exact_numeric_pin_precedes_another_pins_pad_alias(self):
        named = NS(part='U1', gate='G$1', pin='1', pad='2')
        alias = NS(part='U1', gate='G$1', pin='2', pad='1')
        sch = NS(pins=[named, alias])
        self.assertIs(S._resolve_pin(sch, 'U1.1'), named)
        self.assertIs(S._resolve_pin(sch, 'U1.G$1.1'), named)
        alias.pad = '3 4'
        self.assertIs(S._resolve_pin(sch, 'U1.4'), alias)

    def test_airwire_only_signal_is_not_a_routed_net(self):
        b = S.D.parse_board_design(ET.fromstring("""<eagle><drawing><board><signals>
          <signal name="AIR"><wire layer="19"/></signal>
          <signal name="CU"><wire layer="1"/><wire layer="19"/>
            <viastitch><template><via extent="1-16" drill=".2"/></template>
            <vias><pos x="1" y="1"/><pos x="2" y="2"/></vias></viastitch>
          </signal></signals></board></drawing></eagle>"""))
        snap = NS(board=lambda: b, board_xml='unused', fab=lambda: NS(size_mm=(1, 1), outline=[], elements=[]))
        with mock.patch.object(S, '_snap', return_value=snap), mock.patch.object(S, '_v2_rules', return_value=(None, None)), \
             mock.patch.object(S.D, 'read_xml'), mock.patch('fusion_offline.net_classes.effective', return_value={}):
            summary = S.get_board_summary.__wrapped__()
            self.assertEqual(summary['routed_nets'], 1)
            self.assertEqual(summary['vias'], 2)

    def variant_result(self, extra=None, changed=False, moved_hole=False):
        part = plug_part()
        part.data['package']['slots'] = []
        after = ET.fromstring(LIB_XML)
        pkg = ET.fromstring('''<package name="PLUG_TEST">
          <smd name="A1" x="2.75" y=".98" dx=".28" dy="1.06"/>
          <smd name="B1" x="-2.75" y="-.98" dx=".28" dy="1.06"/>
          <pad name="S1" x="-1.75" y="2.8" drill=".4" diameter=".8" shape="slot" slotLength="1.2"/>
          <pad name="S2" x="4" y="0" drill=".5" diameter=".8" shape="slot" slotLength=".9" rot="R90"/>
          <hole x="-3.75" y="0" drill=".7"/>
        </package>''')
        if moved_hole:
            pkg.find('hole').set('x', '-4')
        ET.SubElement(after.find('.//library'), 'packages').append(pkg)
        info = deviceset_info(ET.fromstring(LIB_XML), 'CONN_USBC')
        connects, techs = S.plan_variant(part, info, '_NEW', None, None, False)
        got = {t: dict(a, **(extra or {})) for t, a in techs.items()}
        if changed:
            got['']['VALUE'] = 'WRONG'
        variant = {'variant': '_NEW', 'package': part.data['package']['name'], 'connects': connects, 'technologies': got}
        with mock.patch.object(S.library, 'get', return_value=part), mock.patch.object(S, 'session'), \
             mock.patch.object(S.D, 'read_xml', side_effect=[ET.fromstring(LIB_XML), after]), \
             mock.patch('fusion_mcp.library.deviceset_info', side_effect=[info, {'variants': [variant]}]):
            return S.add_library_variant.__wrapped__('plug-test', 'CONN_USBC', '_NEW')

    def test_variant_readback_accepts_only_blank_fusion_defaults(self):
        with self.assertRaisesRegex(WriteFailed, "geometry"):
            self.variant_result(moved_hole=True)
        self.assertTrue(self.variant_result({'CATEGORY_L1': '', 'CATEGORY_L2': '', 'DATASHEET': '',
            'MANUFACTURER': '', 'MPN': '', 'VENDOR': '', 'VPN': ''})['ok'])
        for extras, changed in [({'MPN': 'unexpected'}, False), ({'UNKNOWN': ''}, False), ({}, True)]:
            with self.subTest(extras=extras, changed=changed), self.assertRaises(WriteFailed):
                self.variant_result(extras, changed)

    def test_autoroute_unknown_does_not_read_or_restore_while_job_may_run(self):
        bridge = mock.Mock(lock=None)
        sess = mock.Mock(bridge=bridge)
        board = {'kind': 'board', 'name': 'fixture', 'document_id': 'fixture-board'}
        sess.edit_target.return_value = (board, board)
        with mock.patch.object(S, 'session', sess), \
             mock.patch.object(AR, 'require_idle'), \
             mock.patch.object(AR, 'run', side_effect=AR.AutorouteStateUnknown('still running')):
            result = S.autoroute.__wrapped__(nets=['TEST'], top_router=True)
        self.assertEqual(result['status'], 'state_unknown')
        self.assertFalse(result['ok'])
        self.assertEqual(sess.snapshot.call_count, 1)
        bridge.call.assert_not_called()
