"""Hardened Agent Client Protocol (ACP) JSON-RPC 2.0 over NDJSON stdio client."""

from __future__ import annotations

import json
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Callable

import project_usage
from acp_permissions import AcpPermissionBroker, CREDENTIAL_BASENAMES, resolve_confined_path
from project_supervisor import ProjectError

MAX_FRAME_BYTES = 1024 * 1024
MAX_FILE_READ_BYTES = 2 * 1024 * 1024


def _confined_relative_segments(root: str, requested: str, *, write: bool) -> list[str]:
    resolved = resolve_confined_path(root, requested, write=write)
    canonical_root = os.path.realpath(root, strict=True)
    if str(resolved) == canonical_root:
        raise ProjectError("acp_path_forbidden")
    rel = os.path.relpath(resolved, canonical_root)
    segments = [part for part in rel.split(os.sep) if part]
    if not segments or any(s in ("", ".", "..") for s in segments):
        raise ProjectError("acp_path_forbidden")
    if segments[-1] in CREDENTIAL_BASENAMES:
        raise ProjectError("acp_path_forbidden")
    if write and ".git" in segments:
        raise ProjectError("acp_path_forbidden")
    return segments


def _with_pinned_parent(root: str, requested: str, *, write: bool, action):
    """Walk directory hierarchy using O_DIRECTORY | O_NOFOLLOW to pin final parent `dir_fd`."""
    segments = _confined_relative_segments(root, requested, write=write)
    canonical_root = os.path.realpath(root, strict=True)
    current_fd = os.open(canonical_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for seg in segments[:-1]:
            try:
                next_fd = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  dir_fd=current_fd)
            except FileNotFoundError:
                if not write:
                    raise
                try:
                    os.mkdir(seg, mode=0o755, dir_fd=current_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                      dir_fd=current_fd)
                except OSError:
                    raise ProjectError("acp_path_forbidden") from None
            except OSError:
                raise ProjectError("acp_path_forbidden") from None
            os.close(current_fd)
            current_fd = next_fd
        return action(current_fd, segments[-1])
    finally:
        try:
            os.close(current_fd)
        except OSError:
            pass


def _extract_update_text(update: dict) -> str:
    content = update.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
        return content["text"]
    if isinstance(content, list):
        parts = [part["text"] for part in content
                 if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]
        return "".join(parts)
    return ""


def _manifest_version() -> str:
    try:
        data = json.loads((Path(__file__).resolve().parent / "manifest.json").read_text(encoding="utf-8"))
        ver = str(data.get("version") or "").strip()
        if ver:
            return ver
    except OSError:
        pass
    except ValueError:
        pass
    return "0.0.0"


