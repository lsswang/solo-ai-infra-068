// ============================================================================
// 冷链批次前缀聚合内核 (natively compiled prefix aggregation kernel)
//
// 语义:
//   - 批次编码: 定长 ASCII 字符串 ("温区-货类-序号", 如 "FZ-DAIR-000001")
//   - 权值:     uint64 大整数 (严防窄位截断)
//   - 排序:     权值降序, 等权依批次编码升序 (靠前者胜)
//   - 操作:     insert(新增/复活) / deactivate(停用) / update(改权, 代次+1)
//   - 查询:     任意字面子前缀 -> 在库批次中 Top-K
//
// 双视图:
//   1) 密排数组 (dense):   编码升序排序数组 + 线段树(区间最优) -> 堆式选取 Top-K
//   2) 反序跳读 (skip):    编码降序数组 + 分块最大值摘要 -> 顺序扫描按块跳过
// 两视图结构独立, 结果必须与纯解释器参照零偏差吻合。
// ============================================================================
#include <cstdint>
#include <cstring>
#include <vector>
#include <algorithm>
#include <unordered_map>

extern "C" {

// 跨边界结果行 (与 ctypes 布局一致)
typedef struct {
    char     code[16];   // 批次编码 (零填充)
    uint64_t weight;     // 大整数权值
    char     loc[12];    // 库位
    uint32_t gen;        // 代次 (改权/复活递增)
} QRes;

void*  kp_create();
void   kp_free(void*);
void   kp_insert(void*, const char* code, uint64_t w, const char* loc);
void   kp_deactivate(void*, const char* code);
void   kp_update(void*, const char* code, uint64_t w);
void   kp_rebuild(void*);
int    kp_query_dense(void*, const char* prefix, int k, QRes* out);
int    kp_query_skip (void*, const char* prefix, int k, QRes* out);
uint64_t kp_count(void*);   // 在库(未停用)批次数
uint64_t kp_mem(void*);     // 内核侧占用估算(字节)

}

namespace kprefix {

struct Code {
    char b[16];  // 零填充定长编码; memcmp 序 == 字符串字典序 ('\0' < 任何可打印字符)
};

inline int codeCmp(const Code& a, const Code& b) {
    return std::memcmp(a.b, b.b, 16);
}

struct CodeHash {
    std::size_t operator()(const Code& c) const noexcept {
        uint64_t x, y;
        std::memcpy(&x, c.b, 8);
        std::memcpy(&y, c.b + 8, 8);
        x ^= y + 0x9E3779B97F4A7C15ull + (x << 6) + (x >> 2);
        x ^= x >> 33; x *= 0xff51afd7ed558ccdull; x ^= x >> 33;
        return (std::size_t)x;
    }
};
struct CodeEq {
    bool operator()(const Code& a, const Code& b) const noexcept { return codeCmp(a, b) == 0; }
};

struct Rec {
    Code     code;     // 16
    uint64_t weight;   // 8
    char     loc[12];  // 12
    uint32_t gen;      // 4
    uint8_t  active;   // 1
};

// 全序: 权值降序, 等权编码升序
inline bool better(const Rec& a, const Rec& b) {
    if (a.weight != b.weight) return a.weight > b.weight;
    return codeCmp(a.code, b.code) < 0;
}

void setCode(Code& c, const char* s) {
    std::memset(c.b, 0, 16);
    std::strncpy(c.b, s, 15);
}
void setLoc(char* dst, const char* s) {
    std::memset(dst, 0, 12);
    std::strncpy(dst, s, 11);
}

struct Kernel {
    std::unordered_map<Code, Rec, CodeHash, CodeEq> mp;  // 全量状态(含停用)
    std::vector<Rec> dense;    // 视图1: 在库批次, 编码升序密排
    std::vector<Rec> rdense;   // 视图2: 在库批次, 编码降序(反序)
    std::vector<int> seg;      // 线段树: 区间最优下标(相对 dense)
    std::vector<int> bmax;     // 跳读摘要: 每块最优下标(相对 rdense)
    size_t S = 1;              // 线段树底宽(2 的幂)
    static constexpr size_t BLK = 64;   // 跳读块长
    bool dirty = false;

    Kernel() { mp.reserve(1 << 19); }

    int pickDense(int i, int j) const {
        if (i < 0) return j;
        if (j < 0) return i;
        return better(dense[i], dense[j]) ? i : j;
    }
    int pickRev(int i, int j) const {
        if (i < 0) return j;
        if (j < 0) return i;
        return better(rdense[i], rdense[j]) ? i : j;
    }

