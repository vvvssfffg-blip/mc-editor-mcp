# -*- coding: utf-8 -*-
"""
MC_MCP_Bridge Sunshine plugin entry point (Python 3.6+ compatible).

Installed into: E:\\MCStudioDownload\\MCX64Editor\\ExtPlugins\\MC_MCP_Bridge\\
Auto-loaded via MCController.loadLastPlugins() using %LOCALAPPDATA%\\Netease\\MCEditor\\app.json.
"""

import atexit
import os
import time

try:
    from Sunshine.Plugin import Plugin as _BasePlugin
except Exception:
    class _BasePlugin(object):
        NAME = "Default"
        CONFIG_CLASS = None
        SERVICES = []
        EXTENSION_POINTS = []
        EXTENSIONS = []

from . import PROTOCOL_VERSION, __version__
from .bridge_state import BridgeStateStore, generate_session_token
from .dispatcher import MainThreadDispatcher
from .handlers import EditorAccessor, register_editor_handlers
from .registry import HandlerRegistry
from .server import BridgeServer


def _log_info(msg):
    try:
        from Sunshine import Log
        if hasattr(Log, "getLogger"):
            Log.getLogger("MC_MCP_Bridge").info(msg)
            return
        if hasattr(Log, "logInfo"):
            Log.logInfo("[MC_MCP_Bridge] %s" % msg)
    except Exception:
        pass


def _log_error(msg):
    try:
        from Sunshine import Log
        if hasattr(Log, "getLogger"):
            Log.getLogger("MC_MCP_Bridge").error(msg)
            return
        if hasattr(Log, "logError"):
            Log.logError("[MC_MCP_Bridge] %s" % msg)
    except Exception:
        pass


