# -*- coding: utf-8 -*-
"""
Live MC_Editor action handlers (Python 3.6+ compatible).

Verified directly against local MC_Editor.exe Sunshine runtime bytecode:
- Resolves top-level package singletons (MC.Controller, MC.GameHwnd, MC.Controller.switchManager,
  MC.Controller.addonCtrl, Uluru.McguiManager, Preset.PresetManager/PresetManagerSingleton,
  Spark.Controller, Lightning.Controller, Genesis.MainWindow, etc.)
- Awaits asynchronous SunshineRPC Callback objects properly instead of returning repr()
- Uses verified SwitchEditorManager.EditorNameDict keys (Map/Addon/Effect/UI/RNGL/Preset/Logic)
- Uses verified SunshineSDK PluginClient RPC method signatures across MC/Genesis/Uluru/Spark
- Checks real RPC connection status via GetMainClientAddress / get_main_client_proxy
- Prevents viewport screenshot from capturing full desktop when GameHwnd == 0
"""

import base64
import contextlib
import ctypes
import inspect
import io
import os
import shutil
import sys
import time
import traceback

from .bridge_state import get_screenshots_dir
from .model_auditor import audit_project_models
from .registry import ActionError


PLUGIN_SERVER_UUIDS = {
    "MC": "773baab2-511b-49a7-8e94-0e7f0d316da3",
    "Genesis": "32822b00-7911-11e8-b16d-1c1b0dac2c22",
    "Uluru": "694d4e0e-74b8-47dc-b9ca-6fb77e0508e9",
    "Spark": "4af1de13-b5fe-45bc-8f8d-47f40c7a0604",
    "Arena": "ae48a078-891f-48d7-b93d-b2f634b7fff1",
    "Galaxy": "98efd553-30b6-4efd-862c-9810e0bdf65a",
    "Lightning": "3e9b15f0-0227-11e6-9560-a45e60e3528e",
    "Rainbow": "504492a8-6d6d-47a8-83e1-02f0d1c9fadb",
    "RNGL": "1501a8ab-a30e-42ae-b15c-64ae88479e33",
    "Atmosphere": "dfdd1bae-ccd7-11e6-b8b4-14dda9de0dd8",
}

PLUGIN_CLIENT_CLASSES = {
    "MC": ("SunshineSDK.Plugin.MCPlugin.MCPluginClient", "MCPluginClient"),
    "Genesis": ("SunshineSDK.Plugin.GenesisPlugin.GenesisPluginClient", "GenesisPluginClient"),
    "Uluru": ("SunshineSDK.Plugin.UluruPlugin.UluruPluginClient", "UluruPluginClient"),
    "Spark": ("SunshineSDK.Plugin.SparkPlugin.SparkPluginClient", "SparkPluginClient"),
    "Arena": ("SunshineSDK.Plugin.ArenaPlugin.ArenaPluginClient", "ArenaPluginClient"),
    "Galaxy": ("SunshineSDK.Plugin.GalaxyPlugin.GalaxyPluginClient", "GalaxyPluginClient"),
    "Lightning": ("SunshineSDK.Plugin.LightningPlugin.LightningPluginClient", "LightningPluginClient"),
    "Rainbow": ("SunshineSDK.Plugin.RainbowPlugin.RainbowPluginClient", "RainbowPluginClient"),
    "RNGL": ("SunshineSDK.Plugin.RNGLPlugin.RNGLPluginClient", "RNGLPluginClient"),
    "Atmosphere": ("SunshineSDK.Plugin.AtmospherePlugin.AtmospherePluginClient", "AtmospherePluginClient"),
}

# Exact keys accepted by MC.Controller.switchManager.setCurrentEditor(...)
SUB_EDITOR_KEY_MAP = {
    "map": ("Map", "Genesis"),
    "terrain": ("Map", "Genesis"),
    "genesis": ("Map", "Genesis"),
    "地图": ("Map", "Genesis"),
    "addon": ("Addon", "MC"),
    "level": ("Addon", "MC"),
    "mc": ("Addon", "MC"),
    "arena": ("Addon", "Arena"),
    "关卡": ("Addon", "MC"),
    "ui": ("UI", "Uluru"),
    "uluru": ("UI", "Uluru"),
    "界面": ("UI", "Uluru"),
    "preset": ("Preset", "Preset"),
    "预设": ("Preset", "Preset"),
    "effect": ("Effect", "Spark"),
    "spark": ("Effect", "Spark"),
    "vfx": ("Effect", "Spark"),
    "特效": ("Effect", "Spark"),
    "logic": ("Logic", "Galaxy"),
    "galaxy": ("Logic", "Galaxy"),
    "逻辑": ("Logic", "Galaxy"),
    "rngl": ("RNGL", "RNGL"),
    "preview": ("RNGL", "RNGL"),
}


def _is_bgra_all_black(buf, width, height):
    """Fast strided check whether a 32-bit BGRA buffer is blank (100% black OR 100% white)."""
    total_pixels = int(width) * int(height)
    if total_pixels <= 0 or len(buf) < total_pixels * 4:
        return True
    step = max(1, total_pixels // 4096)
    mv = memoryview(buf)
    all_black = True
    all_white = True
    for px in range(0, total_pixels, step):
        off = px * 4
        b, g, r = mv[off], mv[off + 1], mv[off + 2]
        if b != 0 or g != 0 or r != 0:
            all_black = False
        if b != 255 or g != 255 or r != 255:
            all_white = False
        if not all_black and not all_white:
            return False
    return all_black or all_white


def _is_qimage_all_black(qimg):
    """Fast strided check whether a PyQt5 QImage is 100% black."""
    if qimg is None or qimg.isNull():
        return True
    w = int(qimg.width())
    h = int(qimg.height())
    if w <= 0 or h <= 0:
        return True
    step_x = max(1, w // 64)
    step_y = max(1, h // 64)
    for y in range(0, h, step_y):
        for x in range(0, w, step_x):
            rgb = int(qimg.pixel(x, y)) & 0x00FFFFFF
            if rgb != 0:
                return False
    return True


def _win32_capture_bgra(hwnd, use_desktop_dc=False, crop_rect=None):
    """
    Capture an HWND to raw top-down 32-bit BGRA bytes via Win32 PrintWindow(PW_RENDERFULLCONTENT=2)
    or DWM-composited desktop BitBlt (fixes DX11 Flip-Model pure-black QScreen.grabWindow captures).
    Returns (bgra_bytes, width, height) or (None, 0, 0).
    """
    if os.name != "nt" or not hwnd:
        return None, 0, 0

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_int32),
            ("biHeight", ctypes.c_int32),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_int32),
            ("biYPelsPerMeter", ctypes.c_int32),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.restype = ctypes.c_int
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    user32.PrintWindow.restype = ctypes.c_int

    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.BitBlt.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_uint32,
    ]
    gdi32.BitBlt.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_void_p, ctypes.POINTER(_BITMAPINFOHEADER), ctypes.c_uint,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteObject.restype = ctypes.c_int
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.restype = ctypes.c_int

    rect = _RECT()
    if not user32.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(rect)):
        return None, 0, 0
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w <= 0 or h <= 0:
        return None, 0, 0

    src_dc = None
    mem_dc = None
    hbmp = None
    old_obj = None
    try:
        src_dc = user32.GetDC(None)
        if not src_dc:
            return None, 0, 0
        mem_dc = gdi32.CreateCompatibleDC(src_dc)
        if not mem_dc:
            return None, 0, 0
        hbmp = gdi32.CreateCompatibleBitmap(src_dc, w, h)
        if not hbmp:
            return None, 0, 0
        old_obj = gdi32.SelectObject(mem_dc, hbmp)

        if use_desktop_dc:
            SRCCOPY_CAPTUREBLT = 0x00CC0020 | 0x40000000
            ok = gdi32.BitBlt(mem_dc, 0, 0, w, h, src_dc, int(rect.left), int(rect.top), SRCCOPY_CAPTUREBLT)
        else:
            PW_RENDERFULLCONTENT = 0x00000002
            ok = user32.PrintWindow(ctypes.c_void_p(int(hwnd)), mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            return None, 0, 0

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        buf = (ctypes.c_ubyte * (w * h * 4))()
        lines = gdi32.GetDIBits(mem_dc, hbmp, 0, h, ctypes.byref(buf), ctypes.byref(bmi), 0)
        if lines <= 0:
            return None, 0, 0

        raw = bytes(buf)
        if crop_rect is not None:
            cx, cy, cw, ch = crop_rect
            cx = max(0, min(int(cx), w - 1))
            cy = max(0, min(int(cy), h - 1))
            cw = max(1, min(int(cw), w - cx))
            ch = max(1, min(int(ch), h - cy))
            stride = w * 4
            row_bytes = cw * 4
            cropped = bytearray(cw * ch * 4)
            for row in range(ch):
                src_off = (cy + row) * stride + cx * 4
                dst_off = row * row_bytes
                cropped[dst_off : dst_off + row_bytes] = raw[src_off : src_off + row_bytes]
            return bytes(cropped), cw, ch
        return raw, w, h
    except Exception:
        return None, 0, 0
    finally:
        if old_obj and mem_dc:
            try:
                gdi32.SelectObject(mem_dc, old_obj)
            except Exception:
                pass
        if hbmp:
            try:
                gdi32.DeleteObject(hbmp)
            except Exception:
                pass
        if mem_dc:
            try:
                gdi32.DeleteDC(mem_dc)
            except Exception:
                pass
        if src_dc:
            try:
                user32.ReleaseDC(None, src_dc)
            except Exception:
                pass


def _win32_get_window_rect(hwnd):
    if os.name != "nt" or not hwnd:
        return None

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
        user32.GetWindowRect.restype = ctypes.c_int
        r = _RECT()
        if user32.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(r)):
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass
    return None


def _win32_get_root_hwnd(hwnd):
    if os.name != "nt" or not hwnd:
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetAncestor.restype = ctypes.c_void_p
        GA_ROOT = 2
        root = user32.GetAncestor(ctypes.c_void_p(int(hwnd)), GA_ROOT)
        return int(root) if root else None
    except Exception:
        return None


def _win32_is_window_occluded(hwnd):
    """Return True if another unrelated top-level window sits above the center of hwnd."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        rect = _win32_get_window_rect(hwnd)
        if not rect:
            return False
        cx = int((rect[0] + rect[2]) // 2)
        cy = int((rect[1] + rect[3]) // 2)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.WindowFromPoint.argtypes = [_POINT]
        user32.WindowFromPoint.restype = ctypes.c_void_p
        top_hwnd = user32.WindowFromPoint(_POINT(cx, cy))
        if not top_hwnd:
            return False
        top_root = _win32_get_root_hwnd(int(top_hwnd)) or int(top_hwnd)
        my_root = _win32_get_root_hwnd(int(hwnd)) or int(hwnd)
        return top_root != my_root
    except Exception:
        return False


def _find_best_main_window(acc, app=None):
    """Find the real visible MC_Editor shell window (e.g. 2282x1169 MCTabbedWindow), avoiding hidden 285x100 Sunshine.MainWindow stubs."""
    best = None
    best_score = -1
    if app is not None:
        try:
            for w in app.topLevelWidgets():
                try:
                    if not w.isVisible():
                        continue
                    ww = int(w.width())
                    wh = int(w.height())
                    if ww < 64 or wh < 64:
                        continue
                    area = ww * wh
                    cls_name = type(w).__name__
                    bonus = 100000000 if "TabbedWindow" in cls_name or "MainWindow" in cls_name else 0
                    score = area + bonus
                    if score > best_score:
                        best_score = score
                        best = w
                except Exception:
                    continue
        except Exception:
            pass
    if best is not None:
        return best
    sunshine = acc.get_sunshine()
    return getattr(sunshine, "MainWindow", None) if sunshine else None


def _win32_focus_hwnd(hwnd):
    """Restore (if minimized) and bring hwnd to foreground on Windows."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = ctypes.c_int
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
        user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
        user32.BringWindowToTop.restype = ctypes.c_int
        h = ctypes.c_void_p(int(hwnd))
        if user32.IsIconic(h):
            user32.ShowWindow(h, 9)  # SW_RESTORE
        user32.BringWindowToTop(h)
        user32.SetForegroundWindow(h)
        return True
    except Exception:
        return False


