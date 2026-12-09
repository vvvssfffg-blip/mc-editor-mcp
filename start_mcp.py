#!/usr/bin/env python3
"""
Standalone entry point for mc-editor-mcp (works without requiring cwd).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mc_editor_mcp.server import main


if __name__ == "__main__":
    main()
