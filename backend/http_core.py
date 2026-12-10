# -*- coding: utf-8 -*-
"""Framework-agnostic handlers for the WAL replay desk."""
from __future__ import annotations

import json
import os
from importlib import import_module
from pathlib import Path

from auth import ensure_users, login, user_of
from db import ensure_db
from seed import reconcile_opening_scene, seed_data
from session_util import COOKIE, current_user, require_login, require_write
from services.policy import policy_bundle
from services import GATE_MOD
from services import seal_svc

FRONTEND = Path(os.environ.get("LAB_FRONTEND") or str(Path(__file__).resolve().parents[1] / "frontend"))


def boot() -> None:
    ensure_users()
    ensure_db()
    seed_data()
    # 旧卷里的原始种子草稿行对账升级为“封印已落”的开场局面（幂等、只动未触碰行）。
    reconcile_opening_scene()
    # 把“升正主行已盖印”但还没有封印边的场景对账固化，三页同读。
    seal_svc.sync_seals()


def json_bytes(data, status: int = 200):
    return status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"


def html_bytes(name: str):
    path = FRONTEND / name
    if not path.is_file():
        return 404, "not found".encode("utf-8"), "text/plain"
    return 200, path.read_text(encoding="utf-8").encode("utf-8"), "text/html; charset=utf-8"


def static_bytes(rel: str):
    base = FRONTEND.resolve()
    target = (FRONTEND / rel).resolve()
    if not str(target).startswith(str(base)) or not target.is_file():
        return 404, b"not found", "text/plain"
    ctype = "application/octet-stream"
    if target.suffix == ".css":
        ctype = "text/css; charset=utf-8"
    elif target.suffix == ".js":
        ctype = "application/javascript; charset=utf-8"
    return 200, target.read_bytes(), ctype


def _expect_lsn(body: dict | None):
    raw = (body or {}).get("expect_lsn")
    if raw in (None, ""):
        return None, None
    try:
        return int(float(raw)), None
    except (TypeError, ValueError):
        return None, "期望日志号不是整数"


def _blobs_from_body(body: dict | None):
    from services.wal_core import decode_hex
    parts = (body or {}).get("segments")
    blobs = []
    if isinstance(parts, list) and parts:
        for item in parts:
            decoded = decode_hex(str(item))
            if decoded.get("status") != "成功":
                return None, decoded.get("reason") or "段十六进制无法解码"
            blobs.append(decoded["data"])
        return blobs, None
    decoded = decode_hex(str((body or {}).get("hex") or ""))
    if decoded.get("status") != "成功":
        return None, decoded.get("reason") or "十六进制无法解码"
    return [decoded["data"]], None


def _denied_status(result: dict) -> int:
    if result.get("ok"):
        return 200
    if result.get("code") in ("CHECKPOINT_NOT_FOUND", "REPLAY_NOT_FOUND", "PROMOTE_NOT_FOUND"):
        return 404
    return 400


