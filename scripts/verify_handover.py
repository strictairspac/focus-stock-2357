#!/usr/bin/env python3
"""交班退片率查询的端到端验证脚本（只依赖标准库 + app 包）。

验证四件事并打印证据：
1. 精确退片率与升降幅度（Fraction，不报零）；
2. 回执重试幂等（含 8 线程并发同键），不重复计数；
3. 回执与出单并发时报告始终来自同一快照、无数据库错误；确认后重查计入该单；
4. 流式查询的额外峰值内存 <= 8 MiB（tracemalloc 峰值 + 子进程 RSS 增量）。

用法：python3 scripts/verify_handover.py
"""

from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
import tempfile
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.errors import Conflict  # noqa: E402
from app.handover import (  # noqa: E402
    MEMORY_LIMIT_BYTES,
    HandoverLedger,
    report_from_jsonl,
)

EXAMPLE = ROOT / "examples" / "handover-ledger.jsonl"
failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(name)


def section(title: str) -> None:
    print(f"\n===== {title} =====")


def verify_numbers() -> dict:
    section("1. 精确退片率（题述事实：旧20000/1片，新20001/2片，在途1片）")
    report = report_from_jsonl(EXAMPLE)
    d = report["delta_confirmed"]
    d2 = report["delta_after_pending_receipt"]
    print("旧率            :", report["kits"]["old"]["return_rate_confirmed"])
    print("新率(已确认2片) :", report["kits"]["new"]["return_rate_confirmed"])
    print("升幅(回执前)    :", d["percentage_points"], d["basis_points"],
          "相对", d["relative_change_percent"], "精确差", d["absolute_change_fraction"])
    print("新率(回执后3片) :", report["kits"]["new"]["return_rate_if_pending_confirmed"])
    print("升幅(回执后)    :", d2["percentage_points"], d2["basis_points"],
          "相对", d2["relative_change_percent"], "精确差", d2["absolute_change_fraction"])
    check("回执前新版退回件数=2", report["headline"]["new_version_returned_pieces_confirmed"] == 2)
    check("含在途回执新版件数=3", report["headline"]["new_version_returned_pieces_with_pending"] == 3)
    check("回执前升幅精确分数", d["absolute_change_fraction"] == "19999/400020000")
    check("回执前升幅=+0.00499950pp", d["percentage_points"] == "+0.00499950 pp")
    check("回执后升幅精确分数", d2["absolute_change_fraction"] == "13333/133340000")
    check("回执后升幅=+0.00999925pp", d2["percentage_points"] == "+0.00999925 pp")
    check("两口径方向均为上升",
          d["direction"] == "up" and d2["direction"] == "up")
    check("台账内重试已去重1次",
          report["integrity"]["duplicate_receipt_deliveries_deduped"] == 1)
    return report


def verify_idempotency_and_read_after_confirm() -> None:
    section("2. SQLite 回执幂等 / 并发重试 / 确认后重查")
    with tempfile.TemporaryDirectory(prefix="ho-verify-") as tmp:
        db = Path(tmp) / "handover.sqlite3"
        ledger = HandoverLedger(db)
        ledger.seed()
        before = ledger.report()
        check("确认前新版计数=2且在途1",
              before["kits"]["new"]["confirmed_return_pieces"] == 2
              and before["kits"]["new"]["pending_return_pieces"] == 1)

        workers = 8
        gate = Barrier(workers)
        outcomes: list[dict] = []
        lock = threading.Lock()

        def confirm(_: int) -> None:
            gate.wait(timeout=10)
            result = ledger.confirm_receipt("RCP-NEW-02", "RET-NEW-02", 1)
            with lock:
                outcomes.append(result)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(confirm, range(workers)))
        recorded = [r for r in outcomes if r["recorded"]]
        check("8 并发同键仅 1 次落账", len(recorded) == 1, f"recorded={len(recorded)}")
        check("8 次投递 attempts 恰为 1..8",
              sorted(r["attempts"] for r in outcomes) == list(range(1, workers + 1)))
        after = ledger.report()
        check("确认后重查计入该单：新版=3件",
              after["kits"]["new"]["confirmed_return_pieces"] == 3,
              f"pieces={after['kits']['new']['confirmed_return_pieces']}")
        check("确认后在途清零", after["kits"]["new"]["pending_return_pieces"] == 0)
        check("并发重试去重事件=7",
              after["integrity"]["duplicate_receipt_deliveries_deduped"] == 7)

        try:
            ledger.confirm_receipt("RCP-NEW-02", "RET-NEW-02", 2)
            check("同键不同内容报 Conflict", False)
        except Conflict:
            check("同键不同内容报 Conflict", True)


