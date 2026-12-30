import copy
import tempfile
import unittest
from importlib.util import find_spec
import xml.etree.ElementTree as ET
from pathlib import Path

from fusion_offline import eagle, stitch, placement_check as PC, gerbers
from fusion_mcp.library import same_package


SLOT='<pad name="S1" x="0" y="0" drill="0.6" diameter="1.0" shape="slot" slotLength="1.7" rot="R90"/>'


def board(pad=SLOT, rot='R0'):
    return ET.fromstring('<eagle><drawing><board><plain/><libraries><library name="L"><packages>'
                         '<package name="P">'+pad+'</package></packages></library></libraries>'
                         '<elements><element name="J1" library="L" package="P" x="10" y="20" rot="'+rot+'"/>'
                         '</elements><signals/><designrules/></board></drawing></eagle>')


class SlotGeometryTest(unittest.TestCase):
    def test_parser_retains_declared_slot_parameters_without_certifying_dimensions(self):
        package=eagle._parse_package('L',ET.fromstring('<package name="P">'+SLOT+'</package>'))
        pad=package.pads[0]
        self.assertEqual((pad.name,pad.drill,pad.diameter,pad.shape,pad.rot,pad.slot_length),
                         ('S1',0.6,1.0,'slot',90,1.7))

    def test_shared_clearance_and_drill_checks_never_substitute_a_circle(self):
        for rot in ('R0','R90','MR90'):
            for check in (stitch.board_obstacles,PC.pads,gerbers.design_holes):
                with self.subTest(rot=rot,check=check.__name__),self.assertRaisesRegex(ValueError,'Unverified.*SLOT.*J1.S1'):
                    check(board(SLOT.replace('1.7', '0.5'), rot))

    def test_land_and_drill_share_the_rotated_tool_path(self):
        from fusion_offline.compiler.trace_contacts import _objects
        from fusion_offline.design import parse_board_design
        for rot, axis in [('R0', 1), ('R90', 0), ('MR90', 0)]:
            root = board(rot=rot)
            pad, = PC.pads(root)
            copper, = stitch.board_obstacles(root)[0]
            slot, = gerbers.design_holes(root)[0].slots
            self.assertEqual(copper.kind, 'seg')
            self.assertAlmostEqual(pad.bbox[axis+2] - pad.bbox[axis], 2.1)
            self.assertAlmostEqual(slot.length, 1.7)
            self.assertTrue(slot.plated)
            for end in (slot.start, slot.end):
                self.assertAlmostEqual(copper.distance(*end), -.5)
            self.assertAlmostEqual(stitch.drill_keepouts(root, {'mdDrill': '.2mm'}, .3)[0].distance(*slot.end), -.65)
            for _, item in _objects(root.find('.//board'), parse_board_design(root), [1, 16]):
                self.assertEqual(item.contact(slot.start, slot.end, .1), 'clear')
                self.assertEqual(item.contact(slot.start, slot.end, .35), 'touch')

    def test_drill_web_at_slot_end_includes_native_stitch_positions(self):
        from fusion_offline.compiler.validate import _drill_spacing, _via_annulus_overlaps
        from fusion_offline.design import parse_board_design
        root = board()
        signal = ET.SubElement(root.find('.//signals'), 'signal', name='GND')
        signal.append(ET.fromstring('<viastitch><template><via extent="1-16" drill=".3" diameter=".6"/></template>'
                                    '<vias><pos x="10" y="21.19"/></vias></viastitch>'))
        with self.assertRaisesRegex(ValueError, '0.1900 mm'):
            _drill_spacing(root, {'mdDrill': '.2mm'})
        signal.find('.//pos').set('y', '21.2')
        _drill_spacing(root, {'mdDrill': '.2mm'})
        ET.SubElement(signal, 'via', x='10.5', y='21.2', drill='.3', diameter='.6', extent='1-16')
        self.assertTrue(_via_annulus_overlaps(parse_board_design(root), [1, 16])[0])

    def test_stubs_join_the_slot_centre_and_native_stitch_instead_of_the_template(self):
        root = board()
        signal = ET.SubElement(root.find('.//signals'), 'signal', name='GND')
        ET.SubElement(signal, 'contactref', element='J1', pad='S1')
        ET.SubElement(signal, 'wire', x1='10', y1='20', x2='15', y2='20', layer='1', width='.2')
        signal.append(ET.fromstring('<viastitch><template><via extent="1-16" drill=".3"/></template>'
                                    '<vias><pos x="15" y="20"/></vias></viastitch>'))
        self.assertEqual(stitch.stub_candidates(root), [])
        self.assertEqual(stitch.find_stubs(root), [])
        ET.SubElement(root.find('.//designrules'), 'param', name='layerSetup', value='(1*2*15*16)')
        signal.find('viastitch/template/via').set('extent', '2-15')
        for check in (stitch.stub_candidates, stitch.find_stubs):
            self.assertEqual(check(root)[0]['dangling'], (15, 20))

    def test_crossing_drill_axes_cannot_pass_web_check(self):
        from fusion_offline.compiler.validate import _drill_spacing
        root = board(SLOT.replace('1.7', '3.7'))
        root.find('.//package').append(ET.fromstring(SLOT.replace('1.7', '3.7').replace('R90', 'R0')))
        with self.assertRaisesRegex(ValueError, 'drill spacings'):
            _drill_spacing(root, {})
        with self.assertRaisesRegex(ValueError, 'mdDrill'):
            _drill_spacing(root, {'mdDrill': '-2mm'})

    @unittest.skipUnless(find_spec("shapely"), "requires the power extra")
    def test_slot_bore_in_power_model(self):
        from fusion_offline.power_copper import CopperBoard
        copper = CopperBoard(board(rot='MR90'))
        for layer in copper.layers:
            left, bottom, right, top = copper.drills[layer].bounds
            self.assertAlmostEqual(right - left, 1.7)
            self.assertAlmostEqual(top - bottom, .6)

    def test_missing_length_or_slot_length_without_shape_is_still_unverified(self):
        for pad in (SLOT.replace(' slotLength="1.7"',''),SLOT.replace(' shape="slot"','')):
            with self.subTest(pad=pad),self.assertRaisesRegex(ValueError,'Unverified.*SLOT'):
                stitch.board_obstacles(board(pad))

    def test_placement_and_malformed_cam_slots_are_explicitly_unverified(self):
        placement=PC.check(board(SLOT.replace('diameter="1.0"', 'diameter="0.6"')))
        self.assertEqual(placement['status'],'unverified')
        self.assertIn('J1.S1',placement['summary'])
        with tempfile.TemporaryDirectory() as directory:
            cam=gerbers.check(directory,board(SLOT.replace('1.7','0.5')),2)
        self.assertFalse(cam['ok'])
        self.assertEqual(cam['status'],'unverified')
        self.assertTrue(any('SLOT' in p for p in cam['problems']))

    def test_reuse_compares_declared_shape_length_and_axis(self):
        pkg={'smds':[],'pads':[{'name':'S1','x':0,'y':0,'drill':0.6,'diameter':1,
                              'shape':'slot','slot_length':1.7,'rot':90}]}
        exported=ET.fromstring('<package name="P">'+SLOT+'</package>')
        self.assertTrue(same_package(exported,pkg))
        self.assertTrue(same_package(ET.fromstring('<package>'+SLOT.replace('R90','R270')+'</package>'),pkg))
        for attr,value in (('shape','round'),('slotLength','1.4'),('rot','R0')):
            changed=copy.deepcopy(exported); changed.find('pad').set(attr,value)
            with self.subTest(attr=attr): self.assertFalse(same_package(changed,pkg))
        missing=copy.deepcopy(exported); del missing.find('pad').attrib['slotLength']
        self.assertFalse(same_package(missing,pkg))

    def test_existing_round_pad_checks_keep_working(self):
        root=board(SLOT.replace(' shape="slot"','').replace(' slotLength="1.7"',''))
        self.assertEqual(stitch.board_obstacles(root)[0][0].kind,'circle')
        self.assertEqual(len(PC.pads(root)),1)
        self.assertEqual(gerbers.design_holes(root)[0].holes,[(0.6,10.0,20.0)])

    def test_routed_cam_commands_are_not_misread_as_round_drills(self):
        for command in ('X10.0Y20.0G85X10.0Y21.7','G00X10.0Y20.0\nM15\nG01X10.0Y21.7\nM16'):
            with self.subTest(command=command),tempfile.TemporaryDirectory() as directory:
                drill=Path(directory)/'board.drl'
                drill.write_text('M48\nMETRIC\nT01C0.6\n%\nT01\n'+command+'\nM30\n')
                parsed = gerbers.parse_excellon(str(drill))
                self.assertEqual(parsed.holes, [])
                self.assertEqual(len(parsed.slots), 1)
                root=board(SLOT.replace(' shape="slot"','').replace(' slotLength="1.7"',''))
                result=gerbers.check(directory,root,2)
                self.assertTrue(any('extra' in p and 'slot' in p for p in result['problems']))
                self.assertFalse(result['ok'])

    def test_routed_slots_match_rotated_mirrored_pads_and_fusion_center_record(self):
        root = board(SLOT.replace('x="0"', 'x="2"'), 'MR90')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'board-PTH.drl'
            for cut in ('X9450Y22000G85X10550Y22000',
                        'G00X10550Y22000\nM15\nG01X9450Y22000\nM16\nX10000Y22000\nG05'):
                path.write_text(f'M48\nMETRIC,TZ,000.000\nT01C0.6\n%\nT01\n{cut}\nM30\n')
                report = gerbers.check(tmp, root, 2)
                self.assertEqual(report['slots_matched'], '1 of 1 design slots (1 in CAM)')
                self.assertFalse(any('slot' in p or 'hole' in p for p in report['problems']), report)

    def test_unsupported_or_incomplete_cuts_never_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'board.xln'
            for cut in ('G00X1Y2\nM15\nG01X2Y2', 'G00X1Y2\nM15\nG02X2Y2\nM16',
                        'G00X1Y2\nM15\nG01X2Y2\nG01X2Y3\nM16', 'X1Y2G85', 'G85X2Y2', 'G01X1Y2'):
                with self.subTest(cut=cut):
                    path.write_text(f'M48\nMETRIC\nT01C0.6\n%\nT01\n{cut}\nM30\n')
                    self.assertEqual(gerbers.check(tmp, board(), 2)['status'], 'unverified')

    def test_sourced_geometry_requirement_is_unverified_instead_of_passing(self):
        from fusion_offline import requirements as R
        from test_design_requirements import fixture,req
        root,spec,evidence=fixture()
        root.find('.//package[@name="QFN"]').append(ET.fromstring(SLOT.replace('1.7', '0.4')))
        spec['requirements']=[req('keepout',region_mm=[20,0,25,5],layers=[1],allowed_nets=[])]
        report=R.check(root,spec,evidence)
        self.assertEqual(report['status'],'unverified')
        self.assertIn('SLOT',report['findings'][-1]['observed'])


if __name__=='__main__': unittest.main()
