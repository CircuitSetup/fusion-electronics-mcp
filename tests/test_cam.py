from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch
from zipfile import ZipFile

from fusion_mcp import cam, dialogs, server
from fusion_mcp.bridge import Bridge, BridgeOpError
from fusion_mcp.session import Session
from test_server import FIX, load_addin


def preset():
    layers = [("copper_top", [1, 17, 18]), ("copper_bottom", [304, 17, 18]),
              ("profile", []), ("soldermask_top", [29]), ("soldermask_bottom", [30]),
              ("silkscreen_top", [21, 25]), ("paste_top", [31]), ("paste_bottom", [32])]
    return {"output_type": "directory", "units": "metric", "outputs": [
        {"output_type": "gerber", "version": "RS274X", "format_specifier": {"integer": 3, "decimal": 4},
         "outputs": [{"type": "gerber_layer", "layers": ids, "filename_format": f"%PREFIX/{name}.gbr",
                      "board_outline": name == "profile"} for name, ids in layers]},
        {"output_type": "drill", "format_specifier": {"integer": 3, "decimal": 3},
         "outputs": [{"type": "autodrills", "filename_format": "%DRILLPREFIX/drill_%FROM_%TO.xln"}]}]}


class CamTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.preset = self.folder / "job's name.cam"
        self.target = self.folder / "board.zip"
        self.board = Path(FIX) / "mini.brd"
        self.job = preset()
        self.preset.write_text(json.dumps(self.job))

    def test_saved_board_inspection_normalizes_bottom_and_checks_drills(self):
        result = server.inspect_cam_job(str(self.preset), str(self.board))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["cam_copper_layers"], [1, 304])
        self.assertEqual(result["board_copper_layers"], [1, 16])
        gerber, drill = self.job["outputs"]
        gerber["version"] = "unknown"
        gerber["outputs"][1]["layers"] = [2, 17, 18]
        drill["outputs"][0].update(type="excellon", layers={"from": 1, "to": 16},
                                   drills={"NPTH": True, "PTH": True, "VIA": False},
                                   advanced_options={"offset_x": 0.1})
        self.preset.write_text(json.dumps(self.job))
        result = server.inspect_cam_job(str(self.preset), str(self.board))
        self.assertFalse(result["ok"])
        for detail in ("copper", "offset", "VIA", "Gerber format"):
            self.assertIn(detail, str(result["problems"]))
        self.assertEqual(result["outputs"][1], drill)

    def test_old_addin_refuses_before_sending(self):
        bridge = Bridge()
        with (patch.object(bridge, "transport", return_value="addin"),
              patch.object(bridge, "_info", return_value={"addin_version": "0.15.0"}),
              self.assertRaisesRegex(BridgeOpError, "0.15.1")):
            bridge._call("export_gerbers")

    def test_inspection_rejects_mixed_fabrication_roles(self):
        for left, right in ((0, 3), (3, 4), (5, 6), (6, 7), (0, 2)):
            with self.subTest(left=left, right=right):
                job = preset()
                rows = job["outputs"][0]["outputs"]
                removed = rows.pop(right)
                rows[left]["layers"] += removed["layers"]
                rows[left]["board_outline"] |= removed["board_outline"]
                self.preset.write_text(json.dumps(job))
                self.assertFalse(server.inspect_cam_job(str(self.preset), str(self.board))["ok"])

    def test_inspection_and_zip_require_the_via_layer_span(self):
        root = ET.parse(self.board).getroot()
        root.find(".//param[@name='layerSetup']").set("value", "(1+2*15+16)")
        root.find(".//via").set("extent", "1-2")
        gerber, drill = self.job["outputs"]
        for k in (2, 303):
            gerber["outputs"].append(dict(gerber["outputs"][0], layers=[k, 17, 18],
                                          filename_format=f"inner{k}.gbr"))
        for end in (16, 2):
            drill["outputs"][0].update(type="excellon", layers={"from": 1, "to": end}, drills={"VIA": True})
            self.preset.write_text(json.dumps(self.job))
            report = cam.inspect(self.preset, root)[1]
            self.assertEqual(report["ok"], end == 2, report)
        self.write_zip(self.target)
        with self.assertRaisesRegex(ValueError, "missing preset output"):
            cam._verify_zip(self.target.read_bytes(), report)
        self.write_zip(self.target, drill="drill_1_2.xln")
        self.assertIn("drills/drill_1_2.xln", cam._verify_zip(self.target.read_bytes(), report))
        self.write_zip(self.target, drill="drill_1_2.xln", hit="")
        with self.assertRaisesRegex(ValueError, "drill"):
            cam._verify_zip(self.target.read_bytes(), report)

    def test_zip_drills_must_account_for_every_hit_in_a_span(self):
        root = ET.parse(self.board).getroot()
        ET.SubElement(root.find(".//plain"), "hole", x="1", y="1", drill="1")
        report = cam.inspect(self.preset, root)[1]
        self.write_zip(self.target)
        with self.assertRaisesRegex(ValueError, "drill"):
            cam._verify_zip(self.target.read_bytes(), report)
        self.write_zip(self.target, hit="X2Y1\nX1Y1")
        self.assertIn("drills/drill_1_64.xln", cam._verify_zip(self.target.read_bytes(), report))

    def test_zip_cannot_publish_header_only_copper(self):
        report = server.inspect_cam_job(str(self.preset), str(self.board))
        self.write_zip(self.target, artwork="")
        with self.assertRaisesRegex(ValueError, "copper"):
            cam._verify_zip(self.target.read_bytes(), report)

    def test_export_preserves_open_cam_dialog(self):
        bridge = Bridge()
        info = {"addin_version": "0.15.1", "protocol": 1, "pid": 12}
        with (patch.object(bridge, "transport", return_value="addin"), patch.object(bridge, "_info", return_value=info),
              patch.object(dialogs, "windows", return_value=[dialogs.Window(1, "CAM Processor", "Qt683QWindowIcon")]),
              self.assertRaisesRegex(BridgeOpError, "open CAM")):
            bridge._call("export_gerbers")

    def test_export_refuses_existing_cam_window_before_preparation(self):
        bridge = Bridge(keep_focus=False)
        bridge.lock = Mock()
        bridge.lock.hold.side_effect = lambda *_: nullcontext()
        session = Session(bridge)
        window = dialogs.Window(1, "CAM Export File List", "Qt683QWindowIcon")
        info = dict(addin_version="0.15.1", protocol=1, pid=12, token="test", port=1)
        sock = Mock()
        sock.recv.side_effect = [socket.timeout(), b'{"ok":false,"error":{"code":"busy","message":"busy"}}\n']
        with (patch.object(bridge, "transport", return_value="addin"), patch.object(bridge, "_info", return_value=info),
              patch.object(dialogs, "windows", return_value=[window]), patch.object(dialogs, "supported", return_value=True),
              patch.object(dialogs, "read", return_value=dict(buttons=["OK", "Cancel"], radios=[], checks=[], edits=[])),
              patch.object(dialogs, "act") as act, patch("fusion_mcp.bridge.POLL_S", 0),
              patch("socket.create_connection", return_value=nullcontext(sock))):
            with self.assertRaises(BridgeOpError) as caught:
                cam.export(session, self.preset, self.target, "A")
            self.assertIsNone(act.call_args)
            self.assertEqual(caught.exception.code, "fusion_busy")
            self.assertIsNone(sock.sendall.call_args)

    def test_cam_rejects_upload_or_unknown_job_without_cancel(self):
        win = dialogs.Window(1, "CAM Export File List", "Qt683QWindowIcon")
        for job, upload in (("job.cam", True), ("job.cam", None), ("other.cam", False)):
            info = dict(texts=[f"One-Click Manufacturing Export a ZIP archive based on {job}."],
                        checks=[dict(name="Upload to Fusion", on=upload)] if upload is not None else [],
                        buttons=["OK"], radios=[], edits=[])
            with self.subTest(job=job, upload=upload), patch.object(dialogs, "read", return_value=info), \
                    patch.object(dialogs, "act") as act:
                seen = dialogs.handle(win, forms=[dialogs.FORM_CAM_EXPORT])
                self.assertIsNone(seen.answer)
                self.assertFalse(seen.expected)
                act.assert_not_called()

    def test_dialog_read_timeout_reports_error_without_acting(self):
        window = dialogs.Window(1, "CAM Export File List", "Qt683QWindowIcon")
        with patch.object(dialogs, "_ps", side_effect=TimeoutError("UI timeout")), patch.object(dialogs, "act") as act:
            seen = dialogs.handle(window, forms=[dialogs.FORM_CAM_EXPORT])
            self.assertEqual(seen.kind, "unknown")
            self.assertIn("UI timeout", seen.text)
            act.assert_not_called()

    def test_existing_native_check_notification_is_not_completion(self):
        window = dialogs.Window(2, "Fusion360", "QtToolSaveBits")
        info = dict(addin_version="0.15.1", protocol=1, pid=12, token="test", port=1)
        for command in ("ERC;", "DRC;"):
            bridge = Bridge(keep_focus=False)
            sock = Mock()
            sock.recv.return_value = b'{"ok":true,"result":{"raw":""}}\n'
            with (self.subTest(command=command), patch.object(bridge, "transport", return_value="addin"),
                  patch.object(bridge, "_info", return_value=info), patch("time.sleep"),
                  patch.object(dialogs, "supported", return_value=True), patch.object(dialogs, "windows", return_value=[window]),
                  patch.object(dialogs, "read", return_value=dict(texts=["0 errors"])),
                  patch("socket.create_connection", return_value=nullcontext(sock))):
                self.assertNotIn("messages", bridge._call("run", {"commands": command}))

    def test_library_update_preserves_toast_evidence_from_the_watchdog(self):
        from fusion_mcp.bridge import Bridge
        bridge = Bridge(keep_focus=False)
        text = "1 error(s) The Update command can only be used in the base assembly variant!"
        with patch.object(bridge, "_new_toasts", return_value=[text]):
            result = bridge._finish({"ok": True, "result": {}}, "update_libraries", True, 12)
        self.assertEqual(result["messages"], [text])

    def test_network_paths_rejected_before_filesystem_access(self):
        with (patch.object(Path, "exists", side_effect=AssertionError("remote stat")),
              patch.object(Path, "read_bytes", side_effect=AssertionError("remote read"))):
            with self.assertRaisesRegex(ValueError, "local"):
                cam.export(Session(), self.preset, "//example.invalid/share/board.zip", "A")
            with self.assertRaisesRegex(ValueError, "local"):
                cam.inspect("//example.invalid/share/job.cam", None)

    def test_late_cam_result_is_discarded_after_timeout(self):
        addin = load_addin()
        addin._token = "test"
        addin.WORK_DIR = str(self.folder)
        addin._app = Mock()
        finished = threading.Event()
        started = threading.Event()
        archive = self.folder / "cam-example.zip"

        def export(_):
            started.set()
            if not finished.wait(5):
                raise RuntimeError("No timeout reply")
            self.write_zip(archive)
            return {"path": str(archive), "document_id": "A"}

        def dispatch(_, jid):
            worker = threading.Thread(target=addin._Handler().notify, args=(SimpleNamespace(additionalInfo=jid),))
            worker.start()
            self.assertTrue(started.wait(5))
            workers.append(worker)

        workers = []
        addin._app.fireCustomEvent.side_effect = dispatch
        addin.OPS["export_gerbers"] = export
        conn = Mock()
        conn.recv.return_value = b'{"token":"test","op":"export_gerbers","timeout":0.01}\n'
        addin._serve_conn(conn)
        finished.set()
        self.assertEqual(json.loads(conn.sendall.call_args.args[0])["error"]["code"], "timeout")
        workers[0].join(5)
        self.assertFalse(workers[0].is_alive())
        self.assertFalse(archive.exists())
        self.assertFalse(addin._jobs)

    def test_cam_prompt_only_confirms_the_staged_preset_with_upload_off(self):
        win = dialogs.Window(1, "CAM Export File List", "Qt683QWindowIcon")
        for job, upload, button in (("job.cam", False, "OK"), ("other.cam", False, "Cancel"),
                                    ("job.cam", True, "Cancel"), ("job.cam", None, "Cancel")):
            info = {"texts": ["One-Click Manufacturing Export", "Fusion will create a ZIP archive containing files:",
                              f"These outputs will be generated based on {job}."],
                    "checks": [{"name": "Upload to Fusion", "on": upload}] if upload is not None else [],
                    "buttons": ["OK", "Cancel", "Update Active CAM Job"], "radios": [], "edits": [], "others": 1}
            with (self.subTest(job=job, upload=upload), patch.object(dialogs, "read", return_value=info),
                  patch.object(dialogs, "act", return_value="press:OK") as act):
                seen = dialogs.handle(win, forms=[dialogs.FORM_CAM_EXPORT])
                self.assertEqual(seen.expected, button == "OK")
                if button == "OK":
                    act.assert_called_once_with(win, [{"do": "press", "target": button, "unchecked": "Upload to Fusion"}],
                                                strict=True)
                else:
                    act.assert_called_once_with(win, [{"do": "press", "target": button}])

    def test_native_command_is_fixed_local_and_document_bound(self):
        addin = load_addin()
        addin._app = app = Mock()
        app.activeDocument.objectType = "adsk::electron::BoardDocument"
        app.activeProduct.objectType = "adsk::electron::Board"
        addin._ui = Mock(activeCommand="SelectCommand")
        addin.WORK_DIR = str(self.folder)
        args = {"job": self.job, "expected_document_id": addin._document_id(app.activeDocument)}
        op = addin.OPS["export_gerbers"]
        with self.assertRaisesRegex(addin.BridgeError, "document changed"):
            op(dict(args, expected_document_id="other"))
        for value in ("../out", "C:/outside", "%P"):
            with self.subTest(value=value), self.assertRaises(addin.BridgeError):
                self.job["outputs"][0]["filename_prefix"] = value
                op(args)
        self.job["outputs"][0]["filename_prefix"] = "gerber"
        app.executeTextCommand.assert_not_called()
        app.executeTextCommand.return_value = ""
        with self.assertRaisesRegex(addin.BridgeError, "new CAM ZIP"):
            op(args)

        def process(command):
            match = re.fullmatch(r"Electron.run MANUFACTURING EXPORT '([^']+\.zip)' '([^']+\.cam)';", command)
            self.assertEqual(json.loads(Path(match[2]).read_text()), self.job)
            self.assertFalse(Path(match[1]).exists())
            self.write_zip(Path(match[1]))
            return ""

        app.executeTextCommand.side_effect = process
        result = op(args)
        self.assertTrue(Path(result["path"]).exists())
        self.assertEqual(result["document_id"], args["expected_document_id"])

    def write_zip(self, path, missing=False, *, drill="drill_1_64.xln", artwork="X0Y0D03*", hit="X2Y1"):
        with ZipFile(path, "w") as archive:
            for row in self.job["outputs"][0]["outputs"]:
                archive.writestr(row["filename_format"].replace("%PREFIX", "gerber"),
                                 f"%FSLAX34Y34*%\n%MOMM*%\n%ADD10C,0.1*%\nD10*\n{artwork}\nM02*\n")
            if not missing:
                archive.writestr("drills/" + drill, f"M48\nMETRIC\nT1C0.3\n%\nT1\n{hit}\nM30\n")

    def test_publish_requires_fresh_complete_zip_and_unchanged_board(self):
        session = Session()
        session.bridge = Mock()
        session.bridge.lock.hold.return_value = nullcontext()
        session.context = Mock(return_value={"active_editor": "board", "active_document": {"document_id": "A"}})
        session.export = Mock(return_value=self.board.read_bytes())
        temp = self.folder / "native.zip"
        session.bridge.call.return_value = {"path": str(temp), "document_id": "A"}

        def export():
            return cam.export(session, self.preset, self.target, "A")

        with self.assertRaisesRegex(ValueError, "document_id"):
            cam.export(session, self.preset, self.target, "B")
        self.preset.write_text(json.dumps(dict(self.job, units="unsupported")))
        self.assertFalse(export()["ok"])
        self.preset.write_text(json.dumps(self.job))
        session.bridge.call.assert_not_called()
        temp.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "valid CAM ZIP"):
            export()
        self.write_zip(temp, missing=True)
        with self.assertRaisesRegex(ValueError, "missing preset output"):
            export()
        self.write_zip(temp)
        session.export.side_effect = [self.board.read_bytes(), b"changed"]
        with self.assertRaisesRegex(ValueError, "Board changed"):
            export()
        self.assertFalse(temp.exists())
        self.assertFalse(self.target.exists())
        session.export.side_effect = None
        session.bridge.call.return_value["success"] = False
        self.write_zip(temp)
        with self.assertRaisesRegex(ValueError, "confirm CAM export"):
            export()
        self.assertFalse(self.target.exists())
        del session.bridge.call.return_value["success"]
        self.write_zip(temp)
        digest = hashlib.sha256(temp.read_bytes()).hexdigest()
        with patch.object(server, "session", session):
            result = server.export_gerbers(str(self.preset), str(self.target), "A")
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(hashlib.sha256(self.target.read_bytes()).hexdigest(), digest)
        with self.assertRaisesRegex(ValueError, "new .zip"):
            export()

    def test_native_snapshot_binds_saved_revision_and_checks_generated_drill_positions(self):
        from test_offline import GerberCheckTest
        root = ET.parse(self.board).getroot()
        board = root.find('.//board')
        ET.SubElement(ET.SubElement(board, 'variantdefs'), 'variantdef', name='SCREWLESS', current='yes')
        connector = ET.SubElement(board.find('.//packages'), 'package', name='CONNECTOR')
        for i in range(8):
            ET.SubElement(connector, 'pad', name=str(i+1), x=str(2*i), y='0', drill='.6',
                          shape='slot', slotLength='1.4', diameter='1', rot='R90')
        element = ET.SubElement(board.find('elements'), 'element', library='TESTLIB', package='CONNECTOR',
                                name='J1', x='2', y='8.8')
        ET.SubElement(element, 'variant', name='SCREWLESS', populate='no')
        for i in range(267):
            ET.SubElement(board.find('plain'), 'hole', drill='.2',
                          x=str(.5 + i % 36 * .54), y=str(.35 + i // 36 * .5))
        legacy = ET.SubElement(connector, 'polygon', layer='31', width='0')
        corners = [('0', '0'), ('0.45', '0'), ('0.45', '.2'), ('0', '.2')]
        for x, y in corners:
            ET.SubElement(legacy, 'vertex', x=x, y=y)
        live = ET.tostring(root)
        connector.remove(legacy)
        window = ET.SubElement(connector, 'polygonshape', layer='31')
        for tag, points in [('polygonoutlineobjects', corners), ('polygonoutlinesegments', corners + corners[:1])]:
            group = ET.SubElement(window, tag)
            for x, y in points:
                ET.SubElement(group, 'vertex', x=x, y=y)
        report = cam.inspect(self.preset, root)[1]
        self.assertEqual(report['drill_spans'][0]['holes'], 268)
        self.assertEqual(report['plated_slots'], 8)
        signal = root.find('.//signal')
        stitch = ET.SubElement(signal, 'viastitch')
        ET.SubElement(ET.SubElement(stitch, 'template'), 'via', drill='.2', extent='1-16')
        positions = ET.SubElement(stitch, 'vias')
        for i in range(56):
            ET.SubElement(positions, 'pos', x=str(2 + i % 14), y=str(6 + .5 * (i // 14)))
        path = self.folder / 'reviewed.fbrd'
        def save():
            with ZipFile(path, 'w') as archive:
                archive.writestr('manifest.dat', 'synthetic')
                archive.writestr('Board/electron.BlobParts/ExtFile.test.brd', ET.tostring(root))
            return hashlib.sha256(path.read_bytes()).hexdigest()
        identity = dict(project_id='project', data_file_id='pcb', version=48)
        pin = dict(identity, path=str(path), sha256=save(), variant='SCREWLESS')
        doc = dict(identity, document_id='A', kind='board', modified=False, saved=True,
                   modified_epoch=int(path.stat().st_mtime) - 5)
        context = dict(active_editor='board', active_document=doc)
        session = Session(Mock())
        session.bridge.lock.hold.return_value = nullcontext()
        session.context = Mock(return_value=context)
        session.export = Mock(return_value=live)
        artwork = self.folder / 'files'
        artwork.mkdir()
        fixture = GerberCheckTest()
        fixture._cam(root, artwork)
        drill = artwork / 'drill_1_16.xln'
        cuts = ''.join(f'X{x}Y8.4G85X{x}Y9.2\n' for x in range(2, 17, 2))
        drill.write_text(drill.read_text().replace('%', 'T3C0.6\n%').replace('M30', f'T3\n{cuts}M30'))
        for side in ('top_l1', 'bottom_l2'):
            copper = artwork / f'copper_{side}.gbr'
            strokes = ''.join(fixture._coord(x, 8.4, 2) + fixture._coord(x, 9.2, 1) for x in range(2, 17, 2))
            copper.write_text(fixture._header.replace('C,0.1', 'C,1.0') + strokes + 'M02*\n')
        for row in self.job['outputs'][0]['outputs']:
            row['filename_format'] = row['filename_format'].replace('paste_', 'solderpaste_').replace(
                'copper_top', 'copper_top_l1').replace('copper_bottom', 'copper_bottom_l2')
        self.job['outputs'][0]['format_specifier'] = dict(integer=4, decimal=6)
        self.preset.write_text(json.dumps(self.job))
        temp = self.folder / 'native.zip'
        def dispatch(op, args, **kw):
            self.assertEqual(args['expected_document_id'], 'A')
            if op == 'run_bundled_ulp':
                return {'editor': 'board', 'document_id': 'A', 'data': {'editor': 'board', 'complete': True,
                                                                        'variant': 'SCREWLESS'}}
            self.assertEqual(op, 'export_gerbers')
            with ZipFile(temp, 'w') as archive:
                for file in artwork.iterdir():
                    archive.write(file, file.name)
            return dict(document_id='A', path=str(temp))
        session.bridge.call.side_effect = dispatch
        def export(**changes):
            return cam.export(session, self.preset, self.target, 'A', native_snapshot=pin | changes)
        for change in [dict(version=47), dict(project_id='wrong'), dict(data_file_id='wrong'),
                       dict(sha256='1'*64), dict(variant='other')]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                export(**change)
        for change in [dict(modified=True), dict(saved=False), dict(modified_epoch=doc['modified_epoch'] + 50)]:
            with patch.dict(doc, change), self.assertRaises(ValueError):
                export()
        for previous, replacement in [(b'x2="11"', b'x2="12"'), (b'dx="0.6"', b'dx="0.8"'),
                                      (b'x="0.45"', b'x="0.47"'),
                                      (b'populate="no"', b'populate="yes"'), (b'slotLength="1.4"', b'slotLength="1.7"'),
                                      (b'</signal>', b'<polygon layer="1"><vertex x="1" y="1"/><vertex x="2" y="1"/>'
                                                     b'<vertex x="2" y="2"/></polygon></signal>'),
                                      (b'x="11.3"', b'x="11.4"'), (b'x="5"', b'x="6"')]:
            session.export.return_value = live.replace(previous, replacement)
            with self.assertRaisesRegex(ValueError, 'geometry'):
                export()
        session.export.return_value = live
        self.assertFalse(any(c.args[0] == 'export_gerbers' for c in session.bridge.call.call_args_list))
        for offset in ('1', '2.020'):
            positions[0].set('x', offset)
            with self.assertRaisesRegex(ValueError, 'holes missing'):
                export(sha256=save())
        self.assertFalse(temp.exists())
        self.assertFalse(self.target.exists())
        positions[0].set('x', '2')
        pin.update(sha256=save())
        session.context.side_effect = [context, dict(context, active_document=dict(doc, version=49))]
        with self.assertRaisesRegex(ValueError, 'revision'):
            export()
        self.assertFalse(self.target.exists())
        session.context.side_effect = None
        result = export()
        self.assertEqual(result['verification']['design_counts']['vias'], 57)
        self.assertIn('324 of 324', result['verification']['drills_matched'])
        self.assertIn('8 of 8', result['verification']['slots_matched'])
        self.assertEqual(result['native_snapshot'], pin)
        with self.assertRaisesRegex(ValueError, 'new .zip'):
            export()