def verify_concurrent_snapshot() -> None:
    section("3. 回执与出单并发：快照一致、无 busy 错误")
    with tempfile.TemporaryDirectory(prefix="ho-conc-") as tmp:
        db = Path(tmp) / "handover.sqlite3"
        ledger = HandoverLedger(db)
        ledger.seed()
        stop = threading.Event()
        errors: list[Exception] = []
        reports: list[dict] = []
        rlock = threading.Lock()

        def writer() -> None:
            i = 0
            while not stop.is_set():
                try:
                    oid = f"RET-CONC-{i:06d}"
                    ledger.create_order(oid, "new", 1)
                    ledger.confirm_receipt(f"RCP-CONC-{i:06d}", oid, 1)
                    i += 1
                except Exception as error:  # noqa: BLE001
                    errors.append(error)
                    return

        def reader() -> None:
            while not stop.is_set():
                try:
                    report = ledger.report()
                    with rlock:
                        reports.append(report)
                except Exception as error:  # noqa: BLE001
                    errors.append(error)
                    return

        threads = [threading.Thread(target=writer)] + [
            threading.Thread(target=reader) for _ in range(4)]
        for thread in threads:
            thread.start()
        threading.Event().wait(2.0)
        stop.set()
        for thread in threads:
            thread.join(timeout=15)
        check("并发期间无异常（含 database is busy）", not errors,
              "; ".join(repr(e) for e in errors[:3]))
        check("读到多份快照报告", len(reports) > 20, f"reports={len(reports)}")
        consistent = all(
            kit["confirmed_return_pieces"]
            == sum(o["pieces"] for o in kit["confirmed_orders"])
            for report in reports for kit in report["kits"].values())
        check("每份快照内部件数与订单逐项一致", consistent)
        final = ledger.report()
        stress = len([o for o in final["kits"]["new"]["confirmed_orders"]
                      if o["order_id"].startswith("RET-CONC-")])
        check("并发写入全部落账且最终计数精确",
              final["kits"]["new"]["confirmed_return_pieces"] == 2 + stress
              and final["kits"]["new"]["pending_return_pieces"] == 1,
              f"stress={stress}, new={final['kits']['new']['confirmed_return_pieces']}")


def verify_memory() -> None:
    section("4. 流式查询额外峰值内存 <= 8 MiB")
    with tempfile.TemporaryDirectory(prefix="ho-mem-") as tmp:
        big = Path(tmp) / "large.jsonl"
        rows = 400_000
        with big.open("w", encoding="utf-8") as handle:
            handle.write(EXAMPLE.read_text(encoding="utf-8"))
            for i in range(rows):
                if i % 2 == 0:
                    handle.write(
                        '{"event":"receipt_confirmed","receipt_key":"RCP-RET-NEW-01",'
                        f'"order_id":"RET-NEW-01","pieces":2,"i":{i}}}\n')
                else:
                    handle.write(f'{{"event":"noise","i":{i},"pad":"{"z" * 48}"}}\n')
        size_mib = big.stat().st_size / 1024 / 1024
        print(f"大台账: {rows} 行 +  canonical 8 行, 文件 {size_mib:.1f} MiB")

        tracemalloc.start()
        report = report_from_jsonl(big)
        _, peak_py = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        check("tracemalloc 峰值 < 8 MiB", peak_py < MEMORY_LIMIT_BYTES,
              f"peak={peak_py / 1024 / 1024:.3f} MiB")
        check("大台账结果仍精确（新=2，重试去重）",
              report["kits"]["new"]["confirmed_return_pieces"] == 2
              and report["integrity"]["duplicate_receipt_deliveries_deduped"] >= rows // 2)

        env = dict(os.environ, PYTHONPATH=str(ROOT))
        driver_query = (
            "import resource,sys; from app.handover import report_from_jsonl; "
            "r=report_from_jsonl(sys.argv[1]); "
            "print('MAXRSS_KB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss); "
            "print('NEW', r['headline']['new_version_returned_pieces_confirmed'])"
        )
        driver_base = (
            "import resource; import app.handover; "
            "print('MAXRSS_KB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)"
        )
        q = subprocess.run([sys.executable, "-c", driver_query, str(big)],
                          cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
        b = subprocess.run([sys.executable, "-c", driver_base],
                           cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
        if q.returncode != 0 or b.returncode != 0:
            check("RSS 子进程测量可运行", False, q.stderr or b.stderr)
            return
        q_rss = int([ln for ln in q.stdout.splitlines() if ln.startswith("MAXRSS_KB")][0].split()[1])
        b_rss = int([ln for ln in b.stdout.splitlines() if ln.startswith("MAXRSS_KB")][0].split()[1])
        delta_kib = q_rss - b_rss
        print(f"子进程峰值 RSS: 查询 {q_rss/1024:.2f} MiB / 同导入基线 {b_rss/1024:.2f} MiB "
              f"/ 增量 {delta_kib/1024:.3f} MiB")
        check("查询额外 RSS 增量 < 8 MiB", delta_kib < 8 * 1024,
              f"delta={delta_kib/1024:.3f} MiB")


def main() -> int:
    verify_numbers()
    verify_idempotency_and_read_after_confirm()
    verify_concurrent_snapshot()
    verify_memory()
    print("\n===== 总结 =====")
    if failures:
        print(f"存在 {len(failures)} 项失败: {failures}")
        return 1
    print("全部验证通过：数值精确、重试幂等、快照一致、确认可见、内存 <= 8 MiB。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
