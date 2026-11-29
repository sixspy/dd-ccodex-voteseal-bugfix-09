"""BUGFIX-09 甲路径失败测（红）：有引用仍 void 则整笔拒写，正式快照零改。

复现夹具起笔：「投票中快照被 void 成功」。
引用修锚：有引用作废必须拒写（引用修锚：有）。
本文件只核「作废跳引用」证据，不并入冻会、同址双票等其它议题。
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

dbmod.DB_PATH = ROOT / "data" / "test_bugfix09_red.db"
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


def _make_voting_proposal(client, h, tag: str) -> tuple[int, int, str]:
    """造一具「投票中且引用该快照」的提案，返回 (snapshot_id, proposal_id, code)。"""
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-RED-{tag}", "council_id": 1, "block_label": f"blk-{tag}"},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    r = client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "frozen"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-RED-{tag}",
            "council_id": 1,
            "title": f"引用中的提案 {tag}",
            "body": "投票中快照被 void 成功 复现夹具",
            "calldata_digest": f"cd-red-{tag}",
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 3600},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "voting"
    return sid, pid, f"PROP-RED-{tag}"


def test_void_referenced_snapshot_rejected_and_formal_zero_change(client):
    """甲路径：提案处于投票中并引用快照时，void 必须整笔拒写。"""
    h = _auth(client)
    sid, pid, pcode = _make_voting_proposal(client, h, str(int(time.time() * 1000)))

    before = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert before["status"] == "frozen"
    assert before["total_power"] > 0

    # 引用修锚：有 —— 被投票中提案引用的快照，作废必须 409 拒写
    r = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert r.status_code == 409, f"{ANCHOR} 期望拒写，实际 {r.status_code}: {r.text}"

    after = client.get(f"/api/snapshots/{sid}", headers=h).json()
    # 正式快照零改：状态仍是 frozen，算力不塌
    assert after["status"] == "frozen", f"{ANCHOR} 正式快照被改写"
    assert after["total_power"] == before["total_power"]
    assert after["frozen_at"] == before["frozen_at"]

    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["status"] == "voting", f"{ANCHOR} 引用提案被波及"
    assert prop["snapshot_id"] == sid

    # 甲路径不得落影子作废草案：拒写就是整笔不落任何作废痕迹
    with dbmod.connect() as conn:
        shadow = conn.execute(
            "SELECT COUNT(*) c FROM snapshot_void_drafts WHERE snapshot_id=?", (sid,)
        ).fetchone()["c"]
        audit_hits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.void.shadow' AND target=?",
            (before["code"],),
        ).fetchone()["c"]
    assert shadow == 0, f"{ANCHOR} 甲路径拒写不得产生影子作废草案"
    assert audit_hits == 0, f"{ANCHOR} 甲路径拒写不得记影子作废审计"

    # 锁期内禁写：拒写后不得遗留争用锁
    with dbmod.connect() as conn:
        locks = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (f"snapshot:{sid}:void",),
        ).fetchone()["c"]
    assert locks == 0, f"{ANCHOR} 拒写后锁必须释放"


def test_illegal_void_only_shadow_draft_keeps_formal_untouched(client):
    """乙路径：非法 void（对已 void 快照再作废）只落影子作废草案，正式快照零改。"""
    h = _auth(client)
    tag = str(int(time.time() * 1000)) + "s"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-SHD-{tag}", "council_id": 1, "block_label": f"blk-{tag}"},
    )
    sid = r.json()["id"]
    # 无引用草稿，首次作废合法，正式落 void
    r = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "void"
    formal_code = r.json()["code"]

    # 第二次作废属非法 void：只许落影子作废草案，正式快照零改
    r = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert r.status_code == 409, f"{ANCHOR} 非法 void 必须拒绝正式写"

    formal = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert formal["status"] == "void", f"{ANCHOR} 正式快照零改"
    assert formal["total_power"] == 0.0 or formal["total_power"] >= 0

    with dbmod.connect() as conn:
        shadow_rows = conn.execute(
            "SELECT * FROM snapshot_void_drafts WHERE snapshot_id=? ORDER BY id", (sid,)
        ).fetchall()
        shadow_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.void.shadow' AND target=?",
            (formal_code,),
        ).fetchone()["c"]
        formal_void_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.void' AND target=?",
            (formal_code,),
        ).fetchone()["c"]
    assert len(shadow_rows) == 1, f"{ANCHOR} 非法 void 必须且只能落一条影子作废草案"
    assert shadow_rows[0]["snapshot_id"] == sid
    assert shadow_rows[0]["status_after_attempt"] == "void"
    assert shadow_audit == 1, f"{ANCHOR} 影子草案须留审计痕"
    assert formal_void_audit == 1, f"{ANCHOR} 正式 void 仅首笔，乙路径不得再改正式区"


def test_legit_unreferenced_void_still_formal(client):
    """无引用草稿快照作废仍走正式写，证明拦截只针对「有引用」。"""
    h = _auth(client)
    tag = str(int(time.time() * 1000)) + "u"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-FREE-{tag}", "council_id": 1, "block_label": f"blk-{tag}"},
    )
    sid = r.json()["id"]
    r = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "void", f"{ANCHOR} 无引用作废应正式落 void"
    with dbmod.connect() as conn:
        shadow = conn.execute(
            "SELECT COUNT(*) c FROM snapshot_void_drafts WHERE snapshot_id=?", (sid,)
        ).fetchone()["c"]
    assert shadow == 0, f"{ANCHOR} 合法正式作废不得落影子草案"
