# -*- coding: utf-8 -*-
"""
Local-only HTTP JSON-RPC 2.0 + RFC 6455 WebSocket bridge server (Python 3.6+ compatible).

Fixes applied:
- RFC 6455 client-to-server mask enforcement (rejects unmasked client WS frames with close 1002)
- Cumulative fragmented WebSocket message size cap (MAX_WS_FRAME_BYTES)
- Active WebSocket sockets tracked and closed on stop() so shutdown never blocks 60s
"""

import base64
import hashlib
import hmac
import json
import os
import socket
import struct
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer, ThreadingMixIn

from . import DEFAULT_PORT, PORT_RANGE_END, PROTOCOL_VERSION, __version__
from .dispatcher import DispatchTimeoutError
from .registry import ActionError


MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_WS_FRAME_BYTES = 16 * 1024 * 1024
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        # Avoid Python 3.6 Windows socket.getfqdn() UnicodeDecodeError on non-ASCII/GBK hostnames
        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host or "127.0.0.1")
        self.server_port = int(port)


class _WSProtocolError(ValueError):
    def __init__(self, message, close_code=1002):
        super(_WSProtocolError, self).__init__(message)
        self.close_code = close_code


def evaluate_authorization(auth_header, expected_token):
    if not expected_token:
        return False, "Bridge session token is not initialized."
    if not auth_header:
        return False, "Missing Authorization header. Send 'Authorization: Bearer <token>'."
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False, "Malformed Authorization header. Expected 'Bearer <token>'."
    provided = parts[1].strip()
    if not provided:
        return False, "Empty Bearer token."
    if not hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8")):
        return False, "Invalid session token."
    return True, "ok"


def _ws_send_frame(sock, opcode, payload_bytes):
    length = len(payload_bytes)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    sock.sendall(bytes(header) + payload_bytes)


def _ws_send_close(sock, code=1000):
    try:
        _ws_send_frame(sock, 0x8, struct.pack("!H", int(code)))
    except Exception:
        pass


def _recv_exact(sock, count):
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _ws_read_frame(sock, require_masked=True):
    hdr = _recv_exact(sock, 2)
    if hdr is None:
        return None, None
    b1, b2 = hdr[0], hdr[1]
    fin = (b1 & 0x80) != 0
    opcode = b1 & 0x0F
    masked = (b2 & 0x80) != 0
    length = b2 & 0x7F

    if require_masked and not masked:
        raise _WSProtocolError("RFC 6455 requires client WebSocket frames to be masked", close_code=1002)

    if opcode >= 0x8:
        if not fin or length > 125:
            raise _WSProtocolError(
                "RFC 6455 control frames must not be fragmented and payload must be <= 125 bytes",
                close_code=1002,
            )

    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None, None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None, None
        length = struct.unpack("!Q", ext)[0]

    if length > MAX_WS_FRAME_BYTES:
        raise _WSProtocolError(
            "WebSocket frame exceeds max size (%d bytes)" % MAX_WS_FRAME_BYTES,
            close_code=1009,
        )

    mask_key = None
    if masked:
        mask_key = _recv_exact(sock, 4)
        if mask_key is None:
            return None, None

    payload = _recv_exact(sock, length) if length > 0 else b""
    if payload is None:
        return None, None

    if masked and mask_key:
        unmasked = bytearray(length)
        for i in range(length):
            unmasked[i] = payload[i] ^ mask_key[i & 3]
        payload = bytes(unmasked)

    return (fin, opcode), payload


def _handle_jsonrpc_message(registry, raw_text):
    req_id = None
    try:
        req = json.loads(raw_text)
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error: %s" % exc},
        }

    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }

    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params")
    timeout = req.get("timeout", 30.0)
    try:
        timeout = max(1.0, min(float(timeout), 300.0))
    except (TypeError, ValueError):
        timeout = 30.0

    if not isinstance(method, str) or not method:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method string"},
        }

    try:
        result = registry.dispatch(method, params, timeout=timeout)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        }
    except ActionError as exc:
        err = {"code": exc.code, "message": exc.message}
        if exc.data is not None:
            err["data"] = exc.data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}
    except DispatchTimeoutError as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32001, "message": str(exc)},
        }
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "message": str(exc),
                "data": {"traceback": traceback.format_exc()},
            },
        }


