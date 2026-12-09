use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use serde_json::{json, Map, Value};
use sha1::{Digest, Sha1};

use crate::util::get_bridge_dir;

const WS_GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
const MAX_WS_HANDSHAKE_BYTES: usize = 65536;
const MAX_WS_FRAME_BYTES: usize = 16 * 1024 * 1024;
const MAX_HTTP_BODY_BYTES: usize = 32 * 1024 * 1024;

#[derive(Debug)]
pub enum BridgeError {
    NotConnected(String),
    Rpc {
        message: String,
        code: i64,
        data: Option<Value>,
    },
}

impl std::fmt::Display for BridgeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            BridgeError::NotConnected(m) => write!(f, "{m}"),
            BridgeError::Rpc { message, .. } => write!(f, "{message}"),
        }
    }
}

#[cfg(windows)]
pub fn is_pid_alive(pid: i64) -> bool {
    use windows_sys::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ACCESS_DENIED};
    use windows_sys::Win32::System::Threading::{
        GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };

    if pid <= 0 {
        return false;
    }
    const STILL_ACTIVE: u32 = 259;
    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid as u32);
        if handle.is_null() {
            return GetLastError() == ERROR_ACCESS_DENIED;
        }
        let mut exit_code: u32 = 0;
        let ok = GetExitCodeProcess(handle, &mut exit_code);
        CloseHandle(handle);
        ok != 0 && exit_code == STILL_ACTIVE
    }
}

#[cfg(not(windows))]
pub fn is_pid_alive(pid: i64) -> bool {
    pid > 0
}

fn safe_i64(v: Option<&Value>, default: i64) -> i64 {
    let Some(val) = v else {
        return default;
    };
    if val.is_boolean() {
        return default;
    }
    if let Some(n) = val.as_i64() {
        return n;
    }
    if let Some(s) = val.as_str() {
        if let Ok(n) = s.trim().parse::<i64>() {
            return n;
        }
    }
    default
}

pub struct EditorBridgeClient {
    bridge_dir: PathBuf,
    req_counter: AtomicU64,
}

impl EditorBridgeClient {
    pub fn new(bridge_dir: Option<PathBuf>) -> Self {
        Self {
            bridge_dir: bridge_dir.unwrap_or_else(get_bridge_dir),
            req_counter: AtomicU64::new(0),
        }
    }

    fn instances_path(&self) -> PathBuf {
        self.bridge_dir.join("instances.json")
    }

    fn next_id(&self) -> u64 {
        self.req_counter.fetch_add(1, Ordering::Relaxed) + 1
    }

    fn read_token_for_port(&self, port: u16, token_file: Option<&str>) -> Result<String, BridgeError> {
        let mut cands: Vec<PathBuf> = Vec::new();
        if let Some(tf) = token_file {
            if !tf.is_empty() {
                cands.push(PathBuf::from(tf));
            }
        }
        cands.push(self.bridge_dir.join(format!("{port}.token")));
        for p in cands {
            if p.is_file() {
                if let Ok(txt) = std::fs::read_to_string(&p) {
                    let tok = txt.trim().to_string();
                    if !tok.is_empty() {
                        return Ok(tok);
                    }
                }
            }
        }
        Err(BridgeError::NotConnected(format!(
            "Session token file missing for MC_MCP_Bridge port {port} in {}",
            self.bridge_dir.display()
        )))
    }

