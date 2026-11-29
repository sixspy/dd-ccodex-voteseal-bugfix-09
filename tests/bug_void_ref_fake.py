"""BUGFIX-09 失败测乙（红）：投票页把作废快照当成仍可计票假绿。

复现夹具起笔：「投票中快照被 void 成功」。
选票算力归零口径：投票页必须跨表联查 power_snapshots 状态，
作废快照下的选票一律标记不可计票，新选票整笔拒写。
引用修锚：有 —— 本文件只证作废跳引用后的假绿，不并入其它议题。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bugfix09_fake.db"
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


def _voting_proposal_on_fresh_snapshot(client, h, tag: str) -> tuple[int, int]:
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-FAKE-{tag}", "council_id": 1, "block_label": f"blk-{tag}"},
    )
    sid = r.json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-FAKE-{tag}",
            "council_id": 1,
            "title": f"假绿复现 {tag}",
            "body": "投票中快照被 void 成功",
            "calldata_digest": f"cd-fake-{tag}",
        },
    )
    pid = r.json()["id"]
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 3600},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "voting"
    return sid, pid


def _force_void(client, sid: int) -> None:
    """模拟「投票中快照被 void 成功」的污染态（修复后该态无法经正式写口产生）。"""
    with dbmod.connect() as conn:
        conn.execute("UPDATE power_snapshots SET status='void' WHERE id=?", (sid,))
        conn.commit()
    assert client is not None


def test_cast_ballot_rejected_when_snapshot_void(client):
    """作废快照上的新选票必须整笔拒写，禁止继续计入算力。"""
    h = _auth(client)
    sid, pid = _voting_proposal_on_fresh_snapshot(client, h, str(int(time.time() * 1000)))

    # 污染前先投一张合法选票（固定该提案已存在的票）
    r = client.post(
        "/api/ballots",
        headers=h,
        json={
            "code": f"BAL-FK-{int(time.time()*1000)}",
            "proposal_id": pid,
            "voter": "0xAAA1",
            "choice": "yes",
        },
    )
    assert r.status_code == 200, r.text
    clean_power = r.json()["power"]
    assert clean_power > 0

    _force_void(client, sid)

    # 修复前：投票写口不查快照状态，选票照样 200 入账（假绿）
    r = client.post(
        "/api/ballots",
        headers=h,
        json={
            "code": f"BAL-FK-{int(time.time()*1000)}b",
            "proposal_id": pid,
            "voter": "0xBBB2",
            "choice": "no",
        },
    )
    assert r.status_code == 409, f"{ANCHOR} 作废快照必须拒写新选票，实际 {r.status_code}: {r.text}"

    # 败方零增：提案票面算力不得被污染选票抬高
    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["no_power"] == 0, f"{ANCHOR} 作废快照选票不得计入 no_power"
    assert prop["yes_power"] == clean_power, f"{ANCHOR} 既有票面不得被改写"


def test_ballot_list_flags_void_snapshot_not_fake_green(client):
    """投票页列表必须跨表联查快照状态，作废快照选票不得呈现可计票假绿。"""
    h = _auth(client)
    sid, pid = _voting_proposal_on_fresh_snapshot(client, h, str(int(time.time() * 1000)) + "l")
    r = client.post(
        "/api/ballots",
        headers=h,
        json={
            "code": f"BAL-FKL-{int(time.time()*1000)}",
            "proposal_id": pid,
            "voter": "0xCCC3",
            "choice": "yes",
        },
    )
    assert r.status_code == 200, r.text

    # 未污染时应为真绿：可计票
    rows = client.get("/api/ballots", headers=h, params={"proposal_id": pid}).json()
    mine = [x for x in rows if x["code"] == r.json()["code"]][0]
    assert mine["countable"] is True, f"{ANCHOR} 冻结快照选票应可计票"
    assert mine["snapshot_status"] == "frozen"

    _force_void(client, sid)

    # 修复前：列表不联查快照状态，返回裸 power，页面继续按可计票渲染（假绿）
    rows = client.get("/api/ballots", headers=h, params={"proposal_id": pid}).json()
    mine = [x for x in rows if x["code"] == r.json()["code"]][0]
    assert mine["snapshot_status"] == "void", f"{ANCHOR} 列表须回传快照状态"
    assert mine["countable"] is False, f"{ANCHOR} 作废快照选票必须标不可计票，禁止假绿"
    # 原始算力留档但明示不计票，而非悄悄清零毁证
    assert mine["power"] > 0
    assert mine["counted_power"] == 0, f"{ANCHOR} 作废快照计票算力必须归零"


def test_quorum_preview_excludes_void_snapshot_power(client):
    """测算页同样不得把作废快照当成有效票权基数。"""
    h = _auth(client)
    sid, pid = _voting_proposal_on_fresh_snapshot(client, h, str(int(time.time() * 1000)) + "q")
    _force_void(client, sid)
    r = client.get(f"/api/quorum/preview/{pid}", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["proposal"]["snapshot_id"] == sid
    assert body["snapshot_status"] == "void", f"{ANCHOR} 测算须披露快照作废"
    assert body["total_power"] == 0, f"{ANCHOR} 作废快照票权基数必须归零"
    assert body["quorum_reached"] is False, f"{ANCHOR} 作废快照不得判达法定人数（假绿）"
