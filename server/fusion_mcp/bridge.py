"""Client for Fusion: through Autodesk's built-in MCP server or our add-in.

Two transports run the same operations (the add-in's op functions):
- builtin: Fusion's own MCP server (127.0.0.1:27182) runs them as scripts;
  nothing to install in Fusion (see builtin.py);
- addin: the FusionElectronicsMCP add-in's token-gated socket (bridge.json).
FUSION_MCP_TRANSPORT=builtin|addin forces one; by default the add-in is used
when it is running and the built-in server otherwise. The add-in is the
reliable one: on Fusion 2705 the built-in server does not save libraries (the
call returns, nothing is written), stops answering after about a minute, and
cancels any command still open at the end of a write, so steps that need a
Fusion dialog answered cannot run through it. Those operations refuse to run
on it (NEEDS_ADDIN) instead of quietly doing nothing. The dialog watchdog and
the focus guard run here, around either transport.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import uuid

from . import dialogs
from .builtin import BuiltinClient, BuiltinError
from .fusion_lock import LOCK, FusionBusy

INFO_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                         "fusion-electronics-mcp", "bridge.json")
PROTOCOL = 1
POLL_S = 1.0   # how often to look for a blocking dialog while a call is in flight


class BridgeUnavailable(Exception):
    """Fusion or the add-in is not running / not reachable."""


class BridgeOpError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


_BUILTIN = BuiltinClient()
# operations the built-in server cannot do properly (see the module docstring)
MANAGEMENT_OPS = {'list_scripts', 'inspect_script', 'control_script', 'events', 'reload_addin'}
INSPECTION_OPS = {'selection', 'commands', 'geometry_bodies', 'geometry_clearance'}
PAIR_IMPORT_OPS = {'start_eagle_pair_import', 'eagle_pair_import_status', 'finish_eagle_pair_import'}
NEEDS_ADDIN = {"save", "new_library", "push_3d", "run_registered_ulp", "native_board_command",
               "export_gerbers"} | MANAGEMENT_OPS | INSPECTION_OPS | PAIR_IMPORT_OPS


def addin_running(info_path: str | None = None) -> bool:
    """The add-in's socket (from bridge.json) accepts a connection."""
    try:
        with open(info_path or INFO_PATH, encoding="utf-8") as f:
            port = int(json.load(f)["port"])
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except (OSError, ValueError, KeyError):
        return False


