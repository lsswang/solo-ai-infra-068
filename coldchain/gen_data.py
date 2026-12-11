#!/usr/bin/env python3
"""冷链批次工作负载生成器 (确定性种子).

产出:
  data/initial.tsv   code<TAB>weight<TAB>loc           (220,000 在库批次)
  data/rounds.tsv    round<TAB>op<TAB>code<TAB>weight<TAB>loc
                     op: ins(新增/复活) del(停用) upd(改权)   (8 轮, 止于 232,000)
  data/queries.tsv   prefix<TAB>k                       (16,000 条字面子前缀检索)
  data/meta.json     生成摘要

内嵌回归锚点:
  - 权值全域 60-bit 大整数, 另植 2^32 边界对 / 9e18 等权簇 / 近 2^63 峰值,
    专杀"窄整型截断把大权重排到尾巴"的旧 bug;
  - IC 温区在第 5~8 轮被整区停用 (全停温区);
  - 空前缀 / 无命中 / 超编码长度前缀 / 不足 K 条 / K=0 / 等权簇 查询俱全。
"""
import json
import os
import random

rng = random.Random(20261210)
BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(BASE, exist_ok=True)

ZONES = {
    "FZ": ["DAIR", "MEAT", "SEAF", "VEGE", "FRUT"],
    "CH": ["DAIR", "MEAT", "DELI", "BAKR", "BEVR"],
    "CO": ["VEGE", "FRUT", "BAKR", "DELI"],
    "RT": ["BEVR", "BAKR", "SNCK", "CANN"],
    "DE": ["MEAT", "SEAF", "ICRM"],
    "IC": ["ICRM", "DAIR"],          # 小温区, 将被整区停用
}
INITIAL_TOTAL = 220_000
FINAL_TOTAL   = 232_000
IC_INITIAL    = {"IC-ICRM": 300, "IC-DAIR": 200}

combo_seq = {}                       # (zone, cat) -> 下一序号
records   = {}                       # code -> [weight, loc, gen, active]
all_codes = []                       # 曾出现的全部编码(含停用)
initial_codes = set()                # 初始 220,000 批

def alloc_code(zone, cat):
    s = combo_seq.get((zone, cat), 0)
    combo_seq[(zone, cat)] = s + 1
    return f"{zone}-{cat}-{s:06d}"

def make_loc(zone, seq_hint):
    return f"{zone}R{seq_hint % 37 + 1:02d}-{seq_hint * 7 % 173 + 1:03d}"

def add_batch(zone, cat, weight=None):
    code = alloc_code(zone, cat)
    w = weight if weight is not None else rng.getrandbits(60)
    records[code] = [w, make_loc(zone, combo_seq[(zone, cat)]), 1, True]
    all_codes.append(code)
    initial_codes.add(code)
    return code

# ---------------- 初始 220,000 ----------------
combos = [(z, c) for z, cats in ZONES.items() for c in cats]
small = {("IC", "ICRM"): IC_INITIAL["IC-ICRM"], ("IC", "DAIR"): IC_INITIAL["IC-DAIR"]}
big_combos = [zc for zc in combos if zc not in small]
rest = INITIAL_TOTAL - sum(small.values())
base, rem = divmod(rest, len(big_combos))
for i, (z, c) in enumerate(big_combos):
    n = base + (1 if i < rem else 0)
    for _ in range(n):
        add_batch(z, c)
for (z, c), n in small.items():
    for _ in range(n):
        add_batch(z, c)
assert sum(1 for r in records.values() if r[3]) == INITIAL_TOTAL

# ---------------- 回归锚点 ----------------
PROTECT = set()   # 不参与随机停用/改权, 保证锚点存活

def plant(code, weight):
    assert code in records, code
    records[code][0] = weight
    PROTECT.add(code)

# 近 2^63 峰值 (int64 安全, uint64 不截断): 初始全局头号
plant("FZ-SEAF-000777", 9_223_372_036_854_775_500)
# 40 条等权簇 (9e18, 高于一切 60-bit 随机值): 专测等权按编码升序
TIE_W = 9_000_000_000_000_000_000
TIE_CODES = [f"CH-DAIR-{s:06d}" for s in range(100, 140)]
for c in TIE_CODES:
    plant(c, TIE_W)
