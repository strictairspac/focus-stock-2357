import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from app.cli import main as cli_main
from app.errors import Conflict
from app.handover import (
    MEMORY_LIMIT_BYTES,
    HandoverLedger,
    report_from_jsonl,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_LEDGER = ROOT / "examples" / "handover-ledger.jsonl"


class HandoverArithmeticTests(unittest.TestCase):
    def test_canonical_ledger_reports_exact_nonzero_delta(self):
        report = report_from_jsonl(EXAMPLE_LEDGER)
        old = report["kits"]["old"]
        new = report["kits"]["new"]
        self.assertEqual(old["issued_sheets"], 20_000)
        self.assertTrue(old["has_manifest"])
        self.assertEqual(new["issued_sheets"], 20_001)
        # 交班时点：旧单退 1 片、新单退 2 片，新版另有 1 片在途回执。
        self.assertEqual(old["confirmed_return_pieces"], 1)
        self.assertEqual(new["confirmed_return_pieces"], 2)
        self.assertEqual([o["order_id"] for o in new["confirmed_orders"]], ["RET-NEW-01"])
        self.assertEqual(new["pending_orders"][0]["order_id"], "RET-NEW-02")
        self.assertEqual(new["pending_return_pieces"], 1)
        self.assertEqual(report["headline"]["new_version_returned_pieces_with_pending"], 3)

        delta = report["delta_confirmed"]
        self.assertEqual(delta["direction"], "up")
        self.assertEqual(delta["old_rate_fraction"], "1/20000")
        self.assertEqual(delta["new_rate_fraction"], "2/20001")
        self.assertEqual(delta["absolute_change_fraction"], "19999/400020000")
        self.assertEqual(delta["percentage_points"], "+0.00499950 pp")
        self.assertEqual(delta["basis_points"], "+0.499950 bp")
        self.assertEqual(delta["relative_change_percent"], "+99.99000050%")
        # 粗取整会把两项都截成 0 —— 精确核算必须不为零。
        self.assertGreater(abs(delta["absolute_change_ratio"]), 0)

        final = report["delta_after_pending_receipt"]
        self.assertEqual(final["absolute_change_fraction"], "13333/133340000")
        self.assertEqual(final["percentage_points"], "+0.00999925 pp")
        self.assertEqual(final["basis_points"], "+0.999925 bp")
        self.assertEqual(final["relative_change_percent"], "+199.98500075%")

    def test_retry_line_in_ledger_is_deduped(self):
        report = report_from_jsonl(EXAMPLE_LEDGER)
        new_order = report["kits"]["new"]["confirmed_orders"][0]
        self.assertEqual(new_order["receipt_attempts"], 2)
        self.assertEqual(report["integrity"]["duplicate_receipt_deliveries_deduped"], 1)
        self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 2)

    def test_reused_receipt_key_with_different_content_rejected(self):
        with tempfile.TemporaryDirectory(prefix="handover-") as tmp:
            ledger = Path(tmp) / "bad.jsonl"
            ledger.write_text(
                EXAMPLE_LEDGER.read_text(encoding="utf-8")
                + '{"seq":9,"event":"receipt_confirmed","receipt_key":"RCP-RET-NEW-01",'
                  '"order_id":"RET-NEW-01","pieces":9}\n',
                encoding="utf-8")
            with self.assertRaises(Conflict):
                report_from_jsonl(ledger)

    def test_unknown_event_lines_are_ignored_without_state_growth(self):
        with tempfile.TemporaryDirectory(prefix="handover-") as tmp:
            ledger = Path(tmp) / "noise.jsonl"
            lines = EXAMPLE_LEDGER.read_text(encoding="utf-8").splitlines()
            lines.extend('{"event":"noise","i":%d,"pad":"%s"}' % (i, "z" * 32)
                        for i in range(1000))
            ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")
            report = report_from_jsonl(ledger)
            self.assertEqual(report["integrity"]["ignored_events"], 1000)
            self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 2)


class HandoverSqliteLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="handover-sqlite-")
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "handover.sqlite3"
        self.ledger = HandoverLedger(self.db)

    def test_seed_is_idempotent_and_report_matches_briefing(self):
        first = self.ledger.seed()
        self.assertTrue(first["created"])
        second = self.ledger.seed()
        self.assertFalse(second["created"])
        report = self.ledger.report()
        self.assertEqual(report["kits"]["old"]["confirmed_return_pieces"], 1)
        self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 2)
        self.assertEqual(report["kits"]["new"]["pending_return_pieces"], 1)
        self.assertFalse(report["headline"]["pending_receipt_confirmed_in_snapshot"])
        self.assertEqual(report["delta_confirmed"]["percentage_points"], "+0.00499950 pp")

    def test_confirmation_then_requery_counts_the_order_once(self):
        self.ledger.seed()
        before = self.ledger.report()
        self.assertEqual(before["kits"]["new"]["confirmed_return_pieces"], 2)
        result = self.ledger.confirm_receipt("RCP-NEW-02", "RET-NEW-02", 1)
        self.assertTrue(result["recorded"])
        # 确认后的新查询（新快照事务）必须算进这单。
        after = self.ledger.report()
        self.assertTrue(after["headline"]["pending_receipt_confirmed_in_snapshot"])
        self.assertEqual(after["kits"]["new"]["confirmed_return_pieces"], 3)
        self.assertEqual(after["kits"]["new"]["pending_return_pieces"], 0)
        self.assertEqual(after["delta_confirmed"]["percentage_points"], "+0.00999925 pp")
        self.assertEqual(
            [o["order_id"] for o in after["kits"]["new"]["confirmed_orders"]],
            ["RET-NEW-01", "RET-NEW-02"])

    def test_sequential_receipt_retries_never_double_count(self):
        self.ledger.seed()
        outcomes = [self.ledger.confirm_receipt("RCP-NEW-02", "RET-NEW-02", 1)
                    for _ in range(5)]
        self.assertEqual(sum(1 for r in outcomes if r["recorded"]), 1)
        self.assertEqual([r["attempts"] for r in outcomes], [1, 2, 3, 4, 5])
        report = self.ledger.report()
        self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 3)
        with self.ledger.store.transaction() as db:
            row = db.execute("SELECT attempts FROM ho_receipts WHERE receipt_key=?",
                              ("RCP-NEW-02",)).fetchone()
        self.assertEqual(row["attempts"], 5)

    def test_concurrent_identical_receipt_retries_share_one_count(self):
        self.ledger.seed()
        workers = 8
        gate = Barrier(workers)
        outcomes = []
        lock = threading.Lock()

        def confirm(_):
            gate.wait(timeout=5)
            result = self.ledger.confirm_receipt("RCP-NEW-02", "RET-NEW-02", 1)
            with lock:
                outcomes.append(result)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(confirm, range(workers)))
        self.assertEqual(sum(1 for r in outcomes if r["recorded"]), 1)
        self.assertEqual(sorted(r["attempts"] for r in outcomes), list(range(1, workers + 1)))
        report = self.ledger.report()
        self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 3)
        self.assertEqual(report["integrity"]["duplicate_receipt_deliveries_deduped"], workers - 1)

    def test_receipt_key_reuse_with_different_content_conflicts(self):
        self.ledger.seed()
        self.ledger.confirm_receipt("DUP-KEY", "RET-OLD-01", 1)
        with self.assertRaises(Conflict):
            self.ledger.confirm_receipt("DUP-KEY", "RET-NEW-01", 2)

    def test_concurrent_orders_and_reports_keep_snapshot_consistency(self):
        self.ledger.seed()
        stop = threading.Event()
        errors = []
        reports = []
        report_lock = threading.Lock()

        def writer():
            i = 0
            while not stop.is_set():
                try:
                    order_id = f"RET-STRESS-{i:05d}"
                    key = f"RCP-STRESS-{i:05d}"
                    self.ledger.create_order(order_id, "new", 1, note="concurrent")
                    self.ledger.confirm_receipt(key, order_id, 1)
                    i += 1
                except Exception as error:  # noqa: BLE001 - test records any concurrency fault
                    errors.append(error)
                    return

        def reader():
            while not stop.is_set():
                try:
                    report = self.ledger.report()
                    with report_lock:
                        reports.append(report)
                except Exception as error:  # noqa: BLE001
                    errors.append(error)
                    return

        writer_thread = threading.Thread(target=writer)
        reader_threads = [threading.Thread(target=reader) for _ in range(4)]
        writer_thread.start()
        for thread in reader_threads:
            thread.start()
        threading.Event().wait(1.5)
        stop.set()
        writer_thread.join(timeout=10)
        for thread in reader_threads:
            thread.join(timeout=10)
        self.assertFalse(errors, msg=[repr(e) for e in errors[:5]])
        self.assertGreater(len(reports), 10)
        # 每份报告内部：已确认件数恒等于已确认订单件数之和（同一快照）。
        for report in reports:
            for kit in report["kits"].values():
                listed = sum(o["pieces"] for o in kit["confirmed_orders"])
                self.assertEqual(kit["confirmed_return_pieces"], listed)
        final = self.ledger.report()
        stress_count = len([o for o in final["kits"]["new"]["confirmed_orders"]
                            if o["order_id"].startswith("RET-STRESS-")])
        self.assertGreater(stress_count, 0)
        # 基线：RET-NEW-01 的 2 片 + 压测每单 1 片；RET-NEW-02 仍在途 1 片。
        self.assertEqual(final["kits"]["new"]["confirmed_return_pieces"], 2 + stress_count)
        self.assertEqual(final["kits"]["new"]["pending_return_pieces"], 1)