class Bridge:
    def __init__(self, info_path: str = INFO_PATH, watch_dialogs: bool = True, keep_focus: bool | None = None):
        self.info_path = info_path
        # hand keyboard focus back when Fusion grabs it (FUSION_MCP_KEEP_FOCUS=0 turns it off)
        self.keep_focus = (os.environ.get("FUSION_MCP_KEEP_FOCUS", "1") != "0") if keep_focus is None else keep_focus
        self.watch_dialogs = watch_dialogs
        self.last_dialogs: list[dict] = []
        self._toasts: dict[int, str] = {}     # toast hwnd -> last text already reported
        self.lock = LOCK                      # one server process at a time talks to Fusion
        # DRC before and after every verified write, the reply listing only new errors
        # (FUSION_MCP_DRC_AFTER_WRITES=0 turns it off); FUSION_MCP_UNDO_ON_NEW_DRC=1 also undoes
        # a write that adds copper errors
        self.drc_after_writes = os.environ.get("FUSION_MCP_DRC_AFTER_WRITES", "1") != "0"
        self.undo_on_new_drc = os.environ.get("FUSION_MCP_UNDO_ON_NEW_DRC", "0") == "1"

    def transport(self) -> str:
        mode = os.environ.get("FUSION_MCP_TRANSPORT", "auto").strip().lower()
        if mode in ("builtin", "addin"):
            return mode
        if addin_running(self.info_path):
            return "addin"
        return "builtin" if _BUILTIN.available() else "addin"

    def _info(self) -> dict:
        if self.transport() == "builtin":
            if not getattr(Bridge, "_builtin_pid", 0):
                res = self._builtin_call("ping", {}, 30.0)
                Bridge._builtin_pid = int((res.get("result") or {}).get("pid") or 0)
            return {"pid": Bridge._builtin_pid, "protocol": PROTOCOL, "transport": "builtin"}
        try:
            with open(self.info_path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            raise BridgeUnavailable(
                "The Fusion add-in is not running (no bridge.json). Start Fusion and run the "
                "FusionElectronicsMCP add-in (Utilities > Add-Ins), or turn on Fusion's built-in "
                "MCP server.") from None

    @staticmethod
    def _builtin_call(op: str, args: dict, timeout: float) -> dict:
        try:
            return _BUILTIN.call(op, args, timeout)
        except BuiltinError as ex:
            return {"ok": False, "error": {"code": ex.code, "message": ex.message}}
        except OSError as ex:          # URLError, timeouts, connection refused
            raise BridgeUnavailable(f"Fusion's built-in MCP server did not answer ({ex}). Is Fusion running?") from None

    def call(self, op: str, args: dict | None = None, timeout: float = 60.0,
             answers: list[tuple[str, str]] | None = None, forms: list[dict] | None = None) -> dict:
        """Run one op while holding the lock every server process shares (see fusion_lock)."""
        try:
            with self.lock.hold(op):
                return self._call(op, args, timeout, answers, forms)
        except FusionBusy as ex:
            raise BridgeUnavailable(str(ex)) from None

    def require_cam_idle(self, pid: int | None = None):
        if pid is None:
            if self.transport() != "addin":
                raise BridgeOpError("needs_addin", "CAM export requires the Fusion Electronics add-in")
            pid = int(self._info().get("pid") or 0)
        if pid and any(w.title in ("CAM Processor", "CAM Export File List") for w in dialogs.windows(pid)):
            raise BridgeOpError("fusion_busy", "Finish the open CAM dialog before exporting")

    def _call(self, op: str, args: dict | None = None, timeout: float = 60.0,
              answers: list[tuple[str, str]] | None = None, forms: list[dict] | None = None) -> dict:
        """Run one add-in op. `answers` lists (regex, button) pairs for message
        boxes the caller expects (e.g. confirming a net merge the user asked
        for); `forms` lists form answers (see dialogs.FORM_*). Any other
        blocking window gets the safe answer. For `run`/`run_script`, new
        Fusion notification toasts (its only error channel) are returned under
        "messages"."""
        mode = self.transport()
        if mode == 'builtin' and op in INSPECTION_OPS:
            raise BridgeOpError('needs_addin', 'Selection, command and geometry inspection requires add-in 0.14.15+')
        if mode == 'builtin' and op in MANAGEMENT_OPS:
            raise BridgeOpError('needs_addin', 'Lifecycle management requires the running add-in 0.14.14+')
        if mode == 'builtin' and op == 'run_registered_ulp':
            raise BridgeOpError('needs_addin', 'Registered ULPs require add-in 0.14.13+ for stable document identity')
        if mode == "builtin" and op in NEEDS_ADDIN:
            raise BridgeOpError("needs_addin",
                                f"'{op}' needs the FusionElectronicsMCP add-in: Fusion's built-in MCP server "
                                "does not do it reliably (library saves are silently dropped; Fusion's dialogs "
                                "are cancelled). Install it with `fusion-electronics-mcp install-addin` and run it "
                                "from Utilities > Add-Ins.")
        info = self._info()
        needs_binding = (op in {"close_design", "close_library"}
                         or (op in {"pours", "update_libraries", "elements3d", "create_package3d", "lib_device3d"}
                             and (args or {}).get("expected_document_id"))
                         or (op in {"export", "layers", "design_rules"} and (args or {}).get("target_document_id")))
        if mode == "addin" and needs_binding and info.get("document_binding") != 1:
            raise BridgeOpError("needs_addin", "Install and reload the add-in with exact document binding")
        guarded = ((op == "context" and (args or {}).get("target_editor"))
                   or (op in {"activate", "export", "errors", "layers", "violation_mode", "design_rules", "save", "run", "run_script"}
                       and (args or {}).get("expected_document_id")))
        guarded_close = op == "close_design" and "expected_document_ids" in (args or {})
        guarded = guarded or guarded_close
        if mode == "addin" and guarded:
            try:
                version = tuple(int(part) for part in info.get("addin_version", "").split("."))
            except ValueError:
                version = ()
            minimum = (0, 14, 27) if op == "run_script" or guarded_close else (0, 14, 26)
            if version < minimum:
                required = ".".join(map(str, minimum))
                raise BridgeOpError("needs_addin", f"Document-bound CAD operations require add-in {required}+; install and reload it first")
        if mode == "addin" and op in ("native_board_command", "export_gerbers"):
            try:
                version = tuple(int(part) for part in info.get("addin_version", "").split("."))
            except ValueError:
                version = ()
            minimum = (0, 14, 25) if (args or {}).get("action") == "apply_via_stitching" else (0, 14, 24)
            if op == "export_gerbers":
                minimum = (0, 15, 1)
            if version < minimum:
                required = ".".join(map(str, minimum))
                raise BridgeOpError("needs_addin", f"Native PCB commands require add-in {required}+; install and reload it first")
        if mode == 'addin' and op in PAIR_IMPORT_OPS:
            try:
                version = tuple(int(part) for part in info.get('addin_version','').split('.'))
            except ValueError:
                version = ()
            required = {"eagle_pair_import_status": (0, 14, 21),
                        "start_eagle_pair_import": (0, 14, 26)}.get(op, (0, 14, 23))
            patched_finish = False
            if (version == (0,14,22) and op == 'finish_eagle_pair_import'
                    and re.fullmatch('[a-f0-9]{32}', (args or {}).get('request_id', ''))):
                ticket = self._call('eagle_pair_import_status', args, timeout=10)
                patched_finish = (ticket.get('request_id') == args['request_id']
                    and ticket.get('session_id') == info.get('event_session_id')
                    and ticket.get('completion_patch_verified') is True
                    and isinstance(ticket.get('completion_patch_sha256'), str)
                    and re.fullmatch('[a-f0-9]{64}', ticket['completion_patch_sha256']) is not None
                    and self._info() == info)
            if version < required and not patched_finish:
                minimum = ".".join(map(str, required))
                raise BridgeOpError('needs_addin', f"'{op}' requires add-in {minimum}+; install and reload it first")
        if mode == 'addin' and op in ('new_library', 'list_designs'):
            try:
                version = tuple(int(part) for part in info.get('addin_version', '').split('.'))
            except ValueError:
                version = ()
            if version < (0, 14, 18):
                raise BridgeOpError('needs_addin', 'Library creation and paginated listing require add-in 0.14.18+; install and reload it first')
        if op in ('geometry_bodies', 'geometry_clearance'):
            try:
                version = tuple(int(part) for part in info.get('addin_version', '').split('.'))
            except ValueError:
                version = ()
            if version < (0, 14, 16):
                raise BridgeOpError('needs_addin', 'Inventory-bound geometry inspection requires add-in 0.14.16+; install and reload it first')
        if info.get("protocol") != PROTOCOL:
            raise BridgeUnavailable(f"add-in protocol {info.get('protocol')} != server protocol {PROTOCOL}; "
                                    "update the add-in")
        self.last_dialogs = []
        pid = int(info.get("pid") or 0)
        if op == "export_gerbers":
            self.require_cam_idle(pid)
        unmanaged_ui = ((op == 'run_registered_ulp' and bool((args or {}).get('legacy_source_sha256')))
                        or op in MANAGEMENT_OPS or op in INSPECTION_OPS or op in PAIR_IMPORT_OPS
                        or op in ('native_board_command', 'ping'))
        watch = self.watch_dialogs and not unmanaged_ui and dialogs.supported() and pid
        if watch and (op == "update_libraries" or
                      op == "run" and (args or {}).get("commands", "").strip().upper() in ("DRC;", "ERC;")):
            # A visible notification may belong to the previous check, even on a
            # new bridge client. Only new or changed text is completion evidence.
            self._toasts = {w.hwnd: dialogs._text(dialogs.read(w)) for w in dialogs.windows(pid) if w.is_toast}
        deadline = time.monotonic() + timeout + 20
        prev_fg = dialogs.foreground() if (self.keep_focus and pid and not unmanaged_ui) else 0
        if prev_fg and dialogs.window_pid(prev_fg) == pid:
            prev_fg = 0                      # the person is in Fusion already: leave focus alone
        guard = {"on": bool(prev_fg), "returned": False, "dialogs": 0}

        def keep_focus():
            if not guard["on"]:
                return
            fg = dialogs.foreground()
            if not fg or fg == prev_fg or dialogs.window_pid(fg) != pid:
                return
            if guard["returned"] and len(self.last_dialogs) == guard["dialogs"]:
                guard["on"] = False          # Fusion came back with no new dialog: the person chose it
                return
            if dialogs.give_back_focus(prev_fg, pid):
                guard["returned"], guard["dialogs"] = True, len(self.last_dialogs)
        if mode == "builtin":
            box: dict = {"done": False, "pinned": False}
            handoff = threading.Lock()

            def work():
                try:
                    box["res"] = self._builtin_call(op, args or {}, timeout + 20)
                except BaseException as ex:          # surfaced on this thread
                    box["exc"] = ex
                finally:
                    with handoff:
                        box["done"] = True
                        if box["pinned"]:            # the caller gave up: the lock was left to us
                            self.lock.unpin()
            th = threading.Thread(target=work, daemon=True)
            th.start()
            started = time.monotonic()
            try:
                while th.is_alive():
                    th.join(POLL_S)
                    if not th.is_alive():
                        break
                    if time.monotonic() > deadline:
                        # Fusion is still working on it: keep the lock held until the worker
                        # finishes, so no session sends work to a busy Fusion
                        with handoff:
                            if not box["done"] and hasattr(self.lock, "pin"):
                                box["pinned"] = self.lock.pin()
                        raise BridgeUnavailable(f"No answer from Fusion within {timeout + 20:.0f}s; "
                                                "a dialog may be open in Fusion that needs a person to close it. "
                                                "Fusion may still be running the call: the next call waits for it.")
                    if watch and time.monotonic() - started > POLL_S:
                        self._dismiss_dialogs(pid, answers or [], forms or [])
                    keep_focus()
            finally:
                keep_focus()
            if "exc" in box:
                raise box["exc"]
            return self._finish(box["res"], op, watch, pid)
        req = {"v": PROTOCOL, "id": uuid.uuid4().hex, "token": info["token"], "op": op,
               "args": args or {}, "timeout": timeout}
        try:
            with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=10) as s:
                s.sendall((json.dumps(req) + "\n").encode("utf-8"))
                s.settimeout(POLL_S)
                buf = b""
                started = time.monotonic()
                while not buf.endswith(b"\n"):
                    try:
                        chunk = s.recv(1 << 20)
                    except socket.timeout:
                        if time.monotonic() > deadline:
                            raise
                        if watch and time.monotonic() - started > POLL_S:
                            self._dismiss_dialogs(pid, answers or [], forms or [])
                        keep_focus()
                        continue
                    if not chunk:
                        break
                    buf += chunk
        except (ConnectionRefusedError, ConnectionResetError) as ex:
            raise BridgeUnavailable(
                f"Cannot reach the Fusion add-in on port {info.get('port')} (pid {info.get('pid')}): {ex}. "
                "Fusion may have closed or crashed; restart it and the FusionElectronicsMCP add-in.") from None
        except socket.timeout:
            raise BridgeUnavailable(f"No answer from Fusion within {timeout + 20:.0f}s; "
                                    "a dialog may be open in Fusion that needs a person to close it.") from None
        finally:
            keep_focus()
        if not buf:
            raise BridgeUnavailable("The Fusion add-in closed the connection without answering.")
        return self._finish(json.loads(buf.decode("utf-8")), op, watch, pid)

    def _finish(self, res: dict, op: str, watch, pid: int):
        if not res.get("ok"):
            err = res.get("error") or {}
            msg = err.get("message", "unknown error")
            if err.get("code") == "timeout" and "before Fusion started it" in msg:
                msg += (". Fusion never started this call: it is still busy with an earlier one, loading a "
                        "design, or showing a dialog (save/discard, sign-in, a newer version). Look at Fusion: "
                        "close the dialog or press Esc and wait until it responds. Calls will keep failing "
                        "this way until it does; don't retry in a loop.")
            if self.last_dialogs:
                msg += " | Fusion showed: " + "; ".join(describe(d) for d in self.last_dialogs)
            raise BridgeOpError(err.get("code", "error"), msg)
        result = res.get("result")
        if isinstance(result, dict):
            if self.last_dialogs:
                result["dialogs"] = self.last_dialogs
            if watch and op in ("run", "run_script", "update_libraries"):
                msgs = self._new_toasts(pid)
                if msgs:
                    result["messages"] = [*(result.get("messages") or []), *msgs]
        return result

    def _dismiss_dialogs(self, pid: int, answers: list[tuple[str, str]], forms: list[dict]) -> None:
        for w in dialogs.windows(pid):
            if w.is_toast or any(d.get("hwnd") == w.hwnd for d in self.last_dialogs):
                continue
            seen = dialogs.handle(w, answers, forms)
            if seen.kind in ("message_box", "form") or seen.text:
                d = seen.as_dict()
                d["hwnd"] = w.hwnd
                self.last_dialogs.append(d)

    def _new_toasts(self, pid: int) -> list[str]:
        """Text of notification toasts that appeared or changed since the last
        call. Toasts show a moment after the command returns, so look twice."""
        out: list[str] = []
        for delay in (0.3, 0.7):
            time.sleep(delay)
            for w in dialogs.windows(pid):
                if not w.is_toast:
                    continue
                text = dialogs._text(dialogs.read(w))
                if text and self._toasts.get(w.hwnd) != text:
                    self._toasts[w.hwnd] = text
                    out.append(text)
            if out:
                break
        return out


def describe(d: dict) -> str:
    ans = d.get("answer")
    what = f"{d.get('kind', 'dialog')} \"{d.get('title', '')}\""
    return (f"{what}: \"{d.get('text') or '(no text)'}\" [{'/'.join(d.get('buttons') or [])}]"
            + (f", answered {ans}" if ans else ", left open (could not answer it safely)"))
