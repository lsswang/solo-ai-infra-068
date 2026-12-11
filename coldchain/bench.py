#!/usr/bin/env python3
"""性能基准: 22 万初建 + 8 轮增删改至 23.2 万 + 16,000 次前缀检索.

单核 (sched_setaffinity), 连跨界 (ctypes) 和落库 (SQLite) 测满 5 轮取中数。
报告: 初建 / 更新(含逐轮重建索引) / 双视图检索 分项开销,
      相对纯解释器加速比, 峰值内存 (VmHWM)。
断言: 单视图检索相 < 1s, 加速比 >= 30x, 峰值内存 <= 220MB,
      双视图逐条摘要一致, 抽样 300 条与解释器参照零偏差。
"""
import hashlib
import os
import random
import sqlite3
import statistics
import time

from kernel import Kernel, QRES_SIZE

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
OUT  = os.path.join(HERE, "out")
DB   = os.path.join(OUT, "bench.db")
RUNS = 5
MEM_LIMIT = 220 * 1024 * 1024

os.sched_setaffinity(0, {0})          # 单核
random.seed(445)


def load_queries():
    qs = []
    with open(os.path.join(DATA, "queries.tsv")) as f:
        for line in f:
            p, k = line.rstrip("\n").split("\t")
            qs.append((p, int(k)))
    return qs


def load_expected_sample(sample_qids):
    """从 expected.tsv 抽取指定 qid 的参照行 (流式)."""
    want = {q: [] for q in sample_qids}
    path = os.path.join(OUT, "expected.tsv")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        for line in f:
            qid, _, code, w, loc, g = line.rstrip("\n").split("\t")
            qid = int(qid)
            if qid in want:
                want[qid].append((code, int(w), loc, int(g)))
    return want


def vmhwm_kb():
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmHWM"):
                return int(line.split()[1])
    return 0


def one_run(run_id, queries, db):
    k = Kernel()
    # ---- 初建 ----
    t0 = time.perf_counter_ns()
    with open(os.path.join(DATA, "initial.tsv")) as f:
        for line in f:
            code, w, loc = line.rstrip("\n").split("\t")
            k.insert(code, int(w), loc)
    k.rebuild()
    t_build = time.perf_counter_ns() - t0

    # ---- 8 轮增删改 (每轮后重建双视图索引) ----
    t0 = time.perf_counter_ns()
    cur_round, nops = 1, 0
    with open(os.path.join(DATA, "rounds.tsv")) as f:
        for line in f:
            rnd, op, code, w, loc = line.rstrip("\n").split("\t")
            rnd = int(rnd)
            while cur_round < rnd:          # 进入新一轮前重建上一轮索引
                k.rebuild()
                cur_round += 1
            if op == "ins":
                k.insert(code, int(w), loc)
            elif op == "del":
                k.deactivate(code)
            else:
                k.update(code, int(w))
            nops += 1
    k.rebuild()
    t_update = time.perf_counter_ns() - t0
    assert k.count() == 232_000, k.count()

    # ---- 16,000 次检索 x 双视图 (跨界 + 落库) ----
    t_query = {}
    digests = {}
    for view in ("dense", "skip"):
        t0 = time.perf_counter_ns()
        rows = []
        for qid, (p, kk) in enumerate(queries):
            n = k.query_n(p, kk, view)
            dg = hashlib.blake2b(k.view[: n * QRES_SIZE], digest_size=8).hexdigest()
            top_code = top_w = None
            if n:
                r = k.buf[0]
                top_code = r.code.split(b"\0", 1)[0].decode()
                top_w = r.weight
            rows.append((run_id, view, qid, n, top_code, top_w, dg))
            if view == "dense":
                digests[qid] = dg
            else:
                assert digests[qid] == dg, f"view mismatch qid={qid}"
        db.executemany(
            "INSERT INTO results(run,view,qid,cnt,top_code,top_weight,digest)"
            " VALUES(?,?,?,?,?,?,?)", rows)
        db.commit()
        t_query[view] = time.perf_counter_ns() - t0
    mem = vmhwm_kb() * 1024
    kmem = k.mem_bytes()
    k.close()
    return t_build, t_update, t_query["dense"], t_query["skip"], mem, kmem


