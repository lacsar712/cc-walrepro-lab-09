# -*- coding: utf-8 -*-
from __future__ import annotations

from pathlib import Path

from auth import ensure_users
from db import connect, ensure_db, now_iso

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def ensure_fixtures() -> dict[str, int]:
    from services.wal_core import write_fixture_set
    return write_fixture_set(FIXTURES)


def seed_data() -> None:
    ensure_users()
    ensure_db()
    sizes = ensure_fixtures()
    with connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM db_instance").fetchone()["c"]
        if count:
            return
        ts = now_iso()
        conn.execute(
            "INSERT INTO db_instance(inst_code, engine_name, page_bytes, wal_dir, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["ORD-01", "heap", 64.0, "/var/lib/wal/ord", "在册", "seed-orders", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO db_instance(inst_code, engine_name, page_bytes, wal_dir, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["ORD-02", "heap", 64.0, "/var/lib/wal/ord2", "草稿", "seed-standby", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_segment(seg_no, inst_code, start_lsn, byte_len, fixture_path, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ["SEG-01", "ORD-01", 100.0, float(sizes["consistent.bin"]), str(FIXTURES / "consistent.bin"), "已装载", "seed-consistent", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_segment(seg_no, inst_code, start_lsn, byte_len, fixture_path, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ["SEG-TORN", "ORD-01", 10.0, float(sizes["torn.bin"]), str(FIXTURES / "torn.bin"), "撕裂", "seed-torn", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_segment(seg_no, inst_code, start_lsn, byte_len, fixture_path, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ["SEG-TRUNC", "ORD-01", 1.0, float(sizes["truncated.bin"]), str(FIXTURES / "truncated.bin"), "截断", "seed-trunc", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_segment(seg_no, inst_code, start_lsn, byte_len, fixture_path, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ["SEG-CRC", "ORD-02", 1.0, float(sizes["bad_crc.bin"]), str(FIXTURES / "bad_crc.bin"), "校验坏", "seed-crc", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_checkpoint(ckpt_no, seg_no, redo_lsn, fuzzy_flag, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["CKPT-01", "SEG-01", 101.0, "模糊", "已钉", "seed-redo-101", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_checkpoint(ckpt_no, seg_no, redo_lsn, fuzzy_flag, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["CKPT-FAR", "SEG-01", 9999.0, "锐利", "阻塞", "seed-beyond", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO torn_page(torn_no, seg_no, page_no, half_gap, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["TORN-07", "SEG-TORN", 7.0, 27.0, "撕裂", "seed-half-gap", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO torn_page(torn_no, seg_no, page_no, half_gap, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["TORN-01", "SEG-01", 1.0, 0.0, "完好", "seed-even-halves", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO crash_replay(replay_no, ckpt_no, applied, skipped, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["RPL-01", "CKPT-01", 3.0, 8.0, "已重放", "seed-applied-3", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO crash_replay(replay_no, ckpt_no, applied, skipped, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["RPL-02", "CKPT-FAR", 0.0, 0.0, "阻塞", "seed-blocked", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO replay_verify(verify_no, replay_no, expect_lsn, got_lsn, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["VER-01", "RPL-01", 109.0, 109.0, "通过", "seed-match", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO replay_verify(verify_no, replay_no, expect_lsn, got_lsn, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["VER-02", "RPL-02", 200.0, 0.0, "未过", "seed-mismatch", "seeder", ts, ts],
        )
        # 任务 walrepro-09 的开场局面：升正放行账册里封印已经落下，
        # CKPT-01 的重做起点基线钉在 101（consistent.bin 首个检查点 redo_lsn）。
        conn.execute(
            "INSERT INTO wal_promote(promo_no, verify_no, signer, seal, status, note, actor, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ["PRM-01", "VER-01", "值班员", "升正封印", "已升正", "seed-sealed-on-promote", "seeder", ts, ts],
        )
        conn.execute(
            "INSERT INTO wal_seal(seal_no, inst_code, promo_no, verify_no, replay_no, ckpt_no, seg_no, baseline_redo_lsn, seal_mark, state, reason, actor, created_at, sealed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ["SEAL-PRM-01-SEED", "ORD-01", "PRM-01", "VER-01", "RPL-01", "CKPT-01", "SEG-01", 101.0,
             "升正封印", "封印中",
             "升正放行已落印：封印在押期间，CKPT-01 重做起点不准回退到基线 LSN 101 之下",
             "seeder", ts, ts],
        )
        conn.commit()


def reconcile_opening_scene() -> None:
    """把旧版种子库的原始 PRM-01 草稿行幂等升级为 walrepro-09 的封印开场局面。

    只处理“仍是原始未盖印种子行、且库中从未发生过封印/钉起点/重放运行活动”的情况；
    评测或值班自建过的场景一律不动，避免覆盖。
    """
    ensure_users()
    ensure_db()
    with connect() as conn:
        row = conn.execute(
            "SELECT id, status, seal FROM wal_promote WHERE promo_no='PRM-01'"
        ).fetchone()
        if row is None:
            return
        if str(row["status"] or "") == "已升正" and str(row["seal"] or "") not in ("未盖印", "", "NONE"):
            return
        if conn.execute("SELECT COUNT(*) AS c FROM wal_seal").fetchone()["c"]:
            return
        if conn.execute("SELECT COUNT(*) AS c FROM wal_pin_attempt").fetchone()["c"]:
            return
        if conn.execute("SELECT COUNT(*) AS c FROM wal_replay_run").fetchone()["c"]:
            return
        ts = now_iso()
        conn.execute(
            "UPDATE wal_promote SET status='已升正', seal='升正封印', "
            "note=COALESCE(note,'') || ' | walrepro-09 开场对账盖印', updated_at=? WHERE id=?",
            (ts, int(row["id"])),
        )
        if not conn.execute(
            "SELECT COUNT(*) AS c FROM wal_seal WHERE seal_no='SEAL-PRM-01-SEED'"
        ).fetchone()["c"]:
            conn.execute(
                "INSERT INTO wal_seal(seal_no, inst_code, promo_no, verify_no, replay_no, ckpt_no, seg_no, baseline_redo_lsn, seal_mark, state, reason, actor, created_at, sealed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ["SEAL-PRM-01-SEED", "ORD-01", "PRM-01", "VER-01", "RPL-01", "CKPT-01", "SEG-01", 101.0,
                 "升正封印", "封印中",
                 "旧版种子库开场对账：升正放行已落印，CKPT-01 重做起点基线冻结 LSN 101",
                 "reconcile", ts, ts],
            )
        conn.commit()
