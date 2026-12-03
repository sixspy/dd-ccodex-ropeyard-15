"""ropeyard-15 · 失败测乙：影子匣零改写 + 卷盘仓页禁止把未释位映成已腾空假绿。

路径乙口径：
  清空先沉影子释放匣，正式占用升正前冻结不动、零改写；
  确认后原子扣占用并落发运。
卷盘仓页口径：
  货位「已腾空」绿只能来自账实核对（占用计数=在架卷盘实数）；
  未释位（占用虚高/账实不符）必须映成红，禁止假绿。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend import bay_svc, cutship_svc, reel_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402


@pytest.fixture()
def conn(tmp_path):
    c = bootstrap(tmp_path / "ry15_mirage.db")
    yield c
    c.close()


def test_shadow_order_freezes_occupancy_with_zero_formal_rewrite(conn):
    """影子释放匣：写入影子单期间余长、状态、货位、占用全部冻结不动。"""
    reel_id = 3  # REEL-2403-A，余长2700，在 B-01，有正式特级检定
    before_reel = reel_svc.get_reel(conn, reel_id)
    before_bay = bay_svc.get_bay_by_code(conn, "B-01")

    shadow = cutship_svc.create_shadow(
        conn, "CUT-F15-SH", reel_id, float(before_reel["residual_m"]), "影子仓", "foreman"
    )
    conn.commit()

    assert int(shadow["is_shadow"]) == 1 and shadow["status"] == "影子"
    frozen_reel = reel_svc.get_reel(conn, reel_id)
    frozen_bay = bay_svc.get_bay_by_code(conn, "B-01")
    # 正式占用与卷盘正式字段零改写
    assert float(frozen_reel["residual_m"]) == float(before_reel["residual_m"])
    assert frozen_reel["status"] == before_reel["status"]
    assert frozen_reel["rack_bay"] == before_reel["rack_bay"]
    assert int(frozen_bay["occupied"]) == int(before_bay["occupied"])


def test_promote_clears_and_releases_atomically(conn):
    """升正确认：原子扣占用并落正式发运，清空与释位同次可见。"""
    reel_id = 3
    before_occ = bay_svc.get_bay_by_code(conn, "B-01")["occupied"]
    shadow = cutship_svc.create_shadow(
        conn, "CUT-F15-SHP", reel_id, 2700.0, "影子仓", "foreman"
    )
    conn.commit()

    promoted = cutship_svc.promote_shadow(conn, shadow["id"], "foreman")
    conn.commit()

    assert int(promoted["is_shadow"]) == 0 and promoted["status"] == "正式"
    reel = reel_svc.get_reel(conn, reel_id)
    bay = bay_svc.get_bay_by_code(conn, "B-01")
    assert float(reel["residual_m"]) == 0.0
    assert reel["status"] == "已发运清空"
    assert reel["rack_bay"] == ""
    assert int(bay["occupied"]) == before_occ - 1


def test_failed_promote_leaves_shadow_box_and_occupancy_untouched(conn):
    """升正失败：影子匣保留，正式占用与发运区不得出现半清。"""
    reel_id = 3
    before_reel = reel_svc.get_reel(conn, reel_id)
    before_occ = bay_svc.get_bay_by_code(conn, "B-01")["occupied"]
    shadow = cutship_svc.create_shadow(
        conn, "CUT-F15-SHF", reel_id, 2700.0, "影子仓", "foreman"
    )
    conn.commit()

    # 升正一个不存在的单号必须整笔拒绝
    with pytest.raises(RuleError):
        cutship_svc.promote_shadow(conn, shadow["id"] + 9999, "foreman")

    reel = reel_svc.get_reel(conn, reel_id)
    bay = bay_svc.get_bay_by_code(conn, "B-01")
    assert float(reel["residual_m"]) == float(before_reel["residual_m"])
    assert reel["rack_bay"] == before_reel["rack_bay"]
    assert int(bay["occupied"]) == before_occ
    still_shadow = cutship_svc.get_order(conn, shadow["id"])
    assert int(still_shadow["is_shadow"]) == 1


def test_reconcile_flags_unreleased_bay_as_red_not_green(conn):
    """失败测乙：卷盘仓页把「未释位」映成已腾空是假绿，对账须判红。"""
    assert hasattr(bay_svc, "reconcile_occupancy"), "须提供释位对账函数"
    # 先把目标货位 B-01 校平到账实相符，隔离种子历史偏差，专测本枪事故
    base = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(conn)}
    conn.execute(
        "UPDATE rack_bays SET occupied=? WHERE bay_code='B-01'",
        (base["B-01"]["resident_reels"],),
    )
    conn.commit()
    flat = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(conn)}
    assert flat["B-01"]["ok"] is True

    # 制造事故态：卷盘1清空并摘牌，但货位占用未减（余长清零 vs 占用未减错位）
    conn.execute("UPDATE reels SET residual_m=0, status='已发运清空', rack_bay='' WHERE id=1")
    stuck = bay_svc.get_bay_by_code(conn, "B-01")["occupied"]  # 占用故意维持原值
    conn.commit()

    recon_after = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(conn)}
    bad = recon_after["B-01"]
    assert bad["ok"] is False, "占用虚高（未释位）不得判绿"
    assert int(bad["occupied"]) == stuck
    # 摘牌后在架实数恰比账面少 1，正是「清空未释位」的指纹
    assert int(bad["delta"]) == 1
    assert int(bad["resident_reels"]) == stuck - 1
    assert bay_svc.reconcile_all_green(conn) is False


def test_reconcile_green_only_when_counts_match_real_residents(conn):
    """真绿：走唯一写口真实释位后，目标货位账实相符亮绿、占用恰好减一。"""
    target = "B-02"  # 种子基线即账实相符（occ=0、无在架物）的货位
    # 校平 B-01 到账实相符，隔离种子历史偏差，专测「真实释位 => 真绿」
    before = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(conn)}
    assert before[target]["ok"] is True
    conn.execute(
        "UPDATE rack_bays SET occupied=? WHERE bay_code='B-01'",
        (before["B-01"]["resident_reels"],),
    )
    conn.commit()
    flat = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(conn)}
    assert flat["B-01"]["ok"] is True
    b01_occ_before = int(flat["B-01"]["occupied"])

    # 走唯一写口做一次真实清空释位（卷盘1原在 B-01）
    conn.execute("UPDATE reels SET residual_m=0, status='已发运清空' WHERE id=1")
    conn.commit()
    bay_svc.release_for_cleared_reel(conn, 1)
    conn.commit()

    after = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(conn)}
    released_bay = after["B-01"]
    # 占用恰好下降一次
    assert int(released_bay["occupied"]) == b01_occ_before - 1
    # 卷盘摘牌与占用释放同事务，账实依旧相符 => honest green，不是假绿
    assert int(released_bay["delta"]) == 0
    assert released_bay["ok"] is True
    assert int(released_bay["occupied"]) == int(released_bay["resident_reels"])
    # 原本就相符的货位依旧绿，没有被写口误伤
    assert after[target]["ok"] is True
