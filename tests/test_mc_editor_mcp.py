"""
Comprehensive unit, security, regression, and MCP stdio E2E test suite for mc-editor-mcp & MC_MCP_Bridge.

Verifies all 22 audited engineering & runtime contract requirements with strict-signature mocks
(zero wildcard *args RPC masking) and hermetic CI-safe tests.
"""

from __future__ import annotations

import ast
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
import zipfile
import zipimport
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "editor_plugin" / "MC_MCP_Bridge"
SRC_DIR = REPO_ROOT / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT / "editor_plugin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "editor_plugin"))

import MC_MCP_Bridge.PluginProperty as plugin_prop_mod
from MC_MCP_Bridge.Plugin import MC_MCP_BridgePlugin
from MC_MCP_Bridge.bridge_state import BridgeStateStore, _FileLock, generate_session_token
from MC_MCP_Bridge.dispatcher import DispatchTimeoutError, MainThreadDispatcher
from MC_MCP_Bridge.handlers import EditorAccessor, _is_bgra_all_black, register_editor_handlers
from MC_MCP_Bridge.registry import ActionError, HandlerRegistry
from MC_MCP_Bridge.server import BridgeServer, evaluate_authorization

from mc_editor_mcp import server as mcp_server_mod
from mc_editor_mcp.analyzer import analyze_project_references, search_project_files
from mc_editor_mcp.bedrock_nbt import read_bedrock_level_dat
from mc_editor_mcp.bridge_client import BridgeNotConnectedError, BridgeRPCError, EditorBridgeClient
from mc_editor_mcp.checkpoints import create_checkpoint, diff_checkpoint, list_checkpoints, restore_checkpoint
from mc_editor_mcp.logs_and_process import check_plugin_installation, read_logs
from mc_editor_mcp.playtest import list_playtest_configs, parse_log_errors, update_work_test_settings
from mc_editor_mcp.validator import validate_project, validate_python_source
from mc_editor_mcp.workspace import (
    DEFAULT_EDITOR_DIR,
    DEFAULT_WORK_ROOT,
    WorkspaceSecurityError,
    assert_not_protected_mc_junction,
    bump_pack_versions,
    create_ui_screen_json,
    find_pack_dirs,
    list_pack_files,
    list_studio_projects,
    package_upload_zip,
    patch_pack_file,
    read_pack_file,
    safe_resolve_inside,
    write_pack_file,
)


# =============================================================================
# 1. Python 3.6 Compatibility & Standalone PluginProperty / zipimport (#1, #21)
# =============================================================================
def test_editor_plugin_python36_compatibility_and_zipimport(tmp_path: Path):
    py_files = sorted(PLUGIN_DIR.glob("*.py"))
    assert len(py_files) == 9

    forbidden_imports = {"secrets", "dataclasses", "zoneinfo", "tomllib", "graphlib"}
    for f in py_files:
        src = f.read_text(encoding="utf-8")
        assert "from __future__ import annotations" not in src
        tree = ast.parse(src, filename=str(f))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.NamedExpr)
            if hasattr(ast, "Match"):
                assert not isinstance(node, ast.Match)
            if isinstance(node, ast.FunctionDef):
                assert not getattr(node.args, "posonlyargs", [])
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_imports
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_imports

    # Bug #21: PluginProperty imports cleanly outside MC_Editor.exe
    prop = plugin_prop_mod.getPluginProperty()
    assert prop.name == "MC_MCP_Bridge"
    assert prop.requirePlugins == ["Atmosphere", "MC"]

    # Bug #1: script.zip built with POSIX forward slashes loads cleanly via sys.path + importlib (same path as MC_Editor)
    zpath = tmp_path / "script.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        for f in py_files:
            zf.write(f, arcname=f"MC_MCP_Bridge/{f.name}")
    sub_importer = zipimport.zipimporter(str(zpath) + os.sep + "MC_MCP_Bridge")
    assert sub_importer.get_source("MC_MCP_Bridge.PluginProperty") is not None
    assert sub_importer.get_source("MC_MCP_Bridge.Plugin") is not None


# =============================================================================
# 2. Strict-Signature Fake Sunshine Runtime + Async Callback (#2, #3, #4, #5, #12, #18)
# =============================================================================
class _FakeCallback:
    """Simulates SunshineSDK.SunshineRpc.simplerpc.simplerpc.Callback."""
    WAITING = 0
    RESULT = 1
    ERROR = 2
    CANCELED = 3

    def __init__(self, value=None, error=None, ticks_until_ready=1):
        self.status = self.WAITING
        self.result = None
        self.error = None
        self._target_value = value
        self._target_error = error
        self._ticks_left = ticks_until_ready
        self._res_cb = None
        self._err_cb = None

    def on_result(self, fn):
        self._res_cb = fn
        if self.status == self.RESULT:
            fn(self.result)

    def on_error(self, fn):
        self._err_cb = fn
        if self.status == self.ERROR:
            fn(self.error)

    def cancel(self):
        self.status = self.CANCELED

    def tick(self):
        if self.status != self.WAITING:
            return
        self._ticks_left -= 1
        if self._ticks_left <= 0:
            if self._target_error is not None:
                self.status = self.ERROR
                self.error = self._target_error
                if self._err_cb:
                    self._err_cb(self.error)
            else:
                self.status = self.RESULT
                self.result = self._target_value
                if self._res_cb:
                    self._res_cb(self.result)


class _FakeSimpleRPCService:
    def __init__(self, connected=True):
        self.connected = connected
        self.pending_callbacks: list[_FakeCallback] = []
        self.proxies: dict[str, Any] = {}

    def GetMainClientAddress(self):
        return ("127.0.0.1", 54321) if self.connected else None

    def GetClientProxyManager(self):
        svc = self

        class _Mgr:
            def get_main_client_proxy(self):
                return object() if svc.connected else None

        return _Mgr()

    def GetClientPluginProxy(self, uuid_str):
        # Mirror real SimpleRPCService: ALWAYS returns proxy even if disconnected!
        return self.proxies.get(uuid_str)

    def Update(self):
        for cb in list(self.pending_callbacks):
            cb.tick()

    def make_cb(self, value=None, error=None):
        cb = _FakeCallback(value=value, error=error, ticks_until_ready=1)
        self.pending_callbacks.append(cb)
        return cb


class _StrictMCProxy:
    """Enforces exact MCPluginClient signatures verified from MC_Editor.exe bytecode."""

    def __init__(self, svc: _FakeSimpleRPCService):
        self.svc = svc
        self.calls: list[tuple[str, tuple]] = []

    def EngineRunCmd(self, cmd):
        self.calls.append(("EngineRunCmd", (cmd,)))
        return self.svc.make_cb({"cmd_ok": cmd})

    def RunCommand(self, cmd):
        self.calls.append(("RunCommand", (cmd,)))
        return self.svc.make_cb({"cmd_ok": cmd})

    def FlyToPosition(self, pos, distance):
        self.calls.append(("FlyToPosition", (pos, distance)))
        return self.svc.make_cb(True)

    def PreviewFlyToPosition(self, classType, pos, distance):
        self.calls.append(("PreviewFlyToPosition", (classType, pos, distance)))
        return self.svc.make_cb(True)

    def ChangeDimension(self, dimension, pos, distance):
        self.calls.append(("ChangeDimension", (dimension, pos, distance)))
        return self.svc.make_cb(dimension)

    def GetLevelId(self):
        self.calls.append(("GetLevelId", ()))
        return self.svc.make_cb("level_001")

    def GetWorldInfo(self, level_id):
        self.calls.append(("GetWorldInfo", (level_id,)))
        return self.svc.make_cb({"level_id": level_id, "name": "TestWorld"})

    def GetDimension(self):
        self.calls.append(("GetDimension", ()))
        return self.svc.make_cb(0)

    def SetGameRule(self, command, playerId):
        self.calls.append(("SetGameRule", (command, playerId)))
        return self.svc.make_cb(True)

    def SetEditorMode(self, mode):
        self.calls.append(("SetEditorMode", (mode,)))
        return self.svc.make_cb(mode)

    def SetSceneMode(self, mode):
        self.calls.append(("SetSceneMode", (mode,)))
        return self.svc.make_cb(mode)

    def SelectEntity(self, entityId):
        self.calls.append(("SelectEntity", (entityId,)))
        return self.svc.make_cb(entityId)

    def ControlEntityAI(self, entity_id, enable):
        self.calls.append(("ControlEntityAI", (entity_id, enable)))
        return self.svc.make_cb({"entity_id": entity_id, "enable": enable})

    def DeleteEntityList(self):
        self.calls.append(("DeleteEntityList", ()))
        return self.svc.make_cb(True)

    def TakePicture(self, width, height):
        self.calls.append(("TakePicture", (width, height)))
        if getattr(self, "on_take_picture", None):
            self.on_take_picture(width, height)
        return self.svc.make_cb({"w": width, "h": height})

    def CreateEntityAtPos(self, identifyName, pos):
        self.calls.append(("CreateEntityAtPos", (identifyName, pos)))
        return self.svc.make_cb(None)

    def ReloadAddon(self):
        self.calls.append(("ReloadAddon", ()))
        return self.svc.make_cb(True)

    def ReloadMap(self):
        self.calls.append(("ReloadMap", ()))
        return self.svc.make_cb(True)

    def ReloadParts(self, addonPath):
        self.calls.append(("ReloadParts", (addonPath,)))
        return self.svc.make_cb(addonPath)

    def LoadPreset(self, addonPath, filePath):
        self.calls.append(("LoadPreset", (addonPath, filePath)))
        return self.svc.make_cb({"addon": addonPath, "file": filePath})

    def SavePresetInstance(self):
        self.calls.append(("SavePresetInstance", ()))
        return self.svc.make_cb(True)


class _StrictGenesisProxy:
    def __init__(self, svc: _FakeSimpleRPCService):
        self.svc = svc
        self.calls: list[tuple[str, tuple]] = []

    def SelectArea(self):
        self.calls.append(("SelectArea", ()))
        return self.svc.make_cb(True)

    def SetSelectionInfo(self, startcoord, endcoord, size):
        self.calls.append(("SetSelectionInfo", (startcoord, endcoord, size)))
        self._last_box = {"start": list(startcoord), "end": list(endcoord), "size": list(size)}
        return self.svc.make_cb(dict(self._last_box))

    def GetCurBoxData(self):
        self.calls.append(("GetCurBoxData", ()))
        return self.svc.make_cb(getattr(self, "_last_box", {}))

    def Fill(self, matinfo):
        self.calls.append(("Fill", (matinfo,)))
        return self.svc.make_cb(True)

    def SetBGM(self, enabled):
        self.calls.append(("SetBGM", (enabled,)))
        return self.svc.make_cb(enabled)


class _StrictUluruProxy:
    def __init__(self, svc: _FakeSimpleRPCService):
        self.svc = svc
        self.calls: list[tuple[str, tuple]] = []

    def RefreshUIJson(self, name):
        self.calls.append(("RefreshUIJson", (name,)))
        return self.svc.make_cb({"refreshed": name})

    def DeleteScreen(self, screenName, nextScreen):
        self.calls.append(("DeleteScreen", (screenName, nextScreen)))
        return self.svc.make_cb(True)

    def ManualUpdateScreen(self, need_refresh):
        self.calls.append(("ManualUpdateScreen", (need_refresh,)))
        return self.svc.make_cb(need_refresh)

    def GetScreenSize(self):
        return self.svc.make_cb([1280, 720])

    def GetResolutionSize(self):
        return self.svc.make_cb([1280, 720])


class _StrictSparkProxy:
    def __init__(self, svc: _FakeSimpleRPCService):
        self.svc = svc
        self.calls: list[tuple[str, tuple]] = []

    def RefreshTexture(self, model_type, texture):
        self.calls.append(("RefreshTexture", (model_type, texture)))
        return self.svc.make_cb({"type": model_type, "texture": texture})

    def RefreshWorldModel(self, modelName, modelId):
        self.calls.append(("RefreshWorldModel", (modelName, modelId)))
        return self.svc.make_cb(int(modelId))

    def RefreshEffect(self, effect, animation, group):
        self.calls.append(("RefreshEffect", (effect, animation, group)))
        return self.svc.make_cb({"effect": effect, "animation": animation, "group": group})

    def refreshWorldEffect(self, effect_id, effect_type, effect_path, use_pos, pos, rot):
        self.calls.append(("refreshWorldEffect", (effect_id, effect_type, effect_path, use_pos, pos, rot)))
        return self.svc.make_cb({"effect_id": effect_id, "effect_type": effect_type})


class _FakeUndoStack:
    def __init__(self):
        self.macros: list[str] = []
        self.closed = 0

    def beginMacro(self, label: str):
        self.macros.append(label)

    def endMacro(self):
        self.closed += 1

    def canUndo(self): return True
    def canRedo(self): return False
    def undoText(self): return self.macros[-1] if self.macros else "Edit"
    def redoText(self): return ""
    def undo(self): pass
    def redo(self): pass
    def count(self): return len(self.macros)
    def index(self): return len(self.macros)