    // 新增; 已存在(含停用)则复活/改权, 代次+1
    void insert(const char* code, uint64_t w, const char* loc) {
        Code c; setCode(c, code);
        auto it = mp.find(c);
        if (it == mp.end()) {
            Rec r{};
            r.code = c; r.weight = w; r.gen = 1; r.active = 1;
            setLoc(r.loc, loc);
            mp.emplace(c, r);
        } else {
            Rec& r = it->second;
            r.weight = w; r.active = 1; r.gen += 1;
            setLoc(r.loc, loc);
        }
        dirty = true;
    }
    // 停用出库
    void deactivate(const char* code) {
        Code c; setCode(c, code);
        auto it = mp.find(c);
        if (it != mp.end() && it->second.active) { it->second.active = 0; dirty = true; }
    }
    // 改权, 代次+1 (停用批次不改)
    void update(const char* code, uint64_t w) {
        Code c; setCode(c, code);
        auto it = mp.find(c);
        if (it != mp.end() && it->second.active) { it->second.weight = w; it->second.gen += 1; dirty = true; }
    }

    void rebuild() {
        dense.clear();
        dense.reserve(mp.size());
        for (const auto& kv : mp) if (kv.second.active) dense.push_back(kv.second);
        std::sort(dense.begin(), dense.end(),
                  [](const Rec& a, const Rec& b){ return codeCmp(a.code, b.code) < 0; });
        rdense.assign(dense.rbegin(), dense.rend());

        const size_t n = dense.size();
        S = 1; while (S < n) S <<= 1;
        seg.assign(2 * S, -1);
        for (size_t i = 0; i < n; ++i) seg[S + i] = (int)i;
        for (size_t i = S - 1; i >= 1; --i) seg[i] = pickDense(seg[2*i], seg[2*i+1]);

        const size_t m = rdense.size();
        const size_t nb = (m + BLK - 1) / BLK;
        bmax.assign(nb, -1);
        for (size_t b = 0; b < nb; ++b) {
            int best = -1;
            size_t lo = b * BLK, hi = lo + BLK; if (hi > m) hi = m;
            for (size_t i = lo; i < hi; ++i) best = pickRev(best, (int)i);
            bmax[b] = best;
        }
        dirty = false;
    }

    // 前缀 p -> 键区间 [loKey, hiKey): loKey = p + 0x00..., hiKey = p + 0xFF...
    static void makeKeys(const char* prefix, Code& lo, Code& hi) {
        size_t len = std::strlen(prefix);
        if (len > 16) len = 16;
        std::memset(lo.b, 0, 16);
        std::memset(hi.b, 0, 16);
        std::memcpy(lo.b, prefix, len);
        std::memcpy(hi.b, prefix, len);
        for (size_t i = len; i < 16; ++i) hi.b[i] = (char)0xFF;
    }

    // 密排视图: 首个 code >= key 的下标
    size_t lowerBound(const Code& key) const {
        size_t lo = 0, hi = dense.size();
        while (lo < hi) {
            size_t mid = (lo + hi) >> 1;
            if (codeCmp(dense[mid].code, key) < 0) lo = mid + 1; else hi = mid;
        }
        return lo;
    }
    // 反序视图(降序): greaterThan=true -> 首个 !(code > key); false -> 首个 !(code >= key)
    size_t partPoint(const Code& key, bool greaterThan) const {
        size_t lo = 0, hi = rdense.size();
        while (lo < hi) {
            size_t mid = (lo + hi) >> 1;
            int c = codeCmp(rdense[mid].code, key);
            bool pred = greaterThan ? (c > 0) : (c >= 0);
            if (pred) lo = mid + 1; else hi = mid;
        }
        return lo;
    }

    static void fillOut(QRes& o, const Rec& r) {
        std::memcpy(o.code, r.code.b, 16);
        o.weight = r.weight;
        std::memcpy(o.loc, r.loc, 12);
        o.gen = r.gen;
    }

    // ---- 视图1: 密排数组 + 线段树堆式选取 ----
    int queryDense(const char* prefix, int K, QRes* out) {
        if (dirty) rebuild();
        if (K <= 0 || dense.empty()) return 0;
        Code loK, hiK; makeKeys(prefix, loK, hiK);
        size_t lo = lowerBound(loK);
        size_t hi = lowerBound(hiK);
        if (lo >= hi) return 0;

        // 区间 [lo,hi) 的线段树规范分解 (<= 2*log2(n) 个节点)
        int nodes[64]; int nc = 0;
        size_t l = lo + S, r = hi + S;
        while (l < r) {
            if (l & 1) nodes[nc++] = (int)l++;
            if (r & 1) { --r; nodes[nc++] = (int)r; }
            l >>= 1; r >>= 1;
        }
        // 大顶堆: 堆顶 = 当前候选最优的节点; 弹出叶子即产出, 弹出内部节点则下放孩子
        auto worse = [&](int a, int b) { return better(dense[seg[b]], dense[seg[a]]); };
        std::vector<int> heap(nodes, nodes + nc);
        std::make_heap(heap.begin(), heap.end(), worse);
        int cnt = 0;
        while (!heap.empty() && cnt < K) {
            std::pop_heap(heap.begin(), heap.end(), worse);
            int v = heap.back(); heap.pop_back();
            if ((size_t)v >= S) {                 // 叶子: 产出一条
                fillOut(out[cnt++], dense[seg[v]]);
            } else {                              // 内部: 孩子入堆
                heap.push_back(2*v);   std::push_heap(heap.begin(), heap.end(), worse);
                heap.push_back(2*v+1); std::push_heap(heap.begin(), heap.end(), worse);
            }
        }
        return cnt;
    }

