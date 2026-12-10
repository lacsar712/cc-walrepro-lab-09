# -*- coding: utf-8 -*-
"""升正封印闸 · 兼容入口。

真正的实现与事实源在 ``services.seal_svc``；这里把常用名字原样转出，
方便评测或值班脚本按 ``services.seal_gate`` / ``services.seal`` 导入。
"""
from __future__ import annotations

from services.seal_svc import (  # noqa: F401
    CODE_DENIED,
    CODE_NOT_FOUND,
    CODE_UNSEALED_PIN,
    SEAL_MARK_DEFAULT,
    SEAL_STATE_ACTIVE,
    SEAL_STATE_LIFTED,
    SealGateError,
    apply_seal,
    board,
    check_seal,
    decide_pin,
    detail,
    lift,
    lift_seal,
    pin_redo_start,
    pin_redo_start_strict,
    pin_start,
    release_seal,
    replay_detail,
    replay_readiness,
    replay_view,
    retarget_redo,
    run,
    run_replay,
    seal_board,
    seal_promote,
    seal_state,
    seal_status,
    start,
    start_replay,
    status,
    sync_seals,
    unseal,
    update_redo_lsn,
)

__all__ = [
    "seal_board", "board", "seal_status", "status", "check_seal", "seal_state",
    "pin_redo_start", "pin_redo_start_strict", "pin_start", "update_redo_lsn",
    "retarget_redo", "decide_pin",
    "apply_seal", "seal_promote", "lift_seal", "unseal", "lift", "release_seal",
    "replay_detail", "replay_readiness", "replay_view", "detail",
    "start_replay", "run_replay", "run", "start", "sync_seals",
    "SealGateError", "CODE_DENIED", "CODE_NOT_FOUND", "CODE_UNSEALED_PIN",
    "SEAL_MARK_DEFAULT", "SEAL_STATE_ACTIVE", "SEAL_STATE_LIFTED",
]