def main():
    queries = load_queries()
    base = {}
    with open(os.path.join(OUT, "baseline.txt")) as f:
        for line in f:
            kk, vv = line.strip().split("=")
            base[kk] = float(vv)
    interpreter_secs = base["interpreter_query_seconds"]

    if os.path.exists(DB):
        os.remove(DB)
    db = sqlite3.connect(DB)
    db.execute("""CREATE TABLE results(
        run INT, view TEXT, qid INT, cnt INT,
        top_code TEXT, top_weight INTEGER, digest TEXT)""")

    stats = {"build": [], "update": [], "dense": [], "skip": [], "mem": []}
    kmem_last = 0
    for r in range(RUNS):
        tb, tu, td, ts, mem, kmem = one_run(r, queries, db)
        stats["build"].append(tb / 1e9)
        stats["update"].append(tu / 1e9)
        stats["dense"].append(td / 1e9)
        stats["skip"].append(ts / 1e9)
        stats["mem"].append(mem)
        kmem_last = kmem
        print(f"run{r}: build={tb/1e9:.3f}s update={tu/1e9:.3f}s "
              f"dense={td/1e9:.3f}s skip={ts/1e9:.3f}s mem={mem/2**20:.0f}MB", flush=True)

    med = {kk: statistics.median(v) for kk, v in stats.items()}
    peak_mem = max(stats["mem"])

    # ---- 抽样 300 条与解释器参照比对 ----
    sample = sorted(random.sample(range(len(queries)), 300))
    want = load_expected_sample(set(sample))
    if want is not None:
        k = Kernel()
        with open(os.path.join(DATA, "initial.tsv")) as f:
            for line in f:
                code, w, loc = line.rstrip("\n").split("\t")
                k.insert(code, int(w), loc)
        with open(os.path.join(DATA, "rounds.tsv")) as f:
            for line in f:
                _, op, code, w, loc = line.rstrip("\n").split("\t")
                if op == "ins":
                    k.insert(code, int(w), loc)
                elif op == "del":
                    k.deactivate(code)
                else:
                    k.update(code, int(w))
        k.rebuild()
        bad = 0
        for qid in sample:
            p, kk = queries[qid]
            got = k.query(p, kk, "dense")
            if got != want[qid]:
                bad += 1
                print(f"  SAMPLE MISMATCH qid={qid} prefix={p!r}")
        k.close()
        assert bad == 0, f"{bad} sample mismatches"
        print(f"sample check: 300 queries vs interpreter reference OK")

    q_dense, q_skip = med["dense"], med["skip"]
    sp_dense = interpreter_secs / q_dense
    sp_skip = interpreter_secs / q_skip
    print("\n================ 基准报告 (5 轮中数, 单核) ================")
    print(f"初建 (220,000 插入+建索引)      : {med['build']*1e3:8.1f} ms")
    print(f"更新 (8 轮 22,401 操作+逐轮重建): {med['update']*1e3:8.1f} ms")
    print(f"检索 密排视图 16,000 次(含落库) : {q_dense*1e3:8.1f} ms")
    print(f"检索 反序跳读 16,000 次(含落库) : {q_skip*1e3:8.1f} ms")
    print(f"纯解释器基线 16,000 次          : {interpreter_secs*1e3:8.1f} ms")
    print(f"加速比  密排={sp_dense:.0f}x  跳读={sp_skip:.0f}x")
    print(f"峰值内存 VmHWM={peak_mem/2**20:.1f} MB (内核自报 {kmem_last/2**20:.1f} MB)")
    ok = (q_dense < 1.0 and q_skip < 1.0 and sp_dense >= 30 and sp_skip >= 30
          and peak_mem <= MEM_LIMIT)
    print("VERDICT:", "PASS" if ok else "FAIL",
          f"(检索<1s: {q_dense<1.0 and q_skip<1.0}, >=30x: {sp_dense>=30 and sp_skip>=30}, "
          f"<=220MB: {peak_mem<=MEM_LIMIT})")
    db.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
