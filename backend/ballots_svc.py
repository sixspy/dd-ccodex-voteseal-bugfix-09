"""投票。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_proposal_status

router = APIRouter(prefix="/api/ballots", tags=["ballots"])


class BallotIn(BaseModel):
    code: str
    proposal_id: int
    voter: str
    choice: str = Field(pattern="^(yes|no|abstain)$")
    note: str = ""


def _ballot_rows_sql(where: str) -> str:
    # 跨表联查 power_snapshots：作废快照下的选票须明示不可计票，禁止假绿
    return (
        "SELECT b.*, ps.status AS snapshot_status, "
        "CASE WHEN ps.status='frozen' THEN 1 ELSE 0 END AS countable, "
        "CASE WHEN ps.status='frozen' THEN b.power ELSE 0 END AS counted_power "
        "FROM ballots b "
        "JOIN proposals p ON p.id=b.proposal_id "
        "LEFT JOIN power_snapshots ps ON ps.id=p.snapshot_id "
        + where
    )


@router.get("")
def list_ballots(proposal_id: int | None = None, user=Depends(current_user)):
    with connect() as conn:
        if proposal_id:
            rows = conn.execute(
                _ballot_rows_sql("WHERE b.proposal_id=? ORDER BY b.id"), (proposal_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                _ballot_rows_sql("ORDER BY b.id DESC LIMIT 200")
            ).fetchall()
        data = rows_to_list(rows)
        for item in data:
            item["countable"] = bool(item.get("countable"))
        return data


@router.post("")
def cast_ballot(body: BallotIn, user=Depends(require_roles("admin", "delegate"))):
    key = f"proposal-vote:{body.proposal_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "cast-ballot"):
            raise HTTPException(409, "同提案投票争用中")
        try:
            prop = conn.execute("SELECT * FROM proposals WHERE id=?", (body.proposal_id,)).fetchone()
            assert_proposal_status(prop, "voting")
            if prop["voting_ends_at"] and time.time() > prop["voting_ends_at"]:
                raise HTTPException(409, "投票已截止")
            # 跨表联查票权快照：作废快照禁止再计票（选票算力归零防线）
            snap = conn.execute(
                "SELECT * FROM power_snapshots WHERE id=?", (prop["snapshot_id"],)
            ).fetchone()
            if snap is None or snap["status"] != "frozen":
                cur_status = snap["status"] if snap else "missing"
                raise HTTPException(409, f"票权快照已作废（{cur_status}），禁止计票")
            if conn.execute(
                "SELECT 1 FROM ballots WHERE proposal_id=? AND voter=?",
                (body.proposal_id, body.voter),
            ).fetchone():
                raise HTTPException(409, "该地址已投票")
            row = conn.execute(
                "SELECT * FROM snapshot_rows WHERE snapshot_id=? AND address=?",
                (prop["snapshot_id"], body.voter),
            ).fetchone()
            if not row or row["power"] <= 0:
                raise HTTPException(409, "快照中无投票权")
            power = float(row["power"])
            conn.execute(
                "INSERT INTO ballots(code,proposal_id,voter,choice,power,created_at,note) "
                "VALUES(?,?,?,?,?,?,?)",
                (body.code, body.proposal_id, body.voter, body.choice, power, time.time(), body.note),
            )
            col = {"yes": "yes_power", "no": "no_power", "abstain": "abstain_power"}[body.choice]
            conn.execute(f"UPDATE proposals SET {col}={col}+? WHERE id=?", (power, body.proposal_id))
            audit(conn, user["username"], "ballot.cast", body.code, f"{body.choice}:{power}")
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM ballots WHERE code=?", (body.code,)).fetchone())