class _FakeAccessor(EditorAccessor):
    def __init__(self):
        self.undo_stack = _FakeUndoStack()
        self.rpc_svc = _FakeSimpleRPCService(connected=True)
        self.mc_proxy = _StrictMCProxy(self.rpc_svc)
        self.genesis_proxy = _StrictGenesisProxy(self.rpc_svc)
        self.uluru_proxy = _StrictUluruProxy(self.rpc_svc)
        self.spark_proxy = _StrictSparkProxy(self.rpc_svc)
        self.rpc_svc.proxies = {
            "773baab2-511b-49a7-8e94-0e7f0d316da3": self.mc_proxy,
            "32822b00-7911-11e8-b16d-1c1b0dac2c22": self.genesis_proxy,
            "694d4e0e-74b8-47dc-b9ca-6fb77e0508e9": self.uluru_proxy,
            "4af1de13-b5fe-45bc-8f8d-47f40c7a0604": self.spark_proxy,
        }
        self.switched_editors: list[str] = []
        self.spark_reloaded = False
        self.ui_saved_sync = False

        # Simulate REAL MC_Editor top-level package layout (#1, #2, #3, #4, #16, #23):
        # - studioParam is a StudioParam OBJECT (not a dict), with uniqueId/editName/editPath/studioNameSpace
        # - getLevelPath() returns temp AppData minecraftWorlds path (must NOT override real editPath!)
        # - mc_ctrl.dimension holds cached int; calling mc_ctrl.getDimension() triggers async RPC & must NOT be called in snapshot!
        # - Lightning.Controller.getGameWindowHwnd() raises AttributeError("'NoneType' object has no attribute 'pid'") when gameProcess is None!
        self.get_dimension_calls = 0

        def _trap_get_dimension():
            self.get_dimension_calls += 1
            return None

        def _raising_game_hwnd():
            game_proc = None
            return game_proc.pid  # simulates real LightningController.getGameWindowHwnd() crash

        switch_mgr = types.SimpleNamespace(setCurrentEditor=lambda key: self.switched_editors.append(key))
        studio_param_obj = types.SimpleNamespace(
            uniqueId="fake_id",
            editName="FakeWork",
            editPath=r"E:\MCStudioDownload\work\test\Cpp\AddOn\fake_id",
            saveBackAddOnPath=r"E:\MCStudioDownload\work\test\Cpp\AddOn\fake_id",
            studioNameSpace="demo",
        )
        mc_ctrl = types.SimpleNamespace(
            switchManager=switch_mgr,
            addonCtrl=types.SimpleNamespace(refreshModelInfo=lambda: "models_refreshed"),
            studioParam=studio_param_obj,
            dimension=1,
            fov=70.0,
            getLevelPath=lambda: r"C:\Users\Test\AppData\Roaming\MinecraftPE_Netease_Editor\minecraftWorlds\tmpLevel",
            getNamespace=lambda: "demo",
            getDimension=_trap_get_dimension,
            getFov=lambda: 70.0,
        )
        mcgui_mgr = types.SimpleNamespace(
            getCurrentInfo=lambda: {"file": "shop.json"},
            getCurrentWorkingNamespace=lambda: "demo_shop",
            getNamespace=lambda: "demo_shop",
            getCurrentOperateFile=lambda: "ui/shop.json",
            getCurrentPath=lambda: "/main",
            getCurrentRootPath=lambda: "/main",
            getEditorControlRoot=lambda: types.SimpleNamespace(name="main", path="/main", controlType="screen", children=[]),
            SaveProjectSync=lambda: self._mark_ui_saved(),
            SaveScreenSync=lambda: True,
            SaveProject=lambda callback, needUpdatePrefabIcon=False: (_ for _ in ()).throw(AssertionError("Must not call async SaveProject without callback")),
        )
        preset_mgr = types.SimpleNamespace(getUserPresets=lambda: [{"id": "p1", "name": "Boss"}])
        spark_ctrl = types.SimpleNamespace(reload=lambda: self._mark_spark_reloaded())

        self._fake_modules = {
            "MC": types.SimpleNamespace(Controller=mc_ctrl, GameHwnd=0, CurrentEditor="Addon"),
            "Uluru": types.SimpleNamespace(McguiManager=mcgui_mgr, Controller=object()),
            "Preset": types.SimpleNamespace(PresetManager=preset_mgr, Controller=object()),
            "Spark": types.SimpleNamespace(Controller=spark_ctrl),
            "Lightning": types.SimpleNamespace(Controller=types.SimpleNamespace(getGameWindowHwnd=_raising_game_hwnd)),
        }

    def _mark_ui_saved(self):
        self.ui_saved_sync = True
        return True

    def _mark_spark_reloaded(self):
        self.spark_reloaded = True
        return True

    def get_module(self, name):
        return self._fake_modules.get(name)

    def get_rpc_service(self):
        return self.rpc_svc

    def get_undo_stack(self):
        return self.undo_stack


@pytest.fixture()
def running_bridge(tmp_path: Path):
    bridge_dir = tmp_path / "bridge"
    store = BridgeStateStore(bridge_dir=str(bridge_dir))
    accessor = _FakeAccessor()
    dispatcher = MainThreadDispatcher()
    registry = HandlerRegistry(dispatcher=dispatcher, undo_macro_provider=accessor.get_undo_stack)
    register_editor_handlers(registry, accessor=accessor)

    token = generate_session_token()
    server = BridgeServer(
        registry=registry,
        token=token,
        status_provider=accessor.get_project_snapshot,
        preferred_port=0,
    )
    port = server.start()
    token_path = store.write_token(port, token)
    store.register_instance(
        {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": port,
            "token_file": token_path,
            "protocol_version": "1.0",
            "bridge_version": "0.1.0",
            "work_id": "fake_id",
            "work_name": "FakeWork",
            "rpc_connected": True,
        }
    )
    client = EditorBridgeClient(bridge_dir=bridge_dir)
    try:
        yield {
            "port": port,
            "token": token,
            "store": store,
            "accessor": accessor,
            "client": client,
            "bridge_dir": bridge_dir,
            "server": server,
        }
    finally:
        server.stop()
        store.unregister_instance(os.getpid(), port)


def test_session_token_and_origin_security(running_bridge):
    assert evaluate_authorization("", "abc")[0] is False
    assert evaluate_authorization("Bearer ", "abc")[0] is False
    assert evaluate_authorization("Bearer abc", "")[0] is False
    assert evaluate_authorization("Bearer abc", "abc")[0] is True

    port, token = running_bridge["port"], running_bridge["token"]
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/health"), timeout=5)
    assert exc.value.code == 401

    with pytest.raises(urllib.error.HTTPError) as exc2:
        urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/health",
                headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
            ),
            timeout=5,
        )
    assert exc2.value.code == 403


def test_async_callback_resolution_and_verified_rpc_signatures(running_bridge):
    client: EditorBridgeClient = running_bridge["client"]
    acc: _FakeAccessor = running_bridge["accessor"]

    # Bug #2 + v0.2.1: async Callback returns real value over WS; slash commands route to RunCommand
    cmd_res = client.call("run_editor_command", {"command": "/time set day"}, transport="ws")
    assert cmd_res["method"] == "RunCommand"
    assert cmd_res["result"] == {"cmd_ok": "/time set day"}
    eng_res = client.call("run_editor_command", {"command": "engine_stat", "use_engine_cmd": True})
    assert eng_res["method"] == "EngineRunCmd"
    assert eng_res["result"] == {"cmd_ok": "engine_stat"}

    # Bug #5: get_world_info auto-resolves GetLevelId() and passes level_id to GetWorldInfo(level_id)
    wi = client.call("get_world_info")
    assert wi["level_id"] == "level_001"
    assert wi["world_info"] == {"level_id": "level_001", "name": "TestWorld"}
    assert wi["dimension"] == 0

    # Bug #3: switch_sub_editor uses exact SwitchEditorManager.EditorNameDict keys
    sw = client.call("switch_sub_editor", {"editor": "spark"})
    assert sw["editor"] == "Effect"
    assert acc.switched_editors == ["Effect"]

    # Bug #4: top-level module singletons work (Uluru.McguiManager, Preset.PresetManager, Spark.Controller, addonCtrl)
    ui_state = client.call("ui_get_state")
    assert ui_state["mcgui_available"] is True
    assert ui_state["working_namespace"] == "demo_shop"
    assert ui_state["screen_size"] == [1280, 720]
    tree = client.call("ui_get_control_tree")
    assert tree["root"]["name"] == "main"
    presets = client.call("preset_list")
    assert presets["user_presets"][0]["name"] == "Boss"
    assert client.call("spark_action", {"action": "reload"})["invoked"] is True
    assert acc.spark_reloaded is True
    assert client.call("reload_editor_resources", {"target": "models"})["result"] == "models_refreshed"
    # SaveProjectSync used (never async 0-arg SaveProject)
    client.call("ui_action", {"action": "save_project"})
    assert acc.ui_saved_sync is True

    # Bug #5: Genesis SetSelectionInfo(start, end, size) & 0-arg SelectArea()
    sel = client.call("genesis_select_area", {"pos1": [5, 64, 5], "pos2": [0, 60, 1]})
    assert sel["start"] == [0, 60, 1]
    assert sel["end"] == [5, 64, 5]
    assert sel["size"] == [6, 5, 5]
    assert client.call("genesis_select_area", {})["mode"] == "select_area"

    # Bug #5: ControlEntityAI(entity_id, enable), TakePicture(width, height), SetGameRule(cmd, playerId), DeleteEntityList()
    ai = client.call("select_entity", {"entity_id": "-123", "ai_enabled": False})
    assert ai["ai"] == {"entity_id": "-123", "enable": False}
    pic = client.call("capture_screenshot", {"target": "take_picture", "width": 800, "height": 600})
    assert pic["rpc_result"] == {"w": 800, "h": 600}
    gr = client.call("set_game_rule", {"rule": "keepInventory", "value": True})
    assert gr["command"] == "/gamerule keepInventory true"
    dl = client.call("delete_entities", {"entity_ids": ["-10"]})
    assert dl["deleted"] == ["-10"]

    # Bug #20: Schema validation returns JSON-RPC -32602 on missing required param (not KeyError -32000)
    with pytest.raises(BridgeRPCError) as missing_exc:
        client.call("fly_to_position", {"x": 1, "y": 2})
    assert missing_exc.value.code == -32602

    # Bug #12: Real rpc_connected reflects GetMainClientAddress, NOT GetClientPluginProxy != None
    acc.rpc_svc.connected = False
    status = client.call("get_editor_status")
    assert status["rpc_connected"] is False
    with pytest.raises(BridgeRPCError) as disc_exc:
        client.call("run_editor_command", {"command": "/say hi"})
    assert disc_exc.value.code == -32010
    acc.rpc_svc.connected = True

    # Batch execution + SUndoStack macro grouping + Spark min-arg guard
    batch = client.call(
        "batch_execute",
        {
            "undo_label": "Build Platform",
            "operations": [
                {"action": "fly_to_position", "params": {"x": 10, "y": 64, "z": -5}},
                {"action": "genesis_edit_blocks", "params": {"op": "fill", "args": ["minecraft:stone"]}},
                {"action": "spark_action", "params": {"action": "refresh_texture", "args": ["model", "hero_tex"]}},
            ],
        },
    )
    assert batch["ok"] is True
    assert batch["undo_grouped"] is True
    assert acc.undo_stack.macros == ["Build Platform"]
    assert acc.undo_stack.closed == 1


def test_dispatcher_timeout_prevents_ghost_execution_and_detach_wakes_waiters():
    """Bug #11: Timed-out queued tasks must never ghost-execute when drained later."""
    d = MainThreadDispatcher()
    # Simulate Qt attached on another thread
    d._attached = True
    d._qt_thread = object()
    d.is_on_main_thread = lambda: False

    ran = {"count": 0}

    def _mutate():
        ran["count"] += 1
        return "mutated"

    with pytest.raises(DispatchTimeoutError):
        d.invoke(_mutate, timeout=0.05)

    # Now main thread drains queue — canceled task MUST NOT run!
    d.drain_pending()
    assert ran["count"] == 0

    # Detach wakes blocked caller immediately
    err_holder: list[Exception] = []

    def _waiter():
        try:
            d.invoke(_mutate, timeout=5.0)
        except Exception as exc:
            err_holder.append(exc)

    t = threading.Thread(target=_waiter)
    t.start()
    while d._queue.empty():
        pass
    d.detach_qt()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert err_holder and "shutting down" in str(err_holder[0])


def test_websocket_rejects_unmasked_frame_and_multi_instance_health_fallback(running_bridge):
    """Bug #13 & #17: Unmasked client WS frame rejected; dead/reused port skipped in favor of healthy instance."""
    port, token = running_bridge["port"], running_bridge["token"]
    store: BridgeStateStore = running_bridge["store"]
    client: EditorBridgeClient = running_bridge["client"]

    # Register a newer bogus entry with our own alive PID on an unused port (simulates PID reuse!)
    bad_tok = store.write_token(19998, "bogus")
    store.register_instance(
        {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": 19998,
            "token_file": bad_tok,
            "updated_at": 9999999999.0,
        }
    )
    # Re-add healthy entry with older timestamp so bad entry is sorted first
    store.register_instance(
        {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": port,
            "token_file": store.token_path_for_port(port),
            "updated_at": 100.0,
        }
    )
    # Wait: register_instance replaces same PID; add a fake alive-PID entry directly to instances.json
    raw = json.loads((running_bridge["bridge_dir"] / "instances.json").read_text(encoding="utf-8"))
    raw["instances"].append(
        {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": 19998,
            "token_file": bad_tok,
            "updated_at": 9999999999.0,
        }
    )
    (running_bridge["bridge_dir"] / "instances.json").write_text(json.dumps(raw), encoding="utf-8")

    # resolve_instance must verify health and fall back to the real healthy port!
    _, resolved_port, _ = client.resolve_instance(verify_health=True)
    assert resolved_port == port

    # Unmasked client WS frame must receive Close frame (0x8) from server
    import base64 as _b64

    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        ws_key = _b64.b64encode(os.urandom(16)).decode("ascii")
        hs = (
            f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n\r\n"
        ).encode("ascii")
        sock.sendall(hs)
        resp = sock.recv(1024)
        assert b"101" in resp
        # Send UNMASKED text frame (b2 high bit = 0)
        sock.sendall(bytes([0x81, 0x02]) + b"{}")
        reply = sock.recv(16)
        assert reply and (reply[0] & 0x0F) == 0x8  # Close frame!
    finally:
        sock.close()