    // ---- 视图2: 反序跳读 (降序数组 + 分块摘要跳块扫描) ----
    int querySkip(const char* prefix, int K, QRes* out) {
        if (dirty) rebuild();
        if (K <= 0 || rdense.empty()) return 0;
        Code loK, hiK; makeKeys(prefix, loK, hiK);
        size_t lo = partPoint(hiK, true);    // 首个 code <= hiKey
        size_t hi = partPoint(loK, false);   // 首个 code <  loKey
        if (lo >= hi) return 0;

        // 小顶堆(堆顶为当前 Top-K 中最差者), 容量 K.
        // std::*_heap 以 comp 的"最大元"为堆顶: comp=better 时堆顶 = 不比任何人优 = 最差者.
        auto comp = [&](int a, int b) { return better(rdense[a], rdense[b]); };
        std::vector<int> heap; heap.reserve((size_t)K);
        auto consider = [&](int i) {
            if ((int)heap.size() < K) {
                heap.push_back(i); std::push_heap(heap.begin(), heap.end(), comp);
            } else if (better(rdense[i], rdense[heap[0]])) {
                std::pop_heap(heap.begin(), heap.end(), comp);
                heap.back() = i; std::push_heap(heap.begin(), heap.end(), comp);
            }
        };
        const size_t n = rdense.size();
        size_t b0 = lo / BLK, b1 = (hi - 1) / BLK;
        for (size_t b = b0; b <= b1; ++b) {
            size_t blo = b * BLK, bhi = blo + BLK; if (bhi > n) bhi = n;
            size_t s = blo > lo ? blo : lo;
            size_t e = bhi < hi ? bhi : hi;
            bool full = (s == blo && e == bhi);
            if (full && (int)heap.size() == K) {
                int bm = bmax[b];
                // 块内最优都挤不进当前 Top-K -> 整块跳读
                if (bm >= 0 && !better(rdense[bm], rdense[heap[0]])) continue;
            }
            for (size_t i = s; i < e; ++i) consider((int)i);
        }
        std::vector<int> idx; idx.reserve(heap.size());
        for (int i : heap) idx.push_back(i);
        std::sort(idx.begin(), idx.end(),
                  [&](int a, int b){ return better(rdense[a], rdense[b]); });
        int cnt = 0;
        for (int i : idx) fillOut(out[cnt++], rdense[i]);
        return cnt;
    }
};

} // namespace kprefix

using kprefix::Kernel;

void* kp_create() { return new Kernel(); }
void  kp_free(void* p) { delete (Kernel*)p; }
void  kp_insert(void* p, const char* code, uint64_t w, const char* loc) {
    ((Kernel*)p)->insert(code, w, loc);
}
void  kp_deactivate(void* p, const char* code) { ((Kernel*)p)->deactivate(code); }
void  kp_update(void* p, const char* code, uint64_t w) { ((Kernel*)p)->update(code, w); }
void  kp_rebuild(void* p) { ((Kernel*)p)->rebuild(); }
int   kp_query_dense(void* p, const char* prefix, int k, QRes* out) {
    return ((Kernel*)p)->queryDense(prefix, k, out);
}
int   kp_query_skip(void* p, const char* prefix, int k, QRes* out) {
    return ((Kernel*)p)->querySkip(prefix, k, out);
}
uint64_t kp_count(void* p) {
    const Kernel* k = (const Kernel*)p;
    uint64_t n = 0;
    for (const auto& kv : k->mp) n += kv.second.active;
    return n;
}
uint64_t kp_mem(void* p) {
    const Kernel* k = (const Kernel*)p;
    uint64_t bytes = 0;
    bytes += (uint64_t)k->mp.bucket_count() * sizeof(void*);
    bytes += (uint64_t)k->mp.size() * (sizeof(kprefix::Code) + sizeof(kprefix::Rec) + 32);
    bytes += (uint64_t)k->dense.capacity()  * sizeof(kprefix::Rec);
    bytes += (uint64_t)k->rdense.capacity() * sizeof(kprefix::Rec);
    bytes += (uint64_t)k->seg.capacity()  * sizeof(int);
    bytes += (uint64_t)k->bmax.capacity() * sizeof(int);
    return bytes;
}
