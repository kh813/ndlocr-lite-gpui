"""Minimal flet stub so upstream optional_features can be imported without flet installed."""

from __future__ import annotations

import sys
import types


class _StubControl:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        for k, v in kwargs.items():
            setattr(self, k, v)


class _StubFletModule(types.ModuleType):
    def __getattr__(self, name: str):
        return _StubControl


def ensure_flet_stub() -> None:
    """Install a lightweight flet stub only if real flet is not available."""
    if "flet" in sys.modules:
        return
    try:
        import importlib.util

        if importlib.util.find_spec("flet") is not None:
            return
    except Exception:
        pass
    sys.modules["flet"] = _StubFletModule("flet")
