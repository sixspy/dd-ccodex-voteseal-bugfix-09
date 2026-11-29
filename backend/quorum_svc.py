"""法定人数与通过线测算。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from auth import current_user
from db import connect, row_to_dict
from policies import quorum_ok

router = APIRouter(prefix="/api/quorum", tags=["quorum"])


@router.get("/preview/{proposal_id}")
def preview(proposal_id: int, user=Depends(current_user)):
    """按当前票面与议事会阈值预估是否达法定人数 / 是否通过。"""
    with connect() as conn:
        prop = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        if not prop:
            raise HTTPException(404, "提案不存在")
        council = conn.execute(
            "SELECT * FROM councils WHERE id=?", (prop["council_id"],)
        ).fetchone()
        if not council:
            raise HTTPException(404, "议事会不存在")
        total = 0.0
        snapshot_status = None
        if prop["snapshot_id"]:
            snap = conn.execute(
                "SELECT * FROM power_snapshots WHERE id=?", (prop["snapshot_id"],)
            ).fetchone()
            if snap is not None:
                snapshot_status = snap["status"]
                # 作废快照票权归零，禁止按历史总算力判达法定人数（假绿防线）
                total = float(snap["total_power"]) if snap["status"] == "frozen" else 0.0
        yes = float(prop["yes_power"])
        no = float(prop["no_power"])
        abstain = float(prop["abstain_power"])
        cast = yes + no + abstain
        reached, passed = quorum_ok(
            yes, no, abstain, total, council["quorum_bps"], council["pass_bps"]
        )
        return {
            "proposal": row_to_dict(prop),
            "council": {
                "id": council["id"],
                "code": council["code"],
                "quorum_bps": council["quorum_bps"],
                "pass_bps": council["pass_bps"],
            },
            "snapshot_status": snapshot_status,
            "total_power": total,
            "cast_power": cast,
            "turnout_bps": int((cast / total) * 10000) if total > 0 else 0,
            "yes_share_bps": int((yes / cast) * 10000) if cast > 0 else 0,
            "quorum_reached": reached,
            "would_pass": passed,
            "gap_to_quorum": max(0.0, total * council["quorum_bps"] / 10000 - cast),
            "gap_to_pass": max(0.0, cast * council["pass_bps"] / 10000 - yes) if cast else None,
        }


@router.get("/council/{council_id}/matrix")
def council_matrix(council_id: int, user=Depends(current_user)):
    """议事会下各提案的法定人数矩阵，供治理页对照。"""
    with connect() as conn:
        council = conn.execute("SELECT * FROM councils WHERE id=?", (council_id,)).fetchone()
        if not council:
            raise HTTPException(404, "议事会不存在")
        props = conn.execute(
            "SELECT * FROM proposals WHERE council_id=? ORDER BY id DESC",
            (council_id,),
        ).fetchall()
        out = []
        for prop in props:
            total = 0.0
            snapshot_status = None
            if prop["snapshot_id"]:
                snap = conn.execute(
                    "SELECT status, total_power FROM power_snapshots WHERE id=?",
                    (prop["snapshot_id"],),
                ).fetchone()
                if snap is not None:
                    snapshot_status = snap["status"]
                    total = float(snap["total_power"]) if snap["status"] == "frozen" else 0.0
            reached, passed = quorum_ok(
                prop["yes_power"],
                prop["no_power"],
                prop["abstain_power"],
                total,
                council["quorum_bps"],
                council["pass_bps"],
            )
            out.append(
                {
                    "proposal_id": prop["id"],
                    "code": prop["code"],
                    "status": prop["status"],
                    "snapshot_status": snapshot_status,
                    "yes_power": prop["yes_power"],
                    "no_power": prop["no_power"],
                    "abstain_power": prop["abstain_power"],
                    "total_power": total,
                    "quorum_reached": reached,
                    "would_pass": passed,
                }
            )
        return {
            "council_id": council_id,
            "council_code": council["code"],
            "quorum_bps": council["quorum_bps"],
            "pass_bps": council["pass_bps"],
            "items": out,
        }