class AcpClientSession:
    """Runs `initialize` -> `session/new` -> `session/prompt` over an interactive SupervisedProcess."""

    def __init__(self, *, process, effective_cwd: str, broker: AcpPermissionBroker,
                 extra_paths: tuple[str, ...] | list[str] = (),
                 protocol_version: int = 1, client_name: str = "ai-agents-map",
                 client_version: str | None = None, fallback_model: str | None = None,
                 on_output: Callable[[str], None] | None = None,
                 on_usage: Callable[[dict], None] | None = None,
                 on_prompt_sent: Callable[[], None] | None = None):
        self.process = process
        self.effective_cwd = effective_cwd
        self.extra_paths = tuple(p for p in (extra_paths or ()) if isinstance(p, str) and p.strip())
        self.broker = broker
        self.protocol_version = protocol_version
        self.client_name = client_name
        self.client_version = client_version or _manifest_version()
        self.fallback_model = fallback_model
        self.on_output = on_output
        self.on_usage = on_usage
        self.on_prompt_sent = on_prompt_sent

        self._lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, dict] = {}
        self._session_id: str | None = None
        self._session_ready = False
        self._cancelling = False
        self._closed = False

    def _send_raw(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        if not self.process.write_stdin(line):
            raise ProjectError("acp_connection_closed")

    def _request(self, method: str, params: dict | None = None, *, deadline: float) -> object:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProjectError("project_timeout")
        with self._lock:
            if self._closed:
                raise ProjectError("acp_connection_closed")
            req_id = self._next_id
            self._next_id += 1
            waiter = {"event": threading.Event(), "result": None, "error": None}
            self._pending[req_id] = waiter
        self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, **({"params": params} if params is not None else {})})
        while not waiter["event"].is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                with self._lock:
                    self._pending.pop(req_id, None)
                raise ProjectError("project_timeout")
            waiter["event"].wait(min(left, 0.2))
        if waiter["error"] is not None:
            raise waiter["error"]
        return waiter["result"]

    def _reply_result(self, req_id, result) -> None:
        if self._closed:
            return
        try:
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": result})
        except ProjectError as error:
            if error.code != "acp_connection_closed":
                raise

    def _reply_error(self, req_id, code: int, message: str) -> None:
        if self._closed:
            return
        try:
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})
        except ProjectError as error:
            if error.code != "acp_connection_closed":
                raise

    def _confined_root(self, requested: str, *, write: bool) -> str:
        for root in (self.effective_cwd, *self.extra_paths):
            try:
                resolve_confined_path(root, requested, write=write)
                return root
            except ProjectError:
                continue
        raise ProjectError("acp_path_forbidden")

    def _read_confined_text_file(self, requested: str) -> str:
        uid = os.getuid()

        def do_read(parent_fd: int, leaf: str) -> str:
            try:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent_fd)
            except FileNotFoundError:
                raise FileNotFoundError(requested) from None
            except OSError:
                raise ProjectError("acp_path_forbidden") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != uid:
                    raise ProjectError("acp_path_forbidden")
                if st.st_size > MAX_FILE_READ_BYTES:
                    raise OSError("File exceeds size limit")
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    data = handle.read(MAX_FILE_READ_BYTES + 1)
                if len(data) > MAX_FILE_READ_BYTES:
                    raise OSError("File exceeds size limit")
                return data.decode("utf-8", "replace")
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

        return _with_pinned_parent(self._confined_root(requested, write=False), requested, write=False, action=do_read)

    def _write_confined_text_file(self, requested: str, content: str) -> None:
        raw_bytes = content.encode("utf-8")
        if len(raw_bytes) > MAX_FILE_READ_BYTES:
            raise OSError("Content exceeds size limit")
        uid = os.getuid()

        def do_write(parent_fd: int, leaf: str) -> None:
            try:
                existing = os.lstat(leaf, dir_fd=parent_fd)
            except FileNotFoundError:
                existing = None
            except OSError:
                raise ProjectError("acp_path_forbidden") from None
            if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1 or existing.st_uid != uid):
                raise ProjectError("acp_path_forbidden")

            tmp = f".maprisma-acp-{secrets.token_hex(8)}"
            tmp_fd = None
            created = False
            replaced = False
            try:
                tmp_fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=parent_fd)
                created = True
                if existing is not None:
                    try:
                        os.fchmod(tmp_fd, stat.S_IMODE(existing.st_mode))
                    except OSError:
                        pass
                view = memoryview(raw_bytes)
                while view:
                    view = view[os.write(tmp_fd, view):]
                os.fsync(tmp_fd)
                os.close(tmp_fd)
                tmp_fd = None
                try:
                    before = os.lstat(leaf, dir_fd=parent_fd)
                except FileNotFoundError:
                    before = None
                if before is not None and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != uid):
                    raise ProjectError("acp_path_forbidden")
                os.replace(tmp, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                replaced = True
                try:
                    os.fsync(parent_fd)
                except OSError:
                    pass
            finally:
                if tmp_fd is not None:
                    try:
                        os.close(tmp_fd)
                    except OSError:
                        pass
                if created and not replaced:
                    try:
                        os.unlink(tmp, dir_fd=parent_fd)
                    except OSError:
                        pass

        _with_pinned_parent(self._confined_root(requested, write=True), requested, write=True, action=do_write)

    def _fail_all(self, error: Exception) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
        for waiter in pending:
            if waiter["error"] is None:
                waiter["error"] = error
            waiter["event"].set()

    def _handle_frame(self, line: str) -> None:
        if not line.strip():
            return
        try:
            msg = json.loads(line)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return

        # Inbound response to our outbound request
        if "id" in msg and "method" not in msg:
            req_id = msg["id"]
            if type(req_id) is int:
                with self._lock:
                    waiter = self._pending.pop(req_id, None)
                if waiter is not None:
                    if isinstance(msg.get("error"), dict):
                        err = msg["error"]
                        waiter["error"] = ProjectError(
                            "project_agent_failed",
                            str(err.get("message") or err.get("code") or "ACP request failed"),
                        )
                    else:
                        waiter["result"] = msg.get("result")
                    waiter["event"].set()
            return

        method = msg.get("method")
        if not isinstance(method, str):
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notification
        if "id" not in msg:
            if method == "session/update":
                update = params.get("update") if isinstance(params.get("update"), dict) else params
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk" and self.on_output is not None:
                    text = _extract_update_text(update)
                    if text:
                        self.on_output(text)
                usage = project_usage.usage_from_event(update, fallback_model=self.fallback_model)
                if usage is not None and self.on_usage is not None:
                    self.on_usage(usage)
            return

        raw_id = msg["id"]
        if not ((type(raw_id) is int) or (isinstance(raw_id, str) and bool(raw_id))):
            # Reject invalid request ID (None, bool, etc.) cleanly per JSON-RPC 2.0
            self._fail_all(ProjectError("acp_protocol_error", "Invalid ACP request id"))
            self.cancel()
            return

        try:
            if method in ("session/request_permission", "fs/read_text_file", "fs/write_text_file"):
                if not self._session_ready or self._cancelling:
                    self._reply_error(raw_id, -32600, "ACP session is not active")
                    return
                req_sid = params.get("sessionId")
                if req_sid is not None and (not isinstance(req_sid, str) or req_sid != self._session_id):
                    self._reply_error(raw_id, -32602, "sessionId mismatch")
                    return
            if method == "session/request_permission":
                outcome = self.broker.evaluate(params)
                self._reply_result(raw_id, outcome["response"])
                return
            if method == "fs/read_text_file":
                path = params.get("path")
                if not isinstance(path, str):
                    self._reply_error(raw_id, -32602, "path must be a string")
                    return
                self._reply_result(raw_id, {"content": self._read_confined_text_file(path)})
                return
            if method == "fs/write_text_file":
                if not self.broker.can_edit_in_project:
                    self._reply_error(raw_id, -32001, "Write denied by read-only policy")
                    return
                path = params.get("path")
                content = params.get("content")
                if not isinstance(path, str) or not isinstance(content, str):
                    self._reply_error(raw_id, -32602, "path and content must be strings")
                    return
                self._write_confined_text_file(path, content)
                self._reply_result(raw_id, {})
                return
            self._reply_error(raw_id, -32601, f"Method not supported: {method}")
        except ProjectError as error:
            self._reply_error(raw_id, -32001, str(error) or error.code)
        except OSError as error:
            self._reply_error(raw_id, -32001, str(error))
        except Exception as error:
            self._reply_error(raw_id, -32000, str(error))

    def _pump_reader(self) -> None:
        buf = bytearray()
        perm_thread: threading.Thread | None = None

        def dispatch(line: str) -> None:
            nonlocal perm_thread
            if not line.strip():
                return
            try:
                peek = json.loads(line)
            except ValueError:
                return
            method = peek.get("method") if isinstance(peek, dict) else None
            if "id" in (peek if isinstance(peek, dict) else {}) and method == "session/request_permission":
                if perm_thread is not None and perm_thread.is_alive():
                    raw_id = peek.get("id")
                    if (type(raw_id) is int) or (isinstance(raw_id, str) and bool(raw_id)):
                        self._reply_error(raw_id, -32000, "Another permission request is already active")
                    return
                perm_thread = threading.Thread(target=self._handle_frame, args=(line,), daemon=True)
                perm_thread.start()
            else:
                self._handle_frame(line)

        try:
            for chunk in self.process.output():
                if self._closed:
                    return
                encoded = chunk.encode("utf-8", "replace")
                for b in encoded:
                    if b == 10:
                        line = bytes(buf).decode("utf-8", "replace")
                        buf.clear()
                        dispatch(line)
                    else:
                        if len(buf) >= MAX_FRAME_BYTES:
                            buf.clear()
                            self._fail_all(ProjectError("acp_frame_too_large"))
                            self.cancel()
                            return
                        buf.append(b)
            if buf and not self._closed:
                line = bytes(buf).decode("utf-8", "replace")
                buf.clear()
                dispatch(line)
        except Exception as error:
            self._fail_all(error)
        finally:
            if not self._cancelling:
                self._fail_all(ProjectError("acp_connection_closed"))

    def run(self, prompt: str, *, timeout: float = 1800.0, handshake_cap: float = 30.0) -> int:
        if self.protocol_version != 1:
            self.process.stop()
            raise ProjectError("acp_unsupported_protocol")
        deadline = time.monotonic() + max(1.0, float(timeout))
        handshake_deadline = min(deadline, time.monotonic() + handshake_cap)
        reader = threading.Thread(target=self._pump_reader, daemon=True)
        reader.start()

        try:
            init_res = self._request("initialize", {
                "protocolVersion": self.protocol_version,
                "clientInfo": {"name": self.client_name, "version": self.client_version},
                "clientCapabilities": {
                    "fs": {
                        "readTextFile": True,
                        "writeTextFile": self.broker.can_edit_in_project,
                    },
                },
            }, deadline=handshake_deadline)
            if not isinstance(init_res, dict) or init_res.get("protocolVersion") != self.protocol_version:
                self.cancel()
                raise ProjectError("acp_unsupported_protocol")

            created = self._request("session/new", {
                "cwd": self.effective_cwd,
                "mcpServers": [],
            }, deadline=handshake_deadline)
            if not isinstance(created, dict) or not isinstance(created.get("sessionId"), str) or not created["sessionId"]:
                self.cancel()
                raise ProjectError("acp_invalid_session")
            self._session_id = created["sessionId"]
            self._session_ready = True

            # Send prompt and invoke on_prompt_sent only AFTER prompt frame has been written.
            with self._lock:
                if self._closed:
                    raise ProjectError("acp_connection_closed")
                prompt_id = self._next_id
                self._next_id += 1
                prompt_waiter = {"event": threading.Event(), "result": None, "error": None}
                self._pending[prompt_id] = prompt_waiter
            self._send_raw({
                "jsonrpc": "2.0",
                "id": prompt_id,
                "method": "session/prompt",
                "params": {
                    "sessionId": self._session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            })
            if self.on_prompt_sent is not None:
                self.on_prompt_sent()

            while not prompt_waiter["event"].is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    with self._lock:
                        self._pending.pop(prompt_id, None)
                    self.cancel()
                    raise ProjectError("project_timeout")
                prompt_waiter["event"].wait(min(left, 0.2))
            if prompt_waiter["error"] is not None:
                raise prompt_waiter["error"]
            prompt_res = prompt_waiter["result"]
            if self._cancelling:
                return -1
            if not isinstance(prompt_res, dict):
                raise ProjectError("project_agent_failed")
            usage = project_usage.usage_from_event(prompt_res, fallback_model=self.fallback_model)
            if usage is not None and self.on_usage is not None:
                self.on_usage(usage)
            stop_reason = prompt_res.get("stopReason")
            if stop_reason == "cancelled":
                return -1
            if stop_reason != "end_turn":
                raise ProjectError("project_agent_failed")
            return 0
        finally:
            self._session_ready = False
            self.broker.cancel_all()
            self.process.close_stdin()
            stop_error = None
            try:
                self.process.stop()
            except Exception as err:
                stop_error = err
            reader.join(2.0)
            if stop_error is not None:
                import sys as _sys
                if _sys.exc_info()[1] is None:
                    raise stop_error

    def cancel(self) -> None:
        if self._cancelling:
            return
        self._cancelling = True
        self._session_ready = False
        sid = self._session_id
        if sid is not None:
            try:
                self._send_raw({
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": sid},
                })
            except Exception:
                pass
        self.broker.cancel_all()
        self._fail_all(ProjectError("acp_cancelled"))
        self.process.close_stdin()
        try:
            self.process.stop()
        except Exception:
            pass
