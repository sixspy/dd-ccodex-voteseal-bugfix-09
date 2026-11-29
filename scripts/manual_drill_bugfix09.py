"""BUGFIX-09 端到端手工演练（独立临时库，python -I 运行）。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path("/workspace")
sys.path.insert(0, str(ROOT / "backend"))

import db as dbmod  # noqa: E402

_tmp = Path(tempfile.mkdtemp(prefix="voteseal09_")) / "e2e.db"
dbmod.DB_PATH = _tmp
dbmod.init_db()

from fastapi.testclient import TestClient  # noqa: E402
from app import app  # noqa: E402

c = TestClient(app)


def login(u, p):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


h = login("admin", "admin123")

# 1) 起草→冻结→提案引用→公示投票
snap = c.post("/api/snapshots", headers=h, json={
    "code": "SNAP-E2E-1", "council_id": 1, "block_label": "blk-e2e"
}).json()
sid = snap["id"]
assert c.post(f"/api/snapshots/{sid}/freeze", headers=h).json()["status"] == "frozen"
prop = c.post("/api/proposals", headers=h, json={
    "code": "PROP-E2E-1", "council_id": 1, "title": "E2E", "body": "x",
    "calldata_digest": "cd-e2e",
}).json()
pid = prop["id"]
r = c.post(f"/api/proposals/{pid}/publish", headers=h,
           json={"snapshot_id": sid, "voting_secs": 3600})
assert r.json()["status"] == "voting"
print("1) 提案公示投票并引用快照", sid)

# 2) 甲路径：有引用 void 必须 409，正式快照零改
r = c.post(f"/api/snapshots/{sid}/void", headers=h)
assert r.status_code == 409, r.text
detail = c.get(f"/api/snapshots/{sid}", headers=h).json()
assert detail["status"] == "frozen"
assert detail["active_references"][0]["code"] == "PROP-E2E-1"
print("2) 有引用作废被拒写：", r.json()["detail"])

# 3) 投票正常（frozen 快照），选票可计票
r = c.post("/api/ballots", headers=h, json={
    "code": "BAL-E2E-1", "proposal_id": pid, "voter": "0xAAA1", "choice": "yes"})
assert r.status_code == 200 and r.json()["power"] == 1200
rows = c.get("/api/ballots", headers=h, params={"proposal_id": pid}).json()
assert rows[0]["countable"] is True and rows[0]["counted_power"] == 1200
print("3) 冻结快照选票可计票，power=1200")

# 4) 模拟污染态（仅用于验证假绿防线；正式写口已无法产生该态）
with dbmod.connect() as conn:
    conn.execute("UPDATE power_snapshots SET status='void' WHERE id=?", (sid,))
    conn.commit()
r = c.post("/api/ballots", headers=h, json={
    "code": "BAL-E2E-2", "proposal_id": pid, "voter": "0xBBB2", "choice": "no"})
assert r.status_code == 409
rows = c.get("/api/ballots", headers=h, params={"proposal_id": pid}).json()
assert rows[0]["countable"] is False and rows[0]["counted_power"] == 0
prop_after = c.get(f"/api/proposals/{pid}", headers=h).json()
assert prop_after["no_power"] == 0 and prop_after["yes_power"] == 1200
prev = c.get(f"/api/quorum/preview/{pid}", headers=h).json()
assert prev["snapshot_status"] == "void" and prev["total_power"] == 0
assert prev["quorum_reached"] is False
print("4) 作废快照：新票拒写、旧票标不可计票、测算基数归零，无假绿")

# 5) 乙路径：对「无引用的已 void 快照」再作废 → 只落影子草案
#    注：第 4 步的污染快照仍被提案引用，按引用修锚必须先走甲路径拒写，不混入乙路径
s3 = c.post("/api/snapshots", headers=h, json={
    "code": "SNAP-E2E-3", "council_id": 1, "block_label": "blk-e2e-3"}).json()
r = c.post(f"/api/snapshots/{s3['id']}/void", headers=h)
assert r.status_code == 200 and r.json()["status"] == "void"
r = c.post(f"/api/snapshots/{s3['id']}/void", headers=h)
assert r.status_code == 409 and "非法作废" in r.json()["detail"]
detail = c.get(f"/api/snapshots/{s3['id']}", headers=h).json()
assert detail["status"] == "void"
assert len(detail["void_drafts"]) == 1
assert detail["void_drafts"][0]["status_after_attempt"] == "void"
# 被引用的污染快照再作废仍走甲路径：整笔拒写、零影子
r = c.post(f"/api/snapshots/{sid}/void", headers=h)
assert r.status_code == 409 and "引用" in r.json()["detail"]
ref_detail = c.get(f"/api/snapshots/{sid}", headers=h).json()
assert ref_detail["void_drafts"] == []
print("5) 非法 void 仅落影子作废草案（乙），有引用仍整笔拒写（甲），两路径不混用")

# 6) 无引用新草稿：合法正式作废，且不产生影子
s2 = c.post("/api/snapshots", headers=h, json={
    "code": "SNAP-E2E-2", "council_id": 1, "block_label": "blk-e2e-2"}).json()
r = c.post(f"/api/snapshots/{s2['id']}/void", headers=h)
assert r.status_code == 200 and r.json()["status"] == "void"
assert c.get(f"/api/snapshots/{s2['id']}", headers=h).json()["void_drafts"] == []
print("6) 无引用草稿合法正式作废")

# 7) 总览与时间线
dash = c.get("/api/dashboard", headers=h).json()
assert dash["void_snapshots"] >= 2 and dash["void_drafts"] == 1
tl = c.get("/api/history/timeline", headers=h).json()
actions = {x["action"] for x in tl}
assert "snapshot.void.shadow" in actions and "snapshot.void" in actions
print("7) 总览/时间线披露作废与影子草案")

# 8) 锁无残留
with dbmod.connect() as conn:
    n = conn.execute("SELECT COUNT(*) c FROM resource_locks").fetchone()["c"]
assert n == 0, f"锁残留: {n}"
print("8) 争用锁全部释放，败方零增")

print("\nE2E ALL GREEN:", _tmp)
