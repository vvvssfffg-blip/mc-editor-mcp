"""
Client for connecting to the live MC_MCP_Bridge plugin running inside MC_Editor.exe.

Fixes applied:
- 64-bit safe ctypes OpenProcess/GetExitCodeProcess/CloseHandle with ERROR_ACCESS_DENIED handling
- Health-checked instance resolution (handles Windows PID reuse gracefully by falling back to next healthy instance)
- Full RFC 6455 WebSocket v13 frame loop (handles Ping/Pong, Close, fragmented Text frames, wraps errors cleanly)
- Defensive int parsing when pid/port fields are missing or None
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import secrets
import socket
import struct
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_HANDSHAKE_BYTES = 65536
MAX_WS_FRAME_BYTES = 16 * 1024 * 1024


class BridgeNotConnectedError(RuntimeError):
    """Raised when no live MC_Editor MC_MCP_Bridge instance is reachable."""


class BridgeRPCError(RuntimeError):
    """Raised when the editor bridge returns a JSON-RPC error."""

    def __init__(self, message: str, code: int = -32000, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


def get_state_root() -> Path:
    override = os.environ.get("MC_EDITOR_MCP_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".mc-editor-mcp").resolve()


def get_bridge_dir() -> Path:
    d = get_state_root() / "bridge"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_int(val: Any, default: int = -1) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def is_pid_alive(pid: Any) -> bool:
    pid_int = _safe_int(pid, -1)
    if pid_int <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid_int)
        if not handle:
            if ctypes.get_last_error() == ERROR_ACCESS_DENIED:
                return True
            return False
        try:
            exit_code = ctypes.c_uint32(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid_int, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _ws_send_masked(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = secrets.token_bytes(4)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    frame = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        frame.append(0x80 | length)
    elif length < 65536:
        frame.append(0x80 | 126)
        frame.extend(struct.pack("!H", length))
    else:
        frame.append(0x80 | 127)
        frame.extend(struct.pack("!Q", length))
    frame.extend(mask)
    frame.extend(masked)
    sock.sendall(bytes(frame))


class EditorBridgeClient:
    """Discovers and communicates with live MC_MCP_Bridge instances."""

    def __init__(self, bridge_dir: Path | None = None):
        self.bridge_dir = Path(bridge_dir) if bridge_dir else get_bridge_dir()
        self._req_counter = 0

    @property
    def instances_path(self) -> Path:
        return self.bridge_dir / "instances.json"

    def _next_id(self) -> int:
        self._req_counter += 1
        return self._req_counter

    def list_instances(self, verify_health: bool = False) -> list[dict[str, Any]]:
        if not self.instances_path.is_file():
            return []
        try:
            raw = json.loads(self.instances_path.read_text(encoding="utf-8"))
        except Exception:
            return []

        items = raw.get("instances", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        alive: list[dict[str, Any]] = []
        for inst in items:
            if not isinstance(inst, dict):
                continue
            pid = _safe_int(inst.get("pid"), -1)
            port = _safe_int(inst.get("port"), -1)
            if pid <= 0 or port <= 0 or not is_pid_alive(pid):
                continue
            entry = dict(inst)
            if verify_health:
                try:
                    health = self._probe_health_direct(
                        str(entry.get("host") or "127.0.0.1"),
                        port,
                        self._read_token_for_port(port, entry.get("token_file")),
                        timeout=2.0,
                    )
                    entry["healthy"] = bool(health.get("ok"))
                    entry["health"] = health
                    # Merge fresh live fields onto top-level entry so bridge_instances[i] never shows stale boot snapshot
                    if health.get("ok"):
                        for live_k in (
                            "rpc_connected",
                            "level_path",
                            "project_path",
                            "work_id",
                            "work_name",
                            "namespace",
                            "current_editor",
                            "dimension",
                            "game_hwnd",
                            "rpc_client_address",
                        ):
                            if live_k in health and (health[live_k] is not None or live_k == "rpc_connected"):
                                entry[live_k] = health[live_k]
                except Exception as exc:
                    entry["healthy"] = False
                    entry["health_error"] = str(exc)
            alive.append(entry)

        alive.sort(key=lambda x: float(x.get("updated_at") or x.get("started_at") or 0.0), reverse=True)
        return alive

    def _read_token_for_port(self, port: int, token_file: str | None = None) -> str:
        candidates = []
        if token_file:
            candidates.append(Path(token_file))
        candidates.append(self.bridge_dir / f"{int(port)}.token")
        for p in candidates:
            if p.is_file():
                tok = p.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
        raise BridgeNotConnectedError(
            f"Session token file missing for MC_MCP_Bridge port {port} in {self.bridge_dir}"
        )

    def _probe_health_direct(self, host: str, port: int, token: str, timeout: float = 2.0) -> dict[str, Any]:
        url = f"http://{host}:{port}/health"
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise BridgeRPCError(f"HTTP {exc.code} from bridge /health: {body}", code=exc.code) from exc
        except Exception as exc:
            raise BridgeNotConnectedError(f"Cannot reach MC_MCP_Bridge at {url}: {exc}") from exc

    def resolve_instance(
        self,
        port: int | None = None,
        work_id: str | None = None,
        verify_health: bool = True,
    ) -> tuple[str, int, str]:
        instances = self.list_instances(verify_health=False)
        if port is not None:
            p = int(port)
            for inst in instances:
                if _safe_int(inst.get("port"), -1) == p:
                    tok = self._read_token_for_port(p, inst.get("token_file"))
                    return str(inst.get("host") or "127.0.0.1"), p, tok
            tok = self._read_token_for_port(p)
            return "127.0.0.1", p, tok

        candidates = instances
        if work_id:
            candidates = [i for i in instances if i.get("work_id") == work_id]
            if not candidates:
                raise BridgeNotConnectedError(
                    f"No running MC_Editor instance found with work_id='{work_id}'."
                )

        if not candidates:
            raise BridgeNotConnectedError(
                "No running MC_Editor.exe with MC_MCP_Bridge detected. "
                "Please open a project in MCStudio's editor (关卡/地图/界面编辑器), "
                "and verify ExtPlugins/MC_MCP_Bridge is installed and enabled in app.json."
            )

        if not verify_health:
            chosen = candidates[0]
            p = _safe_int(chosen.get("port"), -1)
            tok = self._read_token_for_port(p, chosen.get("token_file"))
            return str(chosen.get("host") or "127.0.0.1"), p, tok

        # Always verify health across candidates (including single candidate) so a reused stale PID fails fast
        last_err: Exception | None = None
        for inst in candidates:
            p = _safe_int(inst.get("port"), -1)
            host = str(inst.get("host") or "127.0.0.1")
            try:
                tok = self._read_token_for_port(p, inst.get("token_file"))
                health = self._probe_health_direct(host, p, tok, timeout=1.5)
                if health.get("ok"):
                    return host, p, tok
            except Exception as exc:
                last_err = exc
                continue
        raise BridgeNotConnectedError(
            f"Registered MC_Editor bridge instance(s) are unreachable: {last_err}"
        )

    def check_health(self, port: int | None = None, work_id: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
        host, resolved_port, token = self.resolve_instance(port=port, work_id=work_id, verify_health=False)
        return self._probe_health_direct(host, resolved_port, token, timeout=timeout)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        port: int | None = None,
        work_id: str | None = None,
        timeout: float = 30.0,
        transport: str = "http",
    ) -> Any:
        host, resolved_port, token = self.resolve_instance(port=port, work_id=work_id, verify_health=True)
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
            "timeout": timeout,
        }

        if transport == "ws":
            resp_data = self._call_websocket(host, resolved_port, token, payload, timeout=timeout + 5.0)
        else:
            resp_data = self._call_http(host, resolved_port, token, payload, timeout=timeout + 5.0)

        if "error" in resp_data and resp_data["error"] is not None:
            err = resp_data["error"]
            raise BridgeRPCError(
                str(err.get("message") or "Unknown bridge error"),
                code=int(err.get("code", -32000)),
                data=err.get("data"),
            )
        return resp_data.get("result")

    def _call_http(
        self,
        host: str,
        port: int,
        token: str,
        payload: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        url = f"http://{host}:{port}/rpc"
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=raw,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise BridgeRPCError(f"HTTP {exc.code} from bridge /rpc: {body}", code=exc.code) from exc
        except json.JSONDecodeError as exc:
            raise BridgeRPCError(f"Invalid JSON from bridge /rpc: {exc}", code=-32700) from exc
        except Exception as exc:
            raise BridgeNotConnectedError(f"Failed calling MC_MCP_Bridge at {url}: {exc}") from exc

    def _call_websocket(
        self,
        host: str,
        port: int,
        token: str,
        payload: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        """RFC 6455 WebSocket v13 client with Ping/Pong, Close, and fragmented-frame support."""
        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        handshake = (
            f"GET /ws HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n\r\n"
        ).encode("ascii")

        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except Exception as exc:
            raise BridgeNotConnectedError(f"WebSocket connect failed to ws://{host}:{port}/ws: {exc}") from exc

        try:
            sock.settimeout(timeout)
            sock.sendall(handshake)
            resp_buf = b""
            while b"\r\n\r\n" not in resp_buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise BridgeNotConnectedError("Bridge closed connection during WebSocket handshake")
                resp_buf += chunk
                if len(resp_buf) > MAX_WS_HANDSHAKE_BYTES:
                    raise BridgeRPCError("WebSocket handshake response headers too large", code=-32002)
            header_part, leftover = resp_buf.split(b"\r\n\r\n", 1)
            header_lines = header_part.decode("ascii", "replace").split("\r\n")
            status_line = header_lines[0] if header_lines else ""
            status_parts = status_line.split(" ", 2)
            if len(status_parts) < 2 or not status_parts[0].upper().startswith("HTTP/") or status_parts[1] != "101":
                raise BridgeRPCError(f"WebSocket upgrade rejected: {status_line}", code=-32002)

            resp_headers: dict[str, str] = {}
            for hl in header_lines[1:]:
                if ":" in hl:
                    hk, hv = hl.split(":", 1)
                    resp_headers[hk.strip().lower()] = hv.strip()
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            if resp_headers.get("sec-websocket-accept") != expected_accept:
                raise BridgeRPCError("WebSocket handshake Sec-WebSocket-Accept mismatch", code=-32002)

            msg = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            _ws_send_masked(sock, 0x1, msg)

            buf = bytearray(leftover)

            def _read_exact(n: int) -> bytes:
                while len(buf) < n:
                    chunk = sock.recv(max(4096, n - len(buf)))
                    if not chunk:
                        raise BridgeNotConnectedError("WebSocket closed before response completed")
                    buf.extend(chunk)
                out = bytes(buf[:n])
                del buf[:n]
                return out

            fragments: list[bytes] = []
            frag_total = 0
            in_fragment = False
            while True:
                hdr = _read_exact(2)
                fin = (hdr[0] & 0x80) != 0
                opcode = hdr[0] & 0x0F
                masked = (hdr[1] & 0x80) != 0
                rlen = hdr[1] & 0x7F
                if rlen == 126:
                    rlen = struct.unpack("!H", _read_exact(2))[0]
                elif rlen == 127:
                    rlen = struct.unpack("!Q", _read_exact(8))[0]
                if opcode >= 0x8 and (not fin or rlen > 125):
                    raise BridgeRPCError("Invalid WebSocket control frame from bridge", code=-32002)
                if rlen > MAX_WS_FRAME_BYTES:
                    raise BridgeRPCError(
                        f"WebSocket frame exceeds max size ({MAX_WS_FRAME_BYTES} bytes)", code=-32002
                    )
                mask_key = _read_exact(4) if masked else None
                frame_payload = _read_exact(rlen) if rlen > 0 else b""
                if masked and mask_key:
                    frame_payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(frame_payload))

                if opcode == 0x9:  # Ping -> reply Pong
                    _ws_send_masked(sock, 0xA, frame_payload)
                    continue
                if opcode == 0xA:  # Pong -> ignore
                    continue
                if opcode == 0x8:  # Close
                    raise BridgeNotConnectedError("Bridge closed WebSocket connection before sending RPC result")
                if opcode == 0x1:  # Text frame start
                    if in_fragment:
                        raise BridgeRPCError("Interleaved WebSocket text frame during fragmentation", code=-32002)
                    fragments = [frame_payload]
                    frag_total = len(frame_payload)
                    if fin:
                        full_text = frame_payload.decode("utf-8", "replace")
                        try:
                            return json.loads(full_text)
                        except json.JSONDecodeError as exc:
                            raise BridgeRPCError(f"Invalid JSON over WebSocket: {exc}", code=-32700) from exc
                    in_fragment = True
                elif opcode == 0x0:  # Continuation frame
                    if not in_fragment:
                        raise BridgeRPCError("Unexpected orphan WebSocket continuation frame", code=-32002)
                    frag_total += len(frame_payload)
                    if frag_total > MAX_WS_FRAME_BYTES:
                        raise BridgeRPCError(
                            f"Fragmented WebSocket message exceeds max size ({MAX_WS_FRAME_BYTES} bytes)",
                            code=-32002,
                        )
                    fragments.append(frame_payload)
                    if fin:
                        in_fragment = False
                        full_text = b"".join(fragments).decode("utf-8", "replace")
                        try:
                            return json.loads(full_text)
                        except json.JSONDecodeError as exc:
                            raise BridgeRPCError(f"Invalid JSON over WebSocket: {exc}", code=-32700) from exc
                else:
                    raise BridgeRPCError(f"Unexpected WebSocket opcode: 0x{opcode:x}", code=-32002)
        except (BridgeNotConnectedError, BridgeRPCError):
            raise
        except Exception as exc:
            raise BridgeNotConnectedError(f"WebSocket communication error: {exc}") from exc
        finally:
            try:
                sock.close()
            except OSError:
                pass
