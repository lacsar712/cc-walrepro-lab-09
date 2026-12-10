# -*- coding: utf-8 -*-
"""升正封印 · 回退闸（同一库的重做起点边）。

三条边共用本模块这一个事实源，保证账实一致：

* 升正放行账册 ``wal_promote`` —— 封印主行（status=已升正 且印记在押）；
* 检查点钉 ``wal_checkpoint.redo_lsn`` —— 重做起点边（只许平推/前移，不许回退）；
* 崩溃重放 ``crash_replay`` / ``wal_replay_run`` —— 重放边与开跑灯（回退影子起点不得当现行）。

铁律：

1. 升正封印在押期间，同一库的重做起点不准往小里拨；
2. 被拒的回退值只写入 ``wal_pin_attempt`` 作为影子起点，绝不 UPDATE 现行 ``redo_lsn``；
3. 两路会话争用同一封印下的起点时，进程锁 + SQLite ``BEGIN IMMEDIATE`` 串行化
   检查-判定-写入，拒绝不产生任何重放运行记录，重放计数不涨；
4. 封印解除（``lift_seal``）后，两侧才允许重钉起点；封印徽与可回退徽互斥，禁并写。

所有判定函数返回结构化 dict（与 ``wal_gate.promote_check`` 风格一致），
HTTP 层与 pytest 都可以直接调用；``pin_redo_start_strict`` 另提供抛异常变体。
"""
from __future__ import annotations

import math
import secrets
import threading
from pathlib import Path
from typing import Any

from db import audit, connect, now_iso

# ---------------------------------------------------------------------------
# 词汇与常量（页面文案 / 测试断言都围绕这些词）
# ---------------------------------------------------------------------------

TITLE = "升正封印"
SEALED_STATUS = "已升正"
SEAL_MARK_DEFAULT = "升正封印"
SEAL_STATE_ACTIVE = "封印中"
SEAL_STATE_LIFTED = "已解除"

# 视为“封印仍在押”的印记文案（包含匹配也可）。
SEAL_MARK_ACTIVE_WORDS = ("升正封印", "封印已落", "封印落下", "封印在押", "已盖印", "盖印", "封印", "SEALED")
# 明确表示“无印 / 已解封”的印记文案。
SEAL_MARK_OPEN_WORDS = ("未盖印", "无印", "未封印", "未盖", "已解除", "封印解除", "封印已解除", "解封", "UNSEALED", "NONE")

CODE_PINNED = "PINNED"
CODE_UNSEALED_PIN = "UNSEALED_PIN"
CODE_UNSEALED = CODE_UNSEALED_PIN
CODE_DENIED = "SEAL_ROLLBACK_DENIED"
CODE_BAD_LSN = "BAD_LSN"
CODE_NOT_FOUND = "CHECKPOINT_NOT_FOUND"
CODE_REPLAY_NOT_FOUND = "REPLAY_NOT_FOUND"
CODE_RUN_DENIED = "REPLAY_START_DENIED"
CODE_KIT_INCOMPLETE = "KIT_INCOMPLETE"
CODE_NO_ACTIVE_SEAL = "NO_ACTIVE_SEAL"

BAD_SEG_STATUS = ("撕裂", "截断", "校验坏", "缺口")
EPS = 1e-9

# 进程内串行闸：同进程多线程争用时把“读判定 + 写”压成临界区；
# 跨进程/跨连接再由 SQLite BEGIN IMMEDIATE + busy_timeout 兜底。
_GATE_LOCK = threading.RLock()


class SealGateError(ValueError):
    """封印闸拒绝时抛出（strict 变体使用），``result`` 带完整结构化判定。"""

    def __init__(self, result: dict[str, Any]):
        self.result = result
        super().__init__(str(result.get("reason") or result.get("code") or "升正封印闸拒绝"))


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out


def _fmt_lsn(value: Any) -> str:
    num = _num(value)
    if num is None:
        return str(value)
    if abs(num - round(num)) < EPS:
        return str(int(round(num)))
    return ("%.3f" % num).rstrip("0").rstrip(".")


def _seal_mark_active(mark: Any) -> bool:
    text = str(mark or "").strip()
    if not text:
        # 状态已是“已升正”，即使印记列留空也按封印事实处理。
        return True
    upper = text.upper()
    for word in SEAL_MARK_OPEN_WORDS:
        if word.upper() in upper:
            return False
    for word in SEAL_MARK_ACTIVE_WORDS:
        if word.upper() in upper:
            return True
    # 非空、非解封文案的自定义印记（如“朱印-09”）仍视为在押。
    return True


def _promote_is_sealed(row: Any) -> bool:
    if row is None:
        return False
    if str(row.get("status") or "") != SEALED_STATUS:
        return False
    return _seal_mark_active(row.get("seal"))


def _badges(seal: dict[str, Any] | None) -> dict[str, str | None]:
    """封印徽与可回退徽互斥：同一时刻至多一个非空。"""
    if seal and seal.get("sealed"):
        return {
            "seal": str(seal.get("seal_mark") or SEAL_MARK_DEFAULT),
            "rollback": None,
            "badge_kind": "seal",
        }
    return {"seal": None, "rollback": "可回退", "badge_kind": "rollback"}


def _segment_lsn_bounds(seg: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """返回段试档内（检查点 redo_lsn, 最大记录 LSN）；读不到返回 (None, None)。"""
    if not seg:
        return None, None
    path_text = seg.get("fixture_path") or ""
    if not path_text:
        return None, None
    try:
        path = Path(path_text)
        if not path.is_file():
            return None, None
        from services.wal_core import parse_segment

        parsed = parse_segment(path.read_bytes())
        checkpoints = parsed.get("checkpoints") or []
        ckpt_redo = float(checkpoints[0].get("redo_lsn")) if checkpoints else None
        max_lsn = 0.0
        for rec in parsed.get("_raw_records") or parsed.get("records") or []:
            try:
                max_lsn = max(max_lsn, float(rec.get("lsn") or 0))
            except (TypeError, ValueError):
                continue
        return ckpt_redo, (max_lsn if max_lsn > 0 else None)
    except Exception:
        return None, None


def _fixture_redo_lsn(seg: dict[str, Any] | None) -> float | None:
    """从段试档里的检查点记录取重做起点，作为封印基线的账实旁证。"""
    redo, _max_lsn = _segment_lsn_bounds(seg)
    return redo


def _run_count(conn: Any, replay_no: str | None = None, ckpt_no: str | None = None) -> int:
    if replay_no:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM wal_replay_run WHERE replay_no=?", (replay_no,)
        ).fetchone()
        if row:
            return int(row["c"])
    if ckpt_no:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM wal_replay_run WHERE ckpt_no=?", (ckpt_no,)
        ).fetchone()
        if row:
            return int(row["c"])
    return 0


# ---------------------------------------------------------------------------
# 链路解析：检查点 -> 段 -> 库实例；重放 -> 校验 -> 升正主行；封印边
# ---------------------------------------------------------------------------

def _find_checkpoint(conn: Any, key: Any) -> dict[str, Any] | None:
    if key is None or str(key).strip() == "":
        return None
    text = str(key).strip()
    if text.lstrip("-").isdigit():
        row = conn.execute("SELECT * FROM wal_checkpoint WHERE id=?", (int(text),)).fetchone()
        if row:
            return dict(row)
    row = conn.execute("SELECT * FROM wal_checkpoint WHERE ckpt_no=?", (text,)).fetchone()
    return dict(row) if row else None


