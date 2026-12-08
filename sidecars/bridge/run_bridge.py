#!/usr/bin/env python3
"""Bundled Sidecar launcher for agent-team plugin (zero hard-coded paths)."""

from __future__ import annotations

from pathlib import Path
import sys

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = PLUGIN_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from manager_bridge import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
