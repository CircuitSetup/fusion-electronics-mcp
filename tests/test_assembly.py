from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from fusion_mcp import server
from fusion_mcp.session import Session, Snapshot, WriteFailed
from fusion_offline import bompnp, eagle, gerbers
from test_server import load_addin


class AssemblyTest(TestCase):
    def setUp(self):
        self.board, self.sch = [ET.parse(Path(__file__).parent / 'fixtures' / ('mini.' + ext)).getroot()
                                for ext in ('brd', 'sch')]
        self.package = self.board.find('.//package')
        ET.SubElement(self.package, 'hole', x='0', y='1', drill='.6')
        self.active = 'schematic'
        self.variant = ''
        self.calls = []
        self.ignore = False
        self.visible = {1}
        self.session = Session(Mock())
        self.session.bridge.lock.hold.return_value = nullcontext()
        self.session.bridge.call.side_effect = self.bridge
        self.session.snapshot = Mock(side_effect=self.snapshot)
        self.enterContext(patch.object(server, 'session', self.session))

    def snapshot(self, **kw):
        self.assertEqual(kw['expected_document_id'], self.active)
        return Snapshot(ET.tostring(self.board), ET.tostring(self.sch))

    def bridge(self, op, args=None, **kw):
        args = args or {}
        def doc(kind):
            return dict(document_id=kind, kind=kind)
        if op == 'context':
            return dict(active_document=doc(self.active), target_document=doc(args.get('target_editor', self.active)))
        self.assertEqual(args['expected_document_id'], self.active)
        if op == 'activate':
            self.active = args['kind']
            return dict(active_document=doc(self.active))
        if op == 'run_bundled_ulp':
            return dict(document_id=self.active, editor=self.active,
                        data=dict(editor=self.active, complete=True, variant=self.variant))
        if op == 'layers':
            return dict(layers=[dict(number=n, visible=n in self.visible, name=name)
                                for n, name in ((1, 'Top'), (23, 'tOrigins'))])
        if op == 'update_libraries':
            self.assertEqual((self.active, self.variant), ('board', ''))
            self.calls.append('UPDATE')
            return {}
        if op == 'elements3d':
            return dict(elements=[])
        self.assertEqual(op, 'run')
        command = args['commands']
        self.calls.append(command)
        if 'REPLACE' in command:
            self.assertEqual((self.active, self.variant), ('board', ''))
            self.visible = {23}
            if not self.ignore:
                self.package.find('smd').set('dx', '.8')
        elif 'DISPLAY' in command:
            self.visible = {1}
        elif not self.ignore:
            self.assertEqual(self.active, 'schematic')
            parts = command.split("'")
            name = parts[1]
            for root, parent, tag in [(self.sch, 'schematic', 'part'), (self.board, 'board', 'element')]:
                document = root.find('.//' + parent)
                group = document.find('variantdefs')
                if group is None:
                    group = ET.SubElement(document, 'variantdefs')
                if '+' in parts[0]:
                    ET.SubElement(group, 'variantdef', name=name)
                elif 'NOPOPULATE' in command:
                    el = document.find(f".//{tag}[@name='{parts[3]}']")
                    ET.SubElement(el, 'variant', name=name, populate='no')
                else:
                    self.variant = name
                    for row in group:
                        row.set('current', 'yes' if row.get('name') == name else 'no')
        return dict(raw='')

    def select(self, name='SCREWLESS', refs=None, dry_run=False):
        return server.set_assembly_variant.__wrapped__('schematic', name, refs, dry_run)

    def test_create_select_and_default_keep_holes_and_filter_both_outputs(self):
        self.assertFalse(self.select(refs=['R1'], dry_run=True)['written'])
        self.assertFalse(self.calls)
        result = self.select(refs=['R1'])
        self.assertEqual(result['dnp_refs'], ['R1'])
        self.assertEqual(len(gerbers.design_holes(self.board)[0].holes), 4)
        def assembly():
            res = bompnp.generate(eagle.parse_board(ET.tostring(self.board)))
            return sorted(ref for row in res.bom for ref in row.designators), [p.designator for p in res.pnp]
        self.assertEqual(assembly(), (['R10', 'R2'], ['R2', 'R10']))
        self.select('')
        self.assertEqual(assembly(), (['R1', 'R10', 'R2'], ['R1', 'R2', 'R10']))
        self.assertEqual(self.select()['dnp_refs'], ['R1'])

    def test_wrong_document_ignored_writes_and_unsafe_variants_fail_closed(self):
        for name, refs in [('', ['R1']), ("x';DELETE", ['R1']), ('*', ['R1']), ('new', ['missing']),
                           ('new', ['R1', 'R1']), ('unknown', None)]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.select(name, refs)
        self.active = 'board'
        with self.assertRaises((ValueError, WriteFailed)):
            self.select(refs=['R1'])
        self.assertFalse(self.calls)
        self.active = 'schematic'
        self.ignore = True
        with self.assertRaises(WriteFailed):
            self.select(refs=['R1'])

    def test_guarded_library_refresh_reselects_and_verifies_pads_even_on_silent_failure(self):
        self.select(refs=['R1'])
        path = Path(self.enterContext(TemporaryDirectory())).resolve() / 'test.lbr'
        library = ET.Element('eagle')
        ET.SubElement(ET.SubElement(library, 'drawing'), 'library').append(self.board.find('.//packages'))
        path.write_bytes(ET.tostring(library).replace(b'dx="0.6"', b'dx=".8"', 1))
        expected = {'R1': {'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}}
        for ignored in (True, False):
            self.calls.clear()
            def replace(op, args=None, **kw):
                self.ignore = ignored and 'REPLACE' in (args or {}).get('commands', '')
                return self.bridge(op, args, **kw)
            self.session.bridge.call.side_effect = replace
            result = server.update_from_libraries.__wrapped__(['R1'], expected, 'board')
            self.assertEqual(result['ok'], not ignored)
            self.assertEqual(result['footprints']['R1'], 'mismatch' if ignored else 'verified')
            self.assertEqual(self.variant, 'SCREWLESS')
            self.assertEqual(self.visible, {1})
            self.assertEqual(self.calls[:2], ["VARIANT '';", "UPDATE"])
            self.assertEqual(self.calls[-1], "VARIANT 'SCREWLESS';")
        self.assertFalse(server.update_from_libraries.__wrapped__(['R1'])['ok'])

    def test_dnp_hole_loss_restores_previous_selection_and_stops(self):
        def drop_hole(op, args=None, **kw):
            result = self.bridge(op, args, **kw)
            if 'NOPOPULATE' in (args or {}).get('commands', ''):
                self.package.remove(self.package.find('hole'))
            return result
        self.session.bridge.call.side_effect = drop_hole
        with self.assertRaisesRegex(WriteFailed, 'geometry'):
            self.select(refs=['R1'])
        self.assertEqual(self.variant, '')
        self.assertEqual(self.calls[-1], "VARIANT '';")

    def test_library_update_detects_lost_dnp_and_restores_selection_after_failure(self):
        self.select(refs=['R1'])
        def corrupt(op, args=None, **kw):
            result = self.bridge(op, args, **kw)
            if op == 'update_libraries':
                for root in (self.board, self.sch):
                    root.find('.//variant').set('populate', 'yes')
            return result
        self.session.bridge.call.side_effect = corrupt
        with self.assertRaisesRegex(WriteFailed, 'population'):
            server.update_from_libraries.__wrapped__(['R1'])
        self.assertEqual(self.variant, 'SCREWLESS')
        self.assertEqual(self.visible, {1})

    def test_variant_allowlist_refuses_delete_wildcard_script_and_unpinned_editor(self):
        addin = load_addin()
        addin._app = Mock()
        addin._product_kind = lambda: 'schematic'
        guard = dict(editor='schematic', expected_document_id=addin._document_id(addin._app.activeDocument))
        for line in ["VARIANT -'ABC';", "VARIANT '*';", "VARIANT 'A'; DELETE (1 2);", "VARIANT 'A' 'C1' POPULATE;"]:
            with self.assertRaises(addin.BridgeError):
                addin.op_run(dict(guard, commands=line))
        with self.assertRaises(addin.BridgeError):
            addin.validate("VARIANT 'ABC';")
        with self.assertRaises(addin.BridgeError):
            addin.op_run(dict(editor='schematic', commands="VARIANT 'ABC';"))
        addin._app.executeTextCommand.assert_not_called()
        for line in ["VARIANT 'ABC';", "VARIANT '';", "VARIANT + 'ABC';", "VARIANT 'ABC' 'R1' NOPOPULATE;"]:
            addin.op_run(dict(guard, commands=line))
            addin._app.executeTextCommand.assert_called_with('Electron.run ' + line)