# =============================================================================
# 3. Workspace, Junction Guard, Validator, UI, Checkpoints, Packaging (#6-#10, #14-#16, #19, #22)
# =============================================================================
def _make_sample_project(base: Path, version: list[int] | None = None) -> Path:
    ver = version or [0, 0, 2]
    proj = base / "demo_work_id"
    beh = proj / "behavior_pack_DemoBeh"
    res = proj / "resource_pack_DemoRes"
    (beh / "demoScript" / "server").mkdir(parents=True)
    (res / "particles").mkdir(parents=True)
    (res / "textures" / "particle").mkdir(parents=True)
    (res / "texts").mkdir(parents=True)
    (res / "ui").mkdir(parents=True)

    beh_uuid = "11111111-1111-4111-8111-111111111111"
    res_uuid = "22222222-2222-4222-8222-222222222222"

    (beh / "manifest.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "header": {"name": "demo_beh", "uuid": beh_uuid, "version": ver},
                "modules": [{"type": "data", "uuid": "33333333-3333-4333-8333-333333333333", "version": ver}],
                "dependencies": [{"uuid": res_uuid, "version": ver}],
            },
            indent=4,
        ),
        encoding="utf-8",
    )
    (res / "manifest.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "header": {"name": "demo_res", "uuid": res_uuid, "version": ver},
                "modules": [{"type": "resources", "uuid": "44444444-4444-4444-8444-444444444444", "version": ver}],
            },
            indent=4,
        ),
        encoding="utf-8",
    )
    (proj / "world_behavior_packs.json").write_text(
        json.dumps([{"pack_id": beh_uuid, "version": ver}], indent=4), encoding="utf-8"
    )
    (proj / "world_resource_packs.json").write_text(
        json.dumps([{"pack_id": res_uuid, "version": ver}], indent=4), encoding="utf-8"
    )
    (proj / "studio.json").write_text(json.dumps({"EditName": "测试模组", "NameSpace": "demo"}), encoding="utf-8")
    (beh / "demoScript" / "__init__.py").write_text("# -*- coding: utf-8 -*-\n", encoding="utf-8")
    (beh / "demoScript" / "server" / "demoServer.py").write_text(
        "#!/usr/bin/env python\n"
        "# -*- coding: utf-8 -*-\n"
        "import io\n"
        "import threading\n"
        "import mod.server.extraServerApi as serverApi\n"
        "def greet(name):\n"
        "    return 'hello %s' % name\n",
        encoding="utf-8",
    )
    (res / "textures" / "particle" / "spark.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    (res / "particles" / "spark.json").write_text(
        json.dumps(
            {
                "format_version": "1.10.0",
                "particle_effect": {
                    "description": {
                        "identifier": "demo:spark",
                        "basic_render_parameters": {"material": "particles_alpha", "texture": "textures/particle/spark"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (res / "texts" / "zh_CN.lang").write_text("item.demo:sword.name=测试之剑\n", encoding="utf-8")
    return proj


def test_junction_guard_runs_before_resolve(monkeypatch, tmp_path: Path):
    """Bug #6: Protected MCStudio junction must be blocked BEFORE .resolve() resolves it away."""
    fake_junction = tmp_path / "MinecraftPE_Netease" / "minecraftWorlds" / "abc" / "behavior_packs"
    fake_junction.mkdir(parents=True)
    monkeypatch.setattr("mc_editor_mcp.workspace.is_windows_reparse_point", lambda p: "behavior_packs" in str(p))
    with pytest.raises(WorkspaceSecurityError):
        assert_not_protected_mc_junction(fake_junction / "pack1" / "script.py")
    with pytest.raises(WorkspaceSecurityError):
        safe_resolve_inside(fake_junction, "pack1/script.py")


def test_validator_py27_whitelist_side_and_cross_dim_rules(tmp_path: Path):
    """Bug #7 & #22: Thorough verification against NetEase ModSDK rules & 456-module whitelist."""
    # Valid PEP 263 shebang + line 2 coding + allowed io/threading + SetBlockNew(pos, d, 0) (oldBlockHandling=0)
    good_py = (
        "#!/usr/bin/env python\n"
        "# -*- coding: utf-8 -*-\n"
        "import io\n"
        "import threading\n"
        "import mod.server.extraServerApi as serverApi\n"
        "def place(comp, pos, d, dim):\n"
        "    comp.SetBlockNew(pos, d, 0, dim)\n"
    )
    assert validate_python_source(good_py, "behavior_pack_server_game/scripts/server/ok.py") == []

    # Client file inside a pack folder named 'behavior_pack_server_game' must NOT be misclassified as server!
    cli_in_srv_pack = (
        "# -*- coding: utf-8 -*-\n"
        "import mod.client.extraClientApi as clientApi\n"
    )
    assert validate_python_source(cli_in_srv_pack, "behavior_pack_server_game/scripts/ui_mgr.py") == []

    # Non-comment fake coding line must fail PY-CODING-HEADER
    fake_header = 'x = "coding: utf-8"\n'
    assert any(i["rule"] == "PY-CODING-HEADER" for i in validate_python_source(fake_header, "a.py"))

    # Python 3 syntax & forbidden stdlib modules (os, sys, subprocess) & SetBlockNew(..., dimensionId=0)
    bad_py = (
        "# -*- coding: utf-8 -*-\n"
        "import os\n"
        "import sys\n"
        "import subprocess\n"
        "def bad(a, /, *, b=1):\n"
        "    n = 1_000\n"
        "    raw = rb'hi'\n"
        "    d = {**{'a': 1}}\n"
        "    lst = [1, *d]\n"
        "    super()\n"
        "    match a:\n"
        "        case 1:\n"
        "            pass\n"
        "    comp.SetBlockNew((0, 0, 0), {}, 0, 0, True)\n"
        "    raise ValueError('x') from None\n"
    )
    issues = validate_python_source(bad_py, "behavior_pack_x/server/bad.py")
    rules = {i["rule"] for i in issues}
    for expected_rule in (
        "MODSDK-IMPORT-WHITELIST",
        "PY27-POSONLY",
        "PY27-KWONLY",
        "PY27-NUM-UNDERSCORE",
        "PY27-RB-PREFIX",
        "PY27-DICT-UNPACK",
        "PY27-STAR-UNPACK",
        "PY27-SUPER-ZERO-ARG",
        "PY27-MATCH",
        "PY27-RAISE-FROM",
        "CROSS-DIM-HARDCODE",
    ):
        assert expected_rule in rules, f"Expected rule {expected_rule}, got {rules}"


def test_excluded_dirs_ancestor_db_checkpoints_ui_bump_zip_and_binary(tmp_path: Path):
    """Bug #8, #9, #14, #15, #16, #22."""
    # Bug #8: Place entire project inside a parent folder named 'db'
    db_parent = tmp_path / "db"
    proj = _make_sample_project(db_parent, version=[0, 0, 2])

    # Bug #16: Also test Map layout with a pack whose name contains 'resource' inside behavior_packs/
    map_proj = tmp_path / "map_proj"
    (map_proj / "behavior_packs" / "behavior_pack_resource_war").mkdir(parents=True)
    (map_proj / "behavior_packs" / "behavior_pack_resource_war" / "manifest.json").write_text(
        json.dumps({"header": {"uuid": "aaa", "version": [1, 0, 0]}, "modules": [{"type": "data", "version": [1, 0, 0]}]}),
        encoding="utf-8",
    )
    found_map_packs = find_pack_dirs(map_proj)
    assert len(found_map_packs["behavior_packs"]) == 1

    # Ancestor 'db' must NOT cause 0 files checked!
    audit = validate_project(proj)
    assert audit["ok"] is True
    assert audit["files_checked"] >= 5
    assert len(list_pack_files(proj)) >= 5

    # Bug #22: Binary file read returns metadata instead of UTF-8 replacement garbage
    bin_read = read_pack_file(proj, "resource_pack_DemoRes/textures/particle/spark.png")
    assert bin_read["is_binary"] is True
    assert bin_read["content"] is None
    assert len(bin_read["sha256"]) == 64

    # Bug #14: HUD UI uses type="panel", Menu UI uses should_steal_mouse=False, corrupt _ui_defs refuses overwrite
    ui_defs = proj / "resource_pack_DemoRes" / "ui" / "_ui_defs.json"
    ui_defs.write_text('// comment\n{"ui_defs": ["ui/existing.json"]}\n', encoding="utf-8")
    hud = create_ui_screen_json(proj, "hud_bar", namespace="demo_hud", is_hud=True, controls={"hp_lbl": {"type": "label"}})
    assert hud["root_type"] == "panel"
    hud_json = json.loads(Path(hud["ui_file"]).read_text(encoding="utf-8"))
    assert hud_json["main"]["type"] == "panel"
    assert any("hp_lbl@demo_hud.hp_lbl" in c for c in hud_json["root_panel"]["controls"])
    defs_after = json.loads(ui_defs.read_text(encoding="utf-8"))
    assert "ui/existing.json" in defs_after["ui_defs"] and "ui/hud_bar.json" in defs_after["ui_defs"]

    menu = create_ui_screen_json(proj, "shop_menu", namespace="demo_menu", is_hud=False)
    menu_json = json.loads(Path(menu["ui_file"]).read_text(encoding="utf-8"))
    assert menu_json["main"]["type"] == "screen"
    assert menu_json["main"]["should_steal_mouse"] is False

    ui_defs.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(ValueError):
        create_ui_screen_json(proj, "another_ui")
    # Restore valid _ui_defs.json for packaging
    ui_defs.write_text(json.dumps(defs_after), encoding="utf-8")

    # Bug #15: package_upload_zip preserves version [0, 0, 2] (NOT misnamed v1.0.0!)
    pkg0 = package_upload_zip(proj, output_dir=tmp_path / "out")
    assert pkg0["zip_path"].endswith("_上传用_v0.0.2.zip")

    # Bug #15: bump_pack_versions updates header, modules, AND dependencies[*].version; rejects bool & invalid bump
    with pytest.raises(ValueError):
        bump_pack_versions(proj, explicit_version=[True, 0, 3])
    with pytest.raises(ValueError):
        bump_pack_versions(proj, bump="typo")
    bump = bump_pack_versions(proj, bump="patch")
    assert bump["new_version"] == [0, 0, 3]
    beh_mf = json.loads((proj / "behavior_pack_DemoBeh" / "manifest.json").read_text(encoding="utf-8"))
    assert beh_mf["dependencies"][0]["version"] == [0, 0, 3]

    pkg1 = package_upload_zip(proj, output_dir=tmp_path / "out", clean_old_zips=True)
    assert pkg1["zip_path"].endswith("_上传用_v0.0.3.zip")
    assert len(pkg1["removed_old_zips"]) == 1

    # Bug #9: checkpoint_id path traversal blocked & cross-project restore refused
    cp_root = tmp_path / "checkpoints"
    cp = create_checkpoint(proj, label="Snap", checkpoints_root=cp_root)
    assert cp["file_count"] >= 5
    with pytest.raises(WorkspaceSecurityError):
        diff_checkpoint("../escape", checkpoints_root=cp_root)

    other_proj = _make_sample_project(tmp_path / "other", version=[1, 0, 0])
    with pytest.raises(WorkspaceSecurityError):
        restore_checkpoint(cp["checkpoint_id"], project_dir=other_proj, remove_added_files=True, dry_run=False, checkpoints_root=cp_root)


def test_mcp_tool_set_mode_and_partial_camera_guards(running_bridge, monkeypatch):
    """Bug #10 & #20: editor_world_and_entities(action='set_mode') works; partial camera coords error cleanly."""
    monkeypatch.setattr(mcp_server_mod, "_bridge", running_bridge["client"])
    res = json.loads(mcp_server_mod.editor_world_and_entities(action="set_mode", editor_mode="scene", scene_mode=True))
    assert res["ok"] is True
    assert res["result"]["applied"]["editor_mode"] == "scene"
    assert res["result"]["applied"]["scene_mode"] is True

    cam_err = json.loads(mcp_server_mod.editor_camera(x=10.0, y=64.0))
    assert cam_err["ok"] is False
    assert "all be provided" in cam_err["error"]


def test_plugin_shutdown_cleans_status_bar_widget():
    """Bug #21: _shutdown removes and clears status bar label cleanly."""
    plug = MC_MCP_BridgePlugin()
    removed = []
    deleted = []
    fake_label = types.SimpleNamespace(deleteLater=lambda: deleted.append(True))
    fake_sb = types.SimpleNamespace(removeWidget=lambda w: removed.append(w))
    fake_sunshine = types.ModuleType("Sunshine")
    fake_sunshine.MainWindow = types.SimpleNamespace(statusBar=lambda: fake_sb)
    prev = sys.modules.get("Sunshine")
    sys.modules["Sunshine"] = fake_sunshine
    try:
        plug._started = True
        plug._status_label = fake_label
        plug._shutdown()
        assert plug._status_label is None
        assert removed == [fake_label]
        assert deleted == [True]
    finally:
        if prev is None:
            sys.modules.pop("Sunshine", None)
        else:
            sys.modules["Sunshine"] = prev


# =============================================================================
# 3B. GitHub-Inspired Engineering Tools (Patch, Cross-Ref Audit, Search, NBT, Playtest, Errors)
# =============================================================================
def _write_manifest(pack_dir: Path, pack_type: str, uuid_str: str) -> None:
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "format_version": 2,
        "header": {"name": pack_dir.name, "description": "test", "uuid": uuid_str, "version": [1, 0, 0]},
        "modules": [{"type": pack_type, "uuid": uuid_str[:-1] + "1", "version": [1, 0, 0]}],
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_patch_pack_file_and_mcp_validation_guard(tmp_path: Path):
    proj = tmp_path / "proj_patch"
    bp = proj / "behavior_pack_patch"
    _write_manifest(bp, "data", "11111111-1111-1111-1111-111111111110")

    py_rel = "behavior_pack_patch/demoMod/server.py"
    py_file = proj / py_rel
    py_file.parent.mkdir(parents=True, exist_ok=True)
    orig = "# -*- coding: utf-8 -*-\ndef greet(name):\n    return 'hi %s' % name\n"
    py_file.write_text(orig, encoding="utf-8")

    # Dry-run produces unified diff without mutating disk
    dry = patch_pack_file(
        proj,
        py_rel,
        edits=[{"target": "'hi %s' % name", "replacement": "'hello %s' % name"}],
        dry_run=True,
    )
    assert dry["ok"] is True and dry["dry_run"] is True
    assert "-    return 'hi %s' % name" in dry["diff"]
    assert "+    return 'hello %s' % name" in dry["diff"]
    assert py_file.read_text(encoding="utf-8") == orig

    # Atomic failure: second edit misses -> zero disk changes
    with pytest.raises(ValueError, match="target not found"):
        patch_pack_file(
            proj,
            py_rel,
            edits=[
                {"target": "greet", "replacement": "welcome"},
                {"target": "NON_EXISTENT_TOKEN", "replacement": "X"},
            ],
            dry_run=False,
        )
    assert py_file.read_text(encoding="utf-8") == orig

    # MCP wrapper blocks Python 2.7 f-string violation without touching disk
    blocked_resp = json.loads(
        mcp_server_mod.studio_patch_pack_file(
            project=str(proj),
            rel_path=py_rel,
            edits=[{"target": "'hi %s' % name", "replacement": "f'hi {name}'"}],
            dry_run=False,
            validate_before_write=True,
        )
    )
    assert blocked_resp["ok"] is False and blocked_resp["blocked"] is True
    assert py_file.read_text(encoding="utf-8") == orig

    # Valid Python 2.7 patch succeeds and writes to disk
    ok_resp = json.loads(
        mcp_server_mod.studio_patch_pack_file(
            project=str(proj),
            rel_path=py_rel,
            edits=[{"target": "'hi %s' % name", "replacement": "'welcome %s' % name"}],
            dry_run=False,
            validate_before_write=True,
        )
    )
    assert ok_resp["ok"] is True and ok_resp["edits_applied"] == 1
    assert "'welcome %s' % name" in py_file.read_text(encoding="utf-8")


def test_cross_reference_analyzer_and_search(tmp_path: Path):
    proj = tmp_path / "proj_audit"
    bp = proj / "behavior_pack_a"
    rp = proj / "resource_pack_a"
    _write_manifest(bp, "data", "22222222-2222-2222-2222-222222222220")
    _write_manifest(rp, "resources", "33333333-3333-3333-3333-333333333330")

    # Behavior entities: one paired (with broken client refs), one orphan
    (bp / "entities").mkdir(parents=True)
    (bp / "entities" / "boss.json").write_text(
        json.dumps({"minecraft:entity": {"description": {"identifier": "my_mod:boss"}}}),
        encoding="utf-8",
    )
    (bp / "entities" / "orphan.json").write_text(
        json.dumps({"minecraft:entity": {"description": {"identifier": "my_mod:orphan_mob"}}}),
        encoding="utf-8",
    )

    # Client entity referencing missing geometry, texture, animation, and render_controller
    (rp / "entity").mkdir(parents=True)
    (rp / "entity" / "boss.entity.json").write_text(
        json.dumps(
            {
                "minecraft:client_entity": {
                    "description": {
                        "identifier": "my_mod:boss",
                        "geometry": {"default": "geometry.my_mod_boss"},
                        "textures": {"default": "textures/entity/my_mod/boss"},
                        "animations": {"attack": "animation.my_mod_boss.attack"},
                        "render_controllers": ["controller.render.my_mod_boss"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Atlas referencing missing custom texture
    (rp / "textures").mkdir(parents=True)
    (rp / "textures" / "item_texture.json").write_text(
        json.dumps({"texture_data": {"my_sword": {"textures": "textures/items/my_mod/sword"}}}),
        encoding="utf-8",
    )

    # UI: broken _ui_defs + circular '@' inheritance + missing custom texture
    (rp / "ui").mkdir(parents=True)
    (rp / "ui" / "_ui_defs.json").write_text(
        json.dumps({"ui_defs": ["ui/bad_cycle.json", "ui/missing_screen.json"]}),
        encoding="utf-8",
    )
    (rp / "ui" / "bad_cycle.json").write_text(
        json.dumps(
            {
                "namespace": "bad_cycle",
                "panel_a@panel_b": {"type": "panel", "texture": "textures/ui/my_mod/missing_bg"},
                "panel_b@panel_a": {"type": "panel"},
            }
        ),
        encoding="utf-8",
    )

    # modMain.py: one valid RegisterSystem, one missing module
    scripts_dir = bp / "myScripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "__init__.py").write_text("# -*- coding: utf-8 -*-\n", encoding="utf-8")
    (scripts_dir / "serverSys.py").write_text(
        "# -*- coding: utf-8 -*-\nclass MyServerSys(object):\n    pass\n",
        encoding="utf-8",
    )
    (scripts_dir / "modMain.py").write_text(
        "# -*- coding: utf-8 -*-\n"
        "def init(serverApi):\n"
        "    serverApi.RegisterSystem('my_mod', 'SrvOk', 'myScripts.serverSys.MyServerSys')\n"
        "    serverApi.RegisterSystem('my_mod', 'SrvBad', 'myScripts.missingSys.NoSuchClass')\n",
        encoding="utf-8",
    )

    audit = analyze_project_references(proj)
    assert audit["ok"] is False
    cats = {item["category"] for item in audit["broken_references"]}
    for expected in (
        "entity_missing_client_def",
        "entity_geometry",
        "entity_texture",
        "entity_animation",
        "entity_render_controller",
        "atlas_texture",
        "ui_defs",
        "ui_circular_inherit",
        "ui_texture",
        "modmain_system",
    ):
        assert expected in cats, f"Expected broken category '{expected}', got {cats}"

    # Verify registered systems summary captured valid & invalid targets
    reg = {s["system_name"]: s for s in audit["summary"]["registered_systems"]}
    assert reg["SrvOk"]["module_exists"] is True and reg["SrvOk"]["class_found"] is True
    assert reg["SrvBad"]["module_exists"] is False

    # Search project files (content + filename)
    s_res = search_project_files("MyServerSys", project_dir=proj, scope="project")
    assert s_res["ok"] is True
    assert s_res["content_match_count"] >= 2
    s_name = search_project_files("bad_cycle", project_dir=proj, scope="project")
    assert s_name["filename_match_count"] == 1


def _nbt_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<H", len(b)) + b


def _build_synthetic_bedrock_level_dat() -> bytes:
    parts: list[bytes] = []
    # TAG_String LevelName
    parts.append(b"\x08" + _nbt_str("LevelName") + _nbt_str("TestBedrockWorld"))
    # TAG_Int GameType, Difficulty, SpawnX/Y/Z
    for k, v in (("GameType", 1), ("Difficulty", 2), ("SpawnX", 10), ("SpawnY", 64), ("SpawnZ", -20)):
        parts.append(b"\x03" + _nbt_str(k) + struct.pack("<i", v))
    # TAG_Long RandomSeed
    parts.append(b"\x04" + _nbt_str("RandomSeed") + struct.pack("<q", 1234567890123))
    # TAG_Byte keepinventory
    parts.append(b"\x01" + _nbt_str("keepinventory") + struct.pack("<b", 1))
    # TAG_List MinimumCompatibleClientVersion (5 TAG_Int)
    ver_list = struct.pack("<Bi", 3, 5) + struct.pack("<5i", 1, 21, 0, 0, 0)
    parts.append(b"\x09" + _nbt_str("MinimumCompatibleClientVersion") + ver_list)
    # TAG_Compound experiments
    exp_body = b"\x01" + _nbt_str("holiday_creator_features") + struct.pack("<b", 1) + b"\x00"
    parts.append(b"\x0a" + _nbt_str("experiments") + exp_body)

    root_payload = b"\x0a" + _nbt_str("") + b"".join(parts) + b"\x00"
    header = struct.pack("<II", 10, len(root_payload))
    return header + root_payload


def test_bedrock_level_dat_playtest_config_and_error_parser(tmp_path: Path):
    # 1. Pure-Python Bedrock Little-Endian level.dat parser
    ld = tmp_path / "level.dat"
    ld.write_bytes(_build_synthetic_bedrock_level_dat())
    parsed = read_bedrock_level_dat(ld, include_all_tags=True)
    assert parsed["ok"] is True
    sm = parsed["summary"]
    assert sm["storage_version"] == 10
    assert sm["level_name"] == "TestBedrockWorld"
    assert sm["game_type"] == 1
    assert sm["difficulty"] == 2
    assert sm["spawn"] == [10, 64, -20]
    assert sm["random_seed"] == 1234567890123
    assert sm["gamerules"]["keepinventory"] == 1
    assert sm["experiments"]["holiday_creator_features"] == 1
    assert sm["minimum_compatible_client_version"] == [1, 21, 0, 0, 0]

    # 2. work.mcscfg whitelisted update & strict rejection
    proj = tmp_path / "proj_playtest"
    proj.mkdir()
    (proj / "work.mcscfg").write_text(
        json.dumps({"Name": "MyAddon", "TestKeepInventory": False, "SelectComponents": ["base_id"]}),
        encoding="utf-8",
    )
    upd = update_work_test_settings(
        proj,
        settings={"TestKeepInventory": True, "TestDifficulty": 2},
        add_coop_components=["coop_1"],
    )
    assert upd["ok"] is True and upd["updated"] is True
    assert upd["current_test_settings"]["TestKeepInventory"] is True
    assert upd["select_components"] == ["base_id", "coop_1"]

    upd2 = update_work_test_settings(proj, remove_coop_components=["coop_1"])
    assert upd2["select_components"] == ["base_id"]

    with pytest.raises(ValueError, match="Unsupported work.mcscfg test key"):
        update_work_test_settings(proj, settings={"Name": "Hacked"})
    with pytest.raises(ValueError, match="expects int"):
        update_work_test_settings(proj, settings={"TestDifficulty": True})

    # 3. .cppconfig scanner
    cfg_root = tmp_path / "game_cfg" / "user@qq.com" / "Cpp" / "MC_GAME"
    cfg_root.mkdir(parents=True)
    (cfg_root / "test-world.cppconfig").write_text(
        json.dumps(
            {
                "version": "3.5.0",
                "MainComponentId": "main_1",
                "world_info": {"level_id": "lvl_1", "name": "DevWorld", "game_type": 1, "cheat": True},
                "room_info": {"muiltClient": True},
                "LocalComponentPathsDict": {"main_1": {"work_path": "E:/work/main_1"}},
            }
        ),
        encoding="utf-8",
    )
    cfgs = list_playtest_configs(config_root=tmp_path / "game_cfg", limit=10)
    assert cfgs["ok"] is True and cfgs["count"] == 1
    assert cfgs["configs"][0]["world_name"] == "DevWorld"
    assert cfgs["configs"][0]["multiplayer"] is True

    # 4. Structured Python traceback & deduplicated log error parser
    log_file = tmp_path / "modpc_error.log"
    log_file.write_text(
        "2026-12-07 10:00:01 [INFO] Booting game\n"
        "2026-12-07 10:00:02 Traceback (most recent call last):\n"
        '  File "behavior_pack_a/myScripts/serverSys.py", line 42, in OnTick\n'
        "    pos = comp.GetPos()\n"
        "AttributeError: 'NoneType' object has no attribute 'GetPos'\n"
        "2026-12-07 10:00:03 [Error] Molang syntax error in query.mod.foo\n"
        "2026-12-07 10:00:04 [Error] Molang syntax error in query.mod.foo\n"
        "2026-12-07 10:00:05 [Error] Molang syntax error in query.mod.foo\n",
        encoding="utf-8",
    )
    parsed_err = parse_log_errors(source="modpc_error", log_file_override=log_file)
    assert parsed_err["ok"] is True
    assert parsed_err["traceback_count"] == 1
    tb = parsed_err["tracebacks"][0]
    assert tb["exception_type"] == "AttributeError"
    assert tb["last_frame"]["line"] == 42
    assert tb["last_frame"]["function"] == "OnTick"
    assert parsed_err["unique_error_count"] >= 1
    assert parsed_err["errors"][0]["count"] == 3
    assert "Molang syntax error" in parsed_err["errors"][0]["message"]


# =============================================================================
# 3C. Deep Audit Regression Suite (Fixes #1-#23)
# =============================================================================
def test_plugin_p0_fixes_hwnd_studioparam_spark_reentrancy_shutdown_and_lock(running_bridge, tmp_path: Path):
    acc: _FakeAccessor = running_bridge["accessor"]
    client: EditorBridgeClient = running_bridge["client"]

    # #1, #2, #16: get_game_hwnd survives LightningController NoneType.pid crash;
    # StudioParam object populates work_id/work_name/real editPath; cached dimension read without calling getDimension()
    snap = client.call("get_editor_status")
    assert snap["game_hwnd"] is None
    assert snap["work_id"] == "fake_id"
    assert snap["work_name"] == "FakeWork"
    assert snap["project_path"] == r"E:\MCStudioDownload\work\test\Cpp\AddOn\fake_id"
    assert snap["level_path"].endswith("tmpLevel")
    assert snap["dimension"] == 1
    assert acc.get_dimension_calls == 0

    # #4: spark_action("refresh_world_effect") requires 6 args (not 7)
    with pytest.raises(BridgeRPCError) as spark_err:
        client.call("spark_action", {"action": "refresh_world_effect", "args": [1, 2, 3, 4, 5]})
    assert spark_err.value.code == -32602
    ok_spark = client.call(
        "spark_action",
        {"action": "refresh_world_effect", "args": ["fx1", 1, "effects/a.json", True, [0, 64, 0], [0, 0, 0]]},
    )
    assert ok_spark["result"]["effect_id"] == "fx1"

    # #12: change_dimension rejects bad pos length and defaults distance=8.0
    with pytest.raises(BridgeRPCError) as dim_err:
        client.call("change_dimension", {"dimension": 1, "pos": [1, 2]})
    assert dim_err.value.code == -32602
    dim_ok = client.call("change_dimension", {"dimension": 1, "pos": [10, 64, -20]})
    assert dim_ok["distance"] == 8.0
    assert acc.mc_proxy.calls[-1] == ("ChangeDimension", (1, (10.0, 64.0, -20.0), 8.0))

    # #22: HandlerRegistry validates array items.type (returns -32602 instead of -32000)
    with pytest.raises(BridgeRPCError) as arr_err:
        client.call("genesis_select_area", {"pos1": ["bad", 2, 3], "pos2": [4, 5, 6]})
    assert arr_err.value.code == -32602

    # #5: MainThreadDispatcher.drain_pending() blocks reentrant calls
    d = MainThreadDispatcher()
    reenter_res: list[int] = []
    ran: list[str] = []

    def _task1():
        ran.append("t1")
        reenter_res.append(d.drain_pending())

    def _task2():
        ran.append("t2")

    t1 = types.SimpleNamespace(fn=_task1, args=(), kwargs={}, event=threading.Event(), lock=threading.Lock(), canceled=False, started=False, result=None, error=None, error_tb=None)
    t2 = types.SimpleNamespace(fn=_task2, args=(), kwargs={}, event=threading.Event(), lock=threading.Lock(), canceled=False, started=False, result=None, error=None, error_tb=None)
    d._queue.put(t1)
    d._queue.put(t2)
    assert d.drain_pending() == 2
    assert reenter_res == [0]
    assert ran == ["t1", "t2"]

    # #3: Plugin connects Sunshine.EventClosing and self-heals deleted token file
    connected_cbs: list[Any] = []

    class _FakeSignal:
        def connect(self, cb):
            connected_cbs.append(cb)

    prev_sun = sys.modules.get("Sunshine")
    sys.modules["Sunshine"] = types.SimpleNamespace(EventClosing=_FakeSignal())
    try:
        plug = MC_MCP_BridgePlugin()
        plug._started = True
        plug._port = 19955
        plug._token = "secret_tok_123"
        plug._state_store = BridgeStateStore(bridge_dir=str(tmp_path / "plug_bridge"))
        plug._token_path = plug._state_store.write_token(plug._port, plug._token)
        plug._accessor = acc
        plug._connect_shutdown_hooks()
        assert plug._shutdown in connected_cbs

        # Delete token externally -> _update_instance_record self-heals it
        os.remove(plug._token_path)
        assert not os.path.isfile(plug._token_path)
        plug._update_instance_record()
        assert os.path.isfile(plug._token_path)
        assert Path(plug._token_path).read_text(encoding="utf-8") == "secret_tok_123"

        # Trigger EventClosing -> cleanly shuts down
        connected_cbs[0]()
        assert plug._started is False
    finally:
        if prev_sun is None:
            sys.modules.pop("Sunshine", None)
        else:
            sys.modules["Sunshine"] = prev_sun

    # #18: _FileLock times out loudly and never deletes another owner's lock file
    lock_p = str(tmp_path / "test.lock")
    with _FileLock(lock_p, timeout=0.1) as lk1:
        with pytest.raises(TimeoutError):
            with _FileLock(lock_p, timeout=0.05):
                pass
        # Simulate another process replacing lock file with a different token
        if lk1._fd is not None:
            os.close(lk1._fd)
            lk1._fd = None
        Path(lock_p).write_text("99999:other_owner", encoding="ascii")
    assert Path(lock_p).read_text(encoding="ascii") == "99999:other_owner"


def test_validator_exact_whitelist_py3_syntax_and_bom_fixes():
    # #6: Exact whitelist blocks collections.abc & preset.*; from mod import client caught on server;
    # br"" is ALLOWED in Python 2.7, while rb"" is BLOCKED; metaclass=/print kwarg/PEP448/Ellipsis/BOM caught
    good_py = (
        "# -*- coding: utf-8 -*-\n"
        "from math import sin\n"
        "import mod.server.extraServerApi as serverApi\n"
        "raw_ok = br'hello\\n'\n"
        "def ok(arr):\n"
        "    return arr[...]\n"
    )
    assert validate_python_source(good_py, "behavior_pack_a/scripts/server/ok.py") == []

    # BOM in string without raw_bytes reports PY-ENCODING-BOM ONLY (not misleading PY-CODING-HEADER)
    bom_py = "\ufeff# -*- coding: utf-8 -*-\nx = 1\n"
    bom_rules = {i["rule"] for i in validate_python_source(bom_py, "a.py")}
    assert "PY-ENCODING-BOM" in bom_rules
    assert "PY-CODING-HEADER" not in bom_rules

    bad_py = (
        "# -*- coding: utf-8 -*-\n"
        "import collections.abc\n"
        "import preset.controller.presetApi\n"
        "from collections import abc\n"
        "from mod import client\n"
        "class MetaC(metaclass=type):\n"
        "    pass\n"
        "def call_bad(a, b, d1, d2):\n"
        "    print(1, end='')\n"
        "    x = ...\n"
        "    return fn(*a, *b, **d1, **d2)\n"
    )
    bad_rules = {i["rule"] for i in validate_python_source(bad_py, "behavior_pack_a/scripts/server/bad.py")}
    for expected in (
        "MODSDK-IMPORT-WHITELIST",
        "MODSDK-CROSS-SIDE",
        "PY27-CLASS-KEYWORD",
        "PY27-PRINT-KWARG",
        "PY27-ELLIPSIS",
        "PY27-CALL-UNPACK",
    ):
        assert expected in bad_rules, f"Missing rule {expected} in {bad_rules}"


def test_patch_crlf_gbk_overlap_analyzer_py27_jsonc_nbt_and_ui_fixes(tmp_path: Path):
    # #8: CRLF match + preserve, non-UTF-8 rejection, overlapping edit rejection, no serial contamination
    proj = tmp_path / "proj_deep"
    bp = proj / "behavior_pack_d"
    rp = proj / "resource_pack_d"
    _write_manifest(bp, "data", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa0")
    _write_manifest(rp, "resources", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb0")

    crlf_rel = "behavior_pack_d/demo/script.py"
    crlf_file = proj / crlf_rel
    crlf_file.parent.mkdir(parents=True)
    crlf_file.write_bytes(b"# -*- coding: utf-8 -*-\r\nA = 1\r\nB = 2\r\n")

    # Simultaneous edits: replacing A->B and B->C must NOT cause serial contamination!
    res = patch_pack_file(
        proj,
        crlf_rel,
        edits=[
            {"target": "A = 1\n", "replacement": "B = 2\n"},
            {"target": "B = 2\n", "replacement": "C = 3\n"},
        ],
        dry_run=False,
    )
    assert res["ok"] is True
    raw_after = crlf_file.read_bytes()
    assert raw_after == b"# -*- coding: utf-8 -*-\r\nB = 2\r\nC = 3\r\n"

    # Overlapping edit rejected
    with pytest.raises(ValueError, match="overlap"):
        patch_pack_file(proj, crlf_rel, edits=[{"target": "B = 2", "replacement": "X"}, {"target": "= 2", "replacement": "Y"}])

    # Non-UTF-8 (GBK) file refused without corrupting disk
    gbk_rel = "behavior_pack_d/demo/gbk.txt"
    gbk_bytes = "中文内容".encode("gb18030")
    (proj / gbk_rel).write_bytes(gbk_bytes)
    with pytest.raises(ValueError, match="not valid UTF-8"):
        patch_pack_file(proj, gbk_rel, edits=[{"target": "a", "replacement": "b"}])
    assert (proj / gbk_rel).read_bytes() == gbk_bytes

    # #9: Py2.7 modMain + system class, /* */ JSONC comments, legacy geometry inheritance,
    # plural rp/entities/, recursive ui/sub/hud.json + nested controls texture, deduplicated cycle, missing item_texture.json
    (bp / "entities").mkdir(parents=True)
    (bp / "entities" / "golem.json").write_text(json.dumps({"minecraft:entity": {"description": {"identifier": "m:golem"}}}), encoding="utf-8")
    (rp / "entities").mkdir(parents=True)
    (rp / "entities" / "golem.entity.json").write_text(
        '/* block comment */\n{"minecraft:client_entity":{"description":{"identifier":"m:golem","geometry":{"default":"geometry.m_golem"}}}}',
        encoding="utf-8",
    )
    (rp / "models").mkdir(parents=True)
    (rp / "models" / "mobs.geo.json").write_text(
        '/* legacy model */\n{"format_version":"1.8.0","geometry.m_golem:geometry.humanoid":{"bones":[]}}',
        encoding="utf-8",
    )
    (rp / "netease_items_res").mkdir(parents=True)
    (rp / "netease_items_res" / "wand.json").write_text(
        json.dumps({"minecraft:item": {"components": {"minecraft:icon": {"texture": "m:wand_icon"}}}}),
        encoding="utf-8",
    )
    (rp / "ui" / "sub").mkdir(parents=True)
    (rp / "ui" / "sub" / "hud.json").write_text(
        json.dumps(
            {
                "namespace": "sub_hud",
                "a@b": {"type": "panel"},
                "b@a": {"type": "panel"},
                "root": {"type": "panel", "controls": [{"icon": {"type": "image", "texture": "textures/ui/m/missing_nested"}}]},
            }
        ),
        encoding="utf-8",
    )
    py27_dir = bp / "py27mod"
    py27_dir.mkdir(parents=True)
    (py27_dir / "sysPy27.py").write_text('# -*- coding: utf-8 -*-\nclass Py27Srv(object):\n    def f(self):\n        print "legacy py27"\n', encoding="utf-8")
    (py27_dir / "modMain.py").write_text(
        '# -*- coding: utf-8 -*-\nprint "boot"\nserverApi.RegisterSystem("m", "S1", "py27mod.sysPy27.Py27Srv")\n',
        encoding="utf-8",
    )
    audit = analyze_project_references(proj)
    cats = [b["category"] for b in audit["broken_references"]]
    assert "entity_missing_client_def" not in cats
    assert "entity_geometry" not in cats
    assert "modmain_system" not in cats
    assert "item_icon" in cats
    assert "ui_texture" in cats
    assert cats.count("ui_circular_inherit") == 1  # deduplicated!

    # #13: create_ui_screen_json validates namespace and avoids duplicate-mounting child controls or abstract templates
    with pytest.raises(ValueError, match="Invalid UI namespace"):
        create_ui_screen_json(proj, "valid_screen", namespace="bad space!")
    ui_res = create_ui_screen_json(
        proj,
        "shop_ui",
        namespace="shop_ns",
        controls={
            "tpl_btn": {"type": "button", "label": "$btn_text"},
            "close_btn": {"type": "button"},
            "panel_bg": {"type": "panel", "controls": [{"close_btn@shop_ns.close_btn": {}}]},
        },
    )
    ui_doc = json.loads(Path(ui_res["ui_file"]).read_text(encoding="utf-8"))
    mounted = ui_doc["root_panel"]["controls"]
    assert mounted == [{"panel_bg@shop_ns.panel_bg": {}}]

    # #14 & #22: same-named behavior_packs/main + resource_packs/main no collision, string version safe, Thumbs.db excluded
    map_proj = tmp_path / "map_same_name"
    _write_manifest(map_proj / "behavior_packs" / "main", "data", "cccccccc-cccc-cccc-cccc-ccccccccccc0")
    _write_manifest(map_proj / "resource_packs" / "main", "resources", "dddddddd-dddd-dddd-dddd-ddddddddddd0")
    # Stringified version element should not throw TypeError
    mf_beh = map_proj / "behavior_packs" / "main" / "manifest.json"
    md = json.loads(mf_beh.read_text(encoding="utf-8"))
    md["header"]["version"] = ["1", "0", "2"]
    mf_beh.write_text(json.dumps(md), encoding="utf-8")
    (map_proj / "behavior_packs" / "main" / "Thumbs.db").write_bytes(b"junk")
    assert all(not f["pack_rel_path"].endswith("Thumbs.db") for f in list_pack_files(map_proj))
    pkg = package_upload_zip(map_proj, output_dir=tmp_path / "out_zips")
    assert pkg["pack_roots"] == ["behavior_pack_main", "resource_pack_main"]
    with zipfile.ZipFile(pkg["zip_path"]) as zf:
        names = zf.namelist()
        assert "behavior_pack_main/manifest.json" in names
        assert "resource_pack_main/manifest.json" in names
        assert len(names) == len(set(names))

    # #19: Bedrock NBT preserves tiny float and sanitizes NaN/Inf to strict JSON
    payload = (
        b"\x0a" + _nbt_str("")
        + b"\x05" + _nbt_str("nan_f") + struct.pack("<f", float("nan"))
        + b"\x06" + _nbt_str("tiny_d") + struct.pack("<d", 1e-9)
        + b"\x06" + _nbt_str("inf_d") + struct.pack("<d", float("inf"))
        + b"\x00"
    )
    nbt_path = tmp_path / "nan_level.dat"
    nbt_path.write_bytes(struct.pack("<II", 10, len(payload)) + payload)
    nbt_out = read_bedrock_level_dat(nbt_path, include_all_tags=True)
    assert nbt_out["all_tags"]["nan_f"] == "NaN"
    assert nbt_out["all_tags"]["inf_d"] == "Infinity"
    assert abs(nbt_out["all_tags"]["tiny_d"] - 1e-9) < 1e-12
    # Must serialize with strict allow_nan=False
    strict_json = mcp_server_mod._to_json(nbt_out)
    assert json.loads(strict_json)["all_tags"]["nan_f"] == "NaN"


def test_error_parser_gbk_logs_ws_fragmentation_single_health_and_server_fixes(monkeypatch, running_bridge, tmp_path: Path):
    # #10 & #21: SyntaxError without ', in ...', colonless AssertionError, timestamped traceback, and GBK Chinese log lines
    log_p = tmp_path / "gbk_err.log"
    gbk_text = (
        "2026-12-07 19:09:32,100 [ERROR] 中文路径加载失败: 测试用户(中文路径)\n"
        "2026-12-07 19:09:32,200 Traceback (most recent call last):\n"
        '2026-12-07 19:09:32,201   File "mod/bad_syntax.py", line 15\n'
        "2026-12-07 19:09:32,202     if True\n"
        "2026-12-07 19:09:32,203           ^\n"
        "2026-12-07 19:09:32,204 SyntaxError: invalid syntax\n"
        "Traceback (most recent call last):\n"
        '  File "mod/assert_mod.py", line 9, in check\n'
        "    assert False\n"
        "AssertionError\n"
    )
    log_p.write_bytes(gbk_text.encode("gb18030"))
    parsed = parse_log_errors(source="modpc_error", log_file_override=log_p)
    assert parsed["traceback_count"] == 2
    assert parsed["tracebacks"][0]["exception_type"] == "SyntaxError"
    assert parsed["tracebacks"][0]["last_frame"]["file"] == "mod/bad_syntax.py"
    assert parsed["tracebacks"][0]["last_frame"]["line"] == 15
    assert parsed["tracebacks"][1]["exception_type"] == "AssertionError"
    assert any("测试用户(中文路径)" in e["message"] for e in parsed["errors"])

    # #11: resolve_instance(verify_health=True) probes single candidate too (fails fast on unreachable port)
    dead_dir = tmp_path / "dead_bridge"
    dead_store = BridgeStateStore(bridge_dir=str(dead_dir))
    dead_tok = dead_store.write_token(19997, "deadtok")
    dead_store.register_instance({"pid": os.getpid(), "host": "127.0.0.1", "port": 19997, "token_file": dead_tok})
    dead_client = EditorBridgeClient(bridge_dir=dead_dir)
    with pytest.raises(BridgeNotConnectedError, match="unreachable"):
        dead_client.resolve_instance(verify_health=True)

    # #11: editor_status skips _bridge.call when all instances are already probed unhealthy
    called = {"n": 0}
    monkeypatch.setattr(
        mcp_server_mod._bridge,
        "list_instances",
        lambda verify_health=True: [{"port": 19997, "healthy": False, "work_id": "w1"}],
    )
    monkeypatch.setattr(mcp_server_mod._bridge, "call", lambda *a, **kw: called.__setitem__("n", called["n"] + 1))
    st = json.loads(mcp_server_mod.editor_status(verify_health=True))
    assert called["n"] == 0
    assert "live_status_error" in st

    # #12: editor_camera merges dimension + (x, y, z) into single atomic change_dimension call
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        mcp_server_mod,
        "_call_bridge",
        lambda method, params=None, **kw: (recorded.append((method, params or {})), json.dumps({"ok": True}))[1],
    )
    mcp_server_mod.editor_camera(dimension=1, x=10, y=64, z=-20, distance=6.0)
    assert recorded == [("change_dimension", {"dimension": 1, "pos": [10, 64, -20], "distance": 6.0})]

    # #20: studio_create_ui_screen(refresh_live_ui=True) sends screen_name (not namespace)
    ui_proj = tmp_path / "ui_proj"
    _write_manifest(ui_proj / "resource_pack_ui", "resources", "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee0")
    bridge_ui_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        mcp_server_mod._bridge,
        "call",
        lambda method, params=None, **kw: (bridge_ui_calls.append((method, params or {})), {"ok": True})[1],
    )
    mcp_server_mod.studio_create_ui_screen(
        project=str(ui_proj),
        screen_name="shop_panel",
        namespace="demo_shop_ns",
        refresh_live_ui=True,
    )
    assert bridge_ui_calls == [("ui_action", {"action": "refresh_json", "screen_name": "shop_panel"})]

    # #17: WebSocket server rejects orphan continuation frame (opcode 0x0) with close 1002
    port, token = running_bridge["port"], running_bridge["token"]
    ws_sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
    try:
        ws_sock.settimeout(5.0)
        ws_sock.sendall(
            (
                f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                f"Sec-WebSocket-Version: 13\r\nAuthorization: Bearer {token}\r\n\r\n"
            ).encode("ascii")
        )
        hdr = ws_sock.recv(4096)
        assert b"101 Switching Protocols" in hdr
        # Send masked orphan continuation frame (FIN=1, opcode=0x0, masked=1, len=2)
        mask = b"\x01\x02\x03\x04"
        ws_sock.sendall(bytes([0x80, 0x82]) + mask + bytes([ord("h") ^ 1, ord("i") ^ 2]))
        close_frame = ws_sock.recv(64)
        assert close_frame and (close_frame[0] & 0x0F) == 0x8
        close_code = struct.unpack("!H", close_frame[2:4])[0]
        assert close_code == 1002
    finally:
        ws_sock.close()


def test_field_report_12_issues_fixes(monkeypatch, running_bridge, tmp_path: Path):
    """Covers all 12 real-world field issues from MC_MCP_Bridge_工具问题记录.md."""
    acc: _FakeAccessor = running_bridge["accessor"]
    client: EditorBridgeClient = running_bridge["client"]

    # #1: take_picture copies/converts world_icon.jpeg to output_path & returns base64_png; black-frame detector works
    assert _is_bgra_all_black(b"\x00" * (4 * 4 * 4), 4, 4) is True
    assert _is_bgra_all_black(b"\x10\x20\x30\xff" * (4 * 4), 4, 4) is False
    fake_lvl = tmp_path / "fake_level"
    fake_lvl.mkdir()
    acc._fake_modules["MC"].Controller.getLevelPath = lambda: str(fake_lvl)
    icon_bytes = b"\xff\xd8\xff\xe0FAKEJPEGDATA"
    acc.mc_proxy.on_take_picture = lambda w, h: (fake_lvl / "world_icon.jpeg").write_bytes(icon_bytes)
    out_pic = tmp_path / "shots" / "preview.jpeg"
    pic = client.call(
        "capture_screenshot",
        {"target": "take_picture", "width": 1920, "height": 1080, "output_path": str(out_pic), "return_base64": True},
    )
    assert pic["ok"] is True
    assert pic["path"] == str(out_pic)
    assert out_pic.read_bytes() == icon_bytes
    assert pic.get("base64_png")
    assert "world_icon.jpeg" in pic.get("note", "")

    # #2: FlyToPosition uses real 2-arg signature (pos, distance)
    fly = client.call("fly_to_position", {"x": 370, "y": 125, "z": 705})
    assert fly["distance"] == 0.0
    assert acc.mc_proxy.calls[-1] == ("FlyToPosition", ((370.0, 125.0, 705.0), 0.0))
    client.call("fly_to_position", {"x": 10, "y": 20, "z": 30, "distance": 6.5})
    assert acc.mc_proxy.calls[-1] == ("FlyToPosition", ((10.0, 20.0, 30.0), 6.5))

    # #3 & #10: Spark refresh_texture requires 2 args (or 1 for reloadTexture) & refresh_world_model enforces int modelId
    with pytest.raises(BridgeRPCError) as rt_err:
        client.call("spark_action", {"action": "refresh_texture", "args": []})
    assert rt_err.value.code == -32602
    rt_ok = client.call("spark_action", {"action": "refresh_texture", "args": ["model", "zombie_tex"]})
    assert rt_ok["result"] == {"type": "model", "texture": "zombie_tex"}
    with pytest.raises(BridgeRPCError) as wm_err:
        client.call("spark_action", {"action": "refresh_world_model", "args": ["my_zombie", "not_an_int"]})
    assert wm_err.value.code == -32602
    wm_ok = client.call("spark_action", {"action": "refresh_world_model", "args": ["my_zombie", -1]})
    assert wm_ok["result"] == -1

    # #4: editor_world_and_entities(action="set_mode", ai_enabled=False) clear error without entity_id, works with entity_id
    err_ai = json.loads(mcp_server_mod.editor_world_and_entities(action="set_mode", ai_enabled=False))
    assert err_ai["ok"] is False and "entity_id" in err_ai["error"]
    ai_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        mcp_server_mod,
        "_call_bridge",
        lambda m, p=None, **kw: (ai_calls.append((m, p or {})), json.dumps({"ok": True}))[1],
    )
    mcp_server_mod.editor_world_and_entities(action="set_mode", entity_id="-77", ai_enabled=False)
    assert ai_calls == [("select_entity", {"entity_id": "-77", "ai_enabled": False})]

    # #5 & #10: genesis_select_area polls GetCurBoxData -> selection_verified=True; Fill normalizes shorthand matinfo
    sel = client.call("genesis_select_area", {"pos1": [0, 64, 0], "pos2": [5, 66, 5]})
    assert sel["selection_verified"] is True
    assert sel["box_data"]["start"] == [0, 64, 0]
    fill_res = client.call(
        "genesis_edit_blocks",
        {"op": "fill", "args": [{"name": "minecraft:quartz_block", "aux": 0}]},
    )
    assert fill_res["args"] == [[{"id": "minecraft:quartz_block", "auxid": 0, "percent": 100, "weight": 100}]]

    # #6 + v0.2.1: reload_editor_resources(target='addon') includes target='map' hint;
    # create_entity null warns when fallback_summon=False, and falls back to /summon by default
    rel_res = client.call("reload_editor_resources", {"target": "addon"})
    assert "ReloadMap" in rel_res.get("note", "")
    acc._fake_modules["MC"].CurrentEditor = "Map"
    ent_res_no_fb = client.call(
        "create_entity", {"identifier": "czjc:zombie_01", "x": 1, "y": 64, "z": 2, "fallback_summon": False}
    )
    assert ent_res_no_fb["result"] is None
    assert "warning" in ent_res_no_fb and "Map" in ent_res_no_fb["warning"]
    ent_res_fb = client.call("create_entity", {"identifier": "czjc:zombie_01", "x": 1, "y": 64, "z": 2})
    assert ent_res_fb["via"] == "fallback_RunCommand_summon"
    assert ent_res_fb["summon_command"] == "/summon czjc:zombie_01 1.00 64.00 2.00"
    acc._fake_modules["MC"].CurrentEditor = "Addon"

    # v0.2.1: batch_summon_entities, inspect_editor(plugin, filter), and audit_models
    bs = client.call(
        "batch_summon_entities",
        {"identifiers": ["demo:mob_a", "demo:mob_b"], "x": 0, "y": 64, "z": 0, "columns": 2, "spacing": 4.0},
    )
    assert bs["ok"] is True and bs["count"] == 2
    assert bs["spawned"][1]["pos"] == [4.0, 64.0, 0.0]

    filt_info = client.call("inspect_editor", {"plugin": "rpc:MC", "filter": "FlyTo"})
    filt_methods = {m["name"] for m in filt_info.get("methods", [])}
    assert "FlyToPosition" in filt_methods
    assert "GetLevelId" not in filt_methods

    # audit_models detects coplanar Z-fighting cubes in a synthetic project
    audit_proj = tmp_path / "proj_model_audit"
    geo_dir = audit_proj / "resource_pack_audit" / "models" / "entity"
    geo_dir.mkdir(parents=True)
    _write_manifest(audit_proj / "resource_pack_audit", "resources", "77777777-7777-4777-8777-777777777770")
    (geo_dir / "zfight.geo.json").write_text(
        json.dumps(
            {
                "format_version": "1.12.0",
                "minecraft:geometry": [
                    {
                        "description": {"identifier": "geometry.demo_zfight", "texture_width": 64, "texture_height": 64},
                        "bones": [
                            {
                                "name": "body",
                                "pivot": [0, 0, 0],
                                "cubes": [
                                    {"origin": [-4, 0, -4], "size": [8, 8, 8], "uv": [0, 0]},
                                    {"origin": [-4, 0, -4], "size": [8, 8, 8], "uv": [0, 16]},
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ma = client.call("audit_models", {"project_path": str(audit_proj)})
    assert ma["ok"] is False
    assert ma["summary"]["coplanar_z_fighting_pairs"] >= 1

    # #7: validator allows standard @Mod.Binding modMain.py (both top-level & scoped) and blocks wrong-hook imports;
    # analyzer finds RegisterSystem in decoupled helper modules too!
    official_modmain = (
        "# -*- coding: utf-8 -*-\n"
        "from mod.common.mod import Mod\n"
        "import mod.server.extraServerApi as serverApi\n"
        "import mod.client.extraClientApi as clientApi\n"
        "@Mod.Binding(name='demo', version='1.0.0')\n"
        "class DemoMod(object):\n"
        "    @Mod.InitServer()\n"
        "    def init_srv(self):\n"
        "        serverApi.RegisterSystem('demo', 'S', 'demo.srv.S')\n"
        "    @Mod.InitClient()\n"
        "    def init_cli(self):\n"
        "        clientApi.RegisterSystem('demo', 'C', 'demo.cli.C')\n"
    )
    assert validate_python_source(official_modmain, "behavior_pack_demo/demo/modMain.py") == []

    bad_hook_modmain = (
        "# -*- coding: utf-8 -*-\n"
        "from mod.common.mod import Mod\n"
        "@Mod.Binding(name='demo', version='1.0.0')\n"
        "class DemoMod(object):\n"
        "    @Mod.InitServer()\n"
        "    def init_srv(self):\n"
        "        import mod.client.extraClientApi as clientApi\n"
    )
    assert any(i["rule"] == "MODSDK-CROSS-SIDE" for i in validate_python_source(bad_hook_modmain, "behavior_pack_demo/demo/modMain.py"))

    proj_dec = tmp_path / "proj_decoupled"
    bp_dec = proj_dec / "behavior_pack_dec"
    _write_manifest(bp_dec, "data", "12121212-1212-1212-1212-121212121210")
    (bp_dec / "pkg").mkdir(parents=True)
    (bp_dec / "pkg" / "modMain.py").write_text("# -*- coding: utf-8 -*-\nfrom pkg import reg_helper\n", encoding="utf-8")
    (bp_dec / "pkg" / "srv.py").write_text("# -*- coding: utf-8 -*-\nclass MySrv(object):\n    pass\n", encoding="utf-8")
    (bp_dec / "pkg" / "reg_helper.py").write_text(
        "# -*- coding: utf-8 -*-\ndef go(api):\n    api.RegisterSystem('dec', 'S1', 'pkg.srv.MySrv')\n",
        encoding="utf-8",
    )
    audit_dec = analyze_project_references(proj_dec)
    assert len(audit_dec["summary"]["registered_systems"]) == 1
    assert audit_dec["summary"]["registered_systems"][0]["class_found"] is True

    # #8: studio_bump_version syncs live runtime level_path/world_*_packs.json
    proj_bump = tmp_path / "proj_bump_live"
    _write_manifest(proj_bump / "behavior_pack_b", "data", "34343434-3434-3434-3434-343434343430")
    _write_manifest(proj_bump / "resource_pack_b", "resources", "56565656-5656-5656-5656-565656565650")
    wbp_data = [{"pack_id": "34343434-3434-3434-3434-343434343430", "version": [1, 0, 0]}]
    wrp_data = [{"pack_id": "56565656-5656-5656-5656-565656565650", "version": [1, 0, 0]}]
    (proj_bump / "world_behavior_packs.json").write_text(json.dumps(wbp_data), encoding="utf-8")
    (proj_bump / "world_resource_packs.json").write_text(json.dumps(wrp_data), encoding="utf-8")
    live_lvl = tmp_path / "live_editor_world"
    live_lvl.mkdir()
    (live_lvl / "world_behavior_packs.json").write_text(json.dumps(wbp_data), encoding="utf-8")
    (live_lvl / "world_resource_packs.json").write_text(json.dumps(wrp_data), encoding="utf-8")
    monkeypatch.setattr(
        mcp_server_mod._bridge,
        "list_instances",
        lambda verify_health=True: [
            {"healthy": True, "work_id": proj_bump.name, "project_path": str(proj_bump), "level_path": str(live_lvl)}
        ],
    )
    bump_out = json.loads(mcp_server_mod.studio_bump_version(project=str(proj_bump)))
    assert bump_out["ok"] is True and bump_out["new_version"] == [1, 0, 1]
    assert len(bump_out["synced_live_level_files"]) == 2
    assert json.loads((live_lvl / "world_behavior_packs.json").read_text(encoding="utf-8"))[0]["version"] == [1, 0, 1]
    assert json.loads((live_lvl / "world_resource_packs.json").read_text(encoding="utf-8"))[0]["version"] == [1, 0, 1]

    # #9: list_instances(verify_health=True) merges live /health fields onto top-level entry
    store: BridgeStateStore = running_bridge["store"]
    port, token = running_bridge["port"], running_bridge["token"]
    tok_p = store.token_path_for_port(port)
    store.register_instance(
        {"pid": os.getpid(), "host": "127.0.0.1", "port": port, "token_file": tok_p, "rpc_connected": False, "level_path": None}
    )
    insts = client.list_instances(verify_health=True)
    assert insts and insts[0]["healthy"] is True
    assert insts[0]["rpc_connected"] is True
    assert insts[0]["level_path"] == str(fake_lvl)

    # #11: list_windows defaults to visible_only=True
    wins = client.call("list_windows", {})
    assert wins["visible_only"] is True
    assert "hidden_filtered_count" in wins

    # #12: inspect_editor on callable function returns signature & doc
    fn_info = client.call("inspect_editor", {"target": "rpc:MC", "attr_path": "FlyToPosition"})
    assert fn_info["callable"] is True
    assert "signature" in fn_info and "pos" in fn_info["signature"]
    assert "doc" in fn_info


def test_v022_blank_white_hot_reload_and_model_auditor_fixes(running_bridge, tmp_path: Path):
    """Covers v0.2.2 fixes: all-white blank frame detection, RPC hot reload, per-face UV, poly_mesh, and anim/rc refs."""
    acc: _FakeAccessor = running_bridge["accessor"]
    client: EditorBridgeClient = running_bridge["client"]

    # 1. _is_bgra_all_black detects both pure-black and pure-white blank frames
    assert _is_bgra_all_black(b"\x00\x00\x00\xff" * 16, 4, 4) is True
    assert _is_bgra_all_black(b"\xff\xff\xff\xff" * 16, 4, 4) is True
    assert _is_bgra_all_black(b"\x20\x40\x60\xff" * 16, 4, 4) is False

    # 2. hot_reload_entities invokes MC.ReloadAddon, addonCtrl.refreshModelInfo, and MC.ReloadMap RPC
    hr = client.call("hot_reload_entities", {"reload_addon": True, "reload_map": True})
    assert hr["ok"] is True
    assert hr["results"]["rpc_ReloadAddon"] is True
    assert hr["results"]["rpc_ReloadMap"] is True
    assert hr["results"]["refreshModelInfo"]["result"] == "models_refreshed"
    called_methods = [m for m, _ in acc.mc_proxy.calls]
    assert "ReloadAddon" in called_methods and "ReloadMap" in called_methods

    # 3. model_auditor: Per-Face UV OOB/overlap, poly_mesh min_y + normalized UV + unique fp, anim/rc ref audit
    proj = tmp_path / "proj_v022_audit"
    rp = proj / "resource_pack_v022"
    _write_manifest(rp, "resources", "88888888-8888-4888-8888-888888888880")
    (rp / "models" / "entity").mkdir(parents=True)
    (rp / "entity").mkdir(parents=True)
    (rp / "animations").mkdir(parents=True)
    (rp / "animation_controllers").mkdir(parents=True)
    (rp / "render_controllers").mkdir(parents=True)
    (rp / "textures" / "entity").mkdir(parents=True)
    (rp / "textures" / "entity" / "mob.png").write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x40\x00\x00\x00\x40\x08\x06\x00\x00\x00"
    )
    (rp / "animations" / "demo.animation.json").write_text(
        json.dumps({"format_version": "1.8.0", "animations": {"animation.demo.ok": {}}}), encoding="utf-8"
    )
    (rp / "animation_controllers" / "demo.ac.json").write_text(
        json.dumps({"format_version": "1.10.0", "animation_controllers": {"controller.animation.demo.ok": {}}}),
        encoding="utf-8",
    )
    (rp / "render_controllers" / "demo.rc.json").write_text(
        json.dumps({"format_version": "1.8.0", "render_controllers": {"controller.render.demo.ok": {}}}),
        encoding="utf-8",
    )

    # Model A: Per-face UV OOB + overlap
    (rp / "models" / "entity" / "perface.geo.json").write_text(
        json.dumps(
            {
                "format_version": "1.12.0",
                "minecraft:geometry": [
                    {
                        "description": {"identifier": "geometry.demo_perface", "texture_width": 64, "texture_height": 64},
                        "bones": [
                            {
                                "name": "body",
                                "pivot": [0, 0, 0],
                                "cubes": [
                                    {
                                        "origin": [-4, 0, -4],
                                        "size": [8, 8, 8],
                                        "uv": {
                                            "north": {"uv": [0, 0], "uv_size": [8, 8]},
                                            "south": {"uv": [0, 0], "uv_size": [8, 8]},
                                            "east": {"uv": [60, 0], "uv_size": [10, 8]},
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    # Models B & C: Two distinct poly_mesh models (must NOT collide as duplicate silhouettes; B clips ground & OOB UV)
    (rp / "models" / "entity" / "poly_a.geo.json").write_text(
        json.dumps(
            {
                "format_version": "1.12.0",
                "minecraft:geometry": [
                    {
                        "description": {"identifier": "geometry.demo_poly_a", "texture_width": 64, "texture_height": 64},
                        "bones": [
                            {
                                "name": "mesh",
                                "pivot": [0, 0, 0],
                                "poly_mesh": {
                                    "normalized_uvs": True,
                                    "positions": [[0, -2.0, 0], [4, 4, 0], [0, 4, 4]],
                                    "uvs": [[0.0, 0.0], [1.5, 0.5], [0.5, 0.5]],
                                    "polys": [[[0, 0, 0], [1, 0, 1], [2, 0, 2]]],
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (rp / "models" / "entity" / "poly_b.geo.json").write_text(
        json.dumps(
            {
                "format_version": "1.12.0",
                "minecraft:geometry": [
                    {
                        "description": {"identifier": "geometry.demo_poly_b", "texture_width": 64, "texture_height": 64},
                        "bones": [
                            {
                                "name": "mesh",
                                "pivot": [0, 0, 0],
                                "poly_mesh": {
                                    "normalized_uvs": True,
                                    "positions": [[2, 1.0, 0], [6, 5, 0], [2, 5, 4]],
                                    "uvs": [[0.0, 0.0], [0.5, 0.5], [0.2, 0.5]],
                                    "polys": [[[0, 0, 0], [1, 0, 1], [2, 0, 2]]],
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    # Client entity referencing missing animation / ac / rc + allowed vanilla humanoid animation
    (rp / "entity" / "demo_mob.entity.json").write_text(
        json.dumps(
            {
                "format_version": "1.10.0",
                "minecraft:client_entity": {
                    "description": {
                        "identifier": "demo:mob",
                        "geometry": {"default": "geometry.demo_perface"},
                        "textures": {"default": "textures/entity/mob"},
                        "animations": {
                            "walk": "animation.humanoid.move",
                            "bad_anim": "animation.demo.missing",
                            "bad_ac": "controller.animation.demo.missing",
                        },
                        "render_controllers": ["controller.render.demo.missing"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    rep = client.call("audit_models", {"project_path": str(proj)})
    assert rep["ok"] is False
    assert rep["summary"]["duplicate_silhouettes"] == 0
    assert rep["summary"]["uv_out_of_bounds_models"] == 2
    # v0.2.3: Per-Face UV palette/swatch sharing is intentional and must NOT false-positive as uv_overlap_models
    assert rep["summary"]["uv_overlap_models"] == 0
    assert rep["summary"]["ground_clipping_models"] == 1
    ref_kinds = {(r["kind"], r["ref"]) for r in rep["broken_entity_refs"]}
    assert ("missing_animation", "animation.demo.missing") in ref_kinds
    assert ("missing_animation_controller", "controller.animation.demo.missing") in ref_kinds
    assert ("missing_render_controller", "controller.render.demo.missing") in ref_kinds
    assert ("missing_animation", "animation.humanoid.move") not in ref_kinds


def test_v023_err24_zip_dirs_back_to_back_attachables_and_root_panel(running_bridge, tmp_path: Path):
    """Covers v0.2.3 fixes: ERR24 structure warnings, explicit zip dir entries, back-to-back cubes, attachables, vanilla misc/armor textures, and custom root_panel."""
    client: EditorBridgeClient = running_bridge["client"]

    # 1. Back-to-back touching cubes (opposite normals at x=4) must NOT trigger Z-fighting;
    #    attachables/*.json are audited and vanilla textures/misc/* + textures/models/armor/* are allowed
    proj = tmp_path / "proj_v023"
    bp = proj / "behavior_pack_v023"
    rp = proj / "resource_pack_v023"
    _write_manifest(bp, "data", "91919191-1111-4111-8111-111111111110")
    _write_manifest(rp, "resources", "92929292-2222-4222-8222-222222222220")
    (rp / "models" / "entity").mkdir(parents=True)
    (rp / "attachables").mkdir(parents=True)
    (rp / "models" / "entity" / "touching.geo.json").write_text(
        json.dumps(
            {
                "format_version": "1.12.0",
                "minecraft:geometry": [
                    {
                        "description": {"identifier": "geometry.demo_touching", "texture_width": 64, "texture_height": 64},
                        "bones": [
                            {
                                "name": "body",
                                "pivot": [0, 0, 0],
                                "cubes": [
                                    {"origin": [0, 0, 0], "size": [4, 4, 4], "uv": [0, 0]},
                                    {"origin": [4, 0, 0], "size": [4, 4, 4], "uv": [0, 16]},
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (rp / "attachables" / "sword.json").write_text(
        json.dumps(
            {
                "format_version": "1.10.0",
                "minecraft:attachable": {
                    "description": {
                        "identifier": "demo:sword",
                        "geometry": {"default": "geometry.demo_touching"},
                        "textures": {
                            "enchanted": "textures/misc/enchanted_item_glint",
                            "armor": "textures/models/armor/diamond_1",
                            "missing_custom": "textures/entity/demo/not_found",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rep = client.call("audit_models", {"project_path": str(proj)})
    assert rep["summary"]["coplanar_z_fighting_pairs"] == 0
    ref_list = [(r["kind"], r["ref"]) for r in rep["broken_entity_refs"]]
    assert ("missing_texture", "textures/entity/demo/not_found") in ref_list
    assert ("missing_texture", "textures/misc/enchanted_item_glint") not in ref_list
    assert ("missing_texture", "textures/models/armor/diamond_1") not in ref_list

    # 2. ERR24 validator warnings + package_upload_zip explicit directory entries & structure_warnings
    val = validate_project(proj)
    err24_issues = [i for i in val["warnings"] if i["rule"] == "NETEASE-PACK-STRUCTURE-ERR24"]
    assert len(err24_issues) == 2

    pkg = package_upload_zip(proj, output_dir=tmp_path / "zips")
    assert pkg["dir_count"] >= 4
    assert len(pkg["structure_warnings"]) == 2
    with zipfile.ZipFile(pkg["zip_path"]) as zf:
        names = zf.namelist()
        assert "behavior_pack_v023/" in names
        assert "resource_pack_v023/" in names
        assert "resource_pack_v023/attachables/" in names

    # 3. create_ui_screen_json preserves custom root_panel properties and appends unmounted controls
    ui_res = create_ui_screen_json(
        proj,
        "custom_rp_ui",
        namespace="demo_rp",
        controls={
            "root_panel": {"type": "panel", "size": [200, 120], "controls": [{"inner@demo_rp.inner": {}}]},
            "inner": {"type": "label", "text": "keep"},
            "extra_btn": {"type": "button"},
        },
    )
    ui_doc = json.loads(Path(ui_res["ui_file"]).read_text(encoding="utf-8"))
    assert ui_doc["root_panel"]["size"] == [200, 120]
    assert ui_doc["root_panel"]["controls"] == [
        {"inner@demo_rp.inner": {}},
        {"extra_btn@demo_rp.extra_btn": {}},
    ]


# =============================================================================
# 4. Hermetic Host-Specific Tests (Skipped cleanly on CI without MCStudio)
# =============================================================================
@pytest.mark.skipif(
    not (DEFAULT_EDITOR_DIR / "MC_Editor.exe").is_file() or not DEFAULT_WORK_ROOT.is_dir(),
    reason="Local NetEase MCStudio/MC_Editor installation not present on this host",
)
def test_local_mcstudio_environment_and_plugin_install():
    install_info = check_plugin_installation()
    assert install_info["editor_exe_exists"] is True
    assert install_info["installed"] is True, f"Missing in ExtPlugins/MC_MCP_Bridge: {install_info['missing_files']}"
    assert install_info["auto_load_enabled"] is True
    assert install_info["stale_plugins_dir_present"] is False
    # #7: Installed property.json must be UTF-8 WITHOUT BOM
    prop_bytes = (Path(install_info["plugin_dir"]) / "property.json").read_bytes()
    assert not prop_bytes.startswith(b"\xef\xbb\xbf")

    projects = list_studio_projects()
    assert len(projects) > 0

    log_info = read_logs("sunshine", tail=20)
    assert log_info["ok"] is True
    assert log_info["returned_lines"] > 0

    playtests = list_playtest_configs(limit=5)
    assert playtests["ok"] is True

    res_search = search_project_files("base_screen", scope="editor_res", max_matches=10)
    assert res_search["ok"] is True

    # #12: scope='vanilla' finds vanilla entity.material definitions (e.g. entity_emissive_alpha)
    van_search = search_project_files("entity_emissive_alpha", scope="vanilla", max_matches=10)
    assert van_search["ok"] is True
    assert van_search["content_match_count"] > 0

    # #23: list_studio_projects() returns "type": "Map" (NOT "is_map"); verify real host level.dat actually runs!
    map_parsed = False
    for p in projects:
        ld_path = Path(p["path"]) / "level.dat"
        if p.get("type") == "Map" and ld_path.is_file():
            nbt_res = read_bedrock_level_dat(ld_path)
            assert nbt_res["ok"] is True
            assert nbt_res["tag_count"] > 0
            map_parsed = True
            break
    if any(p.get("type") == "Map" and (Path(p["path"]) / "level.dat").is_file() for p in projects):
        assert map_parsed is True


# =============================================================================
# 5. Full MCP Stdio Protocol & Strict JSON Schema E2E Test
# =============================================================================
def _assert_arrays_have_items(schema: Any, path: str = "root") -> None:
    if isinstance(schema, dict):
        if schema.get("type") == "array":
            assert "items" in schema, f"Array schema at {path} missing 'items'"
        for k, v in schema.items():
            _assert_arrays_have_items(v, f"{path}.{k}")
    elif isinstance(schema, list):
        for idx, v in enumerate(schema):
            _assert_arrays_have_items(v, f"{path}[{idx}]")


def test_mcp_stdio_server_e2e():
    py_exe = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    if not py_exe.is_file():
        py_exe = Path(sys.executable)

    proc = subprocess.Popen(
        [str(py_exe), str(REPO_ROOT / "start_mcp.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def send(msg: dict[str, Any]):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def recv() -> dict[str, Any]:
            line = proc.stdout.readline()
            assert line, f"MCP server exited prematurely. stderr={proc.stderr.read() if proc.stderr else ''}"
            return json.loads(line)

        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            }
        )
        init_resp = recv()
        assert init_resp["id"] == 1 and "result" in init_resp
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = recv()["result"]["tools"]
        assert len(tools) == 41
        tool_names = {t["name"] for t in tools}
        for expected_tool in (
            "editor_focus_window",
            "editor_start_playtest",
            "editor_audit_models",
            "editor_hot_reload_entities",
            "studio_patch_pack_file",
            "studio_analyze_project",
            "studio_search_project",
            "studio_inspect_level_dat",
            "studio_playtest_config",
            "studio_parse_errors",
        ):
            assert expected_tool in tool_names
        for t in tools:
            _assert_arrays_have_items(t.get("inputSchema", {}), t["name"])

        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "editor_status", "arguments": {"verify_health": False}},
            }
        )
        status_obj = json.loads(recv()["result"]["content"][0]["text"])
        assert status_obj["processes"]["ok"] is True

        send({"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}})
        res_list = recv()["result"]["resources"]
        res_uris = {r["uri"] for r in res_list}
        assert "mc-editor://status" in res_uris
        assert "mc-editor://projects" in res_uris

        send({"jsonrpc": "2.0", "id": 5, "method": "resources/templates/list", "params": {}})
        tmpl_list = recv()["result"]["resourceTemplates"]
        tmpl_uris = {t["uriTemplate"] for t in tmpl_list}
        assert "mc-editor://logs/{source}" in tmpl_uris

        send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": "mc-editor://status"},
            }
        )
        res_read = recv()["result"]["contents"]
        assert len(res_read) >= 1
        res_status_obj = json.loads(res_read[0]["text"])
        assert res_status_obj["processes"]["ok"] is True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_rust_mcp_binary_stdio_and_bridge_e2e(running_bridge):
    rust_exe = REPO_ROOT / "rust" / "target" / "release" / "mc-editor-mcp.exe"
    if not rust_exe.is_file():
        pytest.skip(f"Rust release binary not built yet: {rust_exe}")

    # Also gather Python tool names to guarantee 100% parity
    py_tool_names = {t.name for t in mcp_server_mod.mcp._tool_manager.list_tools()}

    env = os.environ.copy()
    env["MC_EDITOR_MCP_STATE_DIR"] = str(running_bridge["bridge_dir"].parent)
    proc = subprocess.Popen(
        [str(rust_exe)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def send(msg: dict[str, Any]):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def recv() -> dict[str, Any]:
            line = proc.stdout.readline()
            assert line, f"Rust MCP server exited prematurely. stderr={proc.stderr.read() if proc.stderr else ''}"
            return json.loads(line)

        # 1. MCP Handshake
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-rust-e2e", "version": "1.0"},
                },
            }
        )
        init_resp = recv()
        assert init_resp["id"] == 1 and "result" in init_resp
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

        # 2. 100% Tool, Parameter & Strict Schema Parity (41 tools)
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = recv()["result"]["tools"]
        assert len(tools) == 41
        rust_tool_map = {t["name"]: t for t in tools}
        py_tool_map = {t.name: t for t in mcp_server_mod.mcp._tool_manager.list_tools()}
        assert set(rust_tool_map) == set(py_tool_map), f"Tool drift! diff={set(rust_tool_map) ^ set(py_tool_map)}"
        for name, rt in rust_tool_map.items():
            _assert_arrays_have_items(rt.get("inputSchema", {}), name)
            r_props = set(rt.get("inputSchema", {}).get("properties", {}).keys())
            p_props = set(py_tool_map[name].parameters.get("properties", {}).keys())
            assert r_props == p_props, f"Parameter mismatch on {name}: rust={r_props}, py={p_props}"

        # 3. Live editor_status with native Win32 process list + live /health top-level merge
        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "editor_status", "arguments": {"verify_health": True}},
            }
        )
        status_obj = json.loads(recv()["result"]["content"][0]["text"])
        assert status_obj["processes"]["ok"] is True
        assert status_obj["live_status"] is not None
        assert status_obj["live_status"]["work_id"] == "fake_id"
        assert len(status_obj["bridge_instances"]) == 1
        inst = status_obj["bridge_instances"][0]
        assert inst["healthy"] is True
        assert inst["port"] == running_bridge["port"]
        assert inst["dimension"] == 1
        assert inst["project_path"] == r"E:\MCStudioDownload\work\test\Cpp\AddOn\fake_id"

        # 4. Live HTTP /rpc calls from Rust binary -> Python BridgeServer
        send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "editor_capabilities", "arguments": {}},
            }
        )
        cap_obj = json.loads(recv()["result"]["content"][0]["text"])
        assert cap_obj["ok"] is True
        assert cap_obj["actions"]["count"] > 20

        send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "editor_camera",
                    "arguments": {"x": 12.0, "y": 70.0, "z": -8.0, "distance": 15.0},
                },
            }
        )
        cam_obj = json.loads(recv()["result"]["content"][0]["text"])
        assert cam_obj["ok"] is True
        assert cam_obj["result"]["method"] == "FlyToPosition"
        assert cam_obj["result"]["pos"] == [12.0, 70.0, -8.0]
        assert cam_obj["result"]["distance"] == 15.0

        # 5. Live RFC 6455 WebSocket /ws call from Rust binary -> Python BridgeServer
        send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "editor_call_rpc",
                    "arguments": {
                        "plugin": "MC",
                        "method": "EngineRunCmd",
                        "args": ["/time set day"],
                        "transport": "ws",
                    },
                },
            }
        )
        ws_obj = json.loads(recv()["result"]["content"][0]["text"])
        assert ws_obj["ok"] is True, f"WS call failed: {ws_obj}"
        assert ws_obj["result"]["result"] == {"cmd_ok": "/time set day"}

        # 6. MCP Resources parity
        send({"jsonrpc": "2.0", "id": 7, "method": "resources/list", "params": {}})
        res_uris = {r["uri"] for r in recv()["result"]["resources"]}
        assert res_uris == {"mc-editor://status", "mc-editor://projects"}

        send({"jsonrpc": "2.0", "id": 8, "method": "resources/templates/list", "params": {}})
        tmpl_uris = {t["uriTemplate"] for t in recv()["result"]["resourceTemplates"]}
        assert tmpl_uris == {"mc-editor://logs/{source}"}

        send(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "resources/read",
                "params": {"uri": "mc-editor://status"},
            }
        )
        res_read = recv()["result"]["contents"]
        assert json.loads(res_read[0]["text"])["processes"]["ok"] is True

        # 7. Real host vanilla search speed check (if MCStudio installed)
        if (DEFAULT_EDITOR_DIR / "MC_Editor.exe").is_file():
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "studio_search_project",
                        "arguments": {
                            "query": "entity_emissive_alpha",
                            "scope": "vanilla",
                            "max_matches": 10,
                        },
                    },
                }
            )
            van_obj = json.loads(recv()["result"]["content"][0]["text"])
            assert van_obj["ok"] is True
            assert van_obj["content_match_count"] > 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_analyzer_and_model_auditor_attachable_and_const_regressions(tmp_path: Path):
    """Regression coverage for:
    1) RegisterSystem with imported module constants (e.g., config.SERVER_CLS)
    2) Built-in NetEase shield animation controller (controller.animation.default_custom_shield.wield)
    3) Handheld attachable geometries with bone binding exempt from entity ground-clipping false positives
    4) Detailed cube index + plane distance in coplanar_pairs
    """
    from mc_editor_mcp import analyzer
    import importlib.util

    proj = tmp_path / "attachable_proj"
    bp = proj / "behavior_packs" / "behavior_pack_demo"
    rp = proj / "resource_packs" / "resource_pack_demo"
    (bp / "myMod").mkdir(parents=True)
    (rp / "attachables").mkdir(parents=True)
    (rp / "models" / "entity").mkdir(parents=True)
    (rp / "textures" / "entity").mkdir(parents=True)

    (bp / "manifest.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "header": {"name": "bp", "uuid": "11111111-1111-1111-1111-111111111111", "version": [1, 0, 0]},
                "modules": [{"type": "data", "uuid": "11111111-1111-1111-1111-111111111112", "version": [1, 0, 0]}],
            }
        ),
        encoding="utf-8",
    )
    (rp / "manifest.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "header": {"name": "rp", "uuid": "22222222-2222-2222-2222-222222222221", "version": [1, 0, 0]},
                "modules": [{"type": "resources", "uuid": "22222222-2222-2222-2222-222222222222", "version": [1, 0, 0]}],
            }
        ),
        encoding="utf-8",
    )
    (bp / "myMod" / "config.py").write_text(
        "# -*- coding: utf-8 -*-\nMOD_NS = 'MyMod'\nSRV_NAME = 'MySrv'\nSRV_CLS = 'myMod.srv.MySrv'\n",
        encoding="utf-8",
    )
    (bp / "myMod" / "srv.py").write_text(
        "# -*- coding: utf-8 -*-\nclass MySrv(object):\n    pass\n",
        encoding="utf-8",
    )
    (bp / "myMod" / "modMain.py").write_text(
        "# -*- coding: utf-8 -*-\nimport config\nserverApi.RegisterSystem(config.MOD_NS, config.SRV_NAME, config.SRV_CLS)\n",
        encoding="utf-8",
    )

    # Create a minimal valid 128x128 PNG header
    import struct
    png_hdr = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 128, 128) + b"\x08\x06\x00\x00\x00"
    (rp / "textures" / "entity" / "demo_shield.png").write_bytes(png_hdr)
    (rp / "models" / "entity" / "demo_shield.geo.json").write_text(
        json.dumps(
            {
                "format_version": "1.16.0",
                "minecraft:geometry": [
                    {
                        "description": {
                            "identifier": "geometry.demo_shield",
                            "texture_width": 128,
                            "texture_height": 128,
                        },
                        "bones": [
                            {
                                "name": "shield",
                                "binding": "q.item_slot_to_bone_name(c.item_slot)",
                                "cubes": [
                                    {"origin": [-6, -5, -1], "size": [12, 22, 2], "uv": [0, 0]},
                                    {"origin": [-4, -3, -1], "size": [8, 10, 2], "uv": [30, 0]},
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (rp / "attachables" / "demo_shield.json").write_text(
        json.dumps(
            {
                "format_version": "1.10.0",
                "minecraft:attachable": {
                    "description": {
                        "identifier": "demo:shield",
                        "materials": {"default": "entity_alphatest"},
                        "textures": {"default": "textures/entity/demo_shield"},
                        "geometry": {"default": "geometry.demo_shield"},
                        "animations": {
                            "wield": "controller.animation.default_custom_shield.wield",
                        },
                        "scripts": {"animate": ["wield"]},
                        "render_controllers": ["controller.render.item_default"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    res = analyzer.analyze_project_references(proj)
    assert res["broken_ref_count"] == 0, f"Unexpected broken refs: {res['broken_references']}"
    reg_sys = res["summary"]["registered_systems"]
    assert len(reg_sys) == 1
    assert reg_sys[0]["cls_path"] == "myMod.srv.MySrv"
    assert reg_sys[0]["class_found"] is True

    # Verify model_auditor attachable ground-clip exemption + detailed coplanar_pairs
    auditor_path = Path(__file__).resolve().parent.parent / "editor_plugin" / "MC_MCP_Bridge" / "model_auditor.py"
    spec = importlib.util.spec_from_file_location("test_model_auditor", str(auditor_path))
    ma = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ma)
    audit = ma.audit_project_models(str(proj))
    assert audit["summary"]["ground_clipping_models"] == 0
    assert audit["summary"]["broken_entity_refs"] == 0
    assert audit["summary"]["coplanar_z_fighting_pairs"] >= 1
    first_pair = audit["coplanar_details"][0]["pairs"][0]
    assert "cube_a" in first_pair and "cube_b" in first_pair and "dist" in first_pair