    pub fn list_instances(&self, verify_health: bool) -> Vec<Value> {
        let ip = self.instances_path();
        if !ip.is_file() {
            return Vec::new();
        }
        let Ok(txt) = std::fs::read_to_string(&ip) else {
            return Vec::new();
        };
        let Ok(raw) = serde_json::from_str::<Value>(&txt) else {
            return Vec::new();
        };
        let items: Vec<Value> = if let Some(arr) = raw.get("instances").and_then(|v| v.as_array()) {
            arr.clone()
        } else if let Some(arr) = raw.as_array() {
            arr.clone()
        } else {
            return Vec::new();
        };

        let mut alive: Vec<(f64, Value)> = Vec::new();
        for inst in items {
            let Some(mut obj) = inst.as_object().cloned() else {
                continue;
            };
            let pid = safe_i64(obj.get("pid"), -1);
            let port = safe_i64(obj.get("port"), -1);
            if pid <= 0 || port <= 0 || port > 65535 || !is_pid_alive(pid) {
                continue;
            }
            if verify_health {
                let host = obj
                    .get("host")
                    .and_then(|v| v.as_str())
                    .unwrap_or("127.0.0.1")
                    .to_string();
                let tf = obj
                    .get("token_file")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string());
                match self
                    .read_token_for_port(port as u16, tf.as_deref())
                    .and_then(|tok| self.probe_health_direct(&host, port as u16, &tok, 2.0))
                {
                    Ok(health) => {
                        let ok = health.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
                        obj.insert("healthy".into(), Value::Bool(ok));
                        if ok {
                            if let Some(hobj) = health.as_object() {
                                for live_k in [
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
                                ] {
                                    if let Some(lv) = hobj.get(live_k) {
                                        if !lv.is_null() || live_k == "rpc_connected" {
                                            obj.insert(live_k.to_string(), lv.clone());
                                        }
                                    }
                                }
                            }
                        }
                        obj.insert("health".into(), health);
                    }
                    Err(e) => {
                        obj.insert("healthy".into(), Value::Bool(false));
                        obj.insert("health_error".into(), Value::String(e.to_string()));
                    }
                }
            }
            let ts = obj
                .get("updated_at")
                .or_else(|| obj.get("started_at"))
                .and_then(|v| v.as_f64())
                .unwrap_or(0.0);
            alive.push((ts, Value::Object(obj)));
        }

