#!/usr/bin/env python3
"""冷链品控抽检派单台.

接过前缀内核报的头号待检批(编码/权值/库位/代次), 再查:
  - 冷库封存开关 (按温区): 封存 -> 派单转 "封存暂缓"
  - 化验室抽检员班次名额 (按温区+班次): 名额为 0 -> 派单转 "排队待人"
  - 否则正常派工, 名额 -1

派工单 append-only 落库 (SQLite), 老单按号检索, 定格发单原状, 永不改写。
每次派单前强制刷新内核视图 (防陈旧视图未刷新)。
"""
import os
import sqlite3
import time

from kernel import Kernel

DISPATCHED       = "DISPATCHED"        # 已派工
SEALED_HOLD      = "SEALED_HOLD"       # 封存暂缓 (冷库封存开关拉起)
QUEUED_NO_STAFF  = "QUEUED_NO_STAFF"   # 排队待人 (化验员名额清零)
NO_CANDIDATE     = "NO_CANDIDATE"      # 前缀下无在库批次

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL    NOT NULL,
    prefix     TEXT    NOT NULL,
    shift      TEXT    NOT NULL,
    zone       TEXT,
    code       TEXT,
    weight     INTEGER,
    loc        TEXT,
    gen        INTEGER,
    status     TEXT    NOT NULL,
    quota_left INTEGER,
    sealed     INTEGER NOT NULL
)"""


class DispatchStation:
    def __init__(self, kernel: Kernel, db_path):
        self.k = kernel
        self.db = sqlite3.connect(db_path)
        self.db.execute(_SCHEMA)
        self.db.commit()
        self._sealed = {}   # zone -> bool
        self._quota  = {}   # (zone, shift) -> 剩余名额

    # ---- 开关与名额 ----
    def set_seal(self, zone, on: bool):
        self._sealed[zone] = bool(on)

    def set_quota(self, zone, shift, n: int):
        self._quota[(zone, shift)] = int(n)

    def sealed(self, zone):
        return self._sealed.get(zone, False)

    def quota(self, zone, shift):
        return self._quota.get((zone, shift), 0)

    # ---- 派单 ----
    def inspect(self, prefix, shift):
        """对字面前缀复查头号待检批并派工, 返回 order_id."""
        self.k.rebuild()                       # 防陈旧视图未刷新
        top = self.k.top1(prefix, "dense")     # (code, weight, loc, gen) or None
        if top is None:
            return self._book(prefix, shift, None, None, None, None,
                              NO_CANDIDATE, None, None)
        code, weight, loc, gen = top
        zone = code.split("-", 1)[0]
        sealed = self.sealed(zone)
        qleft = self.quota(zone, shift)
        if sealed:
            status = SEALED_HOLD
        elif qleft <= 0:
            status = QUEUED_NO_STAFF
        else:
            status = DISPATCHED
            self._quota[(zone, shift)] = qleft - 1
        return self._book(prefix, shift, zone, code, weight, loc,
                          status, qleft, sealed, gen)

    def _book(self, prefix, shift, zone, code, weight, loc, status, qleft, sealed, gen=None):
        cur = self.db.execute(
            "INSERT INTO orders(ts,prefix,shift,zone,code,weight,loc,gen,status,quota_left,sealed)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), prefix, shift, zone, code, weight, loc, gen,
             status, qleft, int(bool(sealed)) if sealed is not None else 0))
        self.db.commit()
        return cur.lastrowid

    # ---- 老单检索: 定格发单原状 ----
    def get_order(self, order_id):
        row = self.db.execute(
            "SELECT order_id,ts,prefix,shift,zone,code,weight,loc,gen,status,quota_left,sealed"
            " FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if row is None:
            return None
        keys = ("order_id", "ts", "prefix", "shift", "zone", "code",
                "weight", "loc", "gen", "status", "quota_left", "sealed")
        return dict(zip(keys, row))

    def all_orders(self):
        return [self.get_order(r[0]) for r in
                self.db.execute("SELECT order_id FROM orders ORDER BY order_id")]

    def close(self):
        self.db.close()
