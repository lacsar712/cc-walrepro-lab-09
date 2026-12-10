# -*- coding: utf-8 -*-
"""walrepro-09 升正封印回退闸 · 验收测试。

覆盖任务点名的三类失败测：
* 失败测甲：封印在押时把检查点重做起点拨小 -> 拒绝、现值不变、封印行还在、列表读得到拒因；
* 失败测乙：崩溃重放详情不得把回退影子起点标成可跑、开跑灯保持灭；
* 争用失败测：多会话并发抢拨同一封印下的起点 -> 串行、单一边、无丢失更新、重放计数不涨。
另含解除/重盖的徽章互斥、账实漂移检测、HTTP 路由与只读鉴权、前端契约。
"""
import json
import threading

import pytest

from db import connect
from services import seal_svc


@pytest.fixture()
def scene(tmp_path, monkeypatch):
    monkeypatch.setenv("WALREPRO_DATA", str(tmp_path))
    from seed import seed_data

    seed_data()
    return seal_svc


def _scalar(sql, args=()):
    with connect() as conn:
        return conn.execute(sql, args).fetchone()[0]


def _http(method, path, body=None, headers=None, cookies=None):
    from http_core import handle

    status, payload, ctype, set_cookie, delete_cookie, redirect = handle(
        method, path, body, cookies or {}, headers or {}
    )
    try:
        data = json.loads(payload.decode("utf-8")) if payload else None
    except (ValueError, UnicodeDecodeError):
        data = None
    return status, data, payload


# ---------------------------------------------------------------------------
# 失败测甲
# ---------------------------------------------------------------------------

def test_failure_jia_rollback_denied_value_unchanged_seal_remains(scene):
    result = scene.pin_redo_start(ckpt_no="CKPT-01", redo_lsn=90, session_id="jia-1", actor="tester")

    assert result["ok"] is False
    assert result["code"] == scene.CODE_DENIED
    assert result["changed"] is False
    assert result["current_redo_lsn"] == 101.0
    assert result["shadow_redo_lsn"] == 90.0
    # 现行起点纹丝不动，封印行仍在押。
    assert _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 101.0
    assert _scalar(
        "SELECT COUNT(*) FROM wal_seal WHERE promo_no='PRM-01' AND state='封印中'"
    ) == 1
    assert _scalar("SELECT COUNT(*) FROM wal_promote WHERE promo_no='PRM-01' AND status='已升正'") == 1
    # 影子尝试留痕，但只是 attempt，不是现行边。
    assert _scalar(
        "SELECT COUNT(*) FROM wal_pin_attempt WHERE ckpt_no='CKPT-01' AND decision='DENY' AND shadow_lsn=90"
    ) == 1
    # 拒因文案必须点题，且徽章互斥（只有封印徽）。
    reason = result["reason"]
    assert "升正封印" in reason and "不准回退" in reason and "101" in reason
    assert result["badges"]["seal"] == "升正封印"
    assert result["badges"]["rollback"] is None

    # 检查点钉联板要能读出封印拒因。
    board = scene.seal_board()
    edge = next(c for c in board["checkpoints"] if c["ckpt_no"] == "CKPT-01")
    assert edge["sealed"] is True
    assert "不准回退" in (edge["gate_reason"] or "")
    assert edge["badges"]["seal"] == "升正封印"
    assert edge["badges"]["rollback"] is None

    status = scene.seal_status("CKPT-01")
    assert status["kind"] == "checkpoint" and status["found"] is True
    assert "不准回退" in status["reject_reason"]

    # strict 变体抛带结果的异常。
    with pytest.raises(scene.SealGateError) as exc:
        scene.pin_redo_start_strict(ckpt_no="CKPT-01", redo_lsn=80)
    assert exc.value.result["code"] == scene.CODE_DENIED
    # 第二次拒绝同样不改值。
    assert _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 101.0


# ---------------------------------------------------------------------------
# 失败测乙
# ---------------------------------------------------------------------------