class BridgeServer(object):
    """Background localhost HTTP + WebSocket bridge server."""

    def __init__(self, registry, token, status_provider=None, host="127.0.0.1", preferred_port=None):
        self.registry = registry
        self.token = token
        self.status_provider = status_provider
        self.host = host
        self.preferred_port = preferred_port
        self.port = None
        self._httpd = None
        self._thread = None
        self._running = False
        self._ws_lock = threading.Lock()
        self._active_ws_sockets = set()

    def _register_ws_socket(self, sock):
        with self._ws_lock:
            self._active_ws_sockets.add(sock)

    def _unregister_ws_socket(self, sock):
        with self._ws_lock:
            self._active_ws_sockets.discard(sock)

    def _close_all_ws_sockets(self):
        with self._ws_lock:
            socks = list(self._active_ws_sockets)
            self._active_ws_sockets.clear()
        for sock in socks:
            try:
                _ws_send_close(sock, 1001)
            except Exception:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def _build_handler_class(self):
        bridge_self = self

        class _BridgeHTTPHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _send_json(self, status_code, payload):
                raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _check_security(self):
                if self.headers.get("Origin") is not None:
                    self._send_json(
                        403,
                        {
                            "ok": False,
                            "error": "MC-Editor-MCP bridge does not accept requests from web pages. Connect from a local process instead.",
                        },
                    )
                    return False
                ok, reason = evaluate_authorization(
                    self.headers.get("Authorization"), bridge_self.token
                )
                if not ok:
                    self._send_json(401, {"ok": False, "error": reason})
                    return False
                return True

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if not self._check_security():
                    return

                if path == "/health":
                    info = {}
                    if bridge_self.status_provider is not None:
                        try:
                            info = bridge_self.status_provider() or {}
                        except Exception as exc:
                            info = {"status_error": str(exc)}
                    payload = {
                        "ok": True,
                        "bridge": "mc-editor-mcp-bridge",
                        "bridge_version": __version__,
                        "protocol_version": PROTOCOL_VERSION,
                        "pid": os.getpid(),
                        "port": bridge_self.port,
                        "action_count": len(bridge_self.registry.names()),
                    }
                    payload.update(info)
                    self._send_json(200, payload)
                    return

                if path == "/ws":
                    self._handle_websocket()
                    return

                self._send_json(404, {"ok": False, "error": "Not found: %s" % path})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                if not self._check_security():
                    return

                if path not in ("/rpc", "/"):
                    self._send_json(404, {"ok": False, "error": "Not found: %s" % path})
                    return

                content_len_str = self.headers.get("Content-Length")
                try:
                    content_len = int(content_len_str) if content_len_str else 0
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                    return

                if content_len <= 0 or content_len > MAX_BODY_BYTES:
                    self._send_json(
                        413 if content_len > MAX_BODY_BYTES else 400,
                        {"ok": False, "error": "Invalid request body size: %d" % content_len},
                    )
                    return

                raw = self.rfile.read(content_len).decode("utf-8", "replace")
                response = _handle_jsonrpc_message(bridge_self.registry, raw)
                self._send_json(200, response)

            def _handle_websocket(self):
                upgrade = (self.headers.get("Upgrade") or "").lower()
                ws_key = self.headers.get("Sec-WebSocket-Key")
                ws_ver = self.headers.get("Sec-WebSocket-Version")
                if upgrade != "websocket" or not ws_key:
                    self._send_json(400, {"ok": False, "error": "Expected WebSocket upgrade request"})
                    return
                if ws_ver != "13":
                    self._send_json(426, {"ok": False, "error": "Bridge speaks WebSocket version 13"})
                    return

                accept_raw = hashlib.sha1((ws_key.strip() + WS_GUID).encode("ascii")).digest()
                accept_val = base64.b64encode(accept_raw).decode("ascii")
                handshake = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    "Sec-WebSocket-Accept: %s\r\n\r\n" % accept_val
                )
                self.connection.sendall(handshake.encode("ascii"))
                self.close_connection = True

                bridge_self._register_ws_socket(self.connection)
                self.connection.settimeout(2.0)
                frag_chunks = []
                frag_total_bytes = 0
                in_fragment = False
                try:
                    while bridge_self._running:
                        try:
                            meta, payload = _ws_read_frame(self.connection, require_masked=True)
                        except socket.timeout:
                            continue
                        except _WSProtocolError as exc:
                            _ws_send_close(self.connection, exc.close_code)
                            break
                        except Exception:
                            break
                        if meta is None:
                            break
                        fin, opcode = meta
                        if opcode == 0x8:  # close
                            _ws_send_close(self.connection, 1000)
                            break
                        elif opcode == 0x9:  # ping
                            try:
                                _ws_send_frame(self.connection, 0xA, payload)
                            except Exception:
                                break
                            continue
                        elif opcode == 0xA:  # pong
                            continue
                        elif opcode == 0x1:  # text start
                            if in_fragment:
                                _ws_send_close(self.connection, 1002)
                                break
                            frag_total_bytes = len(payload)
                            if frag_total_bytes > MAX_WS_FRAME_BYTES:
                                _ws_send_close(self.connection, 1009)
                                break
                            frag_chunks = [payload]
                            if fin:
                                full_bytes = b"".join(frag_chunks)
                                frag_chunks = []
                                frag_total_bytes = 0
                                msg_text = full_bytes.decode("utf-8", "replace")
                                resp = _handle_jsonrpc_message(bridge_self.registry, msg_text)
                                resp_bytes = json.dumps(resp, ensure_ascii=False, default=str).encode("utf-8")
                                _ws_send_frame(self.connection, 0x1, resp_bytes)
                            else:
                                in_fragment = True
                        elif opcode == 0x0:  # continuation
                            if not in_fragment:
                                _ws_send_close(self.connection, 1002)
                                break
                            frag_total_bytes += len(payload)
                            if frag_total_bytes > MAX_WS_FRAME_BYTES:
                                _ws_send_close(self.connection, 1009)
                                break
                            frag_chunks.append(payload)
                            if fin:
                                in_fragment = False
                                full_bytes = b"".join(frag_chunks)
                                frag_chunks = []
                                frag_total_bytes = 0
                                msg_text = full_bytes.decode("utf-8", "replace")
                                resp = _handle_jsonrpc_message(bridge_self.registry, msg_text)
                                resp_bytes = json.dumps(resp, ensure_ascii=False, default=str).encode("utf-8")
                                _ws_send_frame(self.connection, 0x1, resp_bytes)
                        else:
                            _ws_send_close(self.connection, 1003)
                            break
                finally:
                    bridge_self._unregister_ws_socket(self.connection)

        return _BridgeHTTPHandler

    def _bind_server(self):
        handler_cls = self._build_handler_class()
        candidates = []
        env_port = os.environ.get("MC_EDITOR_MCP_PORT")
        if self.preferred_port is not None:
            candidates.append(int(self.preferred_port))
        elif env_port:
            try:
                candidates.append(int(env_port))
            except ValueError:
                pass
        for p in range(DEFAULT_PORT, PORT_RANGE_END + 1):
            if p not in candidates:
                candidates.append(p)
        candidates.append(0)

        last_err = None
        for candidate in candidates:
            try:
                httpd = _ThreadingHTTPServer((self.host, candidate), handler_cls)
                return httpd, httpd.server_address[1]
            except OSError as exc:
                last_err = exc
                continue
        raise RuntimeError("Failed to bind MC_MCP_Bridge server: %s" % last_err)

    def start(self):
        if self._running:
            return self.port
        self._httpd, self.port = self._bind_server()
        self._running = True
        self._thread = threading.Thread(
            target=self._serve_loop, name="MC_MCP_Bridge_Server", daemon=True
        )
        self._thread.start()
        return self.port

    def _serve_loop(self):
        try:
            self._httpd.serve_forever(poll_interval=0.25)
        except Exception:
            pass

    def stop(self):
        self._running = False
        self._close_all_ws_sockets()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            try:
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            try:
                self._thread.join(timeout=2.0)
            except Exception:
                pass
        self._thread = None