def handle(method: str, path: str, body: dict | None, cookies: dict, headers: dict, path_params: dict | None = None):
    class Req:
        pass

    req = Req()
    req.cookies = cookies or {}
    req.headers = headers or {}
    req.json_body = body or {}
    req.query = {}
    if "?" in path:
        path, query = path.split("?", 1)
        for part in query.split("&"):
            if "=" in part:
                key, value = part.split("=", 1)
                req.query[key] = value

    def _user():
        return current_user(req)

    if method == "GET" and path == "/login":
        return html_bytes("login.html") + (None, None, None)
    if method == "GET" and path in ("/", ""):
        if not _user():
            return 302, b"", "text/plain", None, None, "/login"
        from services import FIRST_PAGE
        return html_bytes(FIRST_PAGE + ".html") + (None, None, None)
    if method == "GET" and path.endswith(".html"):
        if not _user():
            return 302, b"", "text/plain", None, None, "/login"
        return html_bytes(path.lstrip("/")) + (None, None, None)
    if method == "GET" and path.startswith("/static/"):
        return static_bytes(path[len("/static/"):]) + (None, None, None)
    if method == "POST" and path == "/api/login":
        token = login(str((body or {}).get("username") or ""), str((body or {}).get("password") or ""))
        if not token:
            return json_bytes({"error": "用户名或密码错误"}, 401) + (None, None, None)
        status, payload, ctype = json_bytes({"ok": True, "user": user_of(token), "token": token})
        return status, payload, ctype, (COOKIE, token), None, None
    if method == "POST" and path == "/api/logout":
        return json_bytes({"ok": True}) + (None, COOKIE, None)
    if method == "GET" and path == "/api/me":
        try:
            user = require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes({"user": user}) + (None, None, None)
    if method == "GET" and path == "/api/policy":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(policy_bundle()) + (None, None, None)

    gate = import_module("services." + GATE_MOD)
    if method == "GET" and path.startswith("/api/gate/snapshot"):
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.snapshot(req.query.get("ref") or "")) + (None, None, None)
    if method == "GET" and path == "/api/gate/triage":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.triage()) + (None, None, None)
    if method == "GET" and path == "/api/gate/board":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.board()) + (None, None, None)
    if method == "POST" and path == "/api/gate/promote-check":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(gate.promote_check(str((body or {}).get("verify_no") or ""))) + (None, None, None)

    # ------------------------------------------------------------------
    # 升正封印 · 回退闸：升正放行账册 / 检查点钉 / 崩溃重放 三页同读
    # ------------------------------------------------------------------
    if method == "GET" and path == "/api/seal/board":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        return json_bytes(seal_svc.seal_board()) + (None, None, None)
    if method == "GET" and path == "/api/seal/status":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        ref = (req.query.get("ref") or req.query.get("ckpt_no")
               or req.query.get("replay_no") or req.query.get("promo_no") or "")
        return json_bytes(seal_svc.seal_status(ref)) + (None, None, None)
    if method == "GET" and path in ("/api/seal/replay-detail", "/api/replays/detail"):
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        q = req.query
        view = seal_svc.replay_detail(
            ref=q.get("ref") or "",
            replay_no=q.get("replay_no") or "",
            ckpt_no=q.get("ckpt_no") or "",
            redo_lsn=q.get("redo_lsn") or None,
        )
        return json_bytes(view) + (None, None, None)
    if method == "POST" and path in (
        "/api/seal/pin", "/api/seal/pin-start",
        "/api/checkpoints/pin", "/api/checkpoints/pin-start",
    ):
        try:
            user = require_write(req)
        except PermissionError as exc:
            return json_bytes({"error": str(exc)}, 403) + (None, None, None)
        b = body or {}
        session_id = b.get("session_id") or (req.headers or {}).get("x-walrepro-session") or ""
        result = seal_svc.pin_redo_start(
            ref=b.get("ref"),
            redo_lsn=b.get("redo_lsn", b.get("start_lsn", b.get("new_redo_lsn", b.get("value")))),
            actor=user["username"],
            ckpt_no=b.get("ckpt_no") or b.get("checkpoint_no"),
            checkpoint_id=b.get("checkpoint_id") or b.get("id"),
            inst_code=b.get("inst_code"),
            session_id=session_id or None,
            reason=b.get("reason") or "",
        )
        return json_bytes(result, _denied_status(result)) + (None, None, None)
    if method == "POST" and path in ("/api/seal/apply", "/api/promotes/seal", "/api/promotes/apply-seal"):
        try:
            user = require_write(req)
        except PermissionError as exc:
            return json_bytes({"error": str(exc)}, 403) + (None, None, None)
        b = body or {}
        result = seal_svc.apply_seal(
            ref=b.get("ref"),
            actor=user["username"],
            promo_no=b.get("promo_no"),
            verify_no=b.get("verify_no"),
            ckpt_no=b.get("ckpt_no"),
            seal_mark=b.get("seal") or b.get("seal_mark") or seal_svc.SEAL_MARK_DEFAULT,
            reason=b.get("reason") or "升正放行，盖印落封",
        )
        return json_bytes(result, _denied_status(result)) + (None, None, None)
    if method == "POST" and path in ("/api/seal/lift", "/api/seal/release",
                                     "/api/promotes/lift-seal", "/api/promotes/unseal"):
        try:
            user = require_write(req)
        except PermissionError as exc:
            return json_bytes({"error": str(exc)}, 403) + (None, None, None)
        b = body or {}
        result = seal_svc.lift_seal(
            ref=b.get("ref"),
            actor=user["username"],
            seal_no=b.get("seal_no"),
            promo_no=b.get("promo_no"),
            inst_code=b.get("inst_code"),
            ckpt_no=b.get("ckpt_no"),
            reason=b.get("reason") or "热修窗口解除升正封印，允许重钉起点",
        )
        return json_bytes(result, 200) + (None, None, None)
    if method == "POST" and path in ("/api/replays/run", "/api/replays/start", "/api/seal/replay-run"):
        try:
            user = require_write(req)
        except PermissionError as exc:
            return json_bytes({"error": str(exc)}, 403) + (None, None, None)
        b = body or {}
        result = seal_svc.start_replay(
            ref=b.get("ref"),
            actor=user["username"],
            replay_no=b.get("replay_no"),
            ckpt_no=b.get("ckpt_no"),
            redo_lsn=b.get("redo_lsn"),
        )
        return json_bytes(result, _denied_status(result)) + (None, None, None)

    if method == "GET" and path == "/api/wal/layout":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        from services.wal_core import layout_notes
        return json_bytes({"notes": layout_notes()}) + (None, None, None)
    if path.startswith("/api/wal/") and method == "POST":
        try:
            require_login(req)
        except PermissionError:
            return json_bytes({"error": "未登录"}, 401) + (None, None, None)
        from services import wal_core
        action = path.rsplit("/", 1)[-1]
        if action in {"replay", "verify", "parse", "checkpoint", "torn"}:
            blobs, err = _blobs_from_body(body)
            if err:
                return json_bytes({"status": "失败", "reason": err}, 400) + (None, None, None)
            if action == "parse":
                result = wal_core.parse_segment_public(blobs[0])
            elif action == "checkpoint":
                result = wal_core.checkpoint_view(blobs[0])
            elif action == "torn":
                result = wal_core.torn_view(blobs[0])
            elif action == "replay":
                result = wal_core.replay_segments(blobs)
            else:
                expect, expect_err = _expect_lsn(body)
                if expect_err:
                    return json_bytes({"status": "失败", "reason": expect_err}, 400) + (None, None, None)
                result = wal_core.replay_and_verify(blobs, expect)
            return json_bytes(result) + (None, None, None)
        return json_bytes({"error": "未知预写动作"}, 404) + (None, None, None)

    from services import API_MAP
    for slug, mod_name in API_MAP.items():
        base = "/api/" + slug
        if path == base and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return json_bytes({"error": "未登录"}, 401) + (None, None, None)
            svc = import_module("services." + mod_name)
            return json_bytes({"items": svc.list_items()}) + (None, None, None)
        if path == base + "/summary" and method == "GET":
            try:
                require_login(req)
            except PermissionError:
                return json_bytes({"error": "未登录"}, 401) + (None, None, None)
            svc = import_module("services." + mod_name)
            return json_bytes(svc.summarize()) + (None, None, None)
        if path == base and method == "POST":
            try:
                user = require_write(req)
            except PermissionError as exc:
                return json_bytes({"error": str(exc)}, 403) + (None, None, None)
            svc = import_module("services." + mod_name)
            try:
                item = svc.create_item(body or {}, user["username"])
            except ValueError as exc:
                return json_bytes({"error": str(exc)}, 400) + (None, None, None)
            return json_bytes({"item": item}) + (None, None, None)
        if path.startswith(base + "/") and path.endswith("/status") and method == "POST":
            try:
                user = require_write(req)
            except PermissionError as exc:
                return json_bytes({"error": str(exc)}, 403) + (None, None, None)
            parts = path.strip("/").split("/")
            try:
                item_id = int(parts[2])
            except (IndexError, ValueError):
                return json_bytes({"error": "bad id"}, 400) + (None, None, None)
            svc = import_module("services." + mod_name)
            try:
                item = svc.update_status(item_id, str((body or {}).get("status") or ""), user["username"])
            except ValueError as exc:
                return json_bytes({"error": str(exc)}, 400) + (None, None, None)
            return json_bytes({"item": item}) + (None, None, None)
    return 404, b"not found", "text/plain", None, None, None
