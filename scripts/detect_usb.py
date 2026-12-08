#!/usr/bin/env python3
"""Convenience wrapper around `micro-bridge-detect` for local repo checkouts."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _ensure_project_imports() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    try:
        import serial  # noqa: F401
    except ModuleNotFoundError:
        venv_dir = repo_root / ".venv"
        venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if venv_python.is_file() and Path(sys.prefix).resolve() != venv_dir.resolve():
            os.execv(str(venv_python), [str(venv_python), __file__, *sys.argv[1:]])
        raise


_ensure_project_imports()

from micro_bridge.detect import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
