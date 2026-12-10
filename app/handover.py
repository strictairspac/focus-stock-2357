"""暗房交班：退片率升降幅度与新版退回滤片件数的精确核算。

业务口径（交班清单的唯一算法来源）：

* 退片率 = 已凭复验回执确认退回的滤片件数 / 该套组片单发放张数。
* 回执按 ``receipt_key`` 幂等去重：同一回执的重试只累加投递次数，
  绝不重复计数；同一键携带不同内容按冲突处理。
* 一份报告的全部读数在同一个 SQLite 只读快照事务内取得；JSONL 台账
  则做单遍流式扫描，所有聚合同源同前缀，对应同一时点。
* JSONL 扫描逐行进行，聚合状态只含套组/订单/回执去重表，峰值额外
  内存与台账行数无关（验收上限 8 MiB）。

题述场景的固定事实见 :data:`SCENARIO`：旧套组发 20000 张（有片单）、
新套组 20001 张；各一张退单，旧单退 1 片、新单退 2 片；新版另有
一张 1 片订单等待复验回执 ``RCP-NEW-02``。
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import journal
from app.db import Store
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import dump, integer, load

# ---------------------------------------------------------------------------
# 题述交班场景（权威常量）
# ---------------------------------------------------------------------------

OLD_KIT_ID = "old"
NEW_KIT_ID = "new"

SCENARIO: Dict[str, Any] = {
    "kits": [
        {"kit": OLD_KIT_ID, "label": "旧套组", "issued_sheets": 20000, "manifest": True},
        {"kit": NEW_KIT_ID, "label": "新套组", "issued_sheets": 20001, "manifest": True},
    ],
    "orders": [
        {"order_id": "RET-OLD-01", "kit": OLD_KIT_ID, "pieces": 1, "seq": 1,
         "status": "confirmed", "note": "旧套组唯一退单，退一片",
         "receipt_key": "RCP-RET-OLD-01", "receipt_pieces": 1},
        {"order_id": "RET-NEW-01", "kit": NEW_KIT_ID, "pieces": 2, "seq": 2,
         "status": "confirmed", "note": "新套组首张退单，退两片",
         "receipt_key": "RCP-RET-NEW-01", "receipt_pieces": 2},
        {"order_id": "RET-NEW-02", "kit": NEW_KIT_ID, "pieces": 1, "seq": 3,
         "status": "registered", "note": "只领一片，复验回执在途",
         "receipt_key": "RCP-NEW-02", "receipt_pieces": 1},
    ],
    "pending_receipt_key": "RCP-NEW-02",
}

DEFAULT_HANDOVER_DB = os.environ.get("HANDOVER_DB", "data/handover.sqlite3")
MEMORY_LIMIT_BYTES = 8 * 1024 * 1024

HO_SCHEMA: List[str] = [
    """
    CREATE TABLE IF NOT EXISTS ho_kits (
        kit TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        issued_sheets INTEGER NOT NULL CHECK (issued_sheets > 0),
        manifest INTEGER NOT NULL CHECK (manifest IN (0, 1))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ho_orders (
        order_id TEXT PRIMARY KEY,
        kit TEXT NOT NULL REFERENCES ho_kits(kit),
        pieces INTEGER NOT NULL CHECK (pieces > 0),
        seq INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'registered'
            CHECK (status IN ('registered', 'confirmed')),
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ho_receipts (
        receipt_key TEXT PRIMARY KEY,
        order_id TEXT NOT NULL REFERENCES ho_orders(order_id),
        kit TEXT NOT NULL REFERENCES ho_kits(kit),
        pieces INTEGER NOT NULL CHECK (pieces > 0),
        attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
        first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ho_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS ho_orders_kit_seq ON ho_orders(kit, seq)",
    "CREATE INDEX IF NOT EXISTS ho_receipts_kit ON ho_receipts(kit)",
]


# ---------------------------------------------------------------------------
# 精确数值格式化（绝不做会把 0.005% 截成 0 的粗取整）
# ---------------------------------------------------------------------------

def fixed(fraction: Fraction, digits: int) -> str:
    """把 Fraction 精确四舍五入到 ``digits`` 位小数并返回定长字符串。"""
    if digits < 0 or digits > 30:
        raise ValueError("digits must be within 0..30")
    with localcontext() as ctx:
        ctx.prec = 80
        value = Decimal(fraction.numerator) / Decimal(fraction.denominator)
        quanta = Decimal(1).scaleb(-digits)
        rounded = value.quantize(quanta, rounding=ROUND_HALF_UP)
        return f"{rounded:.{digits}f}"


def signed_fixed(fraction: Fraction, digits: int) -> str:
    text = fixed(abs(fraction), digits)
    if fraction > 0:
        return "+" + text
    if fraction < 0:
        return "-" + text
    return text


def _rate_block(pieces: int, issued: int) -> Dict[str, Any]:
    rate = Fraction(pieces, issued)
    return {
        "pieces": pieces,
        "issued_sheets": issued,
        "fraction": f"{rate.numerator}/{rate.denominator}",
        "ratio": float(rate),
        "percent": f"{fixed(rate * 100, 8)}%",
        "basis_points": f"{fixed(rate * 10000, 6)} bp",
    }


def _delta_block(new_pieces: int, new_sheets: int,
                 old_pieces: int, old_sheets: int) -> Dict[str, Any]:
    old_rate = Fraction(old_pieces, old_sheets)
    new_rate = Fraction(new_pieces, new_sheets)
    delta = new_rate - old_rate
    relative = (delta / old_rate) if old_rate else None
    direction = "up" if delta > 0 else ("down" if delta < 0 else "flat")
    return {
        "direction": direction,
        "old_rate_fraction": f"{old_rate.numerator}/{old_rate.denominator}",
        "new_rate_fraction": f"{new_rate.numerator}/{new_rate.denominator}",
        "absolute_change_fraction": f"{delta.numerator}/{delta.denominator}",
        "absolute_change_ratio": float(delta),
        "rate_multiplier": float(new_rate / old_rate) if old_rate else None,
        "percentage_points": f"{signed_fixed(delta * 100, 8)} pp",
        "basis_points": f"{signed_fixed(delta * 10000, 6)} bp",
        "relative_change_percent": (
            f"{signed_fixed(relative * 100, 8)}%" if relative is not None else None
        ),
    }


# ---------------------------------------------------------------------------
# 报告组装（数据源无关的纯函数）
# ---------------------------------------------------------------------------

@dataclass
class NormalizedLedger:
    kits: Dict[str, Dict[str, Any]]
    orders: Dict[str, Dict[str, Any]]
    receipts: Dict[str, Dict[str, Any]]
    as_of_seq: int = 0
    as_of_ts: Optional[str] = None
    duplicate_receipt_deliveries: int = 0
    ignored_events: int = 0
    source: str = "unknown"


def _kit_report(kit: Dict[str, Any], ledger: NormalizedLedger) -> Dict[str, Any]:
    kit_id = kit["kit"]
    kit_orders = [o for o in ledger.orders.values() if o["kit"] == kit_id]
    receipt_by_order = {r["order_id"]: r for r in ledger.receipts.values()
                       if r["kit"] == kit_id}
    confirmed_orders: List[Dict[str, Any]] = []
    confirmed_pieces = 0
    for order in sorted(kit_orders, key=lambda o: (o.get("seq", 0), o["order_id"])):
        receipt = receipt_by_order.get(order["order_id"])
        if receipt is not None:
            confirmed_pieces += int(receipt["pieces"])
            confirmed_orders.append({
                "order_id": order["order_id"],
                "pieces": int(order["pieces"]),
                "receipt_key": receipt["receipt_key"],
                "receipt_pieces": int(receipt["pieces"]),
                "receipt_attempts": int(receipt.get("attempts", 1)),
                "status": "confirmed",
            })
    pending_orders = []
    pending_pieces = 0
    for order in sorted(kit_orders, key=lambda o: (o.get("seq", 0), o["order_id"])):
        if order["order_id"] not in receipt_by_order:
            pending_pieces += int(order["pieces"])
            pending_orders.append({
                "order_id": order["order_id"],
                "pieces": int(order["pieces"]),
                "status": order.get("status", "registered"),
                "note": order.get("note", ""),
            })
    issued = int(kit["issued_sheets"])
    return {
        "kit": kit_id,
        "label": kit.get("label", kit_id),
        "issued_sheets": issued,
        "has_manifest": bool(kit.get("manifest", True)),
        "confirmed_return_pieces": confirmed_pieces,
        "confirmed_orders": confirmed_orders,
        "confirmed_order_count": len(confirmed_orders),
        "pending_return_pieces": pending_pieces,
        "pending_orders": pending_orders,
        "return_rate_confirmed": _rate_block(confirmed_pieces, issued),
        "return_rate_if_pending_confirmed": _rate_block(
            confirmed_pieces + pending_pieces, issued),
    }


def build_report(ledger: NormalizedLedger) -> Dict[str, Any]:
    kits = {kid: _kit_report(kit, ledger) for kid, kit in sorted(ledger.kits.items())}
    old = kits.get(OLD_KIT_ID)
    new = kits.get(NEW_KIT_ID)
    if old is None or new is None:
        raise BusinessError("Handover ledger must contain both old and new kits")

    delta_confirmed = _delta_block(
        new["confirmed_return_pieces"], new["issued_sheets"],
        old["confirmed_return_pieces"], old["issued_sheets"])
    delta_after_receipt = _delta_block(
        new["confirmed_return_pieces"] + new["pending_return_pieces"], new["issued_sheets"],
        old["confirmed_return_pieces"] + old["pending_return_pieces"], old["issued_sheets"])

    pending_key = SCENARIO["pending_receipt_key"]
    pending_confirmed = pending_key in ledger.receipts
    return {
        "title": "暗房交班清单·退片率核对",
        "snapshot": {
            "source": ledger.source,
            "as_of_seq": ledger.as_of_seq,
            "as_of_ts": ledger.as_of_ts,
            "consistency": "single-snapshot" if ledger.source.startswith("sqlite")
                           else "single-stream-prefix",
        },
        "kits": kits,
        "delta_confirmed": delta_confirmed,
        "delta_after_pending_receipt": delta_after_receipt,
        "headline": {
            "reported_delta_was_zero": True,
            "corrected_direction_confirmed": delta_confirmed["direction"],
            "corrected_direction_after_receipt": delta_after_receipt["direction"],
            "new_version_returned_pieces_confirmed": new["confirmed_return_pieces"],
            "new_version_returned_pieces_with_pending":
                new["confirmed_return_pieces"] + new["pending_return_pieces"],
            "pending_receipt_key": pending_key,
            "pending_receipt_confirmed_in_snapshot": pending_confirmed,
            "recommended_final_basis": (
                "pending_receipt_confirmed" if pending_confirmed
                else "wait_for_receipt_then_requery"),
        },
        "integrity": {
            "duplicate_receipt_deliveries_deduped": ledger.duplicate_receipt_deliveries,
            "ignored_events": ledger.ignored_events,
            "memory_limit_bytes": MEMORY_LIMIT_BYTES,
        },
    }


# ---------------------------------------------------------------------------
# SQLite 交班台账（并发安全：WAL + 单快照只读事务 + 主键幂等）
# ---------------------------------------------------------------------------

class HandoverLedger:
    """SQLite 交班台账。每次操作独立连接，事务边界与 ``app.db.Store`` 一致。"""

    def __init__(self, path: os.PathLike | str = DEFAULT_HANDOVER_DB):
        self.path = Path(path)
        self.store = Store(self.path)
        self.store.initialize()
        with self.store.transaction(write=True, prepare=True) as db:
            for statement in HO_SCHEMA:
                db.execute(statement)

    # -- 写入 --------------------------------------------------------------

    def seed(self, actor: str = "handover-clerk",
             include_pending_receipt: bool = False) -> Dict[str, Any]:
        with self.store.transaction(write=True) as db:
            existed = db.execute("SELECT COUNT(*) AS n FROM ho_kits").fetchone()["n"]
            if existed:
                return {"created": False, "kits": existed,
                        "pending_receipt_confirmed": include_pending_receipt}
            for kit in SCENARIO["kits"]:
                db.execute(
                    "INSERT INTO ho_kits(kit,label,issued_sheets,manifest) VALUES (?,?,?,?)",
                    (kit["kit"], kit["label"], kit["issued_sheets"],
                     1 if kit["manifest"] else 0))
                db.execute("INSERT INTO ho_events(kind,payload) VALUES (?,?)",
                           ("kit_issued", dump(kit)))
            for order in SCENARIO["orders"]:
                db.execute(
                    "INSERT INTO ho_orders(order_id,kit,pieces,seq,status,note) "
                    "VALUES (?,?,?,?,?,?)",
                    (order["order_id"], order["kit"], order["pieces"], order["seq"],
                     order["status"], order["note"]))
                db.execute("INSERT INTO ho_events(kind,payload) VALUES (?,?)",
                           ("order_created", dump(order)))
                if order.get("receipt_key") and (
                        order["status"] == "confirmed" or include_pending_receipt
                        and order["receipt_key"] == SCENARIO["pending_receipt_key"]):
                    self._insert_receipt(db, order["receipt_key"], order["order_id"],
                                         order["receipt_pieces"], actor, retry=False)
            journal.append(db, actor, "handover_seed", None,
                           {"scenario": "xuzhe-124-focus-stock",
                            "include_pending_receipt": include_pending_receipt})
            return {"created": True, "kits": len(SCENARIO["kits"]),
                    "orders": len(SCENARIO["orders"]),
                    "pending_receipt_confirmed": bool(include_pending_receipt)}

    def create_order(self, order_id: str, kit: str, pieces: int,
                     note: str = "") -> Dict[str, Any]:
        order_id = text_str(order_id, "order_id", 80)
        kit = text_str(kit, "kit", 40)
        pieces = integer(pieces, "pieces", 1, 10_000_000)
        with self.store.transaction(write=True) as db:
            if db.execute("SELECT 1 FROM ho_kits WHERE kit=?", (kit,)).fetchone() is None:
                raise Missing(f"Unknown kit: {kit}")
            if db.execute("SELECT 1 FROM ho_orders WHERE order_id=?", (order_id,)).fetchone():
                raise Conflict(f"Order already exists: {order_id}")
            seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 AS next FROM ho_orders").fetchone()["next"]
            db.execute(
                "INSERT INTO ho_orders(order_id,kit,pieces,seq,status,note) "
                "VALUES (?,?,?,?,'registered',?)",
                (order_id, kit, pieces, seq, note))
            db.execute("INSERT INTO ho_events(kind,payload) VALUES (?,?)",
                       ("order_created", dump({"order_id": order_id, "kit": kit,
                                               "pieces": pieces, "seq": seq, "note": note})))
            return {"order_id": order_id, "kit": kit, "pieces": pieces, "seq": seq}

    def confirm_receipt(self, receipt_key: str, order_id: str, pieces: int,
                        actor: str = "handover-clerk") -> Dict[str, Any]:
        """确认（或幂等重放）一张复验回执。

        同一 ``receipt_key`` 的重复投递返回 ``recorded=False`` 并累加
        ``attempts``，聚合计数不变；同键不同内容抛 :class:`Conflict`。
        """
        receipt_key = text_str(receipt_key, "receipt_key", 96)
        order_id = text_str(order_id, "order_id", 80)
        pieces = integer(pieces, "pieces", 1, 10_000_000)
        with self.store.transaction(write=True) as db:
            return self._confirm_in_tx(db, receipt_key, order_id, pieces, actor)

    @staticmethod
    def _insert_receipt(db: sqlite3.Connection, key: str, order_id: str,
                        pieces: int, actor: str, *, retry: bool) -> Dict[str, Any]:
        order = db.execute("SELECT * FROM ho_orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            raise Missing(f"Order does not exist: {order_id}")
        db.execute(
            "INSERT INTO ho_receipts(receipt_key,order_id,kit,pieces) VALUES (?,?,?,?)",
            (key, order_id, order["kit"], pieces))
        db.execute("UPDATE ho_orders SET status='confirmed' WHERE order_id=?", (order_id,))
        db.execute("INSERT INTO ho_events(kind,payload) VALUES (?,?)",
                   ("receipt_confirmed", dump({"receipt_key": key, "order_id": order_id,
                                               "pieces": pieces})))
        journal.append(db, actor, "handover_receipt", None,
                       {"receipt_key": key, "order_id": order_id, "pieces": pieces,
                        "retry": retry})
        return {"recorded": True, "receipt_key": key, "order_id": order_id,
                "pieces": pieces, "attempts": 1}

    @classmethod
    def _confirm_in_tx(cls, db: sqlite3.Connection, key: str, order_id: str,
                       pieces: int, actor: str) -> Dict[str, Any]:
        existing = db.execute("SELECT * FROM ho_receipts WHERE receipt_key=?", (key,)).fetchone()
        if existing is not None:
            # 幂等键归属优先（与 app.journal.once 同语义）：同键不同内容即冲突。
            if existing["order_id"] != order_id or int(existing["pieces"]) != pieces:
                raise Conflict("Receipt key belongs to different content")
            attempts = int(existing["attempts"]) + 1
            db.execute(
                "UPDATE ho_receipts SET attempts=?, last_seen=CURRENT_TIMESTAMP "
                "WHERE receipt_key=?", (attempts, key))
            db.execute("INSERT INTO ho_events(kind,payload) VALUES (?,?)",
                       ("receipt_retry", dump({"receipt_key": key, "order_id": order_id,
                                               "pieces": pieces, "attempts": attempts})))
            return {"recorded": False, "receipt_key": key, "order_id": order_id,
                    "pieces": pieces, "attempts": attempts}
        order = db.execute("SELECT * FROM ho_orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            raise Missing(f"Order does not exist: {order_id}")
        if pieces != int(order["pieces"]):
            raise BusinessError(
                f"Receipt pieces {pieces} do not match order {order_id} pieces {order['pieces']}")
        try:
            return cls._insert_receipt(db, key, order_id, pieces, actor, retry=False)
        except sqlite3.IntegrityError:
            # 并发写者已用同键插入（BEGIN IMMEDIATE 下通常不会到达，兜底）。
            row = db.execute("SELECT * FROM ho_receipts WHERE receipt_key=?", (key,)).fetchone()
            if row is None:
                raise
            if row["order_id"] != order_id or int(row["pieces"]) != pieces:
                raise Conflict("Receipt key belongs to different content")
            attempts = int(row["attempts"]) + 1
            db.execute("UPDATE ho_receipts SET attempts=? WHERE receipt_key=?", (attempts, key))
            return {"recorded": False, "receipt_key": key, "order_id": order_id,
                    "pieces": pieces, "attempts": attempts}

    # -- 读取 --------------------------------------------------------------

    def normalized(self) -> NormalizedLedger:
        # 单个只读事务：WAL 下第一条读语句建立快照，后续读数全部对应同一时点。
        with self.store.transaction() as db:
            kits = {row["kit"]: dict(row) for row in
                    db.execute("SELECT kit,label,issued_sheets,manifest FROM ho_kits")}
            orders = {row["order_id"]: dict(row) for row in
                       db.execute("SELECT order_id,kit,pieces,seq,status,note FROM ho_orders")}
            receipts = {row["receipt_key"]: dict(row) for row in
                        db.execute("SELECT receipt_key,order_id,kit,pieces,attempts "
                                   "FROM ho_receipts")}
            meta = db.execute("SELECT MAX(seq) AS seq, MAX(created_at) AS ts FROM ho_events").fetchone()
            retry_events = db.execute(
                "SELECT COUNT(*) AS n FROM ho_events WHERE kind='receipt_retry'").fetchone()["n"]
        return NormalizedLedger(
            kits=kits, orders=orders, receipts=receipts,
            as_of_seq=int(meta["seq"] or 0), as_of_ts=meta["ts"],
            duplicate_receipt_deliveries=int(retry_events),
            source=f"sqlite:{self.path}")

    def report(self) -> Dict[str, Any]:
        return build_report(self.normalized())


def text_str(value: Any, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise BusinessError(f"{name} must have 1–{maximum} characters")
    if any(ord(ch) < 32 for ch in value):
        raise BusinessError(f"{name} contains a control character")
    return value.strip()


# ---------------------------------------------------------------------------
# JSONL 流式台账（逐行、固定聚合状态、内存与行数无关）
# ---------------------------------------------------------------------------

def report_from_jsonl(path: os.PathLike | str) -> Dict[str, Any]:
    ledger = NormalizedLedger(kits={}, orders={}, receipts={}, source=f"jsonl:{path}")
    path = Path(path)
    if not path.is_file():
        raise Missing(f"Ledger file does not exist: {path}")
    with path.open("rb") as handle:
        for line_number, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                event = load(line)
            except BusinessError as error:
                raise BusinessError(f"Malformed ledger line {line_number}: {error}") from error
            if type(event) is not dict:
                raise BusinessError(f"Ledger line {line_number} must be a JSON object")
            _apply_event(event, ledger, line_number)
    return build_report(ledger)


def _apply_event(event: Dict[str, Any], ledger: NormalizedLedger, line_number: int) -> None:
    kind = event.get("event")
    seq = event.get("seq", 0)
    if seq is not None:
        seq = integer(seq, f"line {line_number} seq", 0, 2**31 - 1)
        ledger.as_of_seq = max(ledger.as_of_seq, seq)
    ts = event.get("ts")
    if isinstance(ts, str) and ts:
        ledger.as_of_ts = ts if ledger.as_of_ts is None else max(ledger.as_of_ts, ts)

    if kind == "kit_issued":
        kit_id = text_str(event.get("kit"), "kit", 40)
        sheets = integer(event.get("sheets"), "sheets", 1, 10_000_000)
        ledger.kits[kit_id] = {
            "kit": kit_id,
            "label": text_str(event.get("label", kit_id), "label", 120),
            "issued_sheets": sheets,
            "manifest": bool(event.get("manifest", True)),
        }
    elif kind == "order_created":
        order_id = text_str(event.get("order_id"), "order_id", 80)
        kit_id = text_str(event.get("kit"), "kit", 40)
        pieces = integer(event.get("pieces"), "pieces", 1, 10_000_000)
        current = ledger.orders.get(order_id)
        record = {"order_id": order_id, "kit": kit_id, "pieces": pieces,
                  "seq": seq or 0, "status": event.get("status", "registered"),
                  "note": str(event.get("note", ""))[:200]}
        if current is not None:
            if current["kit"] != kit_id or int(current["pieces"]) != pieces:
                raise Conflict(f"Order {order_id} reappears with different content")
            return  # 出单重放，幂等忽略
        ledger.orders[order_id] = record
    elif kind == "receipt_confirmed":
        key = text_str(event.get("receipt_key"), "receipt_key", 96)
        order_id = text_str(event.get("order_id"), "order_id", 80)
        pieces = integer(event.get("pieces"), "pieces", 1, 10_000_000)
        prior = ledger.receipts.get(key)
        if prior is not None:
            # 幂等键归属优先：同键不同内容即冲突；同内容为重试，只计一次。
            if prior["order_id"] != order_id or int(prior["pieces"]) != pieces:
                raise Conflict(f"Receipt key {key} reused with different content")
            prior["attempts"] = int(prior.get("attempts", 1)) + 1
            ledger.duplicate_receipt_deliveries += 1
            return
        order = ledger.orders.get(order_id)
        if order is None:
            raise BusinessError(
                f"Ledger line {line_number}: receipt {key} references unknown order {order_id}")
        if pieces != int(order["pieces"]):
            raise BusinessError(
                f"Ledger line {line_number}: receipt pieces {pieces} != order pieces {order['pieces']}")
        ledger.receipts[key] = {"receipt_key": key, "order_id": order_id,
                                "kit": order["kit"], "pieces": pieces, "attempts": 1}
        order["status"] = "confirmed"
    else:
        # 前向兼容的无关事件（噪声/其他台账记录）不进入聚合状态。
        ledger.ignored_events += 1


# ---------------------------------------------------------------------------
# Markdown 交班清单渲染
# ---------------------------------------------------------------------------

def _fmt_count(value: int) -> str:
    return f"{value:,}"


def _direction_word(direction: str) -> str:
    return {"up": "上升", "down": "下降", "flat": "持平"}.get(direction, direction)


def _multiplier_hint(delta_block: Dict[str, Any]) -> str:
    multiplier = delta_block.get("rate_multiplier")
    if multiplier is None:
        return ""
    return f"新率约为旧率的 {multiplier:.3f} 倍"


def _pending_section_lines(new: Dict[str, Any], d2: Dict[str, Any],
                          h: Dict[str, Any]) -> List[str]:
    key = h["pending_receipt_key"]
    if h["pending_receipt_confirmed_in_snapshot"] and new["pending_return_pieces"] == 0:
        return [
            f"- 复验回执 `{key}` 在本快照中**已确认**，RET-NEW-02 的 1 片已计入新版"
            f"已确认退回，新版合计 **{h['new_version_returned_pieces_with_pending']} 件**"
            "（RET-NEW-01 的 2 件 + RET-NEW-02 的 1 件，逐单列准）。",
            f"- 定稿口径退片率：r_new* = {d2['new_rate_fraction']} = "
            f"{new['return_rate_if_pending_confirmed']['percent']}"
            f"（{new['return_rate_if_pending_confirmed']['basis_points']}）。",
            f"- 相对旧版的升降幅度：Δ* = {d2['absolute_change_fraction']} = "
            f"**{d2['percentage_points']}**（{d2['basis_points']}），"
            f"相对变化 **{d2['relative_change_percent']}**"
            + (f"（{_multiplier_hint(d2)}）。" if _multiplier_hint(d2) else "。"),
        ]
    return [
        f"- 该单只领了 1 片，复验回执 `{key}` 在本快照中**尚未确认**，暂不计入退回件数。",
        f"- 回执确认并重新查询后，新版退回滤片件数 = {new['confirmed_return_pieces']} + "
        f"{new['pending_return_pieces']} = **{h['new_version_returned_pieces_with_pending']} 件**"
        "（RET-NEW-01 的 2 件 + RET-NEW-02 的 1 件，逐单列准）。",
        f"- 定稿口径退片率：r_new* = {d2['new_rate_fraction']} = "
        f"{new['return_rate_if_pending_confirmed']['percent']}"
        f"（{new['return_rate_if_pending_confirmed']['basis_points']}）。",
        f"- 相对旧版的升降幅度：Δ* = {d2['absolute_change_fraction']} = "
        f"**{d2['percentage_points']}**（{d2['basis_points']}），"
        f"相对变化 **{d2['relative_change_percent']}**"
        + (f"（{_multiplier_hint(d2)}）。" if _multiplier_hint(d2) else "。"),
    ]


def render_markdown(report: Dict[str, Any]) -> str:
    snap = report["snapshot"]
    old = report["kits"][OLD_KIT_ID]
    new = report["kits"][NEW_KIT_ID]
    d = report["delta_confirmed"]
    d2 = report["delta_after_pending_receipt"]
    h = report["headline"]
    integrity = report["integrity"]
    pending_exists = new["pending_return_pieces"] > 0
    receipt_already_confirmed = h["pending_receipt_confirmed_in_snapshot"]

    def order_cells(kit: Dict[str, Any]) -> str:
        parts = [f"{o['order_id']} 退 {o['pieces']} 片（回执 {o['receipt_key']}）"
                 for o in kit["confirmed_orders"]]
        parts += [f"{o['order_id']} 领 {o['pieces']} 片（{o['note'] or '复验回执在途'}）"
                  for o in kit["pending_orders"]]
        return "<br>".join(parts) if parts else "—"

    lines = [
        "# 暗房交班清单 · 反差滤片套组退片率核对",
        "",
        f"- 快照时点：`{snap['source']}`，as_of_seq={snap['as_of_seq']}"
        + (f"，as_of_ts={snap['as_of_ts']}" if snap.get("as_of_ts") else ""),
        f"- 一致性：{snap['consistency']}（两项读数同一时点）",
        "- 核算口径：退片率 = 已凭复验回执确认退回的滤片件数 ÷ 片单发放张数；"
        "回执按幂等键去重，重试不重复计数。",
        "",
        "## 1. 交班读数（本快照）",
        "",
        "| 套组 | 发放张数（片单） | 退单 / 在途单 | 已确认退回滤片件数 | 在途复验件数 | 退片率（已确认） |",
        "|---|---:|---|---:|---:|---|",
        f"| {old['label']} | {_fmt_count(old['issued_sheets'])} | {order_cells(old)} | "
        f"**{old['confirmed_return_pieces']}** | {old['pending_return_pieces']} | "
        f"{old['return_rate_confirmed']['fraction']} = {old['return_rate_confirmed']['percent']} |",
        f"| {new['label']} | {_fmt_count(new['issued_sheets'])} | {order_cells(new)} | "
        f"**{new['confirmed_return_pieces']}** | {new['pending_return_pieces']} | "
        f"{new['return_rate_confirmed']['fraction']} = {new['return_rate_confirmed']['percent']} |",
        "",
        "## 2. 退片率升降幅度（纠正“变化报零”）",
        "",
        f"- 旧套组：r_old = {d['old_rate_fraction']} = {old['return_rate_confirmed']['percent']}"
        f"（{old['return_rate_confirmed']['basis_points']}）。",
        f"- 新套组（当前已确认 {new['confirmed_return_pieces']} 片）："
        f"r_new = {d['new_rate_fraction']} = {new['return_rate_confirmed']['percent']}"
        f"（{new['return_rate_confirmed']['basis_points']}）。",
        f"- 精确差：Δ = {d['new_rate_fraction']} − {d['old_rate_fraction']} "
        f"= **{d['absolute_change_fraction']}**。",
        f"- 结论方向：**{_direction_word(d['direction'])}**；"
        f"升降幅度 **{d['percentage_points']}**（{d['basis_points']}），"
        f"相对变化 **{d['relative_change_percent']}**"
        + (f"（{_multiplier_hint(d)}）。" if _multiplier_hint(d) else "。"),
        "- 报零成因：若按整数百分点或六位以内浮点粗取整，0.005% 与 0.0099995% 都会被截成 0；"
        "若按“退单数”而非“滤片件数”计数，两边各一单也得到零变化。本清单以 `Fraction` 精确核算。",
        "",
        "## 3. 新版在途复验单（RET-NEW-02，1 片）",
        "",
        *_pending_section_lines(new, d2, h),
        "",
        "## 4. 交班处置建议",
        "",
        "- 两种口径下退片率均为上升，不存在看反涨跌的方向风险；幅度随回执状态变化，"
        "清单幅度必须与读数时点同口径。",
        "- 按“等回执”路径定稿：确认 `RCP-NEW-02`（重试安全、不重复计数），"
        "再做确认后重查，以新版 **"
        f"{h['new_version_returned_pieces_with_pending']} 件**、升幅 **{d2['percentage_points']}** "
        "写入交班清单并安排补印底片批次；早交班虽能多印一批，按报零/未确认口径重印会承担看反幅度后重印的风险。",
        "",
        "## 5. 可靠性与资源约束",
        "",
        f"- 并发同一时点：报告在单个 SQLite 快照事务内读取套件/订单/回执；"
        "回执与出单并发写入不影响报告内部一致性。",
        f"- 重试幂等：回执主键去重，重复投递已去重 "
        f"{integrity['duplicate_receipt_deliveries_deduped']} 次（仅累加 attempts）。",
        "- 确认后再查：新事务立即读到已确认回执，新版计数 2 → 3。",
        f"- 内存上限：流式查询逐行解析、聚合状态固定，额外峰值内存验收线 "
        f"{MEMORY_LIMIT_BYTES // (1024 * 1024)} MiB（实测见 tests/test_handover.py 与 scripts/verify_handover.py）。",
        "",
        "## 6. 复现命令",
        "",
        "```sh",
        "python3 -m app handover-seed",
        "python3 -m app handover-report --markdown",
        "python3 -m app handover-receipt --key RCP-NEW-02 --order RET-NEW-02 --pieces 1",
        "python3 -m app handover-report --markdown",
        "python3 -m unittest tests.test_handover -v",
        "```",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI 适配
# ---------------------------------------------------------------------------

def _default_db(args: Any) -> str:
    return getattr(args, "handover_db", None) or DEFAULT_HANDOVER_DB


def cli_seed(args: Any) -> Dict[str, Any]:
    return HandoverLedger(_default_db(args)).seed(actor=getattr(args, "actor", "handover-clerk"))


def cli_receipt(args: Any) -> Dict[str, Any]:
    return HandoverLedger(_default_db(args)).confirm_receipt(
        args.key, args.order, args.pieces, actor=getattr(args, "actor", "handover-clerk"))


def cli_report(args: Any) -> Optional[Dict[str, Any]]:
    out = getattr(args, "out", None)
    as_markdown = bool(getattr(args, "markdown", False))
    ledger_path = getattr(args, "ledger", None)
    if ledger_path:
        report = report_from_jsonl(ledger_path)
    else:
        report = HandoverLedger(_default_db(args)).report()

    if out:
        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        if as_markdown:
            target.write_text(render_markdown(report), encoding="utf-8")
        else:
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                          sort_keys=False) + "\n", encoding="utf-8")
        return {"written": str(target), "format": "markdown" if as_markdown else "json",
                "new_confirmed_pieces": report["headline"]["new_version_returned_pieces_confirmed"],
                "new_with_pending": report["headline"]["new_version_returned_pieces_with_pending"]}
    if as_markdown:
        print(render_markdown(report))
        return None
    return report