def test_failure_yi_shadow_start_never_relights_lamp(scene):
    shadow = scene.replay_detail(replay_no="RPL-01", redo_lsn=90)
    assert shadow["found"] is True
    assert shadow["runnable"] is False
    assert shadow["can_start"] is False and shadow["ready"] is False
    assert shadow["lamp"] == "灭" and shadow["lamp_on"] is False and shadow["lamp_class"] == "off"
    assert shadow["code"] == scene.CODE_RUN_DENIED
    # 回退影子值不得当现行。
    assert shadow["shadow_redo_lsn"] == 90.0
    assert shadow["current_redo_lsn"] == 101.0
    assert shadow["start_redo_lsn"] == 90.0
    # 封印徽唯一，可回退徽必须为空（禁并写）。
    assert shadow["seal_badge_text"] == "升正封印"
    assert shadow["rollback_badge_text"] == ""
    assert shadow["badges"]["seal"] and not shadow["badges"]["rollback"]
    assert "不准回退" in shadow["reason"]

    # 按现行起点 101：齐套且与基线一致，灯才允许亮。
    current = scene.replay_detail(replay_no="RPL-01")
    assert current["runnable"] is True
    assert current["lamp"] == "亮" and current["lamp_on"] is True
    assert all(c["ok"] for c in current["kit_checks"])
    assert current["badges"]["seal"] == "升正封印"

    # 拒绝开跑：不写运行记录、计数不涨。
    denied_run = scene.start_replay(replay_no="RPL-01", redo_lsn=90, actor="tester")
    assert denied_run["ok"] is False
    assert denied_run["code"] == scene.CODE_RUN_DENIED
    assert denied_run["run_count"] == 0
    assert _scalar("SELECT COUNT(*) FROM wal_replay_run") == 0
    assert _scalar("SELECT run_count FROM crash_replay WHERE replay_no='RPL-01'") == 0

    # 合法开跑：写一条 run，计数 +1，详情灯亮。
    ok_run = scene.start_replay(replay_no="RPL-01", actor="tester")
    assert ok_run["ok"] is True and ok_run["code"] == "RUN_STARTED"
    assert ok_run["run_count"] == 1 and ok_run["lamp"] == "亮"
    assert _scalar("SELECT COUNT(*) FROM wal_replay_run") == 1
    assert _scalar("SELECT run_count FROM crash_replay WHERE replay_no='RPL-01'") == 1


def test_blocked_far_replay_is_not_runnable(scene):
    # RPL-02：CKPT-FAR=9999 阻塞、VER-02 未过、起点越出段内最大 LSN 109。
    view = scene.replay_detail(replay_no="RPL-02")
    assert view["runnable"] is False and view["lamp"] == "灭"
    assert view["code"] == scene.CODE_KIT_INCOMPLETE
    assert any(not c["ok"] for c in view["kit_checks"])
    denied = scene.start_replay(replay_no="RPL-02")
    assert denied["ok"] is False
    assert _scalar("SELECT COUNT(*) FROM wal_replay_run") == 0


# ---------------------------------------------------------------------------
# 争用失败测
# ---------------------------------------------------------------------------

