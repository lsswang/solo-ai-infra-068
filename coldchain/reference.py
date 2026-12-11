#!/usr/bin/env python3
"""纯解释器参照 (旧版全表扫描过滤排序) —— 正确性 oracle + 性能基线.

语义与内核严格一致:
  insert(code,w,loc): 新增; 已存在(含停用)则复活/改权, 代次+1
  deactivate(code):   停用出库
  update(code,w):     在库批次改权, 代次+1 (停用批次不改)
  query(prefix,k):    在库批次中编码带字面前缀者, 按 (权值降序, 编码升序) 取前 k

输出:
  out/expected.tsv   qid<TAB>rank<TAB>code<TAB>weight<TAB>loc<TAB>gen  (按 qid 有序)
  out/baseline.txt   解释器 16,000 次检索耗时(秒), 作为性能基线
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
OUT  = os.path.join(HERE, "out")
os.makedirs(OUT, exist_ok=True)


class Interpreter:
    """旧版抽检排班: 每次检索全表扫描 + 过滤 + 排序."""

    def __init__(self):
        self.rec = {}  # code -> [weight, loc, gen, active]

    def insert(self, code, w, loc):
        r = self.rec.get(code)
        if r is None:
            self.rec[code] = [w, loc, 1, True]
        else:
            r[0] = w; r[1] = loc; r[2] += 1; r[3] = True

    def deactivate(self, code):
        r = self.rec.get(code)
        if r is not None:
            r[3] = False

    def update(self, code, w):
        r = self.rec.get(code)
        if r is not None and r[3]:
            r[0] = w; r[2] += 1

    def query(self, prefix, k):
        if k <= 0:
            return []
        hits = [(c, r[0], r[1], r[2])
                for c, r in self.rec.items()
                if r[3] and c.startswith(prefix)]
        hits.sort(key=lambda t: (-t[1], t[0]))
        return hits[:k]


def load_initial(it):
    with open(os.path.join(DATA, "initial.tsv")) as f:
        for line in f:
            code, w, loc = line.rstrip("\n").split("\t")
            it.insert(code, int(w), loc)


def load_rounds(it):
    with open(os.path.join(DATA, "rounds.tsv")) as f:
        for line in f:
            _, op, code, w, loc = line.rstrip("\n").split("\t")
            if op == "ins":
                it.insert(code, int(w), loc)
            elif op == "del":
                it.deactivate(code)
            else:
                it.update(code, int(w))


def load_queries():
    qs = []
    with open(os.path.join(DATA, "queries.tsv")) as f:
        for line in f:
            p, k = line.rstrip("\n").split("\t")
            qs.append((p, int(k)))
    return qs


def main():
    t0 = time.perf_counter()
    it = Interpreter()
    load_initial(it)
    load_rounds(it)
    queries = load_queries()
    n_active = sum(1 for r in it.rec.values() if r[3])
    print(f"[ref] state ready: {len(it.rec)} codes, {n_active} active, "
          f"{len(queries)} queries ({time.perf_counter()-t0:.1f}s)", flush=True)

    t1 = time.perf_counter()
    with open(os.path.join(OUT, "expected.tsv"), "w") as f:
        for qid, (p, k) in enumerate(queries):
            for rank, (c, w, loc, g) in enumerate(it.query(p, k)):
                f.write(f"{qid}\t{rank}\t{c}\t{w}\t{loc}\t{g}\n")
            if qid % 1000 == 0:
                el = time.perf_counter() - t1
                print(f"[ref] {qid}/{len(queries)}  elapsed {el:.1f}s", flush=True)
    query_secs = time.perf_counter() - t1
    with open(os.path.join(OUT, "baseline.txt"), "w") as f:
        f.write(f"interpreter_query_seconds={query_secs:.6f}\n")
        f.write(f"queries={len(queries)}\n")
    print(f"[ref] DONE: {len(queries)} queries in {query_secs:.2f}s "
          f"({query_secs/len(queries)*1000:.2f} ms/query)", flush=True)


if __name__ == "__main__":
    sys.exit(main())