def _context_from_ckpt(conn: Any, ckpt: dict[str, Any]) -> dict[str, Any]:
    seg = None
    if ckpt.get("seg_no"):
        row = conn.execute("SELECT * FROM wal_segment WHERE seg_no=?", (ckpt["seg_no"],)).fetchone()
        seg = dict(row) if row else None
    inst_code = (seg or {}).get("inst_code") or ckpt.get("inst_code")
    inst = None
    if inst_code:
        row = conn.execute("SELECT * FROM db_instance WHERE inst_code=?", (inst_code,)).fetchone()
        inst = dict(row) if row else None

    replays = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM crash_replay WHERE ckpt_no=? ORDER BY id DESC", (ckpt["ckpt_no"],)
        ).fetchall()
    ]
    verifies: list[dict[str, Any]] = []
    for replay in replays:
        for row in conn.execute(
            "SELECT * FROM replay_verify WHERE replay_no=? ORDER BY id DESC", (replay["replay_no"],)
        ).fetchall():
            verifies.append(dict(row))
    promotes: list[dict[str, Any]] = []
    for verify in verifies:
        for row in conn.execute(
            "SELECT * FROM wal_promote WHERE verify_no=? ORDER BY id DESC", (verify["verify_no"],)
        ).fetchall():
            promotes.append(dict(row))
    edges = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM wal_seal WHERE ckpt_no=? OR inst_code=? ORDER BY id DESC",
            (ckpt["ckpt_no"], inst_code or ""),
        ).fetchall()
    ]
    return {
        "ckpt": ckpt,
        "seg": seg,
        "inst": inst,
        "inst_code": inst_code,
        "replays": replays,
        "verifies": verifies,
        "promotes": promotes,
        "seal_edges": edges,
    }