# 2^32 边界对: 4_294_967_296 必须排在 4_294_967_295 之前 (窄 32 位会截平)
plant("CO-VEGE-000001", 4_294_967_295)
plant("CO-VEGE-000002", 4_294_967_296)
# RT 温区地面峰值
plant("RT-BEVR-000003", 8_500_000_000_000_000_000)

# 建库状态快照 (initial.tsv 必须落原始权值, 轮内改权由 rounds.tsv 记录)
initial_snapshot = {c: (records[c][0], records[c][1]) for c in initial_codes}

# ---------------- 8 轮增删改 ----------------
ops = []            # (round, op, code, weight, loc)
round_of = {}       # code -> 停用轮次(供查询集挑停用码)

def rand_active(exclude_ic=False):
    while True:
        c = rng.choice(all_codes)
        r = records[c]
        if r[3] and c not in PROTECT and not (exclude_ic and c.startswith("IC-")):
            return c

def do_ins(code, w, loc):
    r = records.get(code)
    if r is None:
        records[code] = [w, loc, 1, True]
        all_codes.append(code)
    else:
        r[0], r[1], r[2], r[3] = w, loc, r[2] + 1, True
    ops.append((None, "ins", code, w, loc))

def do_del(code):
    records[code][3] = False
    ops.append((None, "del", code, "", ""))

def do_upd(code, w):
    r = records[code]
    r[0] = w; r[2] += 1
    ops.append((None, "upd", code, w, ""))

IC_INSERT_ROUNDS = {1: 40, 2: 40, 3: 40, 4: 40}     # IC 前 4 轮少量入库
IC_DEACT_PER_ROUND = 165                              # 第 5~8 轮整区停用 660 条
REACT_ROUNDS = {2: 4, 4: 4, 6: 4}                     # 复活已停用批次

def gen_round(rnd, n_ins, n_del, n_upd):
    start = len(ops)
    # 新增
    ic_new = IC_INSERT_ROUNDS.get(rnd, 0)
    for i in range(n_ins):
        if i < ic_new:
            z, c = "IC", rng.choice(ZONES["IC"])
        else:
            z, c = rng.choice(big_combos)
        code = alloc_code(z, c)
        w = rng.getrandbits(60)
        records[code] = [w, make_loc(z, combo_seq[(z, c)]), 1, True]
        all_codes.append(code)
        ops.append((rnd, "ins", code, w, records[code][1]))
    # 第 3 轮植入更高风险新批 (换榜锚点: 全局头号易主)
    if rnd == 3:
        code = alloc_code("FZ", "SEAF")
        records[code] = [9_223_372_036_854_775_600, make_loc("FZ", 999), 1, True]
        all_codes.append(code)
        PROTECT.add(code)
        ops.append((rnd, "ins", code, 9_223_372_036_854_775_600, records[code][1]))
    # 复活
    for _ in range(REACT_ROUNDS.get(rnd, 0)):
        while True:
            c = rng.choice(all_codes)
            r = records[c]
            if not r[3] and not c.startswith("IC-"):
                break
        w = rng.getrandbits(60)
        loc = make_loc(c[:2], rng.randint(1, 999))
        r[0], r[1], r[2], r[3] = w, loc, r[2] + 1, True
        ops.append((rnd, "ins", c, w, loc))
    # 停用
    n_ic = IC_DEACT_PER_ROUND if rnd >= 5 else 0
    ic_alive = [c for c in all_codes if c.startswith("IC-") and records[c][3]]
    rng.shuffle(ic_alive)
    for c in ic_alive[:n_ic]:
        do_del(c)
        round_of[c] = rnd
    for _ in range(n_del - min(n_ic, len(ic_alive))):
        c = rand_active(exclude_ic=True)
        do_del(c)
        round_of[c] = rnd
    # 改权
    for _ in range(n_upd):
        c = rand_active(exclude_ic=False)
        do_upd(c, rng.getrandbits(60))
    # 第 5 轮定向改权: CH-MEAT 地面峰值
    if rnd == 5:
        c = "CH-MEAT-000500"
        if records[c][3]:
            do_upd(c, 8_800_000_000_000_000_000)
            PROTECT.add(c)
    # 回填轮次
    for i in range(start, len(ops)):
        o = ops[i]
        ops[i] = (rnd, o[1], o[2], o[3], o[4])