class MC_MCP_BridgePlugin(_BasePlugin):
    Name = "MC_MCP_Bridge"
    NAME = "MC_MCP_Bridge"
    CONFIG_CLASS = None

    def __init__(self):
        super(MC_MCP_BridgePlugin, self).__init__()
        self._started = False
        self._state_store = None
        self._dispatcher = None
        self._accessor = None
        self._registry = None
        self._server = None
        self._token = None
        self._token_path = None
        self._port = None
        self._started_at = None
        self._refresh_timer = None
        self._status_label = None
        self._closing_hooked = False
        self._qt_quit_hooked = False
        self._atexit_hooked = False
        self._last_reg_sig = None

    def initStarter(self, *args, **kwargs):
        _log_info("initStarter v%s" % __version__)
        self._ensure_started()

    def initPlugin(self):
        _log_info("initPlugin v%s" % __version__)
        self._ensure_started()
        if self._dispatcher is not None:
            self._dispatcher.attach_qt()
        self._install_status_badge()
        self._connect_shutdown_hooks()
        self._start_refresh_timer()
        self._update_instance_record()

    def createWindows(self, isStarter=False):
        return []

    def postInitPlugin(self):
        self._ensure_started()
        self._update_instance_record()

    def onWindowReady(self):
        self._ensure_started()
        if self._dispatcher is not None:
            self._dispatcher.attach_qt()
        self._install_status_badge()
        self._connect_shutdown_hooks()
        self._start_refresh_timer()
        self._update_instance_record()

    def onMainWindowReady(self):
        self.onWindowReady()

    def onWindowClose(self):
        self._shutdown()

    def canExitApp(self, warning=True):
        return True

    def onAppExiting(self):
        self._shutdown()

    def unloadPlugin(self):
        self._shutdown()

    def _ensure_started(self):
        if self._started:
            return
        try:
            self._state_store = BridgeStateStore()
            self._dispatcher = MainThreadDispatcher()
            self._dispatcher.attach_qt()
            self._accessor = EditorAccessor()
            self._registry = HandlerRegistry(
                dispatcher=self._dispatcher,
                undo_macro_provider=self._accessor.get_undo_stack,
            )
            register_editor_handlers(self._registry, accessor=self._accessor)

            self._token = generate_session_token()
            self._server = BridgeServer(
                registry=self._registry,
                token=self._token,
                status_provider=self._build_health_status,
            )
            self._port = self._server.start()
            self._started_at = time.time()
            self._token_path = self._state_store.write_token(self._port, self._token)
            self._started = True
            self._connect_shutdown_hooks()
            self._update_instance_record()
            _log_info("Listening on 127.0.0.1:%d (HTTP /rpc & WebSocket /ws)" % self._port)
        except Exception as exc:
            import traceback
            _log_error("Failed to start MC_MCP_Bridge: %s\n%s" % (exc, traceback.format_exc()))

    def _build_health_status(self):
        if self._accessor is None:
            return {}
        try:
            if self._dispatcher is not None and not self._dispatcher.is_on_main_thread():
                snap = self._dispatcher.invoke(self._accessor.get_project_snapshot, timeout=3.0)
            else:
                snap = self._accessor.get_project_snapshot()
            # Keep instances.json promptly synced when rpc_connected or level_path flips after boot
            sig = (bool(snap.get("rpc_connected")), snap.get("level_path"), snap.get("work_id"), snap.get("current_editor"))
            if sig != self._last_reg_sig:
                try:
                    self._update_instance_record(snap_override=snap)
                except Exception:
                    pass
            return snap
        except Exception:
            return {}

    def _connect_shutdown_hooks(self):
        """
        MainWindow.closeEvent emits Sunshine.EventClosing and quits QApplication without calling
        onWindowClose/onAppExiting/unloadPlugin on dynamic ExtPlugins. Hook all three safely.
        """
        if not self._closing_hooked:
            try:
                import Sunshine
                ev = getattr(Sunshine, "EventClosing", None)
                if ev is not None and hasattr(ev, "connect"):
                    ev.connect(self._shutdown)
                    self._closing_hooked = True
            except Exception:
                pass
        if not self._qt_quit_hooked:
            try:
                from PyQt5.QtWidgets import QApplication
                app = QApplication.instance()
                if app is not None and hasattr(app, "aboutToQuit"):
                    app.aboutToQuit.connect(self._shutdown)
                    self._qt_quit_hooked = True
            except Exception:
                pass
        if not self._atexit_hooked:
            try:
                atexit.register(self._shutdown)
                self._atexit_hooked = True
            except Exception:
                pass

    def _update_instance_record(self, snap_override=None):
        if not self._started or self._state_store is None or self._port is None:
            return
        try:
            # Self-heal if external cleanup removed the per-port token file
            if self._token and (not self._token_path or not os.path.isfile(self._token_path)):
                self._token_path = self._state_store.write_token(self._port, self._token)

            snap = snap_override if isinstance(snap_override, dict) else (self._accessor.get_project_snapshot() if self._accessor else {})
            self._last_reg_sig = (
                bool(snap.get("rpc_connected")),
                snap.get("level_path"),
                snap.get("work_id"),
                snap.get("current_editor"),
            )
            record = {
                "pid": os.getpid(),
                "host": "127.0.0.1",
                "port": int(self._port),
                "token_file": self._token_path,
                "protocol_version": PROTOCOL_VERSION,
                "bridge_version": __version__,
                "project_path": snap.get("project_path"),
                "level_path": snap.get("level_path"),
                "work_id": snap.get("work_id"),
                "work_name": snap.get("work_name"),
                "namespace": snap.get("namespace"),
                "current_editor": snap.get("current_editor"),
                "rpc_connected": bool(snap.get("rpc_connected")),
                "action_count": len(self._registry.names()) if self._registry else 0,
                "started_at": self._started_at,
                "updated_at": time.time(),
            }
            self._state_store.register_instance(record)
        except Exception as exc:
            _log_error("Failed to update instance registry: %s" % exc)

    def _install_status_badge(self):
        if self._status_label is not None or not self._port:
            return
        try:
            import Sunshine
            from PyQt5.QtWidgets import QLabel

            mw = getattr(Sunshine, "MainWindow", None)
            if mw is not None and hasattr(mw, "statusBar"):
                sb = mw.statusBar()
                if sb is not None:
                    label = QLabel("MCP Bridge :%d" % self._port)
                    label.setToolTip("MC_MCP_Bridge listening on 127.0.0.1:%d" % self._port)
                    sb.addPermanentWidget(label)
                    self._status_label = label
        except Exception:
            pass

    def _remove_status_badge(self):
        label = self._status_label
        self._status_label = None
        if label is None:
            return
        try:
            import Sunshine
            mw = getattr(Sunshine, "MainWindow", None)
            if mw is not None and hasattr(mw, "statusBar"):
                sb = mw.statusBar()
                if sb is not None and hasattr(sb, "removeWidget"):
                    sb.removeWidget(label)
        except Exception:
            pass
        try:
            label.deleteLater()
        except Exception:
            pass

    def _start_refresh_timer(self):
        if self._refresh_timer is not None:
            return
        try:
            from PyQt5.QtCore import QTimer
            from PyQt5.QtWidgets import QApplication

            app = QApplication.instance()
            if app is None:
                return
            timer = QTimer(app)
            timer.setInterval(5000)
            timer.timeout.connect(self._update_instance_record)
            timer.start()
            self._refresh_timer = timer
        except Exception:
            pass

    def _shutdown(self):
        if not self._started:
            return
        self._started = False
        self._remove_status_badge()
        if self._refresh_timer is not None:
            try:
                self._refresh_timer.stop()
                self._refresh_timer.deleteLater()
            except Exception:
                pass
            self._refresh_timer = None
        if self._server is not None:
            try:
                self._server.stop()
            except Exception:
                pass
            self._server = None
        if self._dispatcher is not None:
            try:
                self._dispatcher.detach_qt()
            except Exception:
                pass
            self._dispatcher = None
        if self._state_store is not None and self._port is not None:
            try:
                self._state_store.unregister_instance(os.getpid(), self._port)
            except Exception:
                pass
        _log_info("MC_MCP_Bridge stopped cleanly.")


_PLUGIN_INSTANCE = None


def getPlugin():
    global _PLUGIN_INSTANCE
    if _PLUGIN_INSTANCE is None:
        _PLUGIN_INSTANCE = MC_MCP_BridgePlugin()
    return _PLUGIN_INSTANCE