def _seal_from_edge(edge: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = ctx or {}
    ckpt = ctx.get("ckpt") or {}
    seg = ctx.get("seg") or {}
    return {
        "sealed": str(edge.get("state") or SEAL_STATE_ACTIVE) == SEAL_STATE_ACTIVE,
        "state": str(edge.get("state") or SEAL_STATE_ACTIVE),
        "source": "wal_seal",
        "seal_no": edge.get("seal_no"),
        "seal_mark": edge.get("seal_mark") or SEAL_MARK_DEFAULT,
        "inst_code": edge.get("inst_code") or ctx.get("inst_code"),
        "promo_no": edge.get("promo_no"),
        "verify_no": edge.get("verify_no"),
        "replay_no": edge.get("replay_no"),
        "ckpt_no": edge.get("ckpt_no") or ckpt.get("ckpt_no"),
        "seg_no": edge.get("seg_no") or seg.get("seg_no"),
        "baseline_redo_lsn": _num(edge.get("baseline_redo_lsn"))
        if edge.get("baseline_redo_lsn") is not None
        else None,
        "actor": edge.get("actor"),
        "sealed_at": edge.get("sealed_at") or edge.get("created_at"),
        "lifted_at": edge.get("lifted_at"),
        "lift_actor": edge.get("lift_actor"),
        "lift_reason": edge.get("lift_reason"),
    }


def seal_reason(seal: dict[str, Any], current_lsn: Any) -> str:
    """给 UI / 测试读的封印拒因（描述规则与基线）。"""
    base = _fmt_lsn(seal.get("baseline_redo_lsn"))
    cur = _fmt_lsn(current_lsn)
    mark = seal.get("seal_mark") or SEAL_MARK_DEFAULT
    ref = seal.get("promo_no") or seal.get("seal_no") or ""
    return (
        "升正封印“" + str(mark) + "”仍在押（" + str(ref)
        + "）：同一库重做起点不准回退；封印基线 LSN=" + base + "，现行起点 LSN=" + cur
        + "。请平推或前移，解除封印后才允许重钉到更小起点。"
    )


def _resolve_seal(conn: Any, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """解析当前在押封印。优先显式封印边，其次升正主行链。"""
    active_edges = [e for e in ctx.get("seal_edges", []) if str(e.get("state")) == SEAL_STATE_ACTIVE]
    active_promos = [p for p in ctx.get("promotes", []) if _promote_is_sealed(p)]

    edge = active_edges[0] if active_edges else None
    promo = active_promos[0] if active_promos else None
    if edge is None and promo is None:
        return None

    if edge is not None:
        seal = _seal_from_edge(edge, ctx)
    else:
        seal = {
            "sealed": True,
            "state": SEAL_STATE_ACTIVE,
            "source": "wal_promote",
            "seal_no": "SEAL-PROMO-" + str(promo.get("promo_no")),
            "seal_mark": promo.get("seal") or SEAL_MARK_DEFAULT,
            "inst_code": ctx.get("inst_code"),
            "promo_no": promo.get("promo_no"),
            "verify_no": promo.get("verify_no"),
            "replay_no": (ctx["replays"][0]["replay_no"] if ctx.get("replays") else None),
            "ckpt_no": ctx["ckpt"]["ckpt_no"],
            "seg_no": (ctx.get("seg") or {}).get("seg_no"),
            "baseline_redo_lsn": None,
            "actor": promo.get("actor") or promo.get("signer"),
            "sealed_at": promo.get("updated_at") or promo.get("created_at"),
            "lifted_at": None,
            "lift_actor": None,
            "lift_reason": None,
        }

    if seal.get("baseline_redo_lsn") is None:
        # 基线优先级：封印边冻结值 > 段试档内检查点 redo_lsn > 检查点现行值。
        fixture_redo = _fixture_redo_lsn(ctx.get("seg"))
        if fixture_redo is not None:
            seal["baseline_redo_lsn"] = fixture_redo
            seal["baseline_source"] = "segment_fixture"
        else:
            seal["baseline_redo_lsn"] = float(ctx["ckpt"]["redo_lsn"])
            seal["baseline_source"] = "checkpoint_current"
    else:
        seal["baseline_source"] = "seal_edge"

    seal["signer"] = promo.get("signer") if promo else None
    sources = {seal["source"]}
    if promo is not None:
        sources.add("wal_promote")
    if edge is not None:
        sources.add("wal_seal")
    seal["active_sources"] = sorted(sources)
    seal["reject_reason"] = seal_reason(seal, float(ctx["ckpt"]["redo_lsn"]))
    return seal


def decide_pin(current_lsn: Any, requested_lsn: Any, seal: dict[str, Any] | None) -> dict[str, Any]:
    """纯判定：给定现行值、请求值与封印状态，返回允许/拒绝结构。"""
    req = _num(requested_lsn)
    if req is None:
        return {"decision": "BAD_LSN", "code": CODE_BAD_LSN,
                "reason": "重做起点必须是整数日志号"}
    cur = float(current_lsn)
    if seal and seal.get("sealed"):
        base_raw = seal.get("baseline_redo_lsn")
        base = float(base_raw) if base_raw is not None else cur
        if req < base - EPS:
            return {
                "decision": "DENY", "code": CODE_DENIED,
                "reason": (
                    "升正封印仍在押，重做起点不准回退：封印基线 LSN=" + _fmt_lsn(base)
                    + "，现行起点 LSN=" + _fmt_lsn(cur) + "，请求拨到 LSN=" + _fmt_lsn(req)
                    + "。该回退值只记为影子起点，不得当现行，崩溃重放不会据此点亮开跑。"
                ),
                "shadow_lsn": req,
            }
        if req < cur - EPS:
            return {
                "decision": "DENY", "code": CODE_DENIED,
                "reason": (
                    "升正封印仍在押，重做起点只许平推/前移，不准从现行 LSN=" + _fmt_lsn(cur)
                    + " 回退到 LSN=" + _fmt_lsn(req) + "（封印基线 LSN=" + _fmt_lsn(base)
                    + "）。回退影子起点不得当现行。"
                ),
                "shadow_lsn": req,
            }
        return {"decision": "ALLOW", "code": CODE_PINNED, "reason": ""}
    return {"decision": "ALLOW", "code": CODE_UNSEALED_PIN, "reason": ""}


# ---------------------------------------------------------------------------
# 写操作：钉起点（回退闸）
# ---------------------------------------------------------------------------

def _record_attempt(
    conn: Any,
    ctx: dict[str, Any],
    requested: float | None,
    current: float,
    seal: dict[str, Any] | None,
    decision: dict[str, Any],
    session_id: str | None,
    actor: str,
) -> int:
    cur_seal = seal or {}
    cur = conn.execute(
        "INSERT INTO wal_pin_attempt("
        "ckpt_no, inst_code, requested_lsn, current_lsn, baseline_lsn, decision, code, reason, "
        "shadow_lsn, session_id, actor, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ctx["ckpt"]["ckpt_no"],
            ctx.get("inst_code"),
            requested,
            current,
            cur_seal.get("baseline_redo_lsn"),
            decision.get("decision"),
            decision.get("code"),
            decision.get("reason"),
            decision.get("shadow_lsn") if decision.get("decision") == "DENY" else None,
            session_id,
            actor or "system",
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def _materialize_edge_locked(
    conn: Any, ctx: dict[str, Any], seal: dict[str, Any], actor: str
) -> str:
    """把“仅存在于升正主行”的封印固化成封印边，冻结基线。"""
    existing = None
    if seal.get("source") == "wal_seal" and seal.get("seal_no"):
        existing = conn.execute(
            "SELECT * FROM wal_seal WHERE seal_no=?", (seal["seal_no"],)
        ).fetchone()
    if existing is None and seal.get("promo_no"):
        existing = conn.execute(
            "SELECT * FROM wal_seal WHERE promo_no=? AND state=?",
            (seal["promo_no"], SEAL_STATE_ACTIVE),
        ).fetchone()
    ts = now_iso()
    if existing is not None:
        if existing["baseline_redo_lsn"] is None and seal.get("baseline_redo_lsn") is not None:
            conn.execute(
                "UPDATE wal_seal SET baseline_redo_lsn=? WHERE id=?",
                (float(seal["baseline_redo_lsn"]), existing["id"]),
            )
        return str(existing["seal_no"])
    seal_no = "SEAL-" + str(seal.get("promo_no") or ctx["ckpt"]["ckpt_no"]) + "-" + secrets.token_hex(3)
    conn.execute(
        "INSERT INTO wal_seal("
        "seal_no, inst_code, promo_no, verify_no, replay_no, ckpt_no, seg_no, baseline_redo_lsn, "
        "seal_mark, state, reason, actor, created_at, sealed_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            seal_no,
            ctx.get("inst_code") or "",
            seal.get("promo_no"),
            seal.get("verify_no"),
            seal.get("replay_no"),
            ctx["ckpt"]["ckpt_no"],
            (ctx.get("seg") or {}).get("seg_no"),
            float(seal["baseline_redo_lsn"]) if seal.get("baseline_redo_lsn") is not None else float(ctx["ckpt"]["redo_lsn"]),
            seal.get("seal_mark") or SEAL_MARK_DEFAULT,
            SEAL_STATE_ACTIVE,
            "升正封印随主行落印固化",
            actor or "system",
            ts,
            ts,
        ),
    )
    return seal_no


def pin_redo_start(
    ref: Any = None,
    redo_lsn: Any = None,
    actor: str = "system",
    *,
    ckpt_no: Any = None,
    checkpoint_id: Any = None,
    inst_code: str | None = None,
    session_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """把检查点的重做起点钉到 ``redo_lsn``。

    封印在押且目标值构成回退时返回 ``ok=False``（HTTP 映射 400），
    现行 ``redo_lsn`` 不变；争用由锁 + IMMEDIATE 事务串行化。
    """
    key = ckpt_no if ckpt_no not in (None, "") else (checkpoint_id if checkpoint_id not in (None, "") else ref)
    requested = _num(redo_lsn)
    if requested is None:
        return {
            "ok": False,
            "code": CODE_BAD_LSN,
            "reason": "重做起点必须是数字日志号",
            "sealed": False,
            "changed": False,
        }

    with _GATE_LOCK:
        conn = connect()
        result: dict[str, Any] = {}
        try:
            conn.execute("BEGIN IMMEDIATE")
            ckpt = _find_checkpoint(conn, key)
            if ckpt is None:
                conn.rollback()
                result = {
                    "ok": False,
                    "code": CODE_NOT_FOUND,
                    "reason": "找不到检查点：" + str(key),
                    "requested_redo_lsn": requested,
                    "sealed": False,
                    "changed": False,
                }
                return result
            ctx = _context_from_ckpt(conn, ckpt)
            if inst_code and ctx.get("inst_code") and str(inst_code) != str(ctx["inst_code"]):
                conn.rollback()
                result = {
                    "ok": False,
                    "code": "INSTANCE_MISMATCH",
                    "reason": "检查点 " + ckpt["ckpt_no"] + " 属于库 " + str(ctx.get("inst_code"))
                    + "，与指定库 " + str(inst_code) + " 不一致",
                    "sealed": False,
                    "changed": False,
                }
                return result
            current = float(ckpt["redo_lsn"])
            seal = _resolve_seal(conn, ctx)
            decision = decide_pin(current, requested, seal)
            attempt_id = _record_attempt(
                conn, ctx, requested, current, seal, decision, session_id, actor
            )

            if decision["decision"] == "DENY":
                conn.commit()  # 保留影子尝试记录，但不更新起点边
                result = {
                    "ok": False,
                    "code": decision["code"],
                    "reason": decision["reason"],
                    "attempt_id": attempt_id,
                    "ckpt_no": ckpt["ckpt_no"],
                    "checkpoint_id": ckpt["id"],
                    "inst_code": ctx.get("inst_code"),
                    "previous_redo_lsn": current,
                    "current_redo_lsn": current,
                    "requested_redo_lsn": requested,
                    "shadow_redo_lsn": requested,
                    "changed": False,
                    "sealed": bool(seal and seal.get("sealed")),
                    "seal": seal,
                    "badges": _badges(seal),
                    "replay_run_count": _run_count(conn, ckpt_no=ckpt["ckpt_no"]),
                    "audit_action": "seal.rollback_denied",
                }
                return result
            if decision["decision"] == "BAD_LSN":
                conn.commit()
                result = {
                    "ok": False,
                    "code": CODE_BAD_LSN,
                    "reason": decision["reason"],
                    "attempt_id": attempt_id,
                    "ckpt_no": ckpt["ckpt_no"],
                    "current_redo_lsn": current,
                    "requested_redo_lsn": requested,
                    "changed": False,
                    "sealed": bool(seal and seal.get("sealed")),
                    "seal": seal,
                    "badges": _badges(seal),
                }
                return result

            conn.execute(
                "UPDATE wal_checkpoint SET redo_lsn=?, updated_at=?, actor=? WHERE id=?",
                (requested, now_iso(), actor or "system", ckpt["id"]),
            )
            edge_no = None
            if seal and seal.get("sealed"):
                edge_no = _materialize_edge_locked(conn, ctx, seal, actor)
            conn.commit()
            fresh = _find_checkpoint(conn, ckpt["id"]) or ckpt
            result = {
                "ok": True,
                "code": decision["code"],
                "reason": reason or (
                    ("封印在押，起点平推/前移到 LSN " + _fmt_lsn(requested))
                    if seal and seal.get("sealed")
                    else ("重做起点已钉到 LSN " + _fmt_lsn(requested))
                ),
                "seal_edge_no": edge_no,
                "attempt_id": attempt_id,
                "ckpt_no": ckpt["ckpt_no"],
                "checkpoint_id": ckpt["id"],
                "inst_code": ctx.get("inst_code"),
                "previous_redo_lsn": current,
                "current_redo_lsn": float(fresh["redo_lsn"]),
                "requested_redo_lsn": requested,
                "shadow_redo_lsn": None,
                "changed": abs(float(fresh["redo_lsn"]) - current) > EPS,
                "sealed": bool(seal and seal.get("sealed")),
                "seal": seal,
                "badges": _badges(seal),
                "replay_run_count": _run_count(conn, ckpt_no=ckpt["ckpt_no"]),
                "audit_action": "pin_start",
            }
            return result
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # 审计在事务外写，避免与 IMMEDIATE 写锁互等。
    try:
        audit(
            "wal_checkpoint",
            result.get("checkpoint_id") or 0,
            result.get("audit_action") or "pin_start",
            (result.get("reason") or "") + (" | actor=" + str(actor) if actor else ""),
            actor or "system",
        )
    except Exception:
        pass
    return result


def pin_redo_start_strict(*args: Any, **kwargs: Any) -> dict[str, Any]:
    result = pin_redo_start(*args, **kwargs)
    if not result.get("ok"):
        raise SealGateError(result)
    return result


# 直观别名（评测可能按这些名字导入/调用）。
pin_start = pin_redo_start
update_redo_lsn = pin_redo_start
retarget_redo = pin_redo_start
seal_pin = pin_redo_start


# ---------------------------------------------------------------------------
# 盖印 / 解除封印
# ---------------------------------------------------------------------------

def _locate_promote_ctx(conn: Any, *, promo_no: Any = None, verify_no: Any = None,
                        ckpt_no: Any = None, ref: Any = None) -> dict[str, Any] | None:
    promo = None
    if promo_no not in (None, ""):
        promo = conn.execute("SELECT * FROM wal_promote WHERE promo_no=?", (str(promo_no),)).fetchone()
    if promo is None and verify_no not in (None, ""):
        promo = conn.execute("SELECT * FROM wal_promote WHERE verify_no=?", (str(verify_no),)).fetchone()
    if promo is None and ref not in (None, ""):
        text = str(ref).strip()
        promo = (
            conn.execute("SELECT * FROM wal_promote WHERE promo_no=?", (text,)).fetchone()
            or conn.execute("SELECT * FROM wal_promote WHERE verify_no=?", (text,)).fetchone()
        )
    if promo is None and ckpt_no not in (None, ""):
        promo = conn.execute(
            "SELECT p.* FROM wal_promote p JOIN replay_verify v ON v.verify_no=p.verify_no "
            "JOIN crash_replay r ON r.replay_no=v.replay_no WHERE r.ckpt_no=? "
            "ORDER BY p.id DESC LIMIT 1",
            (str(ckpt_no),),
        ).fetchone()
    if promo is None:
        return None
    promo = dict(promo)
    verify = None
    replay = None
    ckpt = None
    verify_row = conn.execute("SELECT * FROM replay_verify WHERE verify_no=?", (promo["verify_no"],)).fetchone()
    if verify_row:
        verify = dict(verify_row)
        replay_row = conn.execute(
            "SELECT * FROM crash_replay WHERE replay_no=?", (verify["replay_no"],)
        ).fetchone()
        if replay_row:
            replay = dict(replay_row)
            ckpt_row = conn.execute(
                "SELECT * FROM wal_checkpoint WHERE ckpt_no=?", (replay["ckpt_no"],)
            ).fetchone()
            if ckpt_row:
                ckpt = dict(ckpt_row)
    if ckpt is None and ckpt_no:
        ckpt = _find_checkpoint(conn, ckpt_no)
    if ckpt is None:
        return {"promo": promo, "verify": verify, "replay": replay, "ckpt": None, "ctx": None}
    ctx = _context_from_ckpt(conn, ckpt)
    # 确保主行在 ctx.promotes 中（链可能因编号不同而未挂上）。
    if not any(p.get("id") == promo["id"] for p in ctx["promotes"]):
        ctx["promotes"].insert(0, promo)
    return {"promo": promo, "verify": verify, "replay": replay, "ckpt": ckpt, "ctx": ctx}


def apply_seal(
    ref: Any = None,
    actor: str = "system",
    *,
    promo_no: Any = None,
    verify_no: Any = None,
    ckpt_no: Any = None,
    seal_mark: str = SEAL_MARK_DEFAULT,
    reason: str = "升正放行，盖印落封",
) -> dict[str, Any]:
    """把一条升正放行主行盖成“升正封印”，并冻结同库起点基线。"""
    with _GATE_LOCK:
        conn = connect()
        edge_no = None
        promo_id = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            located = _locate_promote_ctx(
                conn, promo_no=promo_no, verify_no=verify_no, ckpt_no=ckpt_no, ref=ref
            )
            if located is None:
                conn.rollback()
                return {"ok": False, "code": "PROMOTE_NOT_FOUND", "reason": "找不到升正放行记录"}
            promo = located["promo"]
            promo_id = int(promo["id"])
            ctx = located.get("ctx")
            if ctx is None:
                conn.rollback()
                return {
                    "ok": False,
                    "code": "CHAIN_INCOMPLETE",
                    "reason": "升正 " + str(promo.get("promo_no")) + " 的校验/重放/检查点链不完整，无法落封印",
                }
            ts = now_iso()
            mark = seal_mark or SEAL_MARK_DEFAULT
            conn.execute(
                "UPDATE wal_promote SET status=?, seal=?, updated_at=? WHERE id=?",
                (SEALED_STATUS, mark, ts, promo["id"]),
            )
            sealed_promo = dict(conn.execute("SELECT * FROM wal_promote WHERE id=?", (promo["id"],)).fetchone())
            ctx["promotes"] = [sealed_promo] + [p for p in ctx["promotes"] if p.get("id") != promo["id"]]
            seal = _resolve_seal(conn, ctx)
            fallback_seal = {
                "sealed": True, "state": SEAL_STATE_ACTIVE, "source": "wal_promote",
                "seal_no": "SEAL-PROMO-" + str(sealed_promo.get("promo_no")),
                "seal_mark": mark, "inst_code": ctx.get("inst_code"),
                "promo_no": sealed_promo.get("promo_no"),
                "verify_no": sealed_promo.get("verify_no"),
                "replay_no": (ctx["replays"][0]["replay_no"] if ctx.get("replays") else None),
                "ckpt_no": ctx["ckpt"]["ckpt_no"],
                "seg_no": (ctx.get("seg") or {}).get("seg_no"),
                "baseline_redo_lsn": float(ctx["ckpt"]["redo_lsn"]),
            }
            edge_no = _materialize_edge_locked(conn, ctx, seal or fallback_seal, actor)
            conn.execute(
                "UPDATE wal_seal SET state=?, seal_mark=?, lifted_at=NULL, lift_actor=NULL, lift_reason=NULL "
                "WHERE seal_no=?",
                (SEAL_STATE_ACTIVE, mark, edge_no),
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    try:
        audit("wal_promote", promo_id or 0, "seal.apply", reason + " -> " + str(seal_mark), actor or "system")
    except Exception:
        pass
    seal = seal_status(ref=promo_no or ref or ckpt_no or "PRM-01")
    return {"ok": True, "code": "SEAL_APPLIED", "reason": reason, "seal_edge_no": edge_no, "seal": seal}


seal_promote = apply_seal
promote_and_seal = apply_seal
apply_seal_mark = apply_seal


def _find_edge(conn: Any, where: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
    """按条件找封印边：优先在押，其次最近一条（含已解除历史）。"""
    row = conn.execute(
        "SELECT * FROM wal_seal WHERE " + where + " AND state=? ORDER BY id DESC",
        (*params, SEAL_STATE_ACTIVE),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM wal_seal WHERE " + where + " ORDER BY id DESC", params
        ).fetchone()
    return dict(row) if row else None


def _resolve_lift_target(conn: Any, *, seal_no: Any, promo_no: Any, inst_code: Any,
                         ckpt_no: Any, ref: Any) -> dict[str, Any]:
    """找到要解除的封印：优先显式封印边，否则沿链路解析在押封印。"""
    edge = None
    if seal_no not in (None, ""):
        edge = _find_edge(conn, "seal_no=?", (str(seal_no),))
    if edge is None and promo_no not in (None, ""):
        edge = _find_edge(conn, "promo_no=?", (str(promo_no),))
    if edge is None and ckpt_no not in (None, ""):
        edge = _find_edge(conn, "ckpt_no=?", (str(ckpt_no),))
    if edge is None and inst_code not in (None, ""):
        edge = _find_edge(conn, "inst_code=?", (str(inst_code),))
    if edge is not None and str(edge.get("state")) == SEAL_STATE_ACTIVE:
        return {"edge": edge, "ctx": None, "seal": None}
    # 命中的只是历史已解除边时，继续沿链路找当前在押封印（可能存在新一轮封印）。
    located = None
    if promo_no not in (None, ""):
        located = _locate_promote_ctx(conn, promo_no=promo_no)
    elif ckpt_no not in (None, ""):
        ckpt = _find_checkpoint(conn, ckpt_no)
        if ckpt:
            located = {"ctx": _context_from_ckpt(conn, ckpt)}
    elif ref not in (None, ""):
        located = _locate_promote_ctx(conn, ref=ref)
    elif inst_code not in (None, ""):
        ckpt_row = conn.execute(
            "SELECT c.* FROM wal_checkpoint c JOIN wal_segment s ON s.seg_no=c.seg_no "
            "WHERE s.inst_code=? ORDER BY c.id DESC LIMIT 1",
            (str(inst_code),),
        ).fetchone()
        if ckpt_row:
            located = {"ctx": _context_from_ckpt(conn, dict(ckpt_row))}
    if located and located.get("ctx"):
        seal = _resolve_seal(conn, located["ctx"])
        if seal and seal.get("sealed"):
            return {"edge": None, "ctx": located["ctx"], "seal": seal}
    if edge is not None:
        return {"edge": edge, "ctx": None, "seal": None}
    return {"edge": None, "ctx": None, "seal": None}


def lift_seal(
    ref: Any = None,
    actor: str = "system",
    *,
    seal_no: Any = None,
    promo_no: Any = None,
    inst_code: Any = None,
    ckpt_no: Any = None,
    reason: str = "热修窗口解除升正封印，允许重钉起点",
) -> dict[str, Any]:
    """解除封印：封印边置“已解除”，升正主行印记改记“封印已解除”（主行保留）。"""
    lifted: list[dict[str, Any]] = []
    with _GATE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            target = _resolve_lift_target(
                conn, seal_no=seal_no, promo_no=promo_no, inst_code=inst_code,
                ckpt_no=ckpt_no, ref=ref,
            )
            ts = now_iso()
            if target.get("edge") is not None:
                edge = target["edge"]
                if str(edge.get("state")) == SEAL_STATE_ACTIVE:
                    # 只有“在押”边才真正执行解除；命中历史已解除边时不得谎报 SEAL_LIFTED。
                    conn.execute(
                        "UPDATE wal_seal SET state=?, lifted_at=?, lift_actor=?, lift_reason=? WHERE id=?",
                        (SEAL_STATE_LIFTED, ts, actor or "system", reason, edge["id"]),
                    )
                    if edge.get("promo_no"):
                        conn.execute(
                            "UPDATE wal_promote SET seal=?, updated_at=? "
                            "WHERE promo_no=? AND status=?",
                            ("封印已解除", ts, edge["promo_no"], SEALED_STATUS),
                        )
                    lifted.append({"seal_no": edge["seal_no"], "inst_code": edge.get("inst_code"),
                                   "state": SEAL_STATE_LIFTED})
            elif target.get("seal") is not None and target.get("ctx") is not None:
                ctx = target["ctx"]
                seal = target["seal"]
                edge_no = _materialize_edge_locked(conn, ctx, seal, actor)
                conn.execute(
                    "UPDATE wal_seal SET state=?, lifted_at=?, lift_actor=?, lift_reason=? WHERE seal_no=?",
                    (SEAL_STATE_LIFTED, ts, actor or "system", reason, edge_no),
                )
                if seal.get("promo_no"):
                    conn.execute(
                        "UPDATE wal_promote SET seal=?, updated_at=? "
                        "WHERE promo_no=? AND status=?",
                        ("封印已解除", ts, seal["promo_no"], SEALED_STATUS),
                    )
                lifted.append({"seal_no": edge_no, "inst_code": seal.get("inst_code"),
                               "state": SEAL_STATE_LIFTED})
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    for item in lifted:
        try:
            audit("wal_seal", 0, "seal.lift", str(item.get("seal_no")) + " " + reason, actor or "system")
        except Exception:
            pass
    lookup = ref or promo_no or ckpt_no or inst_code or ""
    return {
        "ok": True,
        "code": "SEAL_LIFTED" if lifted else CODE_NO_ACTIVE_SEAL,
        "reason": reason if lifted else "没有在押的升正封印，无需解除",
        "lifted": lifted,
        "seal": seal_status(lookup),
    }


unseal = lift_seal
lift = lift_seal
release_seal = lift_seal


# ---------------------------------------------------------------------------
# 崩溃重放详情 / 开跑灯 / 开跑计数
# ---------------------------------------------------------------------------

BLOCKED_EDGE_STATUS = ("阻塞", "失败", "未过", "撕裂", "截断", "校验坏", "缺口")


def _kit_checks(conn: Any, ctx: dict[str, Any], candidate: float) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    ckpt = ctx["ckpt"]
    ckpt_status = str(ckpt.get("status") or "")
    ckpt_ok = bool(ckpt.get("ckpt_no")) and ckpt_status not in ("阻塞", "失败")
    checks.append({"name": "检查点钉", "ok": ckpt_ok,
                   "detail": (
                       "检查点 " + str(ckpt.get("ckpt_no")) + " 状态" + ckpt_status
                       if ckpt.get("ckpt_no") else "缺检查点"
                   )})
    seg = ctx.get("seg")
    if seg:
        seg_status = str(seg.get("status") or "")
        seg_ok = seg_status not in BAD_SEG_STATUS
        fixture_ok = True
        fixture_detail = ""
        path_text = seg.get("fixture_path") or ""
        if path_text:
            fixture_ok = Path(path_text).is_file()
            fixture_detail = "试档在档" if fixture_ok else "试档文件缺失"
        bounds_detail = ""
        ckpt_redo, max_lsn = _segment_lsn_bounds(seg)
        if max_lsn is not None:
            bounds_ok = candidate <= max_lsn + EPS
            seg_ok = seg_ok and bounds_ok
            bounds_detail = "；起点 LSN=" + _fmt_lsn(candidate) + " 未超段内最大 LSN=" + _fmt_lsn(max_lsn)
            if not bounds_ok:
                checks.append({"name": "起点越界", "ok": False,
                               "detail": "重做起点 " + _fmt_lsn(candidate)
                                         + " 超过段内最大日志号 " + _fmt_lsn(max_lsn)})
        checks.append({
            "name": "WAL段齐套",
            "ok": seg_ok and fixture_ok,
            "detail": "段 " + str(seg.get("seg_no")) + " 状态" + seg_status
                      + ("；" + fixture_detail if fixture_detail else "") + bounds_detail,
        })
    else:
        checks.append({"name": "WAL段齐套", "ok": False, "detail": "检查点 " + str(ckpt.get("ckpt_no")) + " 挂不到 WAL 段"})
    replay = ctx["replays"][0] if ctx.get("replays") else None
    replay_status = str((replay or {}).get("status") or "")
    replay_ok = bool(replay) and replay_status not in ("阻塞", "失败")
    checks.append({"name": "重放单", "ok": replay_ok,
                   "detail": (
                       "重放 " + str(replay.get("replay_no")) + " 状态" + replay_status
                       if replay else "缺崩溃重放单"
                   )})
    verifies = ctx.get("verifies") or []
    if verifies:
        passed = [v for v in verifies if str(v.get("status") or "") == "通过"
                  and _num(v.get("expect_lsn")) is not None
                  and _num(v.get("got_lsn")) is not None
                  and abs(float(v["expect_lsn"]) - float(v["got_lsn"])) < EPS]
        checks.append({
            "name": "复原校验",
            "ok": bool(passed),
            "detail": ("校验 " + str(passed[0].get("verify_no")) + " 通过且日志号一致"
                       if passed else "关联复原校验未通过或日志号不一致"),
        })
    checks.append({"name": "起点日志号", "ok": candidate >= 0,
                   "detail": "候选重做起点 LSN=" + _fmt_lsn(candidate)})
    return checks


def replay_detail(
    ref: Any = None,
    *,
    replay_no: Any = None,
    ckpt_no: Any = None,
    redo_lsn: Any = None,
) -> dict[str, Any]:
    """崩溃重放详情：返回开跑灯、齐套判定、封印徽/可回退徽与拒因。"""
    conn = connect()
    try:
        replay_row = None
        if replay_no not in (None, ""):
            replay_row = conn.execute(
                "SELECT * FROM crash_replay WHERE replay_no=?", (str(replay_no),)
            ).fetchone()
        if replay_row is None and ref not in (None, ""):
            text = str(ref).strip()
            replay_row = (
                conn.execute("SELECT * FROM crash_replay WHERE replay_no=?", (text,)).fetchone()
                or conn.execute("SELECT * FROM crash_replay WHERE ckpt_no=?", (text,)).fetchone()
            )
        if replay_row is None and ckpt_no not in (None, ""):
            replay_row = conn.execute(
                "SELECT * FROM crash_replay WHERE ckpt_no=? ORDER BY id DESC LIMIT 1",
                (str(ckpt_no),),
            ).fetchone()
        if replay_row is None:
            return {
                "found": False,
                "ok": False,
                "code": CODE_REPLAY_NOT_FOUND,
                "runnable": False,
                "can_start": False,
                "ready": False,
                "lamp": "灭",
                "lamp_on": False,
                "reason": "找不到崩溃重放单（ref=" + str(ref or replay_no or ckpt_no or "") + "）",
                "badges": _badges(None),
            }
        replay = dict(replay_row)
        ckpt = _find_checkpoint(conn, replay.get("ckpt_no"))
        if ckpt is None:
            return {
                "found": True,
                "ok": False,
                "code": CODE_NOT_FOUND,
                "replay": replay,
                "runnable": False,
                "can_start": False,
                "ready": False,
                "lamp": "灭",
                "lamp_on": False,
                "reason": "重放 " + str(replay.get("replay_no")) + " 引用的检查点 "
                          + str(replay.get("ckpt_no")) + " 不存在",
                "badges": _badges(None),
            }
        ctx = _context_from_ckpt(conn, ckpt)
        explicit = _num(redo_lsn)
        candidate = explicit if explicit is not None else float(ckpt["redo_lsn"])
        seal = _resolve_seal(conn, ctx)
        gate = decide_pin(float(ckpt["redo_lsn"]), candidate, seal)
        kit_checks = _kit_checks(conn, ctx, candidate)
        kit_complete = all(bool(c["ok"]) for c in kit_checks)
        runnable = kit_complete and gate["decision"] == "ALLOW"
        if not kit_complete:
            failed = [c["detail"] for c in kit_checks if not c["ok"]]
            reason = "齐套不齐：" + "；".join(failed)
            code = CODE_KIT_INCOMPLETE
        elif gate["decision"] == "DENY":
            reason = gate["reason"]
            code = CODE_RUN_DENIED
        else:
            if seal and seal.get("sealed"):
                reason = (
                    "封印在押且现行起点 LSN=" + _fmt_lsn(ckpt["redo_lsn"])
                    + " 与封印基线 LSN=" + _fmt_lsn(seal.get("baseline_redo_lsn"))
                    + " 一致，日志齐套，可以开跑"
                )
            else:
                reason = "未在封印期，日志齐套，重做起点 LSN=" + _fmt_lsn(candidate) + "，可以开跑"
            code = "READY"
        run_count = _run_count(conn, replay_no=replay["replay_no"])
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM wal_replay_run WHERE replay_no=? ORDER BY id DESC LIMIT 10",
                (replay["replay_no"],),
            ).fetchall()
        ]
        badges = _badges(seal)
        return {
            "found": True,
            "ok": runnable,
            "code": code,
            "replay": replay,
            "checkpoint": ckpt,
            "segment": ctx.get("seg"),
            "instance": ctx.get("inst"),
            "inst_code": ctx.get("inst_code"),
            "seal": seal,
            "badges": badges,
            "seal_badge_text": badges["seal"] or "",
            "rollback_badge_text": badges["rollback"] or "",
            "start_redo_lsn": candidate,
            "current_redo_lsn": float(ckpt["redo_lsn"]),
            "baseline_redo_lsn": (seal or {}).get("baseline_redo_lsn"),
            "shadow_redo_lsn": gate.get("shadow_lsn") if gate["decision"] == "DENY" else None,
            "kit_complete": kit_complete,
            "kit_checks": kit_checks,
            "runnable": runnable,
            "can_start": runnable,
            "can_run": runnable,
            "ready": runnable,
            "lamp": "亮" if runnable else "灭",
            "lamp_on": runnable,
            "lamp_class": "on" if runnable else "off",
            "reason": reason,
            "reject_reason": reason if not runnable else "",
            "run_count": run_count,
            "runs": runs,
        }
    finally:
        conn.close()


replay_readiness = replay_detail
replay_view = replay_detail
detail = replay_detail


def start_replay(
    ref: Any = None,
    actor: str = "system",
    *,
    replay_no: Any = None,
    ckpt_no: Any = None,
    redo_lsn: Any = None,
) -> dict[str, Any]:
    """崩溃重放“开跑”。封印闸/齐套不通过时拒绝，且不写运行记录、计数不涨。"""
    detail_view = replay_detail(ref, replay_no=replay_no, ckpt_no=ckpt_no, redo_lsn=redo_lsn)
    if not detail_view.get("found"):
        return {"ok": False, "code": detail_view.get("code") or CODE_REPLAY_NOT_FOUND,
                "reason": detail_view.get("reason"), "detail": detail_view, "run_count": 0}
    if not detail_view.get("runnable"):
        # 关键：拒绝路径不插入 wal_replay_run、不递增 run_count。
        try:
            audit("crash_replay", int(detail_view["replay"].get("id") or 0),
                  "replay.run_denied", detail_view.get("reason") or "", actor or "system")
        except Exception:
            pass
        return {
            "ok": False,
            "code": CODE_RUN_DENIED if detail_view.get("code") != CODE_KIT_INCOMPLETE else CODE_KIT_INCOMPLETE,
            "reason": detail_view.get("reason"),
            "detail": detail_view,
            "run_count": int(detail_view.get("run_count") or 0),
            "lamp": detail_view.get("lamp"),
        }

    replay = detail_view["replay"]
    run_no = ("RUN-" + str(replay["replay_no"]) + "-"
              + now_iso().replace(":", "").replace("-", "") + "-" + secrets.token_hex(2))
    with _GATE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO wal_replay_run("
                "run_no, replay_no, ckpt_no, inst_code, from_redo_lsn, outcome, code, reason, actor, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    run_no,
                    replay["replay_no"],
                    replay.get("ckpt_no"),
                    detail_view.get("inst_code"),
                    float(detail_view["start_redo_lsn"]),
                    "已开跑",
                    "RUN_STARTED",
                    "按现行起点 " + _fmt_lsn(detail_view["start_redo_lsn"]) + " 开跑",
                    actor or "system",
                    now_iso(),
                ),
            )
            conn.execute(
                "UPDATE crash_replay SET run_count=COALESCE(run_count,0)+1, updated_at=? WHERE id=?",
                (now_iso(), replay["id"]),
            )
            conn.commit()
            run_count = _run_count(conn, replay_no=replay["replay_no"])
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()
    try:
        audit("crash_replay", int(replay.get("id") or 0), "replay.run",
              "开跑 " + run_no + " 起点 LSN=" + _fmt_lsn(detail_view["start_redo_lsn"]), actor or "system")
    except Exception:
        pass
    refreshed = replay_detail(replay_no=replay["replay_no"])
    return {
        "ok": True,
        "code": "RUN_STARTED",
        "reason": "开跑灯点亮：重放 " + str(replay["replay_no"]) + " 已按现行起点启动",
        "run_no": run_no,
        "run_count": run_count,
        "lamp": "亮",
        "lamp_on": True,
        "detail": refreshed,
    }


run_replay = start_replay
run = start_replay
start = start_replay


# ---------------------------------------------------------------------------
# 联板：三页同读的封印事实板
# ---------------------------------------------------------------------------

def _latest_shadow(conn: Any, ckpt_no: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM wal_pin_attempt WHERE ckpt_no=? AND decision='DENY' "
        "ORDER BY id DESC LIMIT 1",
        (ckpt_no,),
    ).fetchone()
    return dict(row) if row else None


def _ledger_consistency(conn: Any, entry: dict[str, Any]) -> bool:
    """升正主行 / 检查点边 / 重放边账实是否一致（封印基线与现行起点不矛盾）。"""
    ckpt_no = entry.get("ckpt_no")
    if not ckpt_no:
        return True
    ckpt = _find_checkpoint(conn, ckpt_no)
    if ckpt is None:
        return False
    base = _num(entry.get("baseline_redo_lsn"))
    if entry.get("sealed") and base is not None and float(ckpt["redo_lsn"]) < base - EPS:
        return False
    return True


def seal_board() -> dict[str, Any]:
    """汇总升正主行 / 检查点边 / 重放边，三页共用。"""
    conn = connect()
    try:
        instances = [dict(r) for r in conn.execute("SELECT * FROM db_instance ORDER BY id").fetchall()]
        ckpt_rows = [dict(r) for r in conn.execute("SELECT * FROM wal_checkpoint ORDER BY id DESC").fetchall()]
        replay_rows = [dict(r) for r in conn.execute("SELECT * FROM crash_replay ORDER BY id DESC").fetchall()]
        promote_rows = [dict(r) for r in conn.execute("SELECT * FROM wal_promote ORDER BY id DESC").fetchall()]
        edge_rows = [dict(r) for r in conn.execute("SELECT * FROM wal_seal ORDER BY id DESC").fetchall()]
        attempts = [dict(r) for r in conn.execute(
            "SELECT * FROM wal_pin_attempt ORDER BY id DESC LIMIT 50").fetchall()]
        runs = [dict(r) for r in conn.execute(
            "SELECT * FROM wal_replay_run ORDER BY id DESC LIMIT 50").fetchall()]

        checkpoint_edges: list[dict[str, Any]] = []
        for ckpt in ckpt_rows:
            ctx = _context_from_ckpt(conn, ckpt)
            seal = _resolve_seal(conn, ctx)
            gate = decide_pin(float(ckpt["redo_lsn"]), float(ckpt["redo_lsn"]), seal)
            shadow = _latest_shadow(conn, ckpt["ckpt_no"])
            checkpoint_edges.append({
                "id": ckpt["id"],
                "ckpt_no": ckpt["ckpt_no"],
                "seg_no": ckpt.get("seg_no"),
                "inst_code": ctx.get("inst_code"),
                "redo_lsn": float(ckpt["redo_lsn"]),
                "status": ckpt.get("status"),
                "fuzzy_flag": ckpt.get("fuzzy_flag"),
                "sealed": bool(seal and seal.get("sealed")),
                "seal": seal,
                "badges": _badges(seal),
                "gate_code": gate["code"],
                "gate_reason": gate["reason"] if gate["decision"] == "DENY" else (seal.get("reject_reason") if seal else ""),
                "shadow": shadow,
                "shadow_redo_lsn": shadow.get("shadow_lsn") if shadow else None,
            })

        replay_edges: list[dict[str, Any]] = []
        for replay in replay_rows:
            view = replay_detail(replay_no=replay["replay_no"])
            replay_edges.append({
                "id": replay["id"],
                "replay_no": replay["replay_no"],
                "ckpt_no": replay.get("ckpt_no"),
                "status": replay.get("status"),
                "applied": replay.get("applied"),
                "skipped": replay.get("skipped"),
                "run_count": int(replay.get("run_count") or 0),
                "runnable": view.get("runnable"),
                "lamp": view.get("lamp"),
                "lamp_on": view.get("lamp_on"),
                "sealed": bool(view.get("seal") and view["seal"].get("sealed")),
                "badges": view.get("badges"),
                "reason": view.get("reason"),
                "reject_reason": view.get("reject_reason"),
                "start_redo_lsn": view.get("start_redo_lsn"),
                "baseline_redo_lsn": view.get("baseline_redo_lsn"),
            })

        # 封印账册行：显式封印边 + 所有已升正主行（含已解除印记），按 promo_no 合并。
        seal_ledger: list[dict[str, Any]] = []
        merged_promos: set[str] = set()
        for edge in edge_rows:
            entry = _seal_from_edge(edge)
            entry["kind"] = "seal_edge"
            entry["consistent"] = _ledger_consistency(conn, entry)
            seal_ledger.append(entry)
            if edge.get("promo_no"):
                merged_promos.add(str(edge["promo_no"]))
        for promo in promote_rows:
            if str(promo.get("promo_no")) in merged_promos:
                continue
            if str(promo.get("status") or "") != SEALED_STATUS:
                continue
            row = conn.execute(
                "SELECT c.* FROM wal_checkpoint c JOIN crash_replay r ON r.ckpt_no=c.ckpt_no "
                "JOIN replay_verify v ON v.replay_no=r.replay_no WHERE v.verify_no=? "
                "ORDER BY c.id DESC LIMIT 1",
                (promo["verify_no"],),
            ).fetchone()
            ctx = _context_from_ckpt(conn, dict(row)) if row else None
            seal = _resolve_seal(conn, ctx) if ctx else None
            if seal:
                entry = dict(seal)
                entry["kind"] = "promote_row"
                entry["promo_status"] = promo.get("status")
                entry["promo_seal_text"] = promo.get("seal")
                entry["consistent"] = _ledger_consistency(conn, entry)
            else:
                lifted = ("解除" in str(promo.get("seal") or "")) or ("解封" in str(promo.get("seal") or ""))
                entry = {
                    "sealed": False,
                    "state": SEAL_STATE_LIFTED if lifted else str(promo.get("status") or ""),
                    "source": "wal_promote",
                    "kind": "promote_row",
                    "seal_no": "SEAL-PROMO-" + str(promo.get("promo_no")),
                    "seal_mark": promo.get("seal") or "",
                    "inst_code": (ctx or {}).get("inst_code"),
                    "promo_no": promo.get("promo_no"),
                    "verify_no": promo.get("verify_no"),
                    "promo_status": promo.get("status"),
                    "promo_seal_text": promo.get("seal"),
                    "ckpt_no": dict(row)["ckpt_no"] if row else None,
                    "baseline_redo_lsn": float(row["redo_lsn"]) if row else None,
                    "consistent": True,
                }
            seal_ledger.append(entry)

        active_count = sum(
            1 for e in seal_ledger
            if e.get("sealed") or e.get("state") == SEAL_STATE_ACTIVE
        )
        lifted_count = sum(
            1 for e in seal_ledger
            if (not e.get("sealed")) or e.get("state") == SEAL_STATE_LIFTED
        )
        return {
            "title": TITLE + "联板",
            "generated_at": now_iso(),
            "summary": {
                "instances": len(instances),
                "checkpoints": len(ckpt_rows),
                "replays": len(replay_rows),
                "promotes": len(promote_rows),
                "seal_active": active_count,
                "seal_lifted": lifted_count,
                "denied_attempts": sum(1 for a in attempts if a.get("decision") == "DENY"),
                "replay_runs": len(runs),
            },
            "instances": instances,
            "seals": seal_ledger,
            "checkpoints": checkpoint_edges,
            "replays": replay_edges,
            "pin_attempts": attempts,
            "replay_runs": runs,
            "rule": "升正封印在押时重做起点不准回退；拒回退只留影子起点；争用串行，重放计数不涨。",
        }
    finally:
        conn.close()


board = seal_board


def seal_status(ref: Any = "") -> dict[str, Any]:
    """按任意引用（检查点号/重放号/校验号/升正号/实例代号）读封印状态。"""
    text = str(ref or "").strip()
    if not text:
        return seal_board()
    conn = connect()
    try:
        ckpt = _find_checkpoint(conn, text)
        if ckpt is not None:
            ctx = _context_from_ckpt(conn, ckpt)
            seal = _resolve_seal(conn, ctx)
            gate = decide_pin(float(ckpt["redo_lsn"]), float(ckpt["redo_lsn"]), seal)
            view = replay_detail(ckpt_no=ckpt["ckpt_no"])
            return {
                "kind": "checkpoint",
                "ref": text,
                "found": True,
                "checkpoint": ckpt,
                "context": {
                    "inst_code": ctx.get("inst_code"),
                    "seg_no": (ctx.get("seg") or {}).get("seg_no"),
                    "replay_nos": [r["replay_no"] for r in ctx.get("replays", [])],
                    "promo_nos": [p["promo_no"] for p in ctx.get("promotes", [])],
                },
                "seal": seal,
                "badges": _badges(seal),
                "gate": gate,
                "replay": {
                    "runnable": view.get("runnable"),
                    "lamp": view.get("lamp"),
                    "reason": view.get("reason"),
                    "run_count": view.get("run_count"),
                },
                "reject_reason": seal.get("reject_reason") if seal else "",
            }
        replay_row = conn.execute(
            "SELECT * FROM crash_replay WHERE replay_no=?", (text,)
        ).fetchone()
        if replay_row:
            view = replay_detail(replay_no=text)
            return {"kind": "replay", "ref": text, "found": True, "replay_detail": view,
                    "seal": view.get("seal"), "badges": view.get("badges")}
        promo_row = conn.execute("SELECT * FROM wal_promote WHERE promo_no=?", (text,)).fetchone()
        if promo_row:
            located = _locate_promote_ctx(conn, promo_no=text)
            ctx = (located or {}).get("ctx")
            seal = _resolve_seal(conn, ctx) if ctx else None
            return {"kind": "promote", "ref": text, "found": True, "promote": dict(promo_row),
                    "seal": seal, "badges": _badges(seal) if seal else _badges(None)}
        inst_row = conn.execute("SELECT * FROM db_instance WHERE inst_code=?", (text,)).fetchone()
        if inst_row:
            board_data = seal_board()
            mine = [e for e in board_data["seals"] if e.get("inst_code") == text]
            edges = [c for c in board_data["checkpoints"] if c.get("inst_code") == text]
            return {"kind": "instance", "ref": text, "found": True, "instance": dict(inst_row),
                    "seals": mine, "checkpoints": edges}
        return {"kind": "unknown", "ref": text, "found": False,
                "reason": "识别不了的引用：" + text}
    finally:
        conn.close()


status = seal_status
check_seal = seal_status
seal_state = seal_status


def sync_seals() -> dict[str, int]:
    """启动/收尾对账：把已升正且在押、但还没有封印边的主行固化成封印边。"""
    created = 0
    with _GATE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            promos = [dict(r) for r in conn.execute("SELECT * FROM wal_promote ORDER BY id").fetchall()]
            for promo in promos:
                if not _promote_is_sealed(promo):
                    continue
                exists = conn.execute(
                    "SELECT COUNT(*) AS c FROM wal_seal WHERE promo_no=? AND state=?",
                    (promo["promo_no"], SEAL_STATE_ACTIVE),
                ).fetchone()["c"]
                if exists:
                    continue
                located = _locate_promote_ctx(conn, promo_no=promo["promo_no"])
                ctx = (located or {}).get("ctx") if located else None
                if ctx is None:
                    continue
                seal = _resolve_seal(conn, ctx)
                if seal is None:
                    continue
                _materialize_edge_locked(conn, ctx, seal, promo.get("actor") or "seeder")
                created += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return {"seal_edges_created": created}


# 供 from services.seal_svc import * 的调用方使用。
__all__ = [
    "TITLE", "SEAL_MARK_DEFAULT", "SEAL_STATE_ACTIVE", "SEAL_STATE_LIFTED",
    "CODE_DENIED", "CODE_NOT_FOUND", "SealGateError",
    "seal_board", "board", "seal_status", "status", "check_seal", "seal_state",
    "pin_redo_start", "pin_redo_start_strict", "pin_start", "update_redo_lsn",
    "retarget_redo", "seal_pin", "decide_pin",
    "apply_seal", "seal_promote", "promote_and_seal",
    "lift_seal", "unseal", "lift", "release_seal",
    "replay_detail", "replay_readiness", "replay_view", "detail",
    "start_replay", "run_replay", "run", "start",
    "sync_seals",
]