for rnd in range(1, 8):
    gen_round(rnd, n_ins=1500, n_del=350, n_upd=600)
# 第 8 轮: 动态补足到 232,000
active_now = sum(1 for r in records.values() if r[3])
n_del8 = 350
need_ins = FINAL_TOTAL - active_now + n_del8
gen_round(8, n_ins=need_ins, n_del=n_del8, n_upd=600)
final_active = sum(1 for r in records.values() if r[3])
assert final_active == FINAL_TOTAL, final_active
assert not any(records[c][3] for c in all_codes if c.startswith("IC-")), "IC 温区应整区停用"

# ---------------- 16,000 条查询 ----------------
queries = []
for _ in range(800):    queries.append(("", rng.choice([1, 10, 100, 500])))
for _ in range(4800):   queries.append((f"{rng.choice(list(ZONES))}-", rng.choice([1, 5, 10, 50])))
for _ in range(5550):
    z, c = rng.choice(combos)
    queries.append((f"{z}-{c}", rng.choice([1, 3, 10, 100])))
for _ in range(3200):   # 深前缀, 部分命中数 < K
    z, c = rng.choice(combos)
    digits = rng.choice([1, 2, 4, 5])
    p = "".join(rng.choice("0123456789") for _ in range(digits))
    queries.append((f"{z}-{c}-{p}", rng.choice([1, 10, 100])))
NO_HIT = ["ZZ-", "FZ-ZZZZ", "IC-XXXX", "A", "-", "FZ-DAIR-0000000",
          "CH-MEAT-9", "RT-XXXX-000001", "DE-MEAT-8", "QW"]
for _ in range(800):    queries.append((rng.choice(NO_HIT), rng.choice([1, 10, 100])))
final_active_codes = [c for c in all_codes if records[c][3]]
final_dead_codes   = [c for c in all_codes if not records[c][3]]
for _ in range(200):    queries.append((rng.choice(final_active_codes), 1))
for _ in range(200):    queries.append((rng.choice(final_dead_codes), 1))   # 停用码 -> 空
for _ in range(400):    queries.append((rng.choice(["CH-DAIR-0001", "CH-DAIR-000"]), 50))
for _ in range(50):     queries.append((rng.choice(["FZ-", "CH-DAIR", ""]), 0))
assert len(queries) == 16_000, len(queries)
rng.shuffle(queries)

# ---------------- 落盘 ----------------
# 初始批 = 建库阶段的 220,000 条 (落建库时快照的原始权值/库位)
with open(os.path.join(BASE, "initial.tsv"), "w") as f:
    for code in all_codes:
        if code in initial_codes:
            w, loc = initial_snapshot[code]
            f.write(f"{code}\t{w}\t{loc}\n")

with open(os.path.join(BASE, "rounds.tsv"), "w") as f:
    for rnd, op, code, w, loc in ops:
        f.write(f"{rnd}\t{op}\t{code}\t{w}\t{loc}\n")

with open(os.path.join(BASE, "queries.tsv"), "w") as f:
    for p, k in queries:
        f.write(f"{p}\t{k}\n")

n_ins = sum(1 for o in ops if o[1] == "ins")
n_del = sum(1 for o in ops if o[1] == "del")
n_upd = sum(1 for o in ops if o[1] == "upd")
meta = {
    "initial": INITIAL_TOTAL, "final": FINAL_TOTAL,
    "rounds": 8, "ops": {"ins": n_ins, "del": n_del, "upd": n_upd},
    "queries": len(queries),
    "tie_cluster": {"prefix": "CH-DAIR-0001", "weight": TIE_W, "size": 40},
    "top_after_round3": 9_223_372_036_854_775_600,
    "ic_zone_retired": True,
}
with open(os.path.join(BASE, "meta.json"), "w") as f:
    json.dump(meta, f, ensure_ascii=False, indent=2)
print(f"initial={INITIAL_TOTAL} final={final_active} ops: ins={n_ins} del={n_del} upd={n_upd} queries={len(queries)}")
