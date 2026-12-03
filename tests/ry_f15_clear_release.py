"""ropeyard-15 · 失败测甲：清空正式发运与货位释放必须同一数据库事务双写。

夹具「余长清空但占用未减」：
  盯点 = 余长清零与占用未减错位；禁止只改货位角标。
本册钉死：
  1. 清空发运成功时，余长清零与货位占用下降必须同次可见；
  2. 双写中途失败时整笔回滚，正式发运与占用同败，不允许半清状态；
  3. 清空释位只有唯一写口，幂等且不得把占用扣成负数。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend import bay_svc, cutship_svc, locks_svc, reel_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402


@pytest.fixture()
def conn(tmp_path):
    c = bootstrap(tmp_path / "ry15_clear.db")
    yield c
    c.close()


def _snapshot(conn, reel_id=1, bay_code="B-01"):
    reel = reel_svc.get_reel(conn, reel_id)
    bay = bay_svc.get_bay_by_code(conn, bay_code)
    orders = conn.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()["c"]
    return {
        "residual": float(reel["residual_m"]),
        "status": reel["status"],
        "rack_bay": reel["rack_bay"],
        "occupied": int(bay["occupied"]),
        "formal_orders": int(orders),
        "locks": conn.execute("SELECT COUNT(*) AS c FROM yard_locks").fetchone()["c"],
    }


def test_formal_clear_releases_bay_in_same_transaction(conn):
    """独核15：清空与释位同次可见，清空后占用必须下降。"""
    before = _snapshot(conn)
    reel = reel_svc.get_reel(conn, 1)

    order = cutship_svc.create_formal(
        conn, "CUT-F15-CLEAR", 1, float(reel["residual_m"]), "收验仓", "foreman"
    )
    conn.commit()

    after = _snapshot(conn)
    assert int(order["is_shadow"]) == 0 and order["status"] == "正式"
    # 余长清零
    assert after["residual"] == 0.0
    assert after["status"] == "已发运清空"
    # 货位角标与占用同事务一起落库，不是只改角标
    assert after["rack_bay"] == ""
    assert after["occupied"] == before["occupied"] - 1
    # 只多了一笔正式发运
    assert after["formal_orders"] == before["formal_orders"] + 1
    # 锁必须释放干净
    assert after["locks"] == 0


def test_failed_formal_cut_rolls_back_both_writes_no_half_clear(conn):
    """失败测甲：双写中途失败，正式发运与占用同败，禁止半清。"""
    before = _snapshot(conn)
    reel = reel_svc.get_reel(conn, 1)

    # 先占一个单号，制造第二笔在写发运单时的唯一性失败
    cutship_svc.create_formal(conn, "CUT-F15-DUP", 1, 100.0, "仓", "foreman")
    conn.commit()
    mid = _snapshot(conn)
    assert mid["residual"] == before["residual"] - 100.0

    # 第二笔：米数合法（走得到写库），但复用单号 -> 在写发运单唯一键处失败。
    # 此刻余长/状态 UPDATE 已先执行，业务层必须统一抛 RuleError 并整笔回滚，
    # 不得让 sqlite3.IntegrityError 裸奔、也不得留下半清。
    with pytest.raises(RuleError):
        cutship_svc.create_formal(
            conn, "CUT-F15-DUP", 1, 50.0, "仓", "foreman"
        )

    # 关键：失败后连接上不得残留任何半成品写口
    after = _snapshot(conn)
    assert after["residual"] == mid["residual"], "余长被半清后未回滚"
    assert after["status"] == mid["status"]
    assert after["rack_bay"] == mid["rack_bay"], "货位角标被半改"
    assert after["occupied"] == mid["occupied"], "占用计数被半改"
    assert after["formal_orders"] == mid["formal_orders"], "失败发运不得落正式区"
    assert after["locks"] == 0, "失败后锁令牌残留"

    # 回滚后连接须仍可正常提交新工作，证明事务已干净终结
    cutship_svc.create_formal(conn, "CUT-F15-AFTER", 1, 50.0, "仓", "foreman")
    conn.commit()
    assert _snapshot(conn)["residual"] == mid["residual"] - 50.0


def test_clear_release_single_path_is_idempotent_and_floored_at_zero(conn):
    """清空释位唯一写口：幂等，不得重复扣减，不得扣成负数。"""
    assert hasattr(bay_svc, "release_for_cleared_reel"), "须提供清空释位唯一写口"
    before = bay_svc.get_bay_by_code(conn, "B-01")["occupied"]

    bay_svc.release_for_cleared_reel(conn, 1)  # 卷盘1在 B-01
    once = bay_svc.get_bay_by_code(conn, "B-01")["occupied"]
    assert once == before - 1
    assert reel_svc.get_reel(conn, 1)["rack_bay"] == ""

    # 卷盘已无货位，再调一次必须空转，禁止二次扣减
    again = bay_svc.release_for_cleared_reel(conn, 1)
    assert again is None
    assert bay_svc.get_bay_by_code(conn, "B-01")["occupied"] == once

    # 占用下限守卫：直接把占用压到 0 后，守卫式扣减不得穿底
    conn.execute("UPDATE rack_bays SET occupied=0 WHERE bay_code='B-02'")
    conn.execute("UPDATE reels SET rack_bay='B-02' WHERE id=2")
    conn.commit()
    bay_svc.release_for_cleared_reel(conn, 2)
    assert bay_svc.get_bay_by_code(conn, "B-02")["occupied"] == 0
