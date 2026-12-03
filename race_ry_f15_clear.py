#!/usr/bin/env python3
"""ropeyard-15 · 并发双请求脚本 race_ry_f15_clear。

两个独立连接在同一屏障后并发清空同一卷盘，验收口径：
  1. 清空释位令牌只许一方拿到，败方业务拒绝且整笔回滚；
  2. 货位占用至多下降一次（一个卷盘只占一个位），禁止重复释放/穿底；
  3. 正式发运区至多新增一笔，败方同败不落正式区；
  4. 账实核对全绿、无锁令牌残留。

用法（隔离临时库，不污染母仓）：
  python3 race_ry_f15_clear.py
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from backend import bay_svc, cutship_svc, reel_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402

REEL_ID = 1


def main() -> int:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ry15_race_")) / "race.db"
    base = bootstrap(tmp)
    residual = float(reel_svc.get_reel(base, REEL_ID)["residual_m"])
    before_occ = int(bay_svc.get_bay_by_code(base, "B-01")["occupied"])
    base_delta = {
        r["bay_code"]: int(r["delta"]) for r in bay_svc.reconcile_occupancy(base)
    }
    base.close()

    barrier = threading.Barrier(2)
    outcomes: dict[str, tuple[str, str]] = {}

    def worker(tag: str) -> None:
        c = connect(tmp)
        c.execute("PRAGMA busy_timeout=5000")
        try:
            barrier.wait()
            cutship_svc.create_formal(
                c, f"CUT-RACE-SCRIPT-{tag}", REEL_ID, residual, f"仓{tag}", f"actor{tag}"
            )
            c.commit()
            outcomes[tag] = ("ok", "")
        except RuleError as e:
            c.rollback()
            outcomes[tag] = ("rule_error", str(e))
        except Exception as e:  # pragma: no cover
            c.rollback()
            outcomes[tag] = ("other_error", f"{type(e).__name__}: {e}")
        finally:
            c.close()

    threads = [threading.Thread(target=worker, args=(t,)) for t in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check = bootstrap(tmp)
    reel = reel_svc.get_reel(check, REEL_ID)
    occ_after = int(bay_svc.get_bay_by_code(check, "B-01")["occupied"])
    new_orders = check.execute(
        "SELECT COUNT(*) AS c FROM cut_orders WHERE reel_id=? AND order_code LIKE 'CUT-RACE-SCRIPT-%'",
        (REEL_ID,),
    ).fetchone()["c"]
    leftover_locks = check.execute("SELECT COUNT(*) AS c FROM yard_locks").fetchone()["c"]
    recon = bay_svc.reconcile_occupancy(check) if hasattr(bay_svc, "reconcile_occupancy") else []
    recon_by = {r["bay_code"]: r for r in recon}
    check.close()

    print("== race_ry_f15_clear 现场 ==")
    for tag in sorted(outcomes):
        print(f"请求 {tag}: {outcomes[tag][0]} {outcomes[tag][1]}")
    print(f"卷盘终态: residual={reel['residual_m']} status={reel['status']} rack_bay={reel['rack_bay']!r}")
    print(f"货位占用: {before_occ} -> {occ_after}（期望 {before_occ - 1}）")
    print(f"新增正式发运单: {new_orders}（期望 1）")
    print(f"残留锁令牌: {leftover_locks}（期望 0）")
    print("账实核对:", [(r['bay_code'], r['ok'], r['delta']) for r in recon])

    statuses = sorted(v[0] for v in outcomes.values())
    # B-01 的账实 delta 须回到赛前基线：胜方一次释位、败方零污染
    b01_delta_ok = int(recon_by.get("B-01", {}).get("delta", 99)) == base_delta["B-01"]
    ok = (
        statuses == ["ok", "rule_error"]
        and float(reel["residual_m"]) == 0.0
        and reel["rack_bay"] == ""
        and occ_after == before_occ - 1
        and int(new_orders) == 1
        and int(leftover_locks) == 0
        and b01_delta_ok
    )
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
