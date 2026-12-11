#!/usr/bin/env python3
"""三边全胜校验: 密排视图 vs 反序跳读视图 vs 纯解释器参照.

Phase A: 8 轮增删改逐轮锁步 —— 每轮后双视图与活解释器在边界查询集上零偏差
         (空前缀/无命中/全停温区/不足K/等权簇/2^32 边界/精确编码/K=0).
Phase B: 终态 16,000 条检索全量比对 out/expected.tsv (逐行流式).
"""
import os
import random
import sys
import time

from kernel import Kernel
from reference import Interpreter, load_initial, load_rounds, DATA, OUT

rng = random.Random(77031)

ZONES = ["FZ", "CH", "CO", "RT", "DE", "IC"]
CATS = {"FZ": ["DAIR", "MEAT", "SEAF", "VEGE", "FRUT"],
        "CH": ["DAIR", "MEAT", "DELI", "BAKR", "BEVR"],
        "CO": ["VEGE", "FRUT", "BAKR", "DELI"],
        "RT": ["BEVR", "BAKR", "SNCK", "CANN"],
        "DE": ["MEAT", "SEAF", "ICRM"],
        "IC": ["ICRM", "DAIR"]}


def edge_queries(rnd, dead_pool, live_pool):
    """每轮的边界查询集 (~190 条)."""
    qs = []
    qs += [("", 1), ("", 10), ("", 500), ("", 0)]
    for z in ZONES:
        qs += [(f"{z}-", 1), (f"{z}-", 5), (f"{z}-", 50)]
    for z in ZONES:
        for c in CATS[z]:
            qs.append((f"{z}-{c}", 3))
    qs += [("CH-DAIR-0001", 50), ("CH-DAIR-000", 50),      # 等权簇
           ("CO-VEGE-00000", 10),                           # 2^32 边界对所在
           ("FZ-SEAF-000", 100), ("FZ-SEAF-010", 100),      # 峰值所在
           ("ZZ-", 10), ("FZ-ZZZZ", 10), ("A", 1), ("-", 5),
           ("FZ-DAIR-0000000", 3), ("IC-XXXX", 10),         # 无命中/超长
           ("IC-", 20), ("IC-ICRM", 10), ("IC-DAIR", 10)]   # 全停温区(逐轮收缩)
    for _ in range(20):                                     # 深前缀, 命中 < K
        z = rng.choice(ZONES); c = rng.choice(CATS[z])
        d = "".join(rng.choice("0123456789") for _ in range(rng.choice([4, 5])))
        qs.append((f"{z}-{c}-{d}", 100))
    for c in dead_pool[:10]:                                # 停用码 -> 空
        qs.append((c, 1))
    for c in live_pool[:10]:                                # 在库精确码 -> 单条
        qs.append((c, 1))
    return qs


def compare(tag, qid, prefix, k, got, want):
    if got != want:
        print(f"FAIL [{tag}] qid={qid} prefix={prefix!r} k={k}")
        print(f"  kernel({len(got)}): {got[:5]}")
        print(f"  oracle({len(want)}): {want[:5]}")
        return False
    return True


def main():
    t0 = time.perf_counter()
    k = Kernel()
    ref = Interpreter()

    # 建库
    with open(os.path.join(DATA, "initial.tsv")) as f:
        for line in f:
            code, w, loc = line.rstrip("\n").split("\t")
            k.insert(code, int(w), loc)
            ref.insert(code, int(w), loc)
    k.rebuild()

    # 按轮分组加载操作
    rounds = {}
    with open(os.path.join(DATA, "rounds.tsv")) as f:
        for line in f:
            rnd, op, code, w, loc = line.rstrip("\n").split("\t")
            rounds.setdefault(int(rnd), []).append((op, code, w, loc))

    dead_pool, live_pool = [], [c for c in ref.rec if ref.rec[c][3]]
    n_checked = 0
    # ---------- Phase A: 逐轮锁步 ----------
    for rnd in range(1, 9):
        for op, code, w, loc in rounds[rnd]:
            if op == "ins":
                k.insert(code, int(w), loc); ref.insert(code, int(w), loc)
            elif op == "del":
                k.deactivate(code); ref.deactivate(code)
                dead_pool.append(code)
            else:
                k.update(code, int(w)); ref.update(code, int(w))
        k.rebuild()
        assert k.count() == sum(1 for r in ref.rec.values() if r[3]), f"count mismatch round {rnd}"
        live_pool = [c for c in ref.rec if ref.rec[c][3]]
        rng.shuffle(live_pool)
        qs = edge_queries(rnd, dead_pool, live_pool)
        for qid, (p, kk) in enumerate(qs):
            want = ref.query(p, kk)
            d = k.query(p, kk, "dense")
            s = k.query(p, kk, "skip")
            if not compare(f"round{rnd}/dense", qid, p, kk, d, want):
                return 1
            if not compare(f"round{rnd}/skip", qid, p, kk, s, want):
                return 1
            n_checked += 2
        ic_alive = sum(1 for c in ref.rec if c.startswith("IC-") and ref.rec[c][3])
        print(f"[A] round {rnd}: {len(qs)} queries x2 views OK "
              f"(active={k.count()}, IC alive={ic_alive}, {time.perf_counter()-t0:.0f}s)", flush=True)

    # ---------- Phase B: 16,000 条全量比对参照输出 ----------
    exp_path = os.path.join(OUT, "expected.tsv")
    if not os.path.exists(exp_path):
        print("[B] expected.tsv 尚未生成 (reference.py 仍在后台跑), 跳过 Phase B")
        print(f"[A] PASS: {n_checked} view-results, {time.perf_counter()-t0:.1f}s")
        return 0

    queries = []
    with open(os.path.join(DATA, "queries.tsv")) as f:
        for line in f:
            p, kk = line.rstrip("\n").split("\t")
            queries.append((p, int(kk)))

    def expected_iter():
        cur_qid, cur = -1, []
        with open(exp_path) as f:
            for line in f:
                qid, rank, code, w, loc, g = line.rstrip("\n").split("\t")
                qid = int(qid)
                if qid != cur_qid:
                    if cur_qid >= 0:
                        yield cur_qid, cur
                    cur_qid, cur = qid, []
                cur.append((code, int(w), loc, int(g)))
        if cur_qid >= 0:
            yield cur_qid, cur

    exp = expected_iter()
    eqid, erows = next(exp, (None, None))
    nB = 0
    tB = time.perf_counter()
    for qid, (p, kk) in enumerate(queries):
        while eqid is not None and eqid < qid:      # 对齐 (空结果查询无行)
            eqid, erows = next(exp, (None, None))
        want = erows if eqid == qid else []
        d = k.query(p, kk, "dense")
        s = k.query(p, kk, "skip")
        if not compare("B/dense", qid, p, kk, d, want):
            return 1
        if not compare("B/skip", qid, p, kk, s, want):
            return 1
        nB += 2
        if qid % 4000 == 0:
            print(f"[B] {qid}/{len(queries)} ({time.perf_counter()-tB:.0f}s)", flush=True)
    print(f"[B] PASS: {len(queries)} queries x2 views == interpreter reference")
    print(f"ALL PASS: phaseA={n_checked} + phaseB={nB} view-results, "
          f"total {time.perf_counter()-t0:.1f}s")
    k.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
