"""投票权快照。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_council_active, assert_snapshot_status

router = APIRouter(prefix="/api/snapshots", tags=["snapshots"])


class SnapshotIn(BaseModel):
    code: str
    council_id: int
    block_label: str
    note: str = ""


def _referenced_by_active_proposal(conn, snapshot_id: int):
    """跨表联查：被非 draft/cancelled 提案引用即视为占用，作废写口必须拒入。"""
    return conn.execute(
        "SELECT code FROM proposals "
        "WHERE snapshot_id=? AND status NOT IN ('draft','cancelled') "
        "ORDER BY id LIMIT 1",
        (snapshot_id,),
    ).fetchone()


def _record_void_shadow(conn, snapshot_id: int, snapshot_code: str, actor: str, reason: str) -> None:
    """乙路径：非法 void 只落影子作废草案，正式快照零改。"""
    row = conn.execute(
        "SELECT status FROM power_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()
    status_after = row["status"] if row else "missing"
    conn.execute(
        "INSERT INTO snapshot_void_drafts"
        "(snapshot_id,snapshot_code,actor,reason,status_after_attempt,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (snapshot_id, snapshot_code, actor, reason, status_after, time.time()),
    )
    audit(conn, actor, "snapshot.void.shadow", snapshot_code, reason)


@router.get("")
def list_snapshots(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM power_snapshots ORDER BY id DESC").fetchall())


@router.get("/{snapshot_id}")
def get_snapshot(snapshot_id: int, user=Depends(current_user)):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        if not snap:
            raise HTTPException(404, "快照不存在")
        rows = rows_to_list(
            conn.execute(
                "SELECT * FROM snapshot_rows WHERE snapshot_id=? ORDER BY power DESC",
                (snapshot_id,),
            ).fetchall()
        )
        # 影子作废草案随正式快照一并披露，便于审计页核对「正式零改」
        shadows = rows_to_list(
            conn.execute(
                "SELECT * FROM snapshot_void_drafts WHERE snapshot_id=? ORDER BY id",
                (snapshot_id,),
            ).fetchall()
        )
        refs = rows_to_list(
            conn.execute(
                "SELECT id, code, status FROM proposals "
                "WHERE snapshot_id=? AND status NOT IN ('draft','cancelled') ORDER BY id",
                (snapshot_id,),
            ).fetchall()
        )
        data = row_to_dict(snap)
        data["rows"] = rows
        data["void_drafts"] = shadows
        data["active_references"] = refs
        return data


@router.post("")
def create_draft(body: SnapshotIn, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        council = conn.execute("SELECT * FROM councils WHERE id=?", (body.council_id,)).fetchone()
        assert_council_active(council)
        if conn.execute("SELECT 1 FROM power_snapshots WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "快照编号已存在")
        cur = conn.execute(
            "INSERT INTO power_snapshots(code,council_id,block_label,status,total_power,created_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (body.code, body.council_id, body.block_label, "draft", 0, time.time(), body.note),
        )
        sid = cur.lastrowid
        total = 0.0
        for d in conn.execute("SELECT * FROM delegates WHERE status='active'").fetchall():
            conn.execute(
                "INSERT INTO snapshot_rows(snapshot_id,address,power) VALUES(?,?,?)",
                (sid, d["address"], d["voting_power"]),
            )
            total += float(d["voting_power"])
        conn.execute("UPDATE power_snapshots SET total_power=? WHERE id=?", (total, sid))
        audit(conn, user["username"], "snapshot.draft", body.code, body.block_label)
        conn.commit()
        return get_snapshot(sid, user)


@router.post("/{snapshot_id}/freeze")
def freeze_snapshot(snapshot_id: int, user=Depends(require_roles("admin"))):
    key = f"snapshot:{snapshot_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "freeze-snapshot"):
            raise HTTPException(409, "快照争用中")
        try:
            snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            assert_snapshot_status(snap, "draft")
            # 正式路径：同事务冻结
            conn.execute(
                "UPDATE power_snapshots SET status='frozen', frozen_at=? WHERE id=?",
                (time.time(), snapshot_id),
            )
            audit(conn, user["username"], "snapshot.freeze", snap["code"], "正式冻结")
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_snapshot(snapshot_id, user)


@router.post("/{snapshot_id}/void")
def void_snapshot(snapshot_id: int, user=Depends(require_roles("admin", "guardian"))):
    # 引用作废互斥：检查与写同处一个锁临界区，锁期内禁写，互撞败方零增
    key = f"snapshot:{snapshot_id}:void"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "void-snapshot"):
            raise HTTPException(409, "快照作废争用中")
        try:
            snap = conn.execute(
                "SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)
            ).fetchone()
            if snap is None:
                raise HTTPException(404, "快照不存在")
            # 跨表联查提案引用（引用修锚：有引用作废必须拒写）
            used = _referenced_by_active_proposal(conn, snapshot_id)
            if used:
                # 甲路径：有引用仍 void → 整笔拒写，正式快照零改，不落影子草案
                raise HTTPException(
                    409,
                    f"快照已被提案 {used['code']} 引用，禁止作废（票权要求引用检查）",
                )
            if snap["status"] not in ("draft", "frozen"):
                # 乙路径：非法 void（如对已 void 快照再作废）只落影子作废草案
                reason = f"非法作废请求：当前状态={snap['status']}"
                _record_void_shadow(conn, snapshot_id, snap["code"], user["username"], reason)
                conn.commit()
                raise HTTPException(409, reason)
            # 无引用合法作废：同事务正式落 void
            conn.execute(
                "UPDATE power_snapshots SET status='void' WHERE id=?", (snapshot_id,)
            )
            audit(conn, user["username"], "snapshot.void", snap["code"], "作废快照")
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_snapshot(snapshot_id, user)


@router.get("/{snapshot_id}/void-drafts")
def list_void_drafts(snapshot_id: int, user=Depends(current_user)):
    with connect() as conn:
        snap = conn.execute(
            "SELECT 1 FROM power_snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
        if not snap:
            raise HTTPException(404, "快照不存在")
        return rows_to_list(
            conn.execute(
                "SELECT * FROM snapshot_void_drafts WHERE snapshot_id=? ORDER BY id",
                (snapshot_id,),
            ).fetchall()
        )