        alive.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        alive.into_iter().map(|(_, v)| v).collect()
    }

    pub fn probe_health_direct(
        &self,
        host: &str,
        port: u16,
        token: &str,
        timeout_secs: f64,
    ) -> Result<Value, BridgeError> {
        let (status, body) = http_request(
            host,
            port,
            "GET",
            "/health",
            token,
            None,
            Duration::from_secs_f64(timeout_secs.max(0.2)),
        )?;
        if status != 200 {
            return Err(BridgeError::Rpc {
                message: format!("HTTP {status} from bridge /health: {body}"),
                code: status as i64,
                data: None,
            });
        }
        serde_json::from_str(&body).map_err(|e| BridgeError::Rpc {
            message: format!("Invalid JSON from bridge /health: {e}"),
            code: -32700,
            data: None,
        })
    }

    pub fn resolve_instance(
        &self,
        port: Option<u16>,
        work_id: Option<&str>,
        verify_health: bool,
    ) -> Result<(String, u16, String), BridgeError> {
        let instances = self.list_instances(false);
        if let Some(p) = port {
            for inst in &instances {
                if safe_i64(inst.get("port"), -1) == p as i64 {
                    let tf = inst.get("token_file").and_then(|v| v.as_str());
                    let tok = self.read_token_for_port(p, tf)?;
                    let host = inst
                        .get("host")
                        .and_then(|v| v.as_str())
                        .unwrap_or("127.0.0.1")
                        .to_string();
                    return Ok((host, p, tok));
                }
            }
            let tok = self.read_token_for_port(p, None)?;
            return Ok(("127.0.0.1".into(), p, tok));
        }

        let candidates: Vec<Value> = if let Some(wid) = work_id.filter(|s| !s.is_empty()) {
            let filtered: Vec<Value> = instances
                .into_iter()
                .filter(|i| i.get("work_id").and_then(|v| v.as_str()) == Some(wid))
                .collect();
            if filtered.is_empty() {
                return Err(BridgeError::NotConnected(format!(
                    "No running MC_Editor instance found with work_id='{wid}'."
                )));
            }
            filtered
        } else {
            instances
        };

        if candidates.is_empty() {
            return Err(BridgeError::NotConnected(
                "No running MC_Editor.exe with MC_MCP_Bridge detected. Please open a project in MCStudio's editor (关卡/地图/界面编辑器), and verify ExtPlugins/MC_MCP_Bridge is installed and enabled in app.json."
                    .into(),
            ));
        }

        if !verify_health {
            let chosen = &candidates[0];
            let p = safe_i64(chosen.get("port"), -1);
            if p <= 0 || p > 65535 {
                return Err(BridgeError::NotConnected("Invalid bridge port".into()));
            }
            let tf = chosen.get("token_file").and_then(|v| v.as_str());
            let tok = self.read_token_for_port(p as u16, tf)?;
            let host = chosen
                .get("host")
                .and_then(|v| v.as_str())
                .unwrap_or("127.0.0.1")
                .to_string();
            return Ok((host, p as u16, tok));
        }

        // Always verify health across candidates (even a single candidate!)
        let mut last_err = String::from("no candidates");
        for inst in &candidates {
            let p = safe_i64(inst.get("port"), -1);
            if p <= 0 || p > 65535 {
                continue;
            }
            let host = inst
                .get("host")
                .and_then(|v| v.as_str())
                .unwrap_or("127.0.0.1")
                .to_string();
            let tf = inst.get("token_file").and_then(|v| v.as_str());
            match self
                .read_token_for_port(p as u16, tf)
                .and_then(|tok| self.probe_health_direct(&host, p as u16, &tok, 1.5).map(|h| (tok, h)))
            {
                Ok((tok, health)) if health.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) => {
                    return Ok((host, p as u16, tok));
                }
                Ok(_) => {
                    last_err = "health returned ok=false".into();
                }
                Err(e) => {
                    last_err = e.to_string();
                }
            }
        }

        Err(BridgeError::NotConnected(format!(
            "Registered MC_Editor bridge instance(s) are unreachable: {last_err}"
        )))
    }

    pub fn call(
        &self,
        method: &str,
        params: Value,
        port: Option<u16>,
        work_id: Option<&str>,
        timeout_secs: f64,
        transport: &str,
    ) -> Result<Value, BridgeError> {
        let (host, resolved_port, token) = self.resolve_instance(port, work_id, true)?;
        let payload = json!({
            "jsonrpc": "2.0",
            "id": self.next_id(),
            "method": method,
            "params": if params.is_object() { params } else { Value::Object(Map::new()) },
            "timeout": timeout_secs,
        });

        let io_timeout = Duration::from_secs_f64((timeout_secs + 5.0).max(1.0));
        let resp_data = if transport == "ws" {
            call_websocket(&host, resolved_port, &token, &payload, io_timeout)?
        } else {
            call_http(&host, resolved_port, &token, &payload, io_timeout)?
        };

        if let Some(err) = resp_data.get("error").filter(|v| !v.is_null()) {
            let msg = err
                .get("message")
                .and_then(|v| v.as_str())
                .unwrap_or("Unknown bridge error")
                .to_string();
            let code = err.get("code").and_then(|v| v.as_i64()).unwrap_or(-32000);
            let data = err.get("data").cloned();
            return Err(BridgeError::Rpc {
                message: msg,
                code,
                data,
            });
        }
        Ok(resp_data.get("result").cloned().unwrap_or(Value::Null))
    }
}

fn connect_host(host: &str, port: u16, timeout: Duration) -> Result<TcpStream, BridgeError> {
    let addr_str = format!("{host}:{port}");
    let sock_addr: SocketAddr = addr_str.parse().unwrap_or_else(|_| {
        SocketAddr::from(([127, 0, 0, 1], port))
    });
    let stream = TcpStream::connect_timeout(&sock_addr, timeout)
        .map_err(|e| BridgeError::NotConnected(format!("Failed connecting to {addr_str}: {e}")))?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let _ = stream.set_nodelay(true);
    Ok(stream)
}

