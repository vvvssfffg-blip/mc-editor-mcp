# -*- coding: utf-8 -*-
"""
Bridge state & session token management (Python 3.6+ compatible).

Fixes applied:
- Proper 64-bit ctypes argtypes/restype on OpenProcess/GetExitCodeProcess/CloseHandle
- Treat ERROR_ACCESS_DENIED (5) as alive so live instances never get their token deleted
- Cross-process lock file around instances.json read-modify-write for multi-instance safety
- Defensive int parsing when pid/port fields are missing or None
"""

import binascii
import ctypes
import json
import os
import time


def get_state_root():
    override = os.environ.get("MC_EDITOR_MCP_STATE_DIR")
    if override:
        root = os.path.abspath(os.path.expanduser(override))
    else:
        root = os.path.join(os.path.expanduser("~"), ".mc-editor-mcp")
    return root


def get_bridge_dir():
    bridge_dir = os.path.join(get_state_root(), "bridge")
    if not os.path.isdir(bridge_dir):
        os.makedirs(bridge_dir)
    return bridge_dir


def get_screenshots_dir():
    shot_dir = os.path.join(get_state_root(), "screenshots")
    if not os.path.isdir(shot_dir):
        os.makedirs(shot_dir)
    return shot_dir


def generate_session_token():
    # Python 3.6 in MC_Editor does not bundle `secrets`; os.urandom uses CSPRNG.
    return binascii.hexlify(os.urandom(32)).decode("ascii")


def _safe_int(val, default=-1):
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def is_pid_alive(pid):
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
            err = ctypes.get_last_error()
            # Access denied means the process exists under another token/elevation
            if err == ERROR_ACCESS_DENIED:
                return True
            return False
        try:
            exit_code = ctypes.c_uint32(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid_int, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False


def _atomic_write_text(path, content):
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    tmp_path = "%s.%d.%d.tmp" % (path, os.getpid(), int(time.time() * 1000))
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    try:
        os.replace(tmp_path, path)
    except OSError:
        try:
            if os.path.exists(path):
                os.remove(path)
            os.rename(tmp_path, path)
        except OSError:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise


class _FileLock(object):
    """Ownership-verified cross-process lock file (Python 3.6 compatible, no extra deps)."""

    def __init__(self, lock_path, timeout=3.0, stale_after=10.0):
        self.lock_path = lock_path
        self.timeout = timeout
        self.stale_after = stale_after
        self._fd = None
        self._acquired = False
        self._lock_token = "%d:%s" % (os.getpid(), binascii.hexlify(os.urandom(8)).decode("ascii"))

    def __enter__(self):
        deadline = time.time() + self.timeout
        while True:
            try:
                self._fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                try:
                    os.write(self._fd, self._lock_token.encode("ascii"))
                except OSError:
                    pass
                self._acquired = True
                return self
            except OSError:
                # Reap stale lock older than stale_after seconds
                try:
                    if os.path.isfile(self.lock_path):
                        age = time.time() - os.path.getmtime(self.lock_path)
                        if age > self.stale_after:
                            os.remove(self.lock_path)
                            continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    raise TimeoutError("Timed out acquiring lock file: %s" % self.lock_path)
                time.sleep(0.02)

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._acquired:
            return
        self._acquired = False
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        # Only unlink the lock file if it still contains our exact ownership token
        try:
            with open(self.lock_path, "rb") as f:
                owner = f.read(128).decode("ascii", "replace").strip()
            if owner == self._lock_token:
                os.remove(self.lock_path)
        except OSError:
            pass


class BridgeStateStore(object):
    """Manages token files and instance discovery registry safely across instances."""

    def __init__(self, bridge_dir=None):
        self.bridge_dir = bridge_dir or get_bridge_dir()
        if not os.path.isdir(self.bridge_dir):
            os.makedirs(self.bridge_dir)
        self.instances_path = os.path.join(self.bridge_dir, "instances.json")
        self.lock_path = os.path.join(self.bridge_dir, "instances.lock")

    def token_path_for_port(self, port):
        return os.path.join(self.bridge_dir, "%d.token" % int(port))

    def write_token(self, port, token):
        path = self.token_path_for_port(port)
        _atomic_write_text(path, token)
        return path

    def remove_token(self, port):
        port_int = _safe_int(port, -1)
        if port_int <= 0:
            return
        path = self.token_path_for_port(port_int)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass

    def _read_instances_raw(self):
        if not os.path.isfile(self.instances_path):
            return []
        try:
            with open(self.instances_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("instances"), list):
                return data["instances"]
            if isinstance(data, list):
                return data
        except Exception:
            return []
        return []

    def _write_instances_raw(self, instances):
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "instances": instances,
        }
        _atomic_write_text(
            self.instances_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def _reap_unlocked(self):
        instances = self._read_instances_raw()
        alive = []
        dead_ports = set()
        alive_ports = set()
        for inst in instances:
            if not isinstance(inst, dict):
                continue
            pid = _safe_int(inst.get("pid"), -1)
            port = _safe_int(inst.get("port"), -1)
            if pid > 0 and is_pid_alive(pid):
                alive.append(inst)
                if port > 0:
                    alive_ports.add(port)
            else:
                if port > 0:
                    dead_ports.add(port)

        for port in dead_ports:
            if port not in alive_ports:
                self.remove_token(port)

        if len(alive) != len(instances):
            try:
                self._write_instances_raw(alive)
            except OSError:
                pass
        return alive

    def reap_dead_instances(self):
        with _FileLock(self.lock_path):
            return self._reap_unlocked()

    def register_instance(self, record):
        with _FileLock(self.lock_path):
            alive = self._reap_unlocked()
            pid = _safe_int(record.get("pid"), -1)
            port = _safe_int(record.get("port"), -1)
            filtered = [
                inst
                for inst in alive
                if not (_safe_int(inst.get("pid"), -1) == pid or _safe_int(inst.get("port"), -1) == port)
            ]
            filtered.append(record)
            self._write_instances_raw(filtered)
            return record

    def unregister_instance(self, pid, port):
        with _FileLock(self.lock_path):
            alive = self._read_instances_raw()
            pid_int = _safe_int(pid, -1)
            port_int = _safe_int(port, -1)
            filtered = [
                inst
                for inst in alive
                if isinstance(inst, dict)
                and _safe_int(inst.get("pid"), -1) != pid_int
                and _safe_int(inst.get("port"), -1) != port_int
            ]
            try:
                self._write_instances_raw(filtered)
            except OSError:
                pass
            self.remove_token(port_int)