def test_contention_many_sessions_serialized_single_edge_no_run_growth(scene):
    plan = [(0, 80), (1, 90), (2, 95), (3, 100), (4, 101), (5, 104), (6, 107), (7, 109)]
    outcomes = []
    lock = threading.Lock()

    def worker(idx, lsn):
        try:
            r = scene.pin_redo_start(
                ckpt_no="CKPT-01", redo_lsn=lsn, session_id="race-%d" % idx, actor="racer"
            )
            with lock:
                outcomes.append((idx, lsn, bool(r["ok"]), r["code"]))
        except Exception as exc:  # 争用中任何异常都是失败
            with lock:
                outcomes.append((idx, lsn, "EXC", repr(exc)))

    threads = [threading.Thread(target=worker, args=p) for p in plan]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert len(outcomes) == len(plan)
    assert all(ok != "EXC" for _, _, ok, _ in outcomes), outcomes
    # 所有基线以下的争抢值全部被拒。
    for _idx, lsn, ok, code in outcomes:
        if lsn < 101:
            assert ok is False and code == scene.CODE_DENIED, outcomes
    # 串行化后唯一的检查点边收敛到最大合法前移值，绝无回退/双写。
    final = _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'")
    assert final == 109.0
    assert _scalar("SELECT COUNT(*) FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 1
    assert _scalar("SELECT COUNT(*) FROM wal_pin_attempt") == len(plan)
    # 争用全程没有开跑，重放计数不涨。
    assert _scalar("SELECT COUNT(*) FROM wal_replay_run") == 0
    assert _scalar("SELECT run_count FROM crash_replay WHERE replay_no='RPL-01'") == 0


def test_two_sessions_racing_same_rollback_both_rejected(scene):
    results = []

    def race(session):
        results.append(scene.pin_redo_start(
            ckpt_no="CKPT-01", redo_lsn=90, session_id=session, actor="session-" + session
        ))

    t1 = threading.Thread(target=race, args=("A",))
    t2 = threading.Thread(target=race, args=("B",))
    t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
    assert len(results) == 2
    assert all(r["ok"] is False and r["code"] == scene.CODE_DENIED for r in results)
    assert _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 101.0
    assert _scalar("SELECT COUNT(*) FROM wal_seal WHERE promo_no='PRM-01' AND state='封印中'") == 1
    assert _scalar("SELECT COUNT(*) FROM wal_replay_run") == 0


# ---------------------------------------------------------------------------
# 解除 / 重盖：唯一结局、徽章互斥
# ---------------------------------------------------------------------------

def test_lift_then_repin_shows_rollback_badge_only_then_reseal(scene):
    lifted = scene.lift_seal(promo_no="PRM-01", actor="hotfix")
    assert lifted["ok"] is True and lifted["code"] == "SEAL_LIFTED"
    assert _scalar(
        "SELECT COUNT(*) FROM wal_promote WHERE promo_no='PRM-01' AND status='已升正' AND seal='封印已解除'"
    ) == 1

    pinned = scene.pin_redo_start(ckpt_no="CKPT-01", redo_lsn=50, actor="hotfix")
    assert pinned["ok"] is True and pinned["code"] == scene.CODE_UNSEALED_PIN
    assert pinned["badges"] == {"seal": None, "rollback": "可回退", "badge_kind": "rollback"}
    assert _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 50.0

    detail = scene.replay_detail(replay_no="RPL-01")
    assert detail["badges"]["rollback"] == "可回退" and detail["badges"]["seal"] is None
    assert detail["rollback_badge_text"] == "可回退" and detail["seal_badge_text"] == ""
    # 50 仍在段内 [101? 不——候选只受 <=max 约束] 齐套范围，解除后灯可亮。
    assert detail["runnable"] is True and detail["lamp"] == "亮"

    board = scene.seal_board()
    edge = next(c for c in board["checkpoints"] if c["ckpt_no"] == "CKPT-01")
    assert edge["badges"]["rollback"] == "可回退" and edge["badges"]["seal"] is None

    # 重新盖印：冻结基线 101，徽章立刻切回唯一封印徽。
    reapplied = scene.apply_seal(promo_no="PRM-01", actor="sealer")
    assert reapplied["ok"] is True and reapplied["code"] == "SEAL_APPLIED"
    assert _scalar(
        "SELECT COUNT(*) FROM wal_seal WHERE promo_no='PRM-01' AND state='封印中'"
    ) == 1
    assert _scalar(
        "SELECT baseline_redo_lsn FROM wal_seal WHERE promo_no='PRM-01' AND state='封印中'"
    ) == 101.0
    assert reapplied["seal"]["badges"]["seal"] == "升正封印"

    # 重盖后当前 50 相对基线 101 是账实漂移：再拨 40 被单调闸拒绝，且详情灯灭。
    deny = scene.pin_redo_start(ckpt_no="CKPT-01", redo_lsn=40)
    assert deny["ok"] is False and deny["code"] == scene.CODE_DENIED
    assert _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 50.0
    drifted = scene.replay_detail(replay_no="RPL-01")
    assert drifted["runnable"] is False and drifted["lamp"] == "灭"
    assert drifted["code"] == scene.CODE_RUN_DENIED

    # 前移恢复到基线之上即可重新放行。
    recover = scene.pin_redo_start(ckpt_no="CKPT-01", redo_lsn=101, actor="hotfix")
    assert recover["ok"] is True
    assert scene.replay_detail(replay_no="RPL-01")["runnable"] is True

    # 再次解除命中的是新一轮在押边；重复解除返回 NO_ACTIVE_SEAL，不谎报。
    lift2 = scene.lift_seal(promo_no="PRM-01", actor="hotfix2")
    assert lift2["code"] == "SEAL_LIFTED" and lift2["lifted"]
    assert _scalar("SELECT COUNT(*) FROM wal_seal WHERE state='封印中'") == 0
    lift3 = scene.lift_seal(promo_no="PRM-01")
    assert lift3["code"] == scene.CODE_NO_ACTIVE_SEAL


def test_ledger_drift_is_flagged_by_gate_board_and_triage(scene):
    scene.lift_seal(promo_no="PRM-01")
    scene.pin_redo_start(ckpt_no="CKPT-01", redo_lsn=50)
    scene.apply_seal(promo_no="PRM-01")  # 基线重新冻结为试档 101，现行 50 -> 漂移

    board = scene.seal_board()
    edge = next(c for c in board["checkpoints"] if c["ckpt_no"] == "CKPT-01")
    assert edge["sealed"] is True
    assert edge["gate_code"] == scene.CODE_DENIED
    entry = next(e for e in board["seals"] if e.get("promo_no") == "PRM-01")
    assert entry["consistent"] is False

    from services.wal_gate import triage

    kinds = [(i["kind"], i["ref"], i["text"]) for i in triage()["items"]]
    assert any(k == "封印回退" and ref == "检查点钉" for k, ref, _ in kinds)
    assert any(k == "封印账实不符" and ref == "升正放行" for k, ref, _ in kinds)


# ---------------------------------------------------------------------------
# wal_gate 联板回归 + 兼容 shim
# ---------------------------------------------------------------------------

def test_wal_gate_board_carries_seal_board(scene):
    from services.wal_gate import board

    desk = board()
    assert desk["bundle_count"] == 7
    assert len(desk["bundles"]) == 7
    assert "seal_board" in desk
    assert desk["seal_board"]["summary"]["seal_active"] >= 1
    # 原有 promote_check 语义不被破坏：VER-01 仍因撕裂页阻塞。
    from services.wal_gate import promote_check

    blocked = promote_check("VER-01")
    assert blocked["promote_ok"] is False and "撕裂" in blocked["reason"]


def test_compat_shims_expose_same_gate(scene):
    from services import seal as seal_short
    from services import seal_gate

    assert seal_short.pin_redo_start is seal_svc.pin_redo_start
    assert seal_gate.seal_board is seal_svc.seal_board
    assert seal_short.lift_seal is seal_svc.lift_seal
    assert callable(seal_short.apply_seal) and callable(seal_short.start_replay)


# ---------------------------------------------------------------------------
# HTTP 层（framework-agnostic handle）+ 鉴权
# ---------------------------------------------------------------------------

def test_http_seal_routes_auth_denial_and_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("WALREPRO_DATA", str(tmp_path))
    import http_core

    http_core.boot()

    status, login, _ = _http("POST", "/api/login", {"username": "admin", "password": "admin123"})
    assert status == 200 and login["user"]["role"] == "dispatcher"
    admin = login["token"]
    admin_hdr = {"X-Walrepro-Token": admin}

    status, board, _ = _http("GET", "/api/seal/board", headers=admin_hdr)
    assert status == 200 and board["summary"]["seal_active"] >= 1

    status, _b, _ = _http("GET", "/api/seal/board")
    assert status == 401

    # 失败测甲走 HTTP：400 + 结构化拒因 + 现值不变。
    status, pin, _ = _http("POST", "/api/seal/pin",
                           {"ckpt_no": "CKPT-01", "redo_lsn": 90, "session_id": "http-jia"},
                           headers=admin_hdr)
    assert status == 400
    assert pin["ok"] is False and pin["code"] == "SEAL_ROLLBACK_DENIED"
    assert pin["current_redo_lsn"] == 101.0
    assert _scalar("SELECT redo_lsn FROM wal_checkpoint WHERE ckpt_no='CKPT-01'") == 101.0

    # 别名路径同样过闸。
    status, pin2, _ = _http("POST", "/api/checkpoints/pin-start",
                            {"id": 1, "redo_lsn": 102}, headers=admin_hdr)
    assert status == 200 and pin2["ok"] is True and pin2["current_redo_lsn"] == 102.0

    # 失败测乙走 HTTP 详情。
    status, detail, _ = _http("GET", "/api/seal/replay-detail?replay_no=RPL-01&redo_lsn=90",
                              headers=admin_hdr)
    assert status == 200 and detail["lamp"] == "灭" and detail["runnable"] is False

    # 拒绝开跑：400 且计数不涨。
    status, run_deny, _ = _http("POST", "/api/replays/run",
                                {"replay_no": "RPL-01", "redo_lsn": 70}, headers=admin_hdr)
    assert status == 400 and run_deny["ok"] is False and run_deny["run_count"] == 0
    assert _scalar("SELECT COUNT(*) FROM wal_replay_run") == 0

    # 合法开跑。
    status, run_ok, _ = _http("POST", "/api/replays/start",
                              {"replay_no": "RPL-01"}, headers=admin_hdr)
    assert status == 200 and run_ok["ok"] is True and run_ok["run_count"] == 1

    # 只读账号：可读、不可写。
    status, obs_login, _ = _http("POST", "/api/login", {"username": "observer", "password": "admin123"})
    assert status == 200 and obs_login["user"]["role"] == "observer"
    obs_hdr = {"X-Walrepro-Token": obs_login["token"]}
    status, _b, _ = _http("GET", "/api/seal/status?ref=CKPT-01", headers=obs_hdr)
    assert status == 200
    status, denied, _ = _http("POST", "/api/seal/lift", {"promo_no": "PRM-01"}, headers=obs_hdr)
    assert status == 403 and "只读" in denied["error"]
    status, denied, _ = _http("POST", "/api/seal/pin", {"ckpt_no": "CKPT-01", "redo_lsn": 103},
                             headers=obs_hdr)
    assert status == 403

    # 页面与脚本资源包含封印契约节点/端点（cookie 会话也能过页面守卫）。
    status, html, raw = _http("GET", "/checkpoints.html", cookies={"walrepro_session": admin})
    assert status == 200
    assert b"seal-pin-card" in raw and b"btn-pin-start" in raw and b"pin-seal-badge" in raw
    status, html2, raw2 = _http("GET", "/replays.html", cookies={"walrepro_session": admin})
    assert status == 200 and b"run-lamp" in raw2 and b"btn-run-replay" in raw2
    status, html3, raw3 = _http("GET", "/promotes.html", cookies={"walrepro_session": admin})
    assert status == 200 and b"seal-ledger" in raw3 and b"btn-apply-seal" in raw3
    status, js, raw_js = _http("GET", "/static/js/pages/checkpoints.js")
    assert status == 200 and b"/api/seal/pin" in raw_js and b"badgeHtml" in raw_js
    status, common, raw_common = _http("GET", "/static/js/common.js")
    assert status == 200 and b"rollback-badge" in raw_common and b"seal-badge" in raw_common


def test_frontend_assets_contract_on_disk():
    root = __import__("pathlib").Path(__file__).resolve().parents[1] / "frontend"
    cp_js = (root / "js/pages/checkpoints.js").read_text(encoding="utf-8")
    rp_js = (root / "js/pages/replays.js").read_text(encoding="utf-8")
    pm_js = (root / "js/pages/promotes.js").read_text(encoding="utf-8")
    common = (root / "js/common.js").read_text(encoding="utf-8")
    # 三页都走同一个封印事实板/闸口，而不是各自编造状态。
    assert "/api/seal/board" in cp_js and "/api/seal/pin" in cp_js
    assert "/api/seal/replay-detail" in rp_js and "/api/replays/run" in rp_js
    assert "/api/seal/apply" in pm_js and "/api/seal/lift" in pm_js
    # 徽章互斥在公共原语里强制：封印文案存在时不输出可回退。
    assert "if (sealText)" in common and 'data-badge="seal"' in common
    # 开跑灯由后端 lamp_on 驱动，不存在前端硬编码点亮。
    assert "lamp_on === true" in rp_js
