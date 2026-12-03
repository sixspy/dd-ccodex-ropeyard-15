"""线架货位。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend import audit_svc
from backend.db import row_dict, rows_dict
from backend.rules import RuleError, bay_has_room


def list_bays(conn: sqlite3.Connection) -> list[dict]:
    return rows_dict(conn.execute("SELECT * FROM rack_bays ORDER BY bay_code").fetchall())


def get_bay_by_code(conn: sqlite3.Connection, bay_code: str) -> dict | None:
    return row_dict(
        conn.execute("SELECT * FROM rack_bays WHERE bay_code=?", (bay_code,)).fetchone()
    )


def occupy_one(conn: sqlite3.Connection, bay_code: str) -> dict:
    bay = get_bay_by_code(conn, bay_code)
    bay_has_room(bay)
    conn.execute(
        "UPDATE rack_bays SET occupied=occupied+1 WHERE bay_code=?",
        (bay_code,),
    )
    return get_bay_by_code(conn, bay_code)  # type: ignore[return-value]


def release_one(conn: sqlite3.Connection, bay_code: str) -> dict | None:
    """挪位/换架释放（非清空场景）：占用计数减一，下限零。"""
    bay = get_bay_by_code(conn, bay_code)
    if not bay:
        return None
    occ = max(0, int(bay["occupied"]) - 1)
    conn.execute("UPDATE rack_bays SET occupied=? WHERE bay_code=?", (occ, bay_code))
    return get_bay_by_code(conn, bay_code)


def release_for_cleared_reel(
    conn: sqlite3.Connection, reel_id: int, actor: str = "system"
) -> dict | None:
    """ropeyard-15 唯一清空释位写口：发运清空卷盘时同事务释放货位占用。

    口径：
      - 卷盘已无货位则空转返回 None，保证幂等，禁止重复扣减；
      - 占用计数以零为下限，绝不穿底成负；
      - 同事务内把 reels.rack_bay 摘空，角标与占用一次双写，不允许只改角标；
      - 同事务落一条 bay_release 审计，清空释位在操作审计页可追溯。
    本口由裁切发运服务在清空手（正式/影子升正同一路径）内调用，禁止第三路写口。
    """
    reel = row_dict(
        conn.execute("SELECT * FROM reels WHERE id=?", (reel_id,)).fetchone()
    )
    if not reel:
        return None
    bay_code = reel.get("rack_bay") or ""
    if not bay_code:
        return None
    bay = get_bay_by_code(conn, bay_code)
    if not bay:
        # 货位记录缺失：只摘角标，不动任何计数，避免脏扣
        conn.execute("UPDATE reels SET rack_bay='' WHERE id=?", (reel_id,))
        return None
    occ = max(0, int(bay["occupied"]) - 1)
    conn.execute(
        "UPDATE rack_bays SET occupied=? WHERE bay_code=?", (occ, bay_code)
    )
    conn.execute("UPDATE reels SET rack_bay='' WHERE id=?", (reel_id,))
    audit_svc.write(
        conn,
        actor,
        "bay_release",
        reel["reel_code"],
        f"bay={bay_code} occupied={int(bay['occupied'])}->{occ} reason=clear_ship",
    )
    return get_bay_by_code(conn, bay_code)


def reconcile_occupancy(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """账实核对：逐货位比对占用计数与在架实数（卷盘 + 纱锭合计）。

    一个货位同时容纳卷盘(reels)与纱锭(yarn_spools)，账面 occupied 必须等于
    两类在架物实数之和。ok 仅当完全相等；占用虚高（清空未释位）或穿底都判红。
    卷盘仓页的「已腾空」绿只能取信于此，禁止按角标自说自话。
    """
    bays = list_bays(conn)

    def _resident(table: str) -> dict[str, int]:
        rows = conn.execute(
            f"SELECT rack_bay, COUNT(*) AS n FROM {table} "
            "WHERE rack_bay IS NOT NULL AND rack_bay<>'' GROUP BY rack_bay"
        ).fetchall()
        return {r["rack_bay"]: int(r["n"]) for r in rows}

    reels_by_bay = _resident("reels")
    spools_by_bay = _resident("yarn_spools")
    out: list[dict[str, Any]] = []
    for bay in bays:
        code = bay["bay_code"]
        occupied = int(bay["occupied"])
        reel_n = reels_by_bay.get(code, 0)
        spool_n = spools_by_bay.get(code, 0)
        real = reel_n + spool_n
        out.append(
            {
                "bay_code": code,
                "zone": bay["zone"],
                "capacity": int(bay["capacity"]),
                "occupied": occupied,
                "resident_reels": real,
                "reel_count": reel_n,
                "spool_count": spool_n,
                "delta": occupied - real,
                "ok": occupied == real,
            }
        )
    return out


def reconcile_all_green(conn: sqlite3.Connection) -> bool:
    """总闸：所有货位账实相符才允许整体亮绿。"""
    return all(r["ok"] for r in reconcile_occupancy(conn))


def create_bay(
    conn: sqlite3.Connection,
    bay_code: str,
    zone: str,
    capacity: int,
    note: str = "",
) -> dict:
    if capacity <= 0:
        raise RuleError("容量无效")
    try:
        conn.execute(
            "INSERT INTO rack_bays(bay_code,zone,capacity,occupied,note) VALUES(?,?,?,?,?)",
            (bay_code.strip(), zone.strip(), int(capacity), 0, note or ""),
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("货位号已存在") from e
    return get_bay_by_code(conn, bay_code)  # type: ignore[return-value]


def zone_summary(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT zone, COUNT(*) AS bays, SUM(capacity) AS cap, SUM(occupied) AS occ "
        "FROM rack_bays GROUP BY zone ORDER BY zone"
    ).fetchall()
    return rows_dict(rows)
