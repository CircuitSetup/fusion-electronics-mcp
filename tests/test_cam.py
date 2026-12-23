from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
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
        self.folder = Path(tmp.name)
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

    def test_export_preserves_open_cam_dialog(self):
        bridge = Bridge()
        info = {"addin_version": "0.15.1", "protocol": 1, "pid": 12}
        with (patch.object(bridge, "transport", return_value="addin"), patch.object(bridge, "_info", return_value=info),
              patch.object(dialogs, "windows", return_value=[dialogs.Window(1, "CAM Processor", "Qt683QWindowIcon")]),
              self.assertRaisesRegex(BridgeOpError, "open CAM")):
            bridge._call("export_gerbers")

    def test_cam_prompt_only_confirms_the_staged_preset_with_upload_off(self):
        win = dialogs.Window(1, "CAM Export File List", "Qt683QWindowIcon")
        for job, upload, button in (("job.cam", False, "OK"), ("other.cam", False, "Cancel"),
                                    ("job.cam", True, "Cancel"), ("job.cam", None, "Cancel")):
            info = {"texts": ["One-Click Manufacturing Export", "Fusion will create a ZIP archive containing files:",
                              f"These outputs will be generated based on {job}."],
                    "checks": [{"name": "Upload to Fusion", "on": upload}] if upload is not None else [],
                    "buttons": ["OK", "Cancel", "Update Active CAM Job"], "radios": [], "edits": [], "others": 1}
            with (self.subTest(job=job, upload=upload), patch.object(dialogs, "read", return_value=info),
                  patch.object(dialogs, "act") as act):
                seen = dialogs.handle(win, forms=[dialogs.FORM_CAM_EXPORT])
                self.assertEqual(seen.expected, button == "OK")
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

    def write_zip(self, path, missing=False):
        with ZipFile(path, "w") as archive:
            for row in self.job["outputs"][0]["outputs"]:
                archive.writestr(row["filename_format"].replace("%PREFIX", "gerber"),
                                 "%FSLAX34Y34*%\n%MOMM*%\nX0Y0D03*\nM02*\n")
            if not missing:
                archive.writestr("drills/drill_1_64.xln", "M48\nMETRIC\nT1C0.3\n%\nT1\nX2Y1\nM30\n")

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
        self.write_zip(temp)
        digest = hashlib.sha256(temp.read_bytes()).hexdigest()
        with patch.object(server, "session", session):
            result = server.export_gerbers(str(self.preset), str(self.target), "A")
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(hashlib.sha256(self.target.read_bytes()).hexdigest(), digest)
        with self.assertRaisesRegex(ValueError, "new .zip"):
            export()