fn http_request(
    host: &str,
    port: u16,
    method: &str,
    path: &str,
    token: &str,
    body: Option<&[u8]>,
    timeout: Duration,
) -> Result<(u16, String), BridgeError> {
    let mut stream = connect_host(host, port, timeout)?;
    let req_head = match body {
        Some(b) => format!(
            "{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAuthorization: Bearer {token}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            b.len()
        ),
        None => format!(
            "{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n"
        ),
    };
    stream
        .write_all(req_head.as_bytes())
        .map_err(|e| BridgeError::NotConnected(format!("HTTP write error: {e}")))?;
    if let Some(b) = body {
        stream
            .write_all(b)
            .map_err(|e| BridgeError::NotConnected(format!("HTTP body write error: {e}")))?;
    }
    let _ = stream.flush();

    let mut raw = Vec::new();
    let mut chunk = [0u8; 8192];
    loop {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&chunk[..n]);
                if raw.len() > MAX_HTTP_BODY_BYTES {
                    return Err(BridgeError::Rpc {
                        message: "HTTP response from bridge exceeded max size".into(),
                        code: -32002,
                        data: None,
                    });
                }
            }
            Err(e) => {
                return Err(BridgeError::NotConnected(format!("HTTP read error: {e}")));
            }
        }
    }

    let Some(hdr_end) = raw.windows(4).position(|w| w == b"\r\n\r\n") else {
        return Err(BridgeError::NotConnected(
            "Malformed HTTP response from bridge".into(),
        ));
    };
    let head_str = String::from_utf8_lossy(&raw[..hdr_end]);
    let mut lines = head_str.split("\r\n");
    let status_line = lines.next().unwrap_or("");
    let status: u16 = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);

    let mut is_chunked = false;
    for hl in lines {
        if let Some((k, v)) = hl.split_once(':') {
            if k.trim().eq_ignore_ascii_case("transfer-encoding")
                && v.to_lowercase().contains("chunked")
            {
                is_chunked = true;
            }
        }
    }

    let body_raw = &raw[hdr_end + 4..];
    let body_bytes = if is_chunked {
        decode_chunked(body_raw)
    } else {
        body_raw.to_vec()
    };
    Ok((status, String::from_utf8_lossy(&body_bytes).into_owned()))
}

fn decode_chunked(raw: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < raw.len() {
        let Some(rel_end) = raw[pos..].windows(2).position(|w| w == b"\r\n") else {
            break;
        };
        let size_line = String::from_utf8_lossy(&raw[pos..pos + rel_end]);
        let size_hex = size_line.split(';').next().unwrap_or("").trim();
        let Ok(sz) = usize::from_str_radix(size_hex, 16) else {
            break;
        };
        pos += rel_end + 2;
        if sz == 0 || pos + sz > raw.len() {
            break;
        }
        out.extend_from_slice(&raw[pos..pos + sz]);
        pos += sz + 2;
    }
    out
}

fn call_http(
    host: &str,
    port: u16,
    token: &str,
    payload: &Value,
    timeout: Duration,
) -> Result<Value, BridgeError> {
    let raw = serde_json::to_vec(payload).map_err(|e| BridgeError::Rpc {
        message: format!("JSON encode error: {e}"),
        code: -32700,
        data: None,
    })?;
    let (status, body) = http_request(host, port, "POST", "/rpc", token, Some(&raw), timeout)?;
    if status != 200 {
        return Err(BridgeError::Rpc {
            message: format!("HTTP {status} from bridge /rpc: {body}"),
            code: status as i64,
            data: None,
        });
    }
    serde_json::from_str(&body).map_err(|e| BridgeError::Rpc {
        message: format!("Invalid JSON from bridge /rpc: {e}"),
        code: -32700,
        data: None,
    })
}

fn ws_send_masked(stream: &mut TcpStream, opcode: u8, payload: &[u8]) -> Result<(), BridgeError> {
    let mut mask = [0u8; 4];
    getrandom::getrandom(&mut mask)
        .map_err(|e| BridgeError::NotConnected(format!("CSPRNG error: {e}")))?;

    let mut frame = Vec::with_capacity(14 + payload.len());
    frame.push(0x80 | (opcode & 0x0F));
    let len = payload.len();
    if len < 126 {
        frame.push(0x80 | (len as u8));
    } else if len < 65536 {
        frame.push(0x80 | 126);
        frame.extend_from_slice(&(len as u16).to_be_bytes());
    } else {
        frame.push(0x80 | 127);
        frame.extend_from_slice(&(len as u64).to_be_bytes());
    }
    frame.extend_from_slice(&mask);
    for (i, &b) in payload.iter().enumerate() {
        frame.push(b ^ mask[i & 3]);
    }
    stream
        .write_all(&frame)
        .map_err(|e| BridgeError::NotConnected(format!("WebSocket write error: {e}")))?;
    let _ = stream.flush();
    Ok(())
}