class HandoverMemoryTests(unittest.TestCase):
    def test_streaming_query_extra_peak_memory_under_8_mib(self):
        with tempfile.TemporaryDirectory(prefix="handover-mem-") as tmp:
            big = Path(tmp) / "large-ledger.jsonl"
            with big.open("w", encoding="utf-8") as handle:
                handle.write(EXAMPLE_LEDGER.read_text(encoding="utf-8"))
                # 40 万行重试/噪声：若实现把整文件或全部行载入，峰值会远超 8 MiB。
                for i in range(400_000):
                    if i % 2 == 0:
                        handle.write(
                            '{"event":"receipt_confirmed","receipt_key":"RCP-RET-NEW-01",'
                            '"order_id":"RET-NEW-01","pieces":2,"delivery":"retry","i":%d}\n' % i)
                    else:
                        handle.write('{"event":"noise","i":%d,"pad":"%s"}\n' % (i, "z" * 48))
            tracemalloc.start()
            try:
                report = report_from_jsonl(big)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertLess(peak, MEMORY_LIMIT_BYTES,
                            msg=f"traced peak {peak/1024/1024:.2f} MiB exceeds 8 MiB")
            self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 2)
            self.assertGreaterEqual(
                report["integrity"]["duplicate_receipt_deliveries_deduped"], 200_000)


class HandoverCliTests(unittest.TestCase):
    def test_cli_jsonl_report_subprocess(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        completed = subprocess.run(
            [sys.executable, "-m", "app", "handover-report",
             "--ledger", str(EXAMPLE_LEDGER)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["kits"]["new"]["confirmed_return_pieces"], 2)
        self.assertEqual(payload["delta_confirmed"]["percentage_points"], "+0.00499950 pp")

    def test_cli_seed_receipt_report_in_process(self):
        with tempfile.TemporaryDirectory(prefix="handover-cli-") as tmp:
            catalog_db = Path(tmp) / "catalog.sqlite3"
            handover_db = Path(tmp) / "handover.sqlite3"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = cli_main(["--db", str(catalog_db), "handover-seed",
                               "--handover-db", str(handover_db)])
                self.assertEqual(rc, 0)
                rc = cli_main(["--db", str(catalog_db), "handover-receipt",
                               "--key", "RCP-NEW-02", "--order", "RET-NEW-02",
                               "--pieces", "1", "--handover-db", str(handover_db)])
                self.assertEqual(rc, 0)
                rc = cli_main(["--db", str(catalog_db), "handover-report",
                               "--handover-db", str(handover_db)])
                self.assertEqual(rc, 0)
            report = json.loads(stdout.getvalue().strip().splitlines()[-1])
            self.assertEqual(report["kits"]["new"]["confirmed_return_pieces"], 3)
            self.assertEqual(report["delta_confirmed"]["percentage_points"], "+0.00999925 pp")


if __name__ == "__main__":
    unittest.main()