def _normalize_genesis_fill_args(call_args):
    """
    Normalize friendly Genesis.Fill(matinfo) inputs so callers do not hit KeyError('id'/'auxid').
    Expected RPC shape: args = [ [ {"id": "minecraft:stone", "auxid": 0, "percent": 100, "weight": 100}, ... ] ]
    """
    if not call_args:
        return []

    def _norm_entry(item):
        if isinstance(item, str):
            return {"id": item, "auxid": 0, "percent": 100, "weight": 100}
        if isinstance(item, dict):
            d = dict(item)
            if "id" not in d and "name" in d:
                d["id"] = d.pop("name")
            if "auxid" not in d:
                if "aux" in d:
                    d["auxid"] = d.pop("aux")
                elif "data" in d:
                    d["auxid"] = d.pop("data")
                else:
                    d["auxid"] = 0
            if "percent" not in d:
                d["percent"] = 100
            if "weight" not in d:
                d["weight"] = d.get("percent", 100)
            return d
        return item

    first = call_args[0]
    if isinstance(first, str):
        return [[_norm_entry(first)]]
    if isinstance(first, dict):
        return [[_norm_entry(first)]]
    if isinstance(first, list):
        return [[_norm_entry(x) for x in first]]
    return list(call_args)


def _safe_serialize(val, depth=0, max_depth=4):
    if depth >= max_depth:
        return repr(val)
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, bytes):
        return val.decode("utf-8", "replace")
    if isinstance(val, (list, tuple)):
        return [_safe_serialize(v, depth + 1, max_depth) for v in val[:200]]
    if isinstance(val, set):
        return [_safe_serialize(v, depth + 1, max_depth) for v in list(val)[:200]]
    if isinstance(val, dict):
        out = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 200:
                out["__truncated__"] = len(val) - 200
                break
            out[str(k)] = _safe_serialize(v, depth + 1, max_depth)
        return out
    if hasattr(val, "x") and hasattr(val, "y") and callable(getattr(val, "x")):
        try:
            if hasattr(val, "width") and hasattr(val, "height"):
                return {
                    "x": val.x(),
                    "y": val.y(),
                    "width": val.width(),
                    "height": val.height(),
                }
            return {"x": val.x(), "y": val.y()}
        except Exception:
            pass
    if hasattr(val, "toDict") and callable(val.toDict):
        try:
            return _safe_serialize(val.toDict(), depth + 1, max_depth)
        except Exception:
            pass
    return repr(val)


def _call_maybe(obj, attr_names, *args, **kwargs):
    if obj is None:
        return False, None
    if isinstance(attr_names, str):
        attr_names = [attr_names]
    for name in attr_names:
        fn = getattr(obj, name, None)
        if callable(fn):
            try:
                return True, fn(*args, **kwargs)
            except Exception:
                continue
    return False, None


def _sp_get(sp, *keys):
    """Read an attribute or dict key from MCController.studioParam (StudioParam object or dict)."""
    if sp is None:
        return None
    if isinstance(sp, dict):
        for k in keys:
            val = sp.get(k)
            if val is not None and val != "":
                return val
        return None
    for k in keys:
        val = getattr(sp, k, None)
        if val is not None and val != "":
            return val
    return None


def _is_sunshine_callback(obj):
    return (
        obj is not None
        and hasattr(obj, "on_result")
        and callable(getattr(obj, "on_result", None))
        and hasattr(obj, "status")
        and hasattr(obj, "WAITING")
    )


class EditorAccessor(object):
    """Defensive runtime accessor for Sunshine / MC_Editor live objects."""

    def get_sunshine(self):
        try:
            import Sunshine
            return Sunshine
        except Exception:
            return None

    def get_plugin_manager(self):
        try:
            from PluginManager import PluginManager
            return PluginManager
        except Exception:
            return None

    def get_module(self, name):
        """Return top-level loaded plugin package module (where MC/Uluru/Preset/Spark/Lightning store singletons)."""
        mod = sys.modules.get(name)
        if mod is not None:
            return mod
        try:
            return __import__(name)
        except Exception:
            return None

    def get_plugin(self, name):
        pm = self.get_plugin_manager()
        if pm is None:
            return None
        try:
            return pm.getPlugin(name)
        except Exception:
            return None

    def get_controller(self, plugin_name):
        # 1. Verified primary location: top-level package module (e.g. MC.Controller, Spark.Controller, Lightning.Controller)
        mod = self.get_module(plugin_name)
        if mod is not None:
            ctrl = getattr(mod, "Controller", None)
            if ctrl is not None:
                return ctrl

        # 2. Fallback: Plugin instance attribute or getController()
        plugin = self.get_plugin(plugin_name)
        if plugin is not None:
            for attr in ("Controller", "controller", "getController"):
                val = getattr(plugin, attr, None)
                if callable(val):
                    try:
                        res = val()
                        if res is not None:
                            return res
                    except Exception:
                        continue
                elif val is not None:
                    return val
        return None

    def get_plugin_main_window(self, plugin_name):
        mod = self.get_module(plugin_name)
        if mod is not None:
            win = getattr(mod, "MainWindow", None)
            if win is not None:
                return win
        plugin = self.get_plugin(plugin_name)
        if plugin is not None:
            win = getattr(plugin, "MainWindow", None)
            if win is not None:
                return win
            if hasattr(plugin, "getWindow"):
                try:
                    return plugin.getWindow()
                except Exception:
                    pass
        return None

    def get_rpc_service(self):
        try:
            from Sunshine import Services
            svc = Services.GetService("RPC")
            if svc is not None:
                return svc
        except Exception:
            pass
        atmo = self.get_plugin("Atmosphere")
        if atmo is not None:
            for attr in ("rpcService", "RPCService", "rpcMgr"):
                val = getattr(atmo, attr, None)
                if val is not None:
                    return val
        return None

    def is_rpc_connected(self):
        """Real check for embedded editor game RPC connection (avoids GetClientPluginProxy false positive)."""
        rpc_svc = self.get_rpc_service()
        if rpc_svc is None:
            return False
        ok, addr = _call_maybe(rpc_svc, ["GetMainClientAddress"])
        if ok and addr:
            return True
        ok, mgr = _call_maybe(rpc_svc, ["GetClientProxyManager"])
        if ok and mgr is not None:
            ok2, main_proxy = _call_maybe(mgr, ["get_main_client_proxy"])
            if ok2 and main_proxy is not None:
                return True
        return False

    def canonical_plugin_name(self, plugin_name):
        if plugin_name in PLUGIN_SERVER_UUIDS:
            return plugin_name
        low = str(plugin_name).lower()
        for k in PLUGIN_SERVER_UUIDS:
            if k.lower() == low:
                return k
        return str(plugin_name)

    def resolve_plugin_uuid(self, plugin_name):
        canon = self.canonical_plugin_name(plugin_name)
        if canon in PLUGIN_SERVER_UUIDS:
            return PLUGIN_SERVER_UUIDS[canon]
        if "-" in str(plugin_name) and len(str(plugin_name)) == 36:
            return str(plugin_name)
        mod = self.get_module(canon)
        if mod is not None and getattr(mod, "UUID", None):
            return str(mod.UUID)
        plugin = self.get_plugin(canon)
        if plugin is not None and getattr(plugin, "UUID", None):
            return str(plugin.UUID)
        return None

    def get_rpc_client_class(self, plugin_name):
        canon = self.canonical_plugin_name(plugin_name)
        spec = PLUGIN_CLIENT_CLASSES.get(canon)
        if not spec:
            return None
        mod_path, cls_name = spec
        try:
            mod = __import__(mod_path, fromlist=[cls_name])
            return getattr(mod, cls_name, None)
        except Exception:
            return None

    def get_known_rpc_methods(self, plugin_name):
        cls = self.get_rpc_client_class(plugin_name)
        if cls is None:
            return None
        methods = {}
        for name in dir(cls):
            if name.startswith("_") or name in ("Register", "getRegisterDict"):
                continue
            member = getattr(cls, name, None)
            if callable(member):
                methods[name] = member
        return methods

    def get_rpc_proxy(self, plugin_name):
        rpc_svc = self.get_rpc_service()
        if rpc_svc is None:
            return None
        uuid_str = self.resolve_plugin_uuid(plugin_name)
        if not uuid_str:
            return None
        for method_name in ("GetClientPluginProxy", "getClientPluginProxy"):
            fn = getattr(rpc_svc, method_name, None)
            if callable(fn):
                try:
                    proxy = fn(uuid_str)
                    if proxy is not None:
                        return proxy
                except Exception:
                    pass
        return None

    def _await_callback(self, cb, timeout=15.0):
        """
        Resolve a SunshineRPC asynchronous Callback object cleanly without returning repr().
        Pumps SimpleRPCService.Update() and Qt events while waiting.
        """
        state = {"done": False, "result": None, "error": None}

        if getattr(cb, "status", None) == getattr(cb, "RESULT", -999):
            return getattr(cb, "result", None)
        if getattr(cb, "status", None) == getattr(cb, "ERROR", -999):
            raise ActionError("SunshineRPC error: %s" % (getattr(cb, "error", None),), code=-32011)

        def _on_res(*args):
            state["done"] = True
            state["result"] = args[0] if len(args) == 1 else list(args)

        def _on_err(*args):
            state["done"] = True
            state["error"] = args[0] if len(args) == 1 else list(args)

        try:
            cb.on_result(_on_res)
        except Exception:
            pass
        if hasattr(cb, "on_error") and callable(cb.on_error):
            try:
                cb.on_error(_on_err)
            except Exception:
                pass

        rpc_svc = self.get_rpc_service()
        deadline = time.time() + float(timeout)
        waiting_status = getattr(cb, "WAITING", None)
        result_status = getattr(cb, "RESULT", None)
        error_status = getattr(cb, "ERROR", None)
        canceled_status = getattr(cb, "CANCELED", None)

        while time.time() < deadline:
            if state["done"]:
                if state["error"] is not None:
                    raise ActionError("SunshineRPC error: %s" % (state["error"],), code=-32011)
                return state["result"]

            cur_status = getattr(cb, "status", None)
            if cur_status is not None and cur_status != waiting_status:
                if cur_status == result_status:
                    return getattr(cb, "result", None)
                if cur_status == error_status:
                    raise ActionError("SunshineRPC error: %s" % (getattr(cb, "error", None),), code=-32011)
                if cur_status == canceled_status:
                    raise ActionError("SunshineRPC call was canceled", code=-32012)
                break

            if rpc_svc is not None and hasattr(rpc_svc, "Update"):
                try:
                    rpc_svc.Update()
                except Exception:
                    pass
            elif hasattr(cb, "agent") and cb.agent is not None and hasattr(cb.agent, "update"):
                try:
                    cb.agent.update()
                except Exception:
                    pass

            # Do NOT call QCoreApplication.processEvents() here: rpc_svc.Update() polls sockets
            # directly, whereas processEvents() reenters drain_pending() / breaks QUndoStack macros.
            time.sleep(0.01)

        if hasattr(cb, "cancel") and callable(cb.cancel):
            try:
                cb.cancel()
            except Exception:
                pass
        raise ActionError("SunshineRPC call timed out after %.1fs" % float(timeout), code=-32001)

    def call_rpc(
        self,
        plugin_name,
        method_name,
        args=None,
        kwargs=None,
        await_result=True,
        rpc_timeout=15.0,
        allow_unknown=False,
    ):
        canon = self.canonical_plugin_name(plugin_name)
        proxy = self.get_rpc_proxy(canon)
        if proxy is None:
            raise ActionError(
                "RPC client proxy not available for plugin '%s' (is the embedded editor game connected?)" % canon,
                code=-32010,
            )

        # Validate method existence against SunshineSDK.<Plugin>Client when available (avoids ClientPluginProxy.__getattr__ trap)
        if not allow_unknown:
            known = self.get_known_rpc_methods(canon)
            if known is not None and method_name not in known:
                raise ActionError(
                    "RPC method '%s' does not exist on %sPluginClient" % (method_name, canon),
                    code=-32601,
                )

        # In real MC_Editor, verify embedded game connection before dispatching
        rpc_svc = self.get_rpc_service()
        if rpc_svc is not None and not self.is_rpc_connected():
            raise ActionError(
                "Embedded editor game RPC is not connected (cannot invoke %s.%s)" % (canon, method_name),
                code=-32010,
            )

        fn = getattr(proxy, method_name, None)
        if not callable(fn):
            raise ActionError(
                "RPC method '%s' not found on plugin proxy '%s'" % (method_name, canon),
                code=-32601,
            )
        call_args = list(args) if args else []
        call_kwargs = dict(kwargs) if kwargs else {}
        res = fn(*call_args, **call_kwargs)

        if await_result and _is_sunshine_callback(res):
            resolved = self._await_callback(res, timeout=rpc_timeout)
            return _safe_serialize(resolved)
        return _safe_serialize(res)

    def get_undo_stack(self):
        sunshine = self.get_sunshine()
        if sunshine is not None:
            us = getattr(sunshine, "UndoStack", None)
            if us is not None:
                return us
            mw = getattr(sunshine, "MainWindow", None)
            if mw is not None and hasattr(mw, "getUndoStack"):
                try:
                    return mw.getUndoStack()
                except Exception:
                    pass
        return None

    def get_tabbed_window_manager(self):
        sunshine = self.get_sunshine()
        if sunshine is not None:
            twm = getattr(sunshine, "TabbedWindowManager", None)
            if twm is not None:
                return twm
        try:
            from Manager.TabbedWindowManager import TabbedWindowManager
            return TabbedWindowManager.instance()
        except Exception:
            return None

    def get_game_hwnd(self):
        # 1. Direct module global MC.GameHwnd
        mc_mod = self.get_module("MC")
        if mc_mod is not None:
            hwnd = getattr(mc_mod, "GameHwnd", None)
            if isinstance(hwnd, int) and hwnd > 0:
                return hwnd
        # 2. Lightning.Controller.getGameWindowHwnd() (can raise AttributeError when gameProcess is None)
        ctrl = self.get_controller("Lightning")
        if ctrl is not None:
            try:
                ok, hwnd = _call_maybe(ctrl, ["getGameWindowHwnd"])
                if ok and isinstance(hwnd, int) and hwnd > 0:
                    return hwnd
            except Exception:
                return None
        return None

    def get_mcgui_manager(self):
        uluru_mod = self.get_module("Uluru")
        if uluru_mod is not None:
            mgr = getattr(uluru_mod, "McguiManager", None)
            if mgr is not None:
                return mgr
        uluru_plug = self.get_plugin("Uluru")
        if uluru_plug is not None:
            for attr in ("McguiManager", "mcguiManager"):
                val = getattr(uluru_plug, attr, None)
                if val is not None:
                    return val
        return None

    def get_preset_manager(self):
        preset_mod = self.get_module("Preset")
        if preset_mod is not None:
            for attr in ("PresetManager", "PresetManagerSingleton"):
                val = getattr(preset_mod, attr, None)
                if val is not None and not isinstance(val, type):
                    return val
        try:
            from Preset.Controller.PresetManager import PresetManagerSingleton
            if PresetManagerSingleton is not None and not isinstance(PresetManagerSingleton, type):
                return PresetManagerSingleton
        except Exception:
            pass
        preset_plug = self.get_plugin("Preset")
        if preset_plug is not None:
            for attr in ("PresetManager", "presetManager"):
                val = getattr(preset_plug, attr, None)
                if val is not None:
                    return val
        return None

    def get_project_snapshot(self):
        info = {
            "project_path": None,
            "level_path": None,
            "namespace": None,
            "dimension": None,
            "fov": None,
            "work_id": None,
            "work_name": None,
            "current_editor": None,
            "rpc_connected": self.is_rpc_connected(),
            "game_hwnd": self.get_game_hwnd(),
        }
        mc_mod = self.get_module("MC")
        if mc_mod is not None:
            cur_ed = getattr(mc_mod, "CurrentEditor", None)
            if cur_ed is not None:
                info["current_editor"] = str(cur_ed)

        mc_ctrl = self.get_controller("MC")
        if mc_ctrl is not None:
            # Read StudioParam (real MC_Editor stores a StudioParam instance, NOT a dict)
            sp = getattr(mc_ctrl, "studioParam", None) or getattr(mc_ctrl, "_studioParam", None)
            if sp is not None:
                wid = _sp_get(sp, "uniqueId", "Id", "id")
                wname = _sp_get(sp, "editName", "EditName", "name")
                wpath = _sp_get(
                    sp,
                    "editPath",
                    "EditPath",
                    "saveBackAddOnPath",
                    "SaveBackAddOnPath",
                    "saveBackMapPath",
                    "SaveBackMapPath",
                )
                wns = _sp_get(sp, "studioNameSpace", "NameSpace", "namespace")
                if wid is not None:
                    info["work_id"] = str(wid)
                if wname is not None:
                    info["work_name"] = str(wname)
                if wpath is not None:
                    info["project_path"] = str(wpath)
                if wns is not None:
                    info["namespace"] = str(wns)

            ok, lvl = _call_maybe(mc_ctrl, ["getLevelPath"])
            if ok and lvl:
                info["level_path"] = str(lvl)
                if not info["project_path"]:
                    info["project_path"] = str(lvl)
            if not info["namespace"]:
                ok, ns = _call_maybe(mc_ctrl, ["getNamespace"])
                if ok and ns:
                    info["namespace"] = str(ns)

            # Read cached mc_ctrl.dimension attribute instead of calling mc_ctrl.getDimension()
            # (MCController.getDimension() fires an async RPC and returns None every 5s!).
            dim_attr = getattr(mc_ctrl, "dimension", None)
            if dim_attr is not None and not callable(dim_attr):
                info["dimension"] = dim_attr

            fov_attr = getattr(mc_ctrl, "fov", None)
            if fov_attr is not None and not callable(fov_attr):
                info["fov"] = fov_attr
            else:
                ok, fov = _call_maybe(mc_ctrl, ["getFov"])
                if ok and fov is not None:
                    info["fov"] = fov

        rpc_svc = self.get_rpc_service()
        if rpc_svc is not None and info["rpc_connected"]:
            ok, addr = _call_maybe(rpc_svc, ["GetMainClientAddress"])
            if ok and addr:
                info["rpc_client_address"] = _safe_serialize(addr)
        return info


