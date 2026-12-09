# -*- coding: utf-8 -*-
"""Official NetEase MC_Editor ExtPlugin property descriptor (Python 3.6+ compatible)."""

import os

try:
    from MC.Data.MCPropertyObject import ExtPluginProperty
except Exception:
    # Allows safe standalone import in unit tests outside MC_Editor.exe
    class ExtPluginProperty(object):
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

        def loadSavedData(self, currentDir):
            pass


def getPluginProperty():
    prop = ExtPluginProperty(
        name="MC_MCP_Bridge",
        contact="local",
        version="0.1.0",
        details="Local HTTP/WebSocket bridge for mc-editor-mcp",
        requirePlugins=["Atmosphere", "MC"],
        auto=True,
    )
    try:
        prop.loadSavedData(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    return prop