/// RFC 6455 WebSocket v13 client with strict handshake verification, Ping/Pong, Close,
/// bounded memory, and full fragmentation state machine.
fn call_websocket(
    host: &str,
    port: u16,
    token: &str,
    payload: &Value,
    timeout: Duration,
) -> Result<Value, BridgeError> {
    let mut key_bytes = [0u8; 16];
    getrandom::getrandom(&mut key_bytes)
        .map_err(|e| BridgeError::NotConnected(format!("CSPRNG error: {e}")))?;
    let ws_key = B64.encode(key_bytes);

    let handshake = format!(
        "GET /ws HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\nAuthorization: Bearer {token}\r\n\r\n"
    );

    let mut stream = connect_host(host, port, timeout)?;
    stream
        .write_all(handshake.as_bytes())
        .map_err(|e| BridgeError::NotConnected(format!("WS handshake write error: {e}")))?;
    let _ = stream.flush();

    let mut resp_buf: Vec<u8> = Vec::new();
    let mut tmp = [0u8; 4096];
    let hdr_end = loop {
        if let Some(pos) = resp_buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos;
        }
        let n = stream
            .read(&mut tmp)
            .map_err(|e| BridgeError::NotConnected(format!("WS handshake read error: {e}")))?;
        if n == 0 {
            return Err(BridgeError::NotConnected(
                "Bridge closed connection during WebSocket handshake".into(),
            ));
        }
        resp_buf.extend_from_slice(&tmp[..n]);
        if resp_buf.len() > MAX_WS_HANDSHAKE_BYTES {
            return Err(BridgeError::Rpc {
                message: "WebSocket handshake response headers too large".into(),
                code: -32002,
                data: None,
            });
        }
    };

    let header_str = String::from_utf8_lossy(&resp_buf[..hdr_end]);
    let mut hlines = header_str.split("\r\n");
    let status_line = hlines.next().unwrap_or("");
    let status_parts: Vec<&str> = status_line.split_whitespace().collect();
    if status_parts.len() < 2
        || !status_parts[0].to_uppercase().starts_with("HTTP/")
        || status_parts[1] != "101"
    {
        return Err(BridgeError::Rpc {
            message: format!("WebSocket upgrade rejected: {status_line}"),
            code: -32002,
            data: None,
        });
    }

    let mut accept_val = String::new();
    for hl in hlines {
        if let Some((k, v)) = hl.split_once(':') {
            if k.trim().eq_ignore_ascii_case("sec-websocket-accept") {
                accept_val = v.trim().to_string();
            }
        }
    }
    let mut sha1 = Sha1::new();
    sha1.update(format!("{ws_key}{WS_GUID}").as_bytes());
    let expected_accept = B64.encode(sha1.finalize());
    if accept_val != expected_accept {
        return Err(BridgeError::Rpc {
            message: "WebSocket handshake Sec-WebSocket-Accept mismatch".into(),
            code: -32002,
            data: None,
        });
    }

    let msg_bytes = serde_json::to_vec(payload).map_err(|e| BridgeError::Rpc {
        message: format!("JSON encode error: {e}"),
        code: -32700,
        data: None,
    })?;
    ws_send_masked(&mut stream, 0x1, &msg_bytes)?;

    let mut buf: Vec<u8> = resp_buf[hdr_end + 4..].to_vec();
    let mut read_exact = |s: &mut TcpStream, n: usize| -> Result<Vec<u8>, BridgeError> {
        let mut rtmp = [0u8; 4096];
        while buf.len() < n {
            let k = s
                .read(&mut rtmp)
                .map_err(|e| BridgeError::NotConnected(format!("WS read error: {e}")))?;
            if k == 0 {
                return Err(BridgeError::NotConnected(
                    "WebSocket closed before response completed".into(),
                ));
            }
            buf.extend_from_slice(&rtmp[..k]);
        }
        let out: Vec<u8> = buf.drain(..n).collect();
        Ok(out)
    };

    let mut fragments: Vec<u8> = Vec::new();
    let mut in_fragment = false;
    loop {
        let hdr = read_exact(&mut stream, 2)?;
        let fin = (hdr[0] & 0x80) != 0;
        let opcode = hdr[0] & 0x0F;
        let masked = (hdr[1] & 0x80) != 0;
        let mut rlen = (hdr[1] & 0x7F) as usize;
        if rlen == 126 {
            let ext = read_exact(&mut stream, 2)?;
            rlen = u16::from_be_bytes([ext[0], ext[1]]) as usize;
        } else if rlen == 127 {
            let ext = read_exact(&mut stream, 8)?;
            rlen = u64::from_be_bytes([
                ext[0], ext[1], ext[2], ext[3], ext[4], ext[5], ext[6], ext[7],
            ]) as usize;
        }
        if opcode >= 0x8 && (!fin || rlen > 125) {
            return Err(BridgeError::Rpc {
                message: "Invalid WebSocket control frame from bridge".into(),
                code: -32002,
                data: None,
            });
        }
        if rlen > MAX_WS_FRAME_BYTES {
            return Err(BridgeError::Rpc {
                message: format!("WebSocket frame exceeds max size ({MAX_WS_FRAME_BYTES} bytes)"),
                code: -32002,
                data: None,
            });
        }
        let mask_key = if masked {
            Some(read_exact(&mut stream, 4)?)
        } else {
            None
        };
        let mut frame_payload = if rlen > 0 {
            read_exact(&mut stream, rlen)?
        } else {
            Vec::new()
        };
        if let Some(mk) = mask_key {
            for (i, b) in frame_payload.iter_mut().enumerate() {
                *b ^= mk[i & 3];
            }
        }

        match opcode {
            0x9 => {
                ws_send_masked(&mut stream, 0xA, &frame_payload)?;
            }
            0xA => {}
            0x8 => {
                return Err(BridgeError::NotConnected(
                    "Bridge closed WebSocket connection before sending RPC result".into(),
                ));
            }
            0x1 => {
                if in_fragment {
                    return Err(BridgeError::Rpc {
                        message: "Interleaved WebSocket text frame during fragmentation".into(),
                        code: -32002,
                        data: None,
                    });
                }
                fragments.clear();
                fragments.extend_from_slice(&frame_payload);
                if fin {
                    let full_text = String::from_utf8_lossy(&fragments);
                    return serde_json::from_str(&full_text).map_err(|e| BridgeError::Rpc {
                        message: format!("Invalid JSON over WebSocket: {e}"),
                        code: -32700,
                        data: None,
                    });
                }
                in_fragment = true;
            }
            0x0 => {
                if !in_fragment {
                    return Err(BridgeError::Rpc {
                        message: "Unexpected orphan WebSocket continuation frame".into(),
                        code: -32002,
                        data: None,
                    });
                }
                if fragments.len() + frame_payload.len() > MAX_WS_FRAME_BYTES {
                    return Err(BridgeError::Rpc {
                        message: format!(
                            "Fragmented WebSocket message exceeds max size ({MAX_WS_FRAME_BYTES} bytes)"
                        ),
                        code: -32002,
                        data: None,
                    });
                }
                fragments.extend_from_slice(&frame_payload);
                if fin {
                    let full_text = String::from_utf8_lossy(&fragments);
                    return serde_json::from_str(&full_text).map_err(|e| BridgeError::Rpc {
                        message: format!("Invalid JSON over WebSocket: {e}"),
                        code: -32700,
                        data: None,
                    });
                }
            }
            other => {
                return Err(BridgeError::Rpc {
                    message: format!("Unexpected WebSocket opcode: 0x{other:x}"),
                    code: -32002,
                    data: None,
                });
            }
        }
    }
}
