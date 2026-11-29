"""BUGFIX-09 争用失败测（红）：两路并发抢「引用作废互斥」不得双成。

并发双路命令：duel_void_skip_ref。
锁修点「引用作废互斥」：同快照的作废写口必须锁期内禁写、检查与写同一临界区；
互撞时败方零增（正式区不增任何状态/审计），合法抢入者才许正式落 void。
引用修锚：有 —— 只证作废跳引用的争用面，不并入冻会、同址双票。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bugfix09_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

ANCHOR = "引用修锚：有"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _auth(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _draft_snapshot(client, h, tag: str) -> int:
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-RACE-{tag}", "council_id": 1, "block_label": f"blk-{tag}"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _referenced_frozen_snapshot(client, h, tag: str) -> int:
    sid = _draft_snapshot(client, h, tag)
    assert client.post(f"/api/snapshots/{sid}/freeze", headers=h).status_code == 200
    prop = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-RACE-{tag}",
            "council_id": 1,
            "title": f"争用引用 {tag}",
            "body": "投票中快照被 void 成功",
            "calldata_digest": f"cd-race-{tag}",
        },
    ).json()
    r = client.post(
        f"/api/proposals/{prop['id']}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 3600},
    )
    assert r.status_code == 200
    return sid


def duel_void_skip_ref(client, sid: int) -> list[int]:
    """并发双路：两个不同持锁人同时作废同一快照，返回两路状态码。"""
    h_admin = _auth(client, "admin", "admin123")
    h_guardian = _auth(client, "guardian", "guardian123")
    barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[str] = []

    def _fire(headers: dict) -> None:
        try:
            barrier.wait()
            r = client.post(f"/api/snapshots/{sid}/void", headers=headers)
            results.append(r.status_code)
        except Exception as exc:  # pragma: no cover - 争用期不应抛异常
            errors.append(repr(exc))

    t1 = threading.Thread(target=_fire, args=(h_admin,))
    t2 = threading.Thread(target=_fire, args=(h_guardian,))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert not errors, f"{ANCHOR} 并发作废不应抛异常: {errors}"
    assert len(results) == 2, f"{ANCHOR} 双路必须都返回"
    return sorted(results)


def test_concurrent_void_mutual_exclusion_single_formal_write(client):
    """无引用草稿：双路并发作废，至多一路正式成功，败方正式区零增。"""
    h = _auth(client)
    sid = _draft_snapshot(client, h, str(int(time.time() * 1000)))
    lock_key = f"snapshot:{sid}:void"

    codes = duel_void_skip_ref(client, sid)

    # 修复前无锁：两路同读 draft 同写 void → [200, 200] 双成
    assert codes.count(200) == 1, f"{ANCHOR} 引用作废互斥：仅许一路正式成功，实际 {codes}"
    assert codes.count(409) == 1, f"{ANCHOR} 败方必须被互斥拒写，实际 {codes}"

    with dbmod.connect() as conn:
        status = conn.execute(
            "SELECT status FROM power_snapshots WHERE id=?", (sid,)
        ).fetchone()["status"]
        formal_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.void' "
            "AND target=(SELECT code FROM power_snapshots WHERE id=?)",
            (sid,),
        ).fetchone()["c"]
        shadow_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.void.shadow' "
            "AND target=(SELECT code FROM power_snapshots WHERE id=?)",
            (sid,),
        ).fetchone()["c"]
        locks_left = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?", (lock_key,)
        ).fetchone()["c"]
        shadow_rows = conn.execute(
            "SELECT COUNT(*) c FROM snapshot_void_drafts WHERE snapshot_id=?", (sid,)
        ).fetchone()["c"]

    assert status == "void", f"{ANCHOR} 正式区只允许一次作废落账"
    assert formal_audits == 1, f"{ANCHOR} 互撞时败方零增：正式审计只能有一条"
    assert locks_left == 0, f"{ANCHOR} 临界区结束后锁必须释放"
    # 败方走乙路径：仅一条影子作废草案，不碰正式区
    assert shadow_rows == 1, f"{ANCHOR} 败方只许落影子作废草案"
    assert shadow_audits == 1, f"{ANCHOR} 败方影子草案须留一条审计"


def test_concurrent_void_on_referenced_snapshot_both_rejected(client):
    """有引用快照：双路并发作废都必须拒写，正式快照保持 frozen。"""
    h = _auth(client)
    sid = _referenced_frozen_snapshot(client, h, str(int(time.time() * 1000)) + "r")

    codes = duel_void_skip_ref(client, sid)

    assert codes == [409, 409], f"{ANCHOR} 有引用作废必须双路拒写，实际 {codes}"
    with dbmod.connect() as conn:
        status = conn.execute(
            "SELECT status FROM power_snapshots WHERE id=?", (sid,)
        ).fetchone()["status"]
        formal_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.void' "
            "AND target=(SELECT code FROM power_snapshots WHERE id=?)",
            (sid,),
        ).fetchone()["c"]
        shadow_rows = conn.execute(
            "SELECT COUNT(*) c FROM snapshot_void_drafts WHERE snapshot_id=?", (sid,)
        ).fetchone()["c"]
        locks_left = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (f"snapshot:{sid}:void",),
        ).fetchone()["c"]
    assert status == "frozen", f"{ANCHOR} 有引用时正式快照零改"
    assert formal_audits == 0, f"{ANCHOR} 拒写不得留正式作废审计"
    assert shadow_rows == 0, f"{ANCHOR} 甲路径拒写不得落影子草案"
    assert locks_left == 0, f"{ANCHOR} 锁必须释放"
