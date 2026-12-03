"""ropeyard-15 · 争用失败测：并发清空释位令牌，败方占用不得半清且发运正式区同败。

两个独立连接在同一屏障后并发清空同一卷盘：
  - 令牌只许一方拿到；败方整笔失败、回滚干净；
  - 货位占用至多下降一次（一个卷盘只占一个位），禁止重复释放；
  - 正式发运区至多新增一笔，禁止重复发运；
  - 不得残留锁令牌。
"""
from __future__ import annotations

import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend import bay_svc, cutship_svc, locks_svc, reel_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402


def _race_once(db_path, reel_id: int, residual: float):
    base = bootstrap(db_path)
    before_occ = int(bay_svc.get_bay_by_code(base, "B-01")["occupied"])
    base_delta = {
        r["bay_code"]: int(r["delta"]) for r in bay_svc.reconcile_occupancy(base)
    }
    base.close()

    barrier = threading.Barrier(2)
    outcomes: dict[str, tuple[str, str]] = {}

    def worker(tag: str) -> None:
        c = connect(db_path)
        c.execute("PRAGMA busy_timeout=5000")
        try:
            barrier.wait()
            cutship_svc.create_formal(
                c, f"CUT-RACE-{tag}-{reel_id}", reel_id, residual, f"仓{tag}", f"actor{tag}"
            )
            c.commit()
            outcomes[tag] = ("ok", "")
        except RuleError as e:
            c.rollback()
            outcomes[tag] = ("rule_error", str(e))
        except Exception as e:  # pragma: no cover - 不允许出现非业务型崩溃
            c.rollback()
            outcomes[tag] = ("other_error", f"{type(e).__name__}: {e}")
        finally:
            c.close()

    t1 = threading.Thread(target=worker, args=("A",))
    t2 = threading.Thread(target=worker, args=("B",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    return before_occ, base_delta, outcomes


@pytest.mark.parametrize("round_no", [1, 2, 3])
def test_concurrent_clear_single_winner_no_half_clear(tmp_path, round_no):
    db_path = tmp_path / f"race_{round_no}.db"
    reel_id = 1
    residual = 2700.0  # 用独立库时 reel1 余长 2800，先在基线库取真实值
    base = bootstrap(db_path)
    residual = float(reel_svc.get_reel(base, reel_id)["residual_m"])
    before_occ = int(bay_svc.get_bay_by_code(base, "B-01")["occupied"])
    base.close()

    before_occ, _base_delta, outcomes = _race_once(db_path, reel_id, residual)
    statuses = sorted(v[0] for v in outcomes.values())

    # 令牌互斥：恰好一方成功，败方必须是业务型 RuleError，不允许双双成功或崩溃
    assert statuses == ["ok", "rule_error"], outcomes

    check = bootstrap(db_path)
    try:
        reel = reel_svc.get_reel(check, reel_id)
        bay = bay_svc.get_bay_by_code(check, "B-01")
        new_orders = check.execute(
            "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND order_code LIKE 'CUT-RACE-%'",
            (reel_id,),
        ).fetchone()["c"]
        leftover_locks = check.execute("SELECT COUNT(*) AS c FROM yard_locks").fetchone()["c"]

        # 胜方完整清空
        assert float(reel["residual_m"]) == 0.0
        assert reel["status"] == "已发运清空"
        assert reel["rack_bay"] == ""
        # 占用恰好下降一次：一个卷盘只占一个位，禁止重复释放
        assert int(bay["occupied"]) == before_occ - 1
        # 正式发运区只新增一笔，败方同败不得落正式区
        assert int(new_orders) == 1
        # 锁令牌不残留
        assert int(leftover_locks) == 0
    finally:
        check.close()


def test_loser_rollback_leaves_no_partial_writes(tmp_path):
    """败方即便先写了部分内容，也必须随失败整体回滚，账实不被污染。"""
    db_path = tmp_path / "race_loser.db"
    base = bootstrap(db_path)
    reel_id = 1
    residual = float(reel_svc.get_reel(base, reel_id)["residual_m"])
    before_occ = int(bay_svc.get_bay_by_code(base, "B-01")["occupied"])
    base.close()

    _, base_delta, outcomes = _race_once(db_path, reel_id, residual)
    assert sorted(v[0] for v in outcomes.values()) == ["ok", "rule_error"]

    check = bootstrap(db_path)
    try:
        # 账实核对：胜方恰做一次释位，B-01 账面与在架实数同步减一，
        # 其 delta 必须回到赛前基线（败方整笔回滚，未造成二次扣减/污染）。
        recon = {r["bay_code"]: r for r in bay_svc.reconcile_occupancy(check)}
        assert int(recon["B-01"]["delta"]) == base_delta["B-01"], recon["B-01"]
        # 占用没有被败方二次扣减
        assert int(bay_svc.get_bay_by_code(check, "B-01")["occupied"]) == before_occ - 1
    finally:
        check.close()