def register_editor_handlers(registry, accessor=None):
    """Register all NetEase MC_Editor action handlers on the given registry."""
    acc = accessor or EditorAccessor()

    # =========================================================================
    # 1. Core / Lifecycle / Window / Undo / Screenshot
    # =========================================================================
    @registry.register(
        name="get_editor_status",
        description="Get live MC_Editor status, open project info, dimension, plugins, and embedded game RPC state.",
        category="core",
        mutates=False,
    )
    def _get_editor_status(params):
        snap = acc.get_project_snapshot()
        pm = acc.get_plugin_manager()
        loaded_plugins = []
        if pm is not None:
            ok, plugs = _call_maybe(pm, ["getLoadedPlugins"])
            if ok and plugs:
                loaded_plugins = sorted(list(plugs.keys()) if isinstance(plugs, dict) else list(plugs))
        snap["loaded_plugins"] = loaded_plugins
        snap["pid"] = os.getpid()
        snap["python_exec_enabled"] = os.environ.get("MC_EDITOR_MCP_ALLOW_PYTHON") == "1"

        sunshine = acc.get_sunshine()
        if sunshine is not None:
            raw_state = _safe_serialize(getattr(sunshine, "SunshineState", None))
            snap["raw_sunshine_state"] = raw_state
            mw = getattr(sunshine, "MainWindow", None)
            mw_visible = False
            if mw is not None and hasattr(mw, "windowTitle"):
                try:
                    snap["main_window_title"] = str(mw.windowTitle())
                    mw_visible = bool(mw.isVisible()) if hasattr(mw, "isVisible") else False
                except Exception:
                    pass
            # MC_Editor leaves Sunshine.SunshineState at PreInitializing after boot; derive practical state
            if snap.get("rpc_connected") and (mw_visible or snap.get("work_id")):
                snap["sunshine_state"] = "Ready"
            else:
                snap["sunshine_state"] = raw_state
        return snap

    @registry.register(
        name="list_plugins",
        description="List loaded Sunshine plugins and real RPC availability inside MC_Editor.",
        category="core",
        mutates=False,
    )
    def _list_plugins(params):
        pm = acc.get_plugin_manager()
        rpc_live = acc.is_rpc_connected()
        loaded = []
        if pm is not None:
            ok, plugs = _call_maybe(pm, ["getLoadedPlugins"])
            if ok and isinstance(plugs, dict):
                for name, inst in sorted(plugs.items()):
                    loaded.append(
                        {
                            "name": str(name),
                            "class": type(inst).__name__,
                            "has_controller": acc.get_controller(name) is not None,
                            "has_rpc_proxy": rpc_live and (acc.get_rpc_proxy(name) is not None),
                        }
                    )
        return {"count": len(loaded), "rpc_connected": rpc_live, "plugins": loaded}

    @registry.register(
        name="list_windows",
        description="List open top-level Qt windows and TabbedWindowManager views in MC_Editor (defaults to visible_only=True).",
        category="core",
        params_schema={
            "type": "object",
            "properties": {
                "visible_only": {"type": "boolean"},
            },
        },
        mutates=False,
    )
    def _list_windows(params):
        visible_only = bool(params.get("visible_only", True))
        top_windows = []
        total_top = 0
        hidden_filtered = 0
        try:
            from PyQt5.QtWidgets import QApplication
            app = QApplication.instance()
            if app is not None:
                for w in app.topLevelWidgets():
                    total_top += 1
                    try:
                        vis = bool(w.isVisible())
                        if visible_only and not vis:
                            hidden_filtered += 1
                            continue
                        geo = w.geometry()
                        top_windows.append(
                            {
                                "class": type(w).__name__,
                                "object_name": str(w.objectName()),
                                "title": str(w.windowTitle()),
                                "visible": vis,
                                "active": bool(w.isActiveWindow()),
                                "geometry": {
                                    "x": geo.x(),
                                    "y": geo.y(),
                                    "width": geo.width(),
                                    "height": geo.height(),
                                },
                            }
                        )
                    except Exception:
                        continue
        except Exception:
            pass

        tabs = []
        twm = acc.get_tabbed_window_manager()
        if twm is not None:
            ok, tws = _call_maybe(twm, ["getTabbedWindows"])
            if ok and tws:
                for tw in tws:
                    try:
                        vis = bool(tw.isVisible()) if hasattr(tw, "isVisible") else None
                        if visible_only and vis is False:
                            continue
                        tabs.append(
                            {
                                "class": type(tw).__name__,
                                "title": str(tw.windowTitle()) if hasattr(tw, "windowTitle") else repr(tw),
                                "visible": vis,
                            }
                        )
                    except Exception:
                        continue
        return {
            "visible_only": visible_only,
            "total_top_windows": total_top,
            "hidden_filtered_count": hidden_filtered,
            "top_windows": top_windows,
            "tabbed_windows": tabs,
        }

    @registry.register(
        name="switch_sub_editor",
        description="Switch active sub-editor inside MC_Editor (Map, Addon, Effect, UI, Preset, Logic, RNGL).",
        category="core",
        params_schema={
            "type": "object",
            "properties": {"editor": {"type": "string"}},
            "required": ["editor"],
        },
        mutates=True,
    )
    def _switch_sub_editor(params):
        raw = str(params["editor"]).strip()
        if not raw:
            raise ActionError("Parameter 'editor' is required", code=-32602)

        editor_key, plugin_name = SUB_EDITOR_KEY_MAP.get(raw.lower(), (raw, raw))

        # 1. Verified primary path: MC.Controller.switchManager.setCurrentEditor(editor_key)
        mc_ctrl = acc.get_controller("MC")
        switch_mgr = getattr(mc_ctrl, "switchManager", None) if mc_ctrl is not None else None
        if switch_mgr is not None and hasattr(switch_mgr, "setCurrentEditor"):
            switch_mgr.setCurrentEditor(editor_key)
            return {"switched": True, "editor": editor_key, "plugin": plugin_name, "method": "MC.Controller.switchManager.setCurrentEditor"}

        # 2. Fallback: package module MainWindow + TabbedWindowManager
        win = acc.get_plugin_main_window(plugin_name)
        twm = acc.get_tabbed_window_manager()
        if win is not None and twm is not None:
            for fn_name in ("setCurrentView", "showView"):
                fn = getattr(twm, fn_name, None)
                if callable(fn):
                    fn(win)
                    return {"switched": True, "editor": editor_key, "plugin": plugin_name, "method": "TabbedWindowManager.%s" % fn_name}

        raise ActionError("Could not switch to sub-editor '%s' (key=%s, plugin=%s)" % (raw, editor_key, plugin_name))

    @registry.register(
        name="save_project",
        description="Save the currently open project/map in MC_Editor (and optionally Uluru UI project via SaveProjectSync).",
        category="core",
        params_schema={
            "type": "object",
            "properties": {"include_ui": {"type": "boolean"}},
        },
        mutates=True,
    )
    def _save_project(params):
        results = {}
        mc_ctrl = acc.get_controller("MC")
        if mc_ctrl is not None:
            ok, res = _call_maybe(mc_ctrl, ["_doSave", "_saveMap"])
            results["mc_controller_save"] = {"invoked": ok, "result": _safe_serialize(res)}

        if acc.is_rpc_connected() and acc.get_rpc_proxy("MC") is not None:
            try:
                results["rpc_save_map"] = acc.call_rpc("MC", "SaveMap")
            except Exception as exc:
                results["rpc_save_map_error"] = str(exc)

        if params.get("include_ui"):
            mgr = acc.get_mcgui_manager()
            if mgr is not None:
                ok, res = _call_maybe(mgr, ["SaveProjectSync"])
                results["ui_save"] = {"invoked": ok, "result": _safe_serialize(res)}
            else:
                results["ui_save"] = {"invoked": False, "reason": "Uluru.McguiManager not active"}
        return {"ok": True, "details": results}

    @registry.register(
        name="reload_editor_resources",
        description="Reload addon, map, parts, or models inside MC_Editor.",
        category="core",
        params_schema={
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["addon", "map", "parts", "models"]},
                "addon_path": {"type": "string"},
            },
        },
        mutates=True,
    )
    def _reload_editor_resources(params):
        target = str(params.get("target") or "addon").lower()
        if target == "addon":
            return {
                "target": target,
                "result": acc.call_rpc("MC", "ReloadAddon"),
                "note": (
                    "MC.ReloadAddon refreshes resource/addon caches, but newly added behavior_pack/entities/*.json "
                    "or new Python scripts require target='map' (MC.ReloadMap) to register on the embedded server "
                    "(call save_project first to preserve unsaved terrain)."
                ),
            }
        if target == "map":
            return {"target": target, "result": acc.call_rpc("MC", "ReloadMap")}
        if target == "parts":
            addon_path = params.get("addon_path")
            if not addon_path:
                snap = acc.get_project_snapshot()
                addon_path = snap.get("project_path") or ""
            return {"target": target, "addon_path": addon_path, "result": acc.call_rpc("MC", "ReloadParts", args=[addon_path])}
        if target == "models":
            mc_ctrl = acc.get_controller("MC")
            addon_ctrl = getattr(mc_ctrl, "addonCtrl", None) or getattr(mc_ctrl, "addonController", None) if mc_ctrl else None
            ok, res = _call_maybe(addon_ctrl, ["refreshModelInfo"])
            return {"target": target, "invoked": ok, "result": _safe_serialize(res)}
        raise ActionError("Unknown reload target: %s" % target, code=-32602)

    @registry.register(
        name="undo",
        description="Trigger Undo in MC_Editor (scope: auto, qt, preset, genesis).",
        category="core",
        params_schema={"type": "object", "properties": {"scope": {"type": "string"}}},
        mutates=True,
    )
    def _undo(params):
        scope = str(params.get("scope") or "auto").lower()
        if scope == "preset":
            return {"scope": "preset", "result": acc.call_rpc("MC", "PresetUndo")}
        if scope == "genesis":
            return {"scope": "genesis", "result": acc.call_rpc("Genesis", "Undo")}
        us = acc.get_undo_stack()
        if us is not None and hasattr(us, "canUndo") and us.canUndo():
            text = us.undoText() if hasattr(us, "undoText") else ""
            us.undo()
            return {"scope": "qt", "undone": True, "text": str(text)}
        if scope == "auto" and acc.is_rpc_connected() and acc.get_rpc_proxy("Genesis") is not None:
            return {"scope": "genesis", "result": acc.call_rpc("Genesis", "Undo")}
        return {"scope": scope, "undone": False, "reason": "Nothing to undo"}

    @registry.register(
        name="redo",
        description="Trigger Redo in MC_Editor (scope: auto, qt, preset, genesis).",
        category="core",
        params_schema={"type": "object", "properties": {"scope": {"type": "string"}}},
        mutates=True,
    )
    def _redo(params):
        scope = str(params.get("scope") or "auto").lower()
        if scope == "preset":
            return {"scope": "preset", "result": acc.call_rpc("MC", "PresetRedo")}
        if scope == "genesis":
            return {"scope": "genesis", "result": acc.call_rpc("Genesis", "Redo")}
        us = acc.get_undo_stack()
        if us is not None and hasattr(us, "canRedo") and us.canRedo():
            text = us.redoText() if hasattr(us, "redoText") else ""
            us.redo()
            return {"scope": "qt", "redone": True, "text": str(text)}
        if scope == "auto" and acc.is_rpc_connected() and acc.get_rpc_proxy("Genesis") is not None:
            return {"scope": "genesis", "result": acc.call_rpc("Genesis", "Redo")}
        return {"scope": scope, "redone": False, "reason": "Nothing to redo"}

    @registry.register(
        name="get_undo_state",
        description="Inspect current Qt SUndoStack undo/redo availability and labels.",
        category="core",
        mutates=False,
    )
    def _get_undo_state(params):
        us = acc.get_undo_stack()
        if us is None:
            return {"available": False}
        return {
            "available": True,
            "can_undo": bool(us.canUndo()) if hasattr(us, "canUndo") else False,
            "can_redo": bool(us.canRedo()) if hasattr(us, "canRedo") else False,
            "undo_text": str(us.undoText()) if hasattr(us, "undoText") else "",
            "redo_text": str(us.redoText()) if hasattr(us, "redoText") else "",
            "count": int(us.count()) if hasattr(us, "count") else 0,
            "index": int(us.index()) if hasattr(us, "index") else 0,
        }

    @registry.register(
        name="capture_screenshot",
        description="Capture PNG screenshot of MC_Editor viewport (requires valid embedded GameHwnd), main_window (uses occlusion-free Qt grab first), or MC.TakePicture(width, height). Optional focus_first=True brings MC_Editor to front before capture.",
        category="core",
        params_schema={
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["viewport", "main_window", "take_picture"]},
                "output_path": {"type": "string"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "return_base64": {"type": "boolean"},
                "focus_first": {"type": "boolean"},
            },
        },
        mutates=False,
        allow_in_batch=False,
    )
    def _capture_screenshot(params):
        target = str(params.get("target") or "viewport").lower()
        out_path = params.get("output_path")
        return_b64 = bool(params.get("return_base64", False))
        focus_first = bool(params.get("focus_first", False))

        if not out_path:
            ext = ".png"
            out_path = os.path.join(
                get_screenshots_dir(),
                "mc_editor_%s_%d%s" % (target, int(time.time() * 1000), ext),
            )
        else:
            out_path = os.path.abspath(out_path)
            parent = os.path.dirname(out_path)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent)

        if target == "take_picture":
            # Verified signature: MCPluginClient.TakePicture(self, width, height) -> writes <level_path>/world_icon.jpeg
            width = int(params.get("width") or 1280)
            height = int(params.get("height") or 720)
            snap = acc.get_project_snapshot()
            candidate_icons = []
            for base_dir in (snap.get("level_path"), snap.get("project_path")):
                if base_dir and os.path.isdir(base_dir):
                    cand = os.path.join(base_dir, "world_icon.jpeg")
                    if cand not in candidate_icons:
                        candidate_icons.append(cand)
            pre_state = {}
            for cand in candidate_icons:
                try:
                    st = os.stat(cand)
                    pre_state[cand] = (st.st_mtime, st.st_size)
                except OSError:
                    pre_state[cand] = None

            res = acc.call_rpc("MC", "TakePicture", args=[width, height])

            src_icon = None
            deadline = time.time() + 4.0
            while time.time() < deadline and candidate_icons:
                for cand in candidate_icons:
                    try:
                        st = os.stat(cand)
                        cur = (st.st_mtime, st.st_size)
                        if st.st_size > 0 and cur != pre_state.get(cand):
                            src_icon = cand
                            break
                    except OSError:
                        continue
                if src_icon:
                    break
                time.sleep(0.05)

            if src_icon is None:
                # Fallback to newest existing world_icon.jpeg if TakePicture updated within same timestamp tick
                existing = [c for c in candidate_icons if os.path.isfile(c) and os.path.getsize(c) > 0]
                if existing:
                    existing.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                    src_icon = existing[0]

            resp = {
                "ok": True,
                "target": target,
                "method": "MC.TakePicture",
                "width": width,
                "height": height,
                "rpc_result": res,
                "source_file": src_icon,
                "note": (
                    "MC.TakePicture renders the engine map thumbnail (world_icon.jpeg) and may omit dynamic actors; "
                    "use target='viewport' to capture live entities."
                ),
            }
            if src_icon and os.path.isfile(src_icon):
                saved_ok = False
                if out_path.lower().endswith(".png"):
                    try:
                        from PyQt5.QtGui import QImage
                        img = QImage(src_icon)
                        if not img.isNull() and img.save(out_path, "PNG"):
                            resp["width"] = int(img.width())
                            resp["height"] = int(img.height())
                            saved_ok = True
                    except Exception:
                        saved_ok = False
                if not saved_ok:
                    shutil.copyfile(src_icon, out_path)
                    saved_ok = True
                resp["path"] = out_path
                if return_b64 and os.path.isfile(out_path):
                    with open(out_path, "rb") as f:
                        b64_data = base64.b64encode(f.read()).decode("ascii")
                    resp["base64_png"] = b64_data
            else:
                resp["warning"] = "MC.TakePicture returned without producing world_icon.jpeg in level_path/project_path."
            return resp

        try:
            from PyQt5.QtGui import QImage
            from PyQt5.QtWidgets import QApplication
        except Exception as exc:
            raise ActionError("PyQt5 QApplication unavailable for screenshot capture: %s" % exc)

        app = QApplication.instance()
        if app is None:
            raise ActionError("No active QApplication instance")
        screen = app.primaryScreen()

        wid = None
        mw = _find_best_main_window(acc, app)
        actual_target = target
        fallback_from = None

        if focus_first and mw is not None:
            try:
                if hasattr(mw, "showNormal") and hasattr(mw, "isMinimized") and mw.isMinimized():
                    mw.showNormal()
                if hasattr(mw, "raise_"):
                    mw.raise_()
                if hasattr(mw, "activateWindow"):
                    mw.activateWindow()
                _win32_focus_hwnd(int(mw.winId()))
                app.processEvents()
                time.sleep(0.08)
            except Exception:
                pass

        if target == "viewport":
            # Guard against GameHwnd == 0 (which causes QScreen.grabWindow(0) to capture the entire user desktop!)
            game_hwnd = acc.get_game_hwnd()
            if isinstance(game_hwnd, int) and game_hwnd > 0:
                wid = game_hwnd
            else:
                actual_target = "main_window"
                fallback_from = "viewport (embedded GameHwnd is 0 / unavailable)"

        if actual_target == "main_window" or not wid:
            if mw is None:
                raise ActionError("No visible MC_Editor window found to capture")
            wid = int(mw.winId())
            if wid <= 0:
                raise ActionError("Editor window handle is invalid (0)")

        captured_method = None
        cap_w = 0
        cap_h = 0
        saved_non_black = False
        occluded_warning = None

        # For main_window, try occlusion-free QWidget.grab() first so overlapping foreground apps are never captured!
        if actual_target == "main_window" and mw is not None and hasattr(mw, "grab"):
            try:
                pm = mw.grab()
                if pm is not None and not pm.isNull() and pm.width() >= 16 and pm.height() >= 16:
                    qi = pm.toImage()
                    if not _is_qimage_all_black(qi) and pm.save(out_path, "PNG"):
                        captured_method = "QWidget.grab(main_window)"
                        cap_w = int(pm.width())
                        cap_h = int(pm.height())
                        saved_non_black = True
            except Exception:
                pass

        # On Windows, QScreen.grabWindow(hwnd) uses GDI BitBlt which returns 100% black on DX11 Flip-Model
        # swapchains (Minecraft.Windows.Editor.exe). Try PrintWindow(PW_RENDERFULLCONTENT=2), root-crop PrintWindow,
        # and DWM desktop BitBlt (with occlusion check!) before falling back to QScreen.grabWindow!
        if not saved_non_black and os.name == "nt":
            win32_attempts = [("Win32.PrintWindow(PW_RENDERFULLCONTENT)", wid, False, None)]
            if actual_target == "viewport":
                root_hwnd = _win32_get_root_hwnd(wid)
                if root_hwnd and root_hwnd != wid:
                    child_rect = _win32_get_window_rect(wid)
                    root_rect = _win32_get_window_rect(root_hwnd)
                    if child_rect and root_rect:
                        crop_w = child_rect[2] - child_rect[0]
                        crop_h = child_rect[3] - child_rect[1]
                        if crop_w >= 16 and crop_h >= 16:
                            crop = (
                                child_rect[0] - root_rect[0],
                                child_rect[1] - root_rect[1],
                                crop_w,
                                crop_h,
                            )
                            win32_attempts.append(("Win32.PrintWindow(root_crop)", root_hwnd, False, crop))
            win32_attempts.append(("Win32.DesktopBitBlt(DWM)", wid, True, None))

            last_bgra = None
            last_dims = (0, 0)
            last_method = None
            for method_name, target_hwnd, use_desk, crop in win32_attempts:
                bgra, bw, bh = _win32_capture_bgra(target_hwnd, use_desktop_dc=use_desk, crop_rect=crop)
                if bgra and bw >= 16 and bh >= 16:
                    last_bgra = bgra
                    last_dims = (bw, bh)
                    last_method = method_name
                    if not _is_bgra_all_black(bgra, bw, bh):
                        qimg = QImage(bgra, bw, bh, bw * 4, QImage.Format_RGB32).copy()
                        if not qimg.isNull() and qimg.save(out_path, "PNG"):
                            captured_method = method_name
                            cap_w, cap_h = bw, bh
                            saved_non_black = True
                            if use_desk and _win32_is_window_occluded(target_hwnd):
                                occluded_warning = (
                                    "DesktopBitBlt succeeded while another window occluded MC_Editor; "
                                    "call focus_editor_window or pass focus_first=True for an unobstructed viewport capture."
                                )
                            break

            if not saved_non_black and last_bgra is not None and screen is None:
                bw, bh = last_dims
                qimg = QImage(last_bgra, bw, bh, bw * 4, QImage.Format_RGB32).copy()
                if not qimg.isNull() and qimg.save(out_path, "PNG"):
                    captured_method = last_method
                    cap_w, cap_h = bw, bh

        if not saved_non_black and screen is not None:
            pixmap = screen.grabWindow(int(wid))
            if pixmap is not None and not pixmap.isNull():
                qimg = pixmap.toImage()
                if not _is_qimage_all_black(qimg) or not captured_method:
                    if pixmap.save(out_path, "PNG"):
                        captured_method = "QScreen.grabWindow"
                        cap_w = int(pixmap.width())
                        cap_h = int(pixmap.height())
                        saved_non_black = not _is_qimage_all_black(qimg)

        if not captured_method or not os.path.isfile(out_path):
            raise ActionError("Failed to capture screenshot PNG to %s (window may be minimized)" % out_path)

        resp = {
            "ok": True,
            "target": actual_target,
            "method": captured_method,
            "hwnd": int(wid),
            "path": out_path,
            "width": int(cap_w),
            "height": int(cap_h),
            "all_black": not saved_non_black,
            "occluded_by_other_window": bool(occluded_warning),
        }
        if not saved_non_black:
            resp["warning"] = (
                "Captured image appears completely black (editor window may be minimized, hidden, or occluded)."
            )
        elif occluded_warning:
            resp["warning"] = occluded_warning
        if fallback_from:
            resp["fallback_from"] = fallback_from
        if return_b64:
            with open(out_path, "rb") as f:
                resp["base64_png"] = base64.b64encode(f.read()).decode("ascii")
        return resp

    @registry.register(
        name="focus_editor_window",
        description="Restore (if minimized) and bring MC_Editor main window to the foreground for unobstructed viewport capture.",
        category="core",
        mutates=False,
    )
    def _focus_editor_window(params):
        app = None
        try:
            from PyQt5.QtWidgets import QApplication
            app = QApplication.instance()
        except Exception:
            pass
        mw = _find_best_main_window(acc, app)
        if mw is None:
            raise ActionError("No MC_Editor window found to focus")
        hwnd = int(mw.winId())
        try:
            if hasattr(mw, "isMinimized") and mw.isMinimized() and hasattr(mw, "showNormal"):
                mw.showNormal()
            if hasattr(mw, "raise_"):
                mw.raise_()
            if hasattr(mw, "activateWindow"):
                mw.activateWindow()
        except Exception:
            pass
        focused = _win32_focus_hwnd(hwnd)
        return {
            "ok": True,
            "hwnd": hwnd,
            "win32_focused": focused,
            "occluded": _win32_is_window_occluded(hwnd),
            "title": str(mw.windowTitle()) if hasattr(mw, "windowTitle") else "",
        }

    @registry.register(
        name="start_playtest",
        description="Trigger live MC_Editor Playtest / Debug C++ Game session (mode: 'debug_cpp', 'start_game', 'offline', or 'game_mode').",
        category="core",
        params_schema={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["debug_cpp", "start_game", "offline", "game_mode"]},
                "enable": {"type": "boolean"},
            },
        },
        mutates=True,
        allow_in_batch=False,
    )
    def _start_playtest(params):
        mode = str(params.get("mode") or "debug_cpp").lower()
        mc_ctrl = acc.get_controller("MC")
        if mc_ctrl is None:
            raise ActionError("MC.Controller is not available")
        if mode == "game_mode":
            enable = bool(params.get("enable", True))
            ok, res = _call_maybe(mc_ctrl, ["setGameMode"], enable)
            return {"ok": ok, "mode": mode, "enable": enable, "result": _safe_serialize(res)}
        fn_map = {
            "debug_cpp": ["runDebugCppGame", "onStartGame"],
            "start_game": ["onStartGame", "runDebugCppGame"],
            "offline": ["onStartGameOffline", "onStartGame"],
        }
        cands = fn_map.get(mode, ["runDebugCppGame"])
        for fn_name in cands:
            fn = getattr(mc_ctrl, fn_name, None)
            if callable(fn):
                res = fn()
                return {"ok": True, "mode": mode, "method": "MCController.%s" % fn_name, "result": _safe_serialize(res)}
        raise ActionError("No matching playtest method found on MC.Controller for mode '%s'" % mode)

    @registry.register(
        name="audit_models",
        description="Audit all Bedrock .geo.json models and .entity.json texture/geometry links in the open project (or project_path) for coplanar Z-fighting flicker, duplicate/cloned silhouettes, Box-UV overlaps/OOB, non-integer sizes, ground clipping, and PNG size mismatches.",
        category="core",
        params_schema={
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "eps_plane": {"type": "number"},
            },
        },
        mutates=False,
        allow_in_batch=False,
    )
    def _audit_models(params):
        proj_path = str(params.get("project_path") or "").strip()
        if not proj_path:
            snap = acc.get_project_snapshot()
            proj_path = snap.get("project_path") or snap.get("level_path") or ""
        if not proj_path or not os.path.isdir(proj_path):
            raise ActionError("Valid project_path could not be resolved (pass project_path explicitly)", code=-32602)
        eps_plane = float(params.get("eps_plane") if params.get("eps_plane") is not None else 0.035)
        return audit_project_models(proj_path, eps_plane=eps_plane)

    @registry.register(
        name="hot_reload_entities",
        description="Hot-reload modified entity geometries, textures, and addon definitions inside live MC_Editor.",
        category="core",
        params_schema={
            "type": "object",
            "properties": {
                "textures": {"type": "array", "items": {"type": "string"}},
                "geometries": {"type": "array", "items": {"type": "string"}},
                "reload_addon": {"type": "boolean"},
                "reload_map": {"type": "boolean"},
            },
        },
        mutates=True,
        allow_in_batch=False,
    )
    def _hot_reload_entities(params):
        results = {}
        mc_ctrl = acc.get_controller("MC")
        if params.get("reload_addon", True):
            if mc_ctrl is not None:
                ok, res = _call_maybe(mc_ctrl, ["reloadAddonData"])
                results["reloadAddonData"] = {"invoked": ok, "result": _safe_serialize(res)}
                addon_ctrl = getattr(mc_ctrl, "addonCtrl", None) or getattr(mc_ctrl, "addonController", None)
                ok_m, res_m = _call_maybe(addon_ctrl, ["refreshModelInfo"])
                results["refreshModelInfo"] = {"invoked": ok_m, "result": _safe_serialize(res_m)}
            try:
                results["rpc_ReloadAddon"] = _safe_serialize(acc.call_rpc("MC", "ReloadAddon"))
            except Exception as exc:
                results["rpc_ReloadAddon_error"] = str(exc)
        tex_list = params.get("textures") or []
        geo_list = params.get("geometries") or []
        if tex_list or geo_list:
            try:
                from Spark.Controller.SparkRpcController import SparkRpcController
                if tex_list:
                    t_res = {}
                    for tp in tex_list[:120]:
                        t_res[str(tp)] = _safe_serialize(SparkRpcController.reloadTexture(str(tp)))
                    results["reloaded_textures"] = len(t_res)
                if geo_list:
                    g_res = {}
                    for gp in geo_list[:120]:
                        g_res[str(gp)] = _safe_serialize(SparkRpcController.refreshGeometry(str(gp), True))
                    results["reloaded_geometries"] = len(g_res)
            except Exception as exc:
                results["spark_hot_reload_note"] = str(exc)
        if params.get("reload_map", False):
            # Must invoke MC.ReloadMap RPC so embedded Minecraft.Windows.Editor.exe actually re-mounts newly added entities!
            try:
                results["rpc_ReloadMap"] = _safe_serialize(acc.call_rpc("MC", "ReloadMap"))
            except Exception as exc:
                results["rpc_ReloadMap_error"] = str(exc)
                if mc_ctrl is not None:
                    ok, res = _call_maybe(mc_ctrl, ["safeReloadMap", "reloadMap"])
                    results["reloadMap_fallback"] = {"invoked": ok, "result": _safe_serialize(res)}
        return {"ok": True, "results": results}

    # =========================================================================
    # 2. 3D Scene / World / Camera / Entities / Commands (MCPluginClient)
    # =========================================================================
    @registry.register(
        name="fly_to_position",
        description="Move editor camera to world coordinates (x, y, z). For preview mode uses PreviewFlyToPosition(classType, pos, distance).",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number"},
                "preview": {"type": "boolean"},
                "class_type": {"type": "string"},
                "distance": {"type": "number"},
            },
            "required": ["x", "y", "z"],
        },
        mutates=True,
    )
    def _fly_to_position(params):
        pos = (float(params["x"]), float(params["y"]), float(params["z"]))
        if params.get("preview"):
            class_type = str(params.get("class_type") or "")
            distance = float(params.get("distance") if params.get("distance") is not None else 5.0)
            return {
                "method": "PreviewFlyToPosition",
                "pos": list(pos),
                "class_type": class_type,
                "distance": distance,
                "result": acc.call_rpc("MC", "PreviewFlyToPosition", args=[class_type, pos, distance]),
            }
        # Verified against TpDialog.onOk & PresetInstanceTreeView.onDoubleClick bytecode:
        # Engine-side FlyToPosition takes 2 args: (pos, distance) where distance=0 teleports directly to pos!
        distance = float(params.get("distance") if params.get("distance") is not None else 0.0)
        return {
            "method": "FlyToPosition",
            "pos": list(pos),
            "distance": distance,
            "result": acc.call_rpc("MC", "FlyToPosition", args=[pos, distance]),
        }

    @registry.register(
        name="fly_to_entity",
        description="Focus/fly the editor camera to a specific entity ID.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {"entity_id": {"type": "string"}},
            "required": ["entity_id"],
        },
        mutates=True,
    )
    def _fly_to_entity(params):
        eid = params["entity_id"]
        return {"entity_id": eid, "result": acc.call_rpc("MC", "FlyToEntity", args=[eid])}

    @registry.register(
        name="set_camera",
        description="Configure editor camera FOV, fly speed, or perspective mode.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "fov": {"type": "number"},
                "fly_speed": {"type": "number"},
                "perspective": {"type": "integer"},
            },
        },
        mutates=True,
    )
    def _set_camera(params):
        applied = {}
        if params.get("fov") is not None:
            applied["fov"] = acc.call_rpc("MC", "SetFov", args=[float(params["fov"])])
        if params.get("fly_speed") is not None:
            applied["fly_speed"] = acc.call_rpc("MC", "SetFlySpeed", args=[float(params["fly_speed"])])
        if params.get("perspective") is not None:
            applied["perspective"] = acc.call_rpc("MC", "SetPerspective", args=[int(params["perspective"])])
        return {"ok": True, "applied": applied}

    @registry.register(
        name="change_dimension",
        description="Switch current editor dimension (0=Overworld, 1=Nether, 2=End, or custom ID). Verified RPC: ChangeDimension(dimension, pos, distance).",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "dimension": {"type": "integer"},
                "pos": {"type": "array", "items": {"type": "number"}},
                "distance": {"type": "number"},
            },
            "required": ["dimension"],
        },
        mutates=True,
    )
    def _change_dimension(params):
        dim = int(params["dimension"])
        raw_pos = params.get("pos")
        mc_ctrl = acc.get_controller("MC")
        if raw_pos is None:
            if mc_ctrl is not None and hasattr(mc_ctrl, "changeDimension"):
                res = mc_ctrl.changeDimension(dim)
                return {"dimension": dim, "via": "MCController.changeDimension", "result": _safe_serialize(res)}
            pos = None
        else:
            if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
                raise ActionError("change_dimension 'pos' must be a 3-element [x, y, z] list", code=-32602)
            pos = (float(raw_pos[0]), float(raw_pos[1]), float(raw_pos[2]))
        distance = float(params["distance"]) if params.get("distance") is not None else 8.0
        return {
            "dimension": dim,
            "pos": list(pos) if pos is not None else None,
            "distance": distance,
            "via": "RPC.ChangeDimension",
            "result": acc.call_rpc("MC", "ChangeDimension", args=[dim, pos, distance]),
        }

    @registry.register(
        name="run_editor_command",
        description="Execute a Minecraft slash command inside the embedded editor game world.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "use_engine_cmd": {"type": "boolean"},
            },
            "required": ["command"],
        },
        mutates=True,
    )
    def _run_editor_command(params):
        cmd = str(params["command"]).strip()
        if not cmd:
            raise ActionError("command must not be empty", code=-32602)
        # Minecraft slash commands (/summon, /time, /fill, /tp...) require RunCommand;
        # EngineRunCmd only dispatches internal Sunshine/Engine functions and rejects '/...'.
        use_eng = bool(params.get("use_engine_cmd", False))
        if cmd.startswith("/"):
            use_eng = False
        method = "EngineRunCmd" if use_eng else "RunCommand"
        return {"command": cmd, "method": method, "result": acc.call_rpc("MC", method, args=[cmd])}

    @registry.register(
        name="set_editor_mode",
        description="Toggle editor mode, scene mode, game mode, preview mode, weather, or UI visibility.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "editor_mode": {"type": "string"},
                "scene_mode": {"type": "boolean"},
                "game_mode": {"type": "boolean"},
                "preview_mode": {"type": "boolean"},
                "ui_visible": {"type": "boolean"},
                "weather_enable": {"type": "boolean"},
                "weather_change_enable": {"type": "boolean"},
            },
        },
        mutates=True,
    )
    def _set_editor_mode(params):
        applied = {}
        mapping = [
            ("editor_mode", "SetEditorMode"),
            ("scene_mode", "SetSceneMode"),
            ("game_mode", "SetGameMode"),
            ("preview_mode", "SetGamePreviewMode"),
            ("ui_visible", "SetUIVisible"),
            ("weather_enable", "SetWeatherEnable"),
            ("weather_change_enable", "SetWeatherChangeEnable"),
        ]
        for key, rpc_name in mapping:
            if params.get(key) is not None:
                applied[key] = acc.call_rpc("MC", rpc_name, args=[params[key]])
        return {"ok": True, "applied": applied}

    @registry.register(
        name="set_game_rule",
        description="Set a Minecraft game rule via verified MC.SetGameRule(command, playerId).",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "rule": {"type": "string"},
                "value": {},
                "player_id": {"type": "string"},
            },
            "required": ["rule"],
        },
        mutates=True,
    )
    def _set_game_rule(params):
        rule = str(params["rule"]).strip()
        val = params.get("value")
        player_id = params.get("player_id")
        # Verified signature: SetGameRule(self, command, playerId)
        if val is not None:
            if isinstance(val, bool):
                val_str = "true" if val else "false"
            else:
                val_str = str(val)
            command = rule if rule.startswith("/gamerule") or rule.startswith("gamerule ") else ("/gamerule %s %s" % (rule, val_str))
        else:
            command = rule
        return {
            "command": command,
            "player_id": player_id,
            "result": acc.call_rpc("MC", "SetGameRule", args=[command, player_id]),
        }

    @registry.register(
        name="get_world_info",
        description="Query world info via verified MC.GetWorldInfo(level_id), dimension, and optional custom blocks.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "level_id": {"type": "string"},
                "include_custom_blocks": {"type": "boolean"},
            },
        },
        mutates=False,
    )
    def _get_world_info(params):
        level_id = params.get("level_id")
        if level_id is None:
            level_id = acc.call_rpc("MC", "GetLevelId")
        out = {
            "level_id": level_id,
            "world_info": acc.call_rpc("MC", "GetWorldInfo", args=[level_id]),
            "dimension": acc.call_rpc("MC", "GetDimension"),
        }
        if params.get("include_custom_blocks"):
            out["custom_blocks"] = acc.call_rpc("MC", "GetCustomBlocks")
        return out

    @registry.register(
        name="create_entity",
        description="Spawn an entity at (x, y, z) via verified MC.CreateEntityAtPos(identifyName, pos), with optional automatic fallback to MC.RunCommand('/summon ...') when CreateEntityAtPos returns null.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "identifier": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number"},
                "fallback_summon": {"type": "boolean"},
            },
            "required": ["identifier", "x", "y", "z"],
        },
        mutates=True,
    )
    def _create_entity(params):
        ident = str(params["identifier"])
        pos = (float(params["x"]), float(params["y"]), float(params["z"]))
        fallback_summon = bool(params.get("fallback_summon", True))
        snap = acc.get_project_snapshot()
        cur_ed = snap.get("current_editor")
        res = acc.call_rpc("MC", "CreateEntityAtPos", args=[ident, pos])
        resp = {
            "identifier": ident,
            "pos": list(pos),
            "current_editor": cur_ed,
            "via": "MC.CreateEntityAtPos",
            "result": res,
        }
        if (res is None or res is False) and fallback_summon:
            cmd = "/summon %s %.2f %.2f %.2f" % (ident, pos[0], pos[1], pos[2])
            sres = acc.call_rpc("MC", "RunCommand", args=[cmd])
            resp["via"] = "fallback_RunCommand_summon"
            resp["summon_command"] = cmd
            resp["summon_result"] = sres
        elif res is None or res is False:
            hints = []
            if cur_ed and str(cur_ed).lower() not in ("addon", "mc", "arena"):
                hints.append(
                    "Current sub-editor is '%s'; MC.CreateEntityAtPos often returns null outside Addon/SceneMode "
                    "(switch_sub_editor('Addon') and set scene_mode=True)." % cur_ed
                )
            hints.append(
                "If '%s' is a newly added custom entity, call save_project then reload_editor_resources(target='map') "
                "so the embedded server registers the new entity definition." % ident
            )
            resp["warning"] = " ".join(hints)
        return resp

    @registry.register(
        name="batch_summon_entities",
        description="Summon a spaced grid/line of custom entities around (x, y, z) in one call for rapid visual showcase and inspection.",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "identifiers": {"type": "array", "items": {"type": "string"}},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number"},
                "columns": {"type": "integer"},
                "spacing": {"type": "number"},
            },
            "required": ["identifiers", "x", "y", "z"],
        },
        mutates=True,
    )
    def _batch_summon_entities(params):
        idents = [str(i).strip() for i in (params.get("identifiers") or []) if str(i).strip()]
        if not idents:
            raise ActionError("identifiers must be a non-empty list", code=-32602)
        ox = float(params["x"])
        oy = float(params["y"])
        oz = float(params["z"])
        cols = max(1, int(params.get("columns") or 10))
        spacing = max(1.5, float(params.get("spacing") if params.get("spacing") is not None else 4.0))
        spawned = []
        for idx, ident in enumerate(idents[:120]):
            r, c = divmod(idx, cols)
            px = round(ox + c * spacing, 2)
            pz = round(oz + r * spacing, 2)
            cmd = "/summon %s %.2f %.2f %.2f" % (ident, px, oy, pz)
            sres = acc.call_rpc("MC", "RunCommand", args=[cmd])
            spawned.append({"identifier": ident, "pos": [px, oy, pz], "result": sres})
        return {"ok": True, "count": len(spawned), "origin": [ox, oy, oz], "columns": cols, "spacing": spacing, "spawned": spawned}

    @registry.register(
        name="delete_entities",
        description="Delete currently selected entities via verified 0-arg MC.DeleteEntityList() (if entity_ids given, selects each first).",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "entity_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
        mutates=True,
    )
    def _delete_entities(params):
        # Verified signature: DeleteEntityList(self) takes 0 arguments (deletes selected entities)
        ids = params.get("entity_ids") or []
        if ids:
            results = []
            for eid in ids:
                acc.call_rpc("MC", "SelectEntity", args=[eid])
                results.append({"entity_id": eid, "result": acc.call_rpc("MC", "DeleteEntityList")})
            return {"deleted": list(ids), "results": results}
        return {"deleted": "current_selection", "result": acc.call_rpc("MC", "DeleteEntityList")}

    @registry.register(
        name="select_entity",
        description="Select an entity by ID and/or toggle its AI via verified MC.ControlEntityAI(entity_id, enable).",
        category="scene",
        params_schema={
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "ai_enabled": {"type": "boolean"},
            },
        },
        mutates=True,
    )
    def _select_entity(params):
        out = {}
        eid = params.get("entity_id")
        if eid is not None:
            out["select"] = acc.call_rpc("MC", "SelectEntity", args=[eid])
        if params.get("ai_enabled") is not None:
            if not eid:
                raise ActionError(
                    "entity_id is required when setting ai_enabled (MC.ControlEntityAI takes (entity_id, enable))",
                    code=-32602,
                )
            out["ai"] = acc.call_rpc("MC", "ControlEntityAI", args=[eid, bool(params["ai_enabled"])])
        return out

    # =========================================================================
    # 3. Terrain / Map Building (GenesisPluginClient)
    # =========================================================================
    @registry.register(
        name="genesis_select_area",
        description="Set a 3D selection box via verified Genesis.SetSelectionInfo(startcoord, endcoord, size) and wait for GetCurBoxData confirmation (avoids batch_execute Fill/Confirm races), or enter 0-arg SelectArea mode.",
        category="genesis",
        params_schema={
            "type": "object",
            "properties": {
                "pos1": {"type": "array", "items": {"type": "number"}},
                "pos2": {"type": "array", "items": {"type": "number"}},
                "enter_select_mode": {"type": "boolean"},
                "wait_ready": {"type": "boolean"},
                "wait_timeout": {"type": "number"},
            },
        },
        mutates=True,
    )
    def _genesis_select_area(params):
        p1 = params.get("pos1")
        p2 = params.get("pos2")
        if p1 is not None and p2 is not None:
            if len(p1) != 3 or len(p2) != 3:
                raise ActionError("pos1 and pos2 must each contain 3 numbers [x, y, z]", code=-32602)
            start = (min(int(p1[0]), int(p2[0])), min(int(p1[1]), int(p2[1])), min(int(p1[2]), int(p2[2])))
            end = (max(int(p1[0]), int(p2[0])), max(int(p1[1]), int(p2[1])), max(int(p1[2]), int(p2[2])))
            size = (end[0] - start[0] + 1, end[1] - start[1] + 1, end[2] - start[2] + 1)
            res = acc.call_rpc("Genesis", "SetSelectionInfo", args=[start, end, size])

            # Poll Genesis.GetCurBoxData() to ensure async selection box creation settles before batch Fill/Confirm!
            wait_ready = bool(params.get("wait_ready", True))
            wait_timeout = float(params.get("wait_timeout") if params.get("wait_timeout") is not None else 2.0)
            verified = False
            box_data = None
            if wait_ready:
                proxy = acc.get_rpc_proxy("Genesis")
                known = acc.get_known_rpc_methods("Genesis")
                can_poll = proxy is not None and (
                    (known is not None and "GetCurBoxData" in known)
                    or (known is None and hasattr(proxy, "GetCurBoxData"))
                )
                if can_poll:
                    deadline = time.time() + max(0.05, wait_timeout)
                    want_s = list(start)
                    want_e = list(end)
                    want_sz = list(size)
                    while time.time() < deadline:
                        try:
                            bd = acc.call_rpc("Genesis", "GetCurBoxData", rpc_timeout=2.0)
                        except ActionError:
                            break
                        box_data = bd
                        if isinstance(bd, dict) and bd:
                            vals = [
                                [int(v) for v in val]
                                for val in bd.values()
                                if isinstance(val, (list, tuple)) and len(val) == 3 and all(isinstance(x, (int, float)) for x in val)
                            ]
                            if (want_s in vals and want_e in vals) or (want_s in vals and want_sz in vals):
                                verified = True
                                break
                        time.sleep(0.04)
            return {
                "start": list(start),
                "end": list(end),
                "size": list(size),
                "selection_verified": verified,
                "box_data": box_data,
                "result": res,
            }
        # Verified 0-arg Genesis.SelectArea()
        return {"mode": "select_area", "result": acc.call_rpc("Genesis", "SelectArea")}

    @registry.register(
        name="genesis_edit_blocks",
        description="Run a Genesis map editing operation: fill, replace, copy, paste, offset, pile, destroy, confirm, reset, cancel_select, stat_blocks, undo, redo.",
        category="genesis",
        params_schema={
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "fill",
                        "replace",
                        "copy",
                        "paste",
                        "offset",
                        "pile",
                        "destroy",
                        "confirm",
                        "reset",
                        "cancel_select",
                        "stat_blocks",
                        "undo",
                        "redo",
                    ],
                },
                "args": {"type": "array", "items": {}},
            },
            "required": ["op"],
        },
        mutates=True,
    )
    def _genesis_edit_blocks(params):
        op_map = {
            "fill": "Fill",
            "replace": "Replace",
            "copy": "Copy",
            "paste": "Paste",
            "offset": "Offset",
            "pile": "Pile",
            "destroy": "DestroySelection",
            "confirm": "Confirm",
            "reset": "ResetEdit",
            "cancel_select": "CancleSelect",
            "stat_blocks": "StatBlocks",
            "undo": "Undo",
            "redo": "Redo",
        }
        op = str(params["op"]).lower()
        call_args = list(params.get("args") or [])
        if op == "fill" and call_args:
            call_args = _normalize_genesis_fill_args(call_args)
        return {"op": op, "args": call_args, "result": acc.call_rpc("Genesis", op_map[op], args=call_args)}

    @registry.register(
        name="genesis_set_tool",
        description="Configure Genesis map editor tool settings (operation_mode, material, night_vision, barrier, bgm, mask_enable, mask_mode, mask_materials).",
        category="genesis",
        params_schema={
            "type": "object",
            "properties": {
                "operation_mode": {"type": "string"},
                "material": {},
                "night_vision": {"type": "boolean"},
                "barrier": {"type": "boolean"},
                "bgm": {"type": "boolean"},
                "mask_enable": {"type": "boolean"},
                "mask_mode": {},
                "mask_materials": {},
            },
        },
        mutates=True,
    )
    def _genesis_set_tool(params):
        applied = {}
        mapping = [
            ("operation_mode", "SetOperationMode"),
            ("material", "SetMaterial"),
            ("night_vision", "SetNightVision"),
            ("barrier", "SetBarrier"),
            ("bgm", "SetBGM"),
            ("mask_enable", "SetMaskEnable"),
            ("mask_mode", "SetMaskMode"),
            ("mask_materials", "SetMaskMaterials"),
        ]
        for key, rpc_name in mapping:
            if params.get(key) is not None:
                applied[key] = acc.call_rpc("Genesis", rpc_name, args=[params[key]])
        return {"ok": True, "applied": applied}

    # =========================================================================
    # 4. UI Editor (Uluru / McguiManager / UluruPluginClient)
    # =========================================================================
    @registry.register(
        name="ui_get_state",
        description="Inspect current Uluru UI Editor state (namespace, active file, screen size, resolution).",
        category="ui",
        mutates=False,
    )
    def _ui_get_state(params):
        state = {"mcgui_available": False}
        mgr = acc.get_mcgui_manager()
        if mgr is not None:
            state["mcgui_available"] = True
            for key, fn_names in [
                ("current_info", ["getCurrentInfo"]),
                ("working_namespace", ["getCurrentWorkingNamespace", "getNamespace"]),
                ("namespace", ["getNamespace"]),
                ("current_file", ["getCurrentOperateFile"]),
                ("current_path", ["getCurrentPath"]),
                ("current_root_path", ["getCurrentRootPath", "getRootItemPathBaseScene"]),
            ]:
                ok, val = _call_maybe(mgr, fn_names)
                if ok:
                    state[key] = _safe_serialize(val)

        if acc.is_rpc_connected() and acc.get_rpc_proxy("Uluru") is not None:
            for key, rpc_name in [
                ("screen_size", "GetScreenSize"),
                ("resolution_size", "GetResolutionSize"),
            ]:
                try:
                    state[key] = acc.call_rpc("Uluru", rpc_name)
                except Exception:
                    pass
        return state

    @registry.register(
        name="ui_get_control_tree",
        description="Read the live UI control hierarchy tree from Uluru.McguiManager.",
        category="ui",
        params_schema={
            "type": "object",
            "properties": {"max_depth": {"type": "integer"}},
        },
        mutates=False,
    )
    def _ui_get_control_tree(params):
        max_depth = max(1, min(int(params.get("max_depth", 8)), 20))
        mgr = acc.get_mcgui_manager()
        if mgr is None:
            raise ActionError("Uluru.McguiManager is not active")

        ok, root = _call_maybe(mgr, ["getEditorControlRoot"])
        if not ok or root is None:
            return {"root": None, "note": "No UI screen currently open in Uluru"}

        def _walk(node, depth):
            item = {"class": type(node).__name__}
            for attr in ("name", "controlName", "path", "controlPath", "controlType", "type", "visible"):
                val = getattr(node, attr, None)
                if callable(val):
                    try:
                        val = val()
                    except Exception:
                        continue
                if val is not None:
                    item[attr] = _safe_serialize(val)
            if depth < max_depth:
                children = None
                for ch_attr in ("children", "getChildren", "childControls"):
                    val = getattr(node, ch_attr, None)
                    if callable(val):
                        try:
                            children = val()
                            break
                        except Exception:
                            pass
                    elif isinstance(val, (list, tuple)):
                        children = val
                        break
                if children:
                    item["children"] = [_walk(c, depth + 1) for c in list(children)[:100]]
            return item

        return {"root": _walk(root, 0)}

    @registry.register(
        name="ui_action",
        description="Execute a verified Uluru UI Editor action: refresh_json(screen_name), refresh_hierarchy(args), refresh_property(args), manual_update(need_refresh), save_screen, save_project, create_screen, switch_screen, delete_screen(screen_name, next_screen), select_control, set_preview.",
        category="ui",
        params_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "screen_name": {"type": "string"},
                "next_screen": {"type": "string"},
                "control_path": {"type": "string"},
                "need_refresh": {"type": "boolean"},
                "project_path": {"type": "string"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "render_game": {"type": "boolean"},
                "render_hud": {"type": "boolean"},
                "scale_rule": {},
                "args": {"type": "array", "items": {}},
            },
            "required": ["action"],
        },
        mutates=True,
    )
    def _ui_action(params):
        act = str(params["action"]).lower()
        mgr = acc.get_mcgui_manager()
        extra_args = params.get("args") or []

        if act == "refresh_json":
            # Verified: UluruPluginClient.RefreshUIJson(self, name)
            name = params.get("screen_name") or (extra_args[0] if extra_args else None)
            if not name and mgr is not None:
                ok, cur_ns = _call_maybe(mgr, ["getCurrentWorkingNamespace", "getNamespace"])
                if ok and cur_ns:
                    name = str(cur_ns)
            if not name:
                raise ActionError("refresh_json requires screen_name (Uluru.RefreshUIJson(name))", code=-32602)
            return {"action": act, "name": name, "result": acc.call_rpc("Uluru", "RefreshUIJson", args=[name])}

        if act == "refresh_hierarchy":
            # Verified: RefreshHierarchy(self, from_path, to_path, extra_data)
            if len(extra_args) < 3:
                raise ActionError(
                    "refresh_hierarchy requires args=[from_path, to_path, extra_data]",
                    code=-32602,
                )
            return {"action": act, "result": acc.call_rpc("Uluru", "RefreshHierarchy", args=extra_args[:3])}

        if act == "refresh_property":
            # Verified: RefreshProperty(self, path, prop, value)
            if len(extra_args) < 3:
                raise ActionError(
                    "refresh_property requires args=[path, prop, value]",
                    code=-32602,
                )
            return {"action": act, "result": acc.call_rpc("Uluru", "RefreshProperty", args=extra_args[:3])}

        if act == "manual_update":
            # Verified: ManualUpdateScreen(self, need_refresh)
            need_refresh = bool(params.get("need_refresh", True))
            return {"action": act, "result": acc.call_rpc("Uluru", "ManualUpdateScreen", args=[need_refresh])}

        if act == "save_screen":
            if mgr is not None:
                ok, res = _call_maybe(mgr, ["SaveScreenSync"])
                if ok:
                    return {"action": act, "via": "McguiManager.SaveScreenSync", "result": _safe_serialize(res)}
            raise ActionError("Uluru.McguiManager.SaveScreenSync is not available")

        if act == "save_project":
            if mgr is not None:
                ok, res = _call_maybe(mgr, ["SaveProjectSync"])
                if ok:
                    return {"action": act, "via": "McguiManager.SaveProjectSync", "result": _safe_serialize(res)}
            proj_path = params.get("project_path") or (acc.get_project_snapshot().get("project_path") or "")
            if not proj_path:
                raise ActionError("save_project requires project_path when McguiManager.SaveProjectSync is unavailable", code=-32602)
            return {"action": act, "result": acc.call_rpc("Uluru", "SaveProject", args=[proj_path])}

        if act == "create_screen":
            name = params.get("screen_name")
            if not name:
                raise ActionError("screen_name is required for create_screen", code=-32602)
            return {"action": act, "result": acc.call_rpc("Uluru", "CreateScreen", args=[name])}

        if act == "switch_screen":
            name = params.get("screen_name")
            if not name:
                raise ActionError("screen_name is required for switch_screen", code=-32602)
            return {"action": act, "result": acc.call_rpc("Uluru", "ChangeEditorScreen", args=[name])}

        if act == "delete_screen":
            # Verified: DeleteScreen(self, screenName, nextScreen)
            name = params.get("screen_name")
            if not name:
                raise ActionError("screen_name is required for delete_screen", code=-32602)
            next_screen = str(params.get("next_screen") or (extra_args[0] if extra_args else ""))
            return {"action": act, "result": acc.call_rpc("Uluru", "DeleteScreen", args=[name, next_screen])}

        if act == "select_control":
            cp = params.get("control_path")
            if not cp:
                raise ActionError("control_path is required for select_control", code=-32602)
            return {"action": act, "result": acc.call_rpc("Uluru", "SetSelectedControl", args=[cp])}

        if act == "set_preview":
            applied = {}
            if params.get("width") is not None and params.get("height") is not None:
                applied["resize"] = acc.call_rpc("Uluru", "ResizeGame", args=[int(params["width"]), int(params["height"])])
            if params.get("render_game") is not None:
                applied["render_game"] = acc.call_rpc("Uluru", "SetRenderGameScreen", args=[bool(params["render_game"])])
            if params.get("render_hud") is not None:
                applied["render_hud"] = acc.call_rpc("Uluru", "SetRenderHudScreen", args=[bool(params["render_hud"])])
            if params.get("scale_rule") is not None:
                applied["scale_rule"] = acc.call_rpc("Uluru", "SetUIScaleRule", args=[params["scale_rule"]])
            return {"action": act, "applied": applied}

        raise ActionError("Unsupported ui_action: %s" % act, code=-32602)

    # =========================================================================
    # 5. Preset & Parts Editor (Preset.PresetManager / MCPluginClient)
    # =========================================================================
    @registry.register(
        name="preset_list",
        description="List user presets (and optionally inner presets / templates) loaded in Preset.PresetManager.",
        category="preset",
        params_schema={
            "type": "object",
            "properties": {
                "include_inner": {"type": "boolean"},
                "include_templates": {"type": "boolean"},
            },
        },
        mutates=False,
    )
    def _preset_list(params):
        pm = acc.get_preset_manager()
        if pm is None:
            raise ActionError("Preset.PresetManager is not active")
        out = {}
        ok, user_presets = _call_maybe(pm, ["getUserPresets"])
        if ok:
            out["user_presets"] = _safe_serialize(user_presets)
        if params.get("include_inner"):
            ok, inner = _call_maybe(pm, ["getInnerPresets"])
            if ok:
                out["inner_presets"] = _safe_serialize(inner)
        if params.get("include_templates"):
            ok, tmpl = _call_maybe(pm, ["getPresetTemplates"])
            if ok:
                out["templates"] = _safe_serialize(tmpl)
        return out

    @registry.register(
        name="preset_action",
        description="Operate on presets/instances: load(addon_path, preset_path), duplicate, remove, save_instances, set_attribute, undo, redo.",
        category="preset",
        params_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "addon_path": {"type": "string"},
                "preset_id": {"type": "string"},
                "object_id": {"type": "string"},
                "attribute": {"type": "string"},
                "value": {},
                "args": {"type": "array", "items": {}},
            },
            "required": ["action"],
        },
        mutates=True,
    )
    def _preset_action(params):
        act = str(params["action"]).lower()
        if act == "load":
            # Verified: MCPluginClient.LoadPreset(self, addonPath, filePath)
            file_path = params.get("preset_id") or ""
            addon_path = params.get("addon_path") or (acc.get_project_snapshot().get("project_path") or "")
            if not file_path:
                raise ActionError("preset_id (filePath) is required for preset load", code=-32602)
            return {"action": act, "result": acc.call_rpc("MC", "LoadPreset", args=[addon_path, file_path])}
        if act == "duplicate":
            oid = params.get("object_id")
            if not oid:
                raise ActionError("object_id is required for duplicate", code=-32602)
            return {"action": act, "result": acc.call_rpc("MC", "DuplicateGameObject", args=[oid])}
        if act == "remove":
            oid = params.get("object_id")
            if not oid:
                raise ActionError("object_id is required for remove", code=-32602)
            return {"action": act, "result": acc.call_rpc("MC", "RemovePresetInstance", args=[oid])}
        if act == "save_instances":
            # Verified: 0-arg SavePresetInstance(self)
            return {"action": act, "result": acc.call_rpc("MC", "SavePresetInstance")}
        if act == "set_attribute":
            oid = params.get("object_id")
            attr = params.get("attribute")
            if not oid or not attr:
                raise ActionError("object_id and attribute are required for set_attribute", code=-32602)
            return {
                "action": act,
                "result": acc.call_rpc("MC", "SetGameObjectAttribute", args=[oid, attr, params.get("value")]),
            }
        if act == "undo":
            return {"action": act, "result": acc.call_rpc("MC", "PresetUndo")}
        if act == "redo":
            return {"action": act, "result": acc.call_rpc("MC", "PresetRedo")}
        raise ActionError("Unsupported preset_action: %s" % act, code=-32602)

    # =========================================================================
    # 6. Spark (VFX / Model / Texture / PBR Material Editor)
    # =========================================================================
    @registry.register(
        name="spark_action",
        description="Control Spark VFX/Model/Material editor: reload, refresh_texture, refresh_model(args=[type,model,animInfo]), refresh_bone(args=[type,bone,box]), refresh_effect(args=[effect,anim,group]), refresh_world_model(args=[modelName,modelId]), refresh_world_effect(args=[...]), get_camera, get_debug_camera, set_debug_camera(args=[pos,rot]), enable_debug_camera(args=[bool]), get_local_player_pos, preview_weapon(args=[itemDict]), drop_weapon.",
        category="spark",
        params_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "args": {"type": "array", "items": {}},
            },
            "required": ["action"],
        },
        mutates=True,
    )
    def _spark_action(params):
        act = str(params["action"]).lower()
        call_args = list(params.get("args") or [])
        if act == "reload":
            ctrl = acc.get_controller("Spark")
            ok, res = _call_maybe(ctrl, ["reload"])
            if not ok:
                raise ActionError("Spark.Controller.reload is not available")
            return {"action": act, "invoked": ok, "result": _safe_serialize(res)}

        # Verified SparkRpcController helper routes (texture/materials/geometry/animation/particle hot-reload)
        if act == "refresh_texture":
            if len(call_args) >= 2:
                return {
                    "action": act,
                    "rpc": "RefreshTexture",
                    "result": acc.call_rpc("Spark", "RefreshTexture", args=call_args[:2]),
                }
            if len(call_args) == 1:
                rel_path = str(call_args[0])
                try:
                    from Spark.Controller.SparkRpcController import SparkRpcController
                    res = SparkRpcController.reloadTexture(rel_path)
                    return {"action": act, "via": "SparkRpcController.reloadTexture", "result": _safe_serialize(res)}
                except Exception:
                    return {
                        "action": act,
                        "rpc": "CallMainRPC(reloadTexture)",
                        "result": acc.call_rpc("Spark", "CallMainRPC", args=["reloadTexture", rel_path], allow_unknown=True),
                    }
            raise ActionError(
                "spark_action 'refresh_texture' calls Spark.RefreshTexture(type, texture) which requires 2 arguments "
                "(e.g. ['model', 'my_tex']), or pass 1 argument ['textures/...'] to reload via SparkRpcController.reloadTexture.",
                code=-32602,
            )

        if act == "reload_texture":
            if len(call_args) < 1:
                raise ActionError("spark_action 'reload_texture' requires 1 argument: [relative_path_without_ext]", code=-32602)
            rel_path = str(call_args[0])
            try:
                from Spark.Controller.SparkRpcController import SparkRpcController
                res = SparkRpcController.reloadTexture(rel_path)
                return {"action": act, "via": "SparkRpcController.reloadTexture", "result": _safe_serialize(res)}
            except Exception:
                return {
                    "action": act,
                    "rpc": "CallMainRPC(reloadTexture)",
                    "result": acc.call_rpc("Spark", "CallMainRPC", args=["reloadTexture", rel_path], allow_unknown=True),
                }

        if act == "refresh_materials":
            try:
                from Spark.Controller.SparkRpcController import SparkRpcController
                res = SparkRpcController.refreshMaterials()
                return {"action": act, "via": "SparkRpcController.refreshMaterials", "result": _safe_serialize(res)}
            except Exception:
                return {
                    "action": act,
                    "rpc": "CallMainRPC(ReloadMaterials)",
                    "result": acc.call_rpc("Spark", "CallMainRPC", args=["ReloadMaterials"], allow_unknown=True),
                }

        if act in ("refresh_geometry", "refresh_animation", "refresh_particle"):
            if len(call_args) < 1:
                raise ActionError("spark_action '%s' requires at least 1 argument: [name]" % act, code=-32602)
            name_arg = str(call_args[0])
            need_rebuild = bool(call_args[1]) if len(call_args) >= 2 else True
            try:
                from Spark.Controller.SparkRpcController import SparkRpcController
                if act == "refresh_geometry":
                    res = SparkRpcController.refreshGeometry(name_arg, need_rebuild)
                elif act == "refresh_animation":
                    res = SparkRpcController.refreshAnimation(name_arg, need_rebuild)
                else:
                    res = SparkRpcController.refreshParticleEffect(name_arg)
                return {"action": act, "via": "SparkRpcController.%s" % act, "result": _safe_serialize(res)}
            except Exception as exc:
                raise ActionError("SparkRpcController.%s unavailable: %s" % (act, exc))

        rpc_map = {
            "refresh_model": ("RefreshModel", 3),
            "refresh_bone": ("RefreshBone", 3),
            "refresh_effect": ("RefreshEffect", 3),
            "refresh_world_model": ("RefreshWorldModel", 2),
            "refresh_world_effect": ("refreshWorldEffect", 6),
            "get_camera": ("GetCameraPosAndRot", 0),
            "get_debug_camera": ("GetDebugCameraPosAndRot", 0),
            "set_debug_camera": ("SetDebugCameraPosAndRot", 2),
            "enable_debug_camera": ("EnableDebugCamera", 1),
            "get_local_player_pos": ("GetLocalPlayerPos", 0),
            "preview_weapon": ("PreviewWeapon", 1),
            "drop_weapon": ("DropWeapon", 0),
        }
        if act not in rpc_map:
            raise ActionError("Unsupported spark_action: %s" % act, code=-32602)
        rpc_name, min_args = rpc_map[act]
        if len(call_args) < min_args:
            raise ActionError(
                "spark_action '%s' calls Spark.%s which requires %d argument(s), got %d"
                % (act, rpc_name, min_args, len(call_args)),
                code=-32602,
            )
        if act == "refresh_world_model":
            raw_mid = call_args[1]
            if isinstance(raw_mid, bool) or not isinstance(raw_mid, int):
                raise ActionError(
                    "spark_action 'refresh_world_model' arg[1] (modelId) must be an integer (e.g. -1 to spawn new, or existing int ID), got %s"
                    % type(raw_mid).__name__,
                    code=-32602,
                )
        return {"action": act, "rpc": rpc_name, "result": acc.call_rpc("Spark", rpc_name, args=call_args)}

    # =========================================================================
    # 7. Generic Sunshine RPC Proxy, Introspection & Gated Python
    # =========================================================================
    @registry.register(
        name="call_rpc",
        description="Invoke any SunshineSDK client RPC method on a plugin proxy (MC, Genesis, Uluru, Spark, Arena, Galaxy, Lightning, Rainbow, RNGL).",
        category="rpc",
        params_schema={
            "type": "object",
            "properties": {
                "plugin": {"type": "string"},
                "method": {"type": "string"},
                "args": {"type": "array", "items": {}},
                "kwargs": {"type": "object"},
                "await_result": {"type": "boolean"},
                "allow_unknown": {"type": "boolean"},
            },
            "required": ["plugin", "method"],
        },
        mutates=True,
    )
    def _call_rpc(params):
        plugin_name = str(params["plugin"])
        method_name = str(params["method"])
        call_args = params.get("args") or []
        call_kwargs = params.get("kwargs") or {}
        await_res = bool(params.get("await_result", True))
        allow_unknown = bool(params.get("allow_unknown", False))
        res = acc.call_rpc(
            plugin_name,
            method_name,
            args=call_args,
            kwargs=call_kwargs,
            await_result=await_res,
            allow_unknown=allow_unknown,
        )
        return {"plugin": plugin_name, "method": method_name, "result": res}

    @registry.register(
        name="inspect_editor",
        description="Read-only reflection on live MC_Editor objects: 'sunshine', 'module:<Name>', 'plugin:<Name>', 'controller:<Name>', or 'rpc:<Name>' (supports optional 'filter' substring & 'plugin' alias).",
        category="reflection",
        params_schema={
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "plugin": {"type": "string"},
                "attr_path": {"type": "string"},
                "filter": {"type": "string"},
                "include_private": {"type": "boolean"},
            },
        },
        mutates=False,
    )
    def _inspect_editor(params):
        raw_target = str(params.get("target") or "").strip()
        raw_plugin = str(params.get("plugin") or "").strip()
        if raw_plugin and (not raw_target or raw_target == "controller:MC"):
            target = raw_plugin if ":" in raw_plugin else ("controller:" + raw_plugin)
        else:
            target = raw_target or "controller:MC"
        attr_path = str(params.get("attr_path") or "").strip()
        filt = str(params.get("filter") or "").strip().lower()
        include_private = bool(params.get("include_private", False))

        obj = None
        if target == "sunshine":
            obj = acc.get_sunshine()
        elif target.startswith("module:"):
            obj = acc.get_module(target.split(":", 1)[1])
        elif target.startswith("plugin:"):
            obj = acc.get_plugin(target.split(":", 1)[1])
        elif target.startswith("controller:"):
            obj = acc.get_controller(target.split(":", 1)[1])
        elif target.startswith("rpc:"):
            pname = target.split(":", 1)[1]
            # Inspect the REAL SunshineSDK <Plugin>PluginClient class (not dynamic __getattr__ proxy!)
            obj = acc.get_rpc_client_class(pname) or acc.get_rpc_proxy(pname)
        else:
            obj = acc.get_controller(target) or acc.get_module(target) or acc.get_plugin(target)

        if obj is None:
            raise ActionError("Target object not found: %s" % target, code=-32004)

        if attr_path:
            for part in attr_path.split("."):
                if part.startswith("__"):
                    raise ActionError("Dunder traversal is blocked in inspect_editor", code=-32602)
                obj = getattr(obj, part, None)
                if obj is None:
                    raise ActionError("Attribute path '%s' resolved to None at '%s'" % (attr_path, part))

        methods = []
        attributes = []
        for name in sorted(dir(obj)):
            if name.startswith("__"):
                continue
            if not include_private and name.startswith("_"):
                continue
            if filt and filt not in name.lower():
                continue
            try:
                member = getattr(obj, name)
            except Exception:
                attributes.append({"name": name, "type": "<unreadable>"})
                continue
            if callable(member):
                try:
                    sig = str(inspect.signature(member))
                except Exception:
                    sig = "(...)"
                doc = (inspect.getdoc(member) or "").splitlines()[:2]
                methods.append({"name": name, "signature": sig, "doc": " ".join(doc)})
            else:
                attributes.append(
                    {
                        "name": name,
                        "type": type(member).__name__,
                        "preview": repr(member)[:120],
                    }
                )
        resp = {
            "target": target,
            "attr_path": attr_path,
            "type": "%s.%s" % (type(obj).__module__, type(obj).__name__),
            "callable": bool(callable(obj)),
            "method_count": len(methods),
            "attribute_count": len(attributes),
            "methods": methods[:150],
            "attributes": attributes[:150],
        }
        if callable(obj):
            resp["name"] = getattr(obj, "__name__", attr_path or target)
            try:
                resp["signature"] = str(inspect.signature(obj))
            except Exception:
                resp["signature"] = "(...)"
            resp["doc"] = inspect.getdoc(obj) or ""
        return resp

    @registry.register(
        name="execute_editor_python",
        description="Execute Python 3.6 code inside MC_Editor's main thread. DISABLED by default; requires MC_EDITOR_MCP_ALLOW_PYTHON=1.",
        category="scripting",
        params_schema={
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
        mutates=True,
        allow_in_batch=False,
    )
    def _execute_editor_python(params):
        if os.environ.get("MC_EDITOR_MCP_ALLOW_PYTHON") != "1":
            raise ActionError(
                "execute_editor_python is disabled by default for safety. "
                "Set environment variable MC_EDITOR_MCP_ALLOW_PYTHON=1 before launching MC_Editor to enable it.",
                code=-32003,
            )
        code = str(params["code"])
        if not code.strip():
            raise ActionError("code must not be empty", code=-32602)

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        env = {
            "__builtins__": __builtins__,
            "accessor": acc,
            "Sunshine": acc.get_sunshine(),
            "PluginManager": acc.get_plugin_manager(),
            "result": None,
        }
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                exec(compile(code, "<mc_mcp_bridge>", "exec"), env, env)
        except Exception as exc:
            raise ActionError(
                "Python execution error: %s" % exc,
                code=-32000,
                data={
                    "stdout": stdout_buf.getvalue(),
                    "stderr": stderr_buf.getvalue(),
                    "traceback": traceback.format_exc(),
                },
            )
        return {
            "ok": True,
            "stdout": stdout_buf.getvalue(),
            "stderr": stderr_buf.getvalue(),
            "result": _safe_serialize(env.get("result")),
        }

    return acc
