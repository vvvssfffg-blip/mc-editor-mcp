# -*- coding: utf-8 -*-
"""
MC_MCP_Bridge - Native Sunshine ExtPlugin bridge for NetEase Minecraft Editor (MC_Editor.exe).

Architecture inspired by UE_MCP_Bridge:
- Local-only 127.0.0.1 HTTP JSON-RPC + RFC6455 WebSocket bridge server
- Per-port random session token + Origin rejection
- Instance discovery registry with dead-PID reaping
- Thread-safe PyQt5 main-thread dispatcher
- Typed HandlerRegistry + Batch execution with SUndoStack macro support
"""

UUID = "a4f7c2e1-8b3d-4c5e-9a12-6f0e8d4b7c31"
Name = "MC_MCP_Bridge"
__version__ = "0.1.0"
PROTOCOL_VERSION = "1.0"
DEFAULT_PORT = 19877
PORT_RANGE_END = 19910
