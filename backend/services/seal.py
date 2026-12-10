# -*- coding: utf-8 -*-
"""升正封印 · 短名兼容入口（实现见 services.seal_svc）。"""
from __future__ import annotations

from services.seal_gate import *  # noqa: F401,F403
from services.seal_gate import __all__ as _GATE_ALL  # noqa: F401

__all__ = _GATE_ALL
