#!/usr/bin/env python3
"""派单台场景检验: 换榜立切 / 陈旧视图未刷新 / 冷库封存 / 缺化验员 / 老单锁死."""
import os
import sys

from kernel import Kernel
from station import (DispatchStation, DISPATCHED, SEALED_HOLD,
                     QUEUED_NO_STAFF, NO_CANDIDATE)

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "out", "dispatch.db")


def main():
    if os.path.exists(DB):
        os.remove(DB)
    k = Kernel()
    # 温区 FZ (货类 DAIR) 与邻区 CH (货类 MEAT)
    k.insert("FZ-DAIR-000001", 300, "FZR01-011")     # 初始头号
    k.insert("FZ-DAIR-000002", 250, "FZR01-012")
    k.insert("FZ-DAIR-000003", 180, "FZR01-013")
    k.insert("CH-MEAT-000001", 150, "CHR01-001")     # 邻区头号
    k.insert("CH-MEAT-000002", 120, "CHR01-002")
    k.rebuild()

    st = DispatchStation(k, DB)
    st.set_quota("FZ", "day", 2)
    st.set_quota("CH", "day", 1)

    # 1) 首查 FZ-DAIR: 派单 000001@300
    o1 = st.inspect("FZ-DAIR", "day")
    r1 = st.get_order(o1)
    assert (r1["code"], r1["weight"], r1["status"]) == ("FZ-DAIR-000001", 300, DISPATCHED), r1
    assert r1["loc"] == "FZR01-011" and r1["gen"] == 1 and r1["quota_left"] == 2

    # 2) 推入更高风险新批 -> 复查立切新头号 (换榜)
    k.insert("FZ-DAIR-000009", 9000, "FZR09-009")
    o2 = st.inspect("FZ-DAIR", "day")
    r2 = st.get_order(o2)
    assert (r2["code"], r2["weight"], r2["status"]) == ("FZ-DAIR-000009", 9000, DISPATCHED), r2
    assert st.quota("FZ", "day") == 0, "两次派工后 FZ 名额应清零"

    # 3) 高风险结果未变, 单拉下冷库封存开关 -> 封存暂缓 (不扣名额)
    st.set_seal("FZ", True)
    o3 = st.inspect("FZ-DAIR", "day")
    r3 = st.get_order(o3)
    assert (r3["code"], r3["status"]) == ("FZ-DAIR-000009", SEALED_HOLD), r3
    assert r3["sealed"] == 1 and st.quota("FZ", "day") == 0

    # 4) 解封但化验员名额已清零 -> 排队待人
    st.set_seal("FZ", False)
    o4 = st.inspect("FZ-DAIR", "day")
    r4 = st.get_order(o4)
    assert (r4["code"], r4["status"]) == ("FZ-DAIR-000009", QUEUED_NO_STAFF), r4

    # 5) 隔壁温区未封且有人手 -> 照常派单
    o5 = st.inspect("CH-MEAT", "day")
    r5 = st.get_order(o5)
    assert (r5["code"], r5["status"]) == ("CH-MEAT-000001", DISPATCHED), r5
    assert st.quota("CH", "day") == 0

    # 6) 陈旧视图未刷新: 入库更高风险新批后不显式 rebuild, 派单台必须自己刷新
    k.insert("FZ-DAIR-000010", 9500, "FZR10-010")   # 无 k.rebuild() 调用
    st.set_quota("FZ", "day", 1)
    o6 = st.inspect("FZ-DAIR", "day")
    r6 = st.get_order(o6)
    assert (r6["code"], r6["weight"], r6["status"]) == ("FZ-DAIR-000010", 9500, DISPATCHED), r6

    # 7) 改权 -> 库位代次递增, 派单照发新代次
    k.update("FZ-DAIR-000010", 9700)
    st.set_quota("FZ", "day", 1)
    o7 = st.inspect("FZ-DAIR", "day")
    r7 = st.get_order(o7)
    assert (r7["code"], r7["weight"], r7["gen"], r7["status"]) == \
           ("FZ-DAIR-000010", 9700, 2, DISPATCHED), r7

    # 8) 无候选前缀
    o8 = st.inspect("FZ-XXXX", "day")
    r8 = st.get_order(o8)
    assert r8["status"] == NO_CANDIDATE and r8["code"] is None, r8

    # 9) 老派工单按号检索, 定格发单原状 (历经换榜/封存/改权后依旧)
    again1 = st.get_order(o1)
    again2 = st.get_order(o2)
    assert (again1["code"], again1["weight"], again1["status"]) == ("FZ-DAIR-000001", 300, DISPATCHED)
    assert (again2["code"], again2["weight"], again2["status"]) == ("FZ-DAIR-000009", 9000, DISPATCHED)
    assert st.get_order(99999) is None

    print("派单台场景回放 (out/dispatch.db):")
    print(f"{'单号':<4}{'前缀':<10}{'班次':<6}{'批次编码':<16}{'权值':<8}{'库位':<11}"
          f"{'代次':<4}{'状态':<18}{'余名额':<6}{'封存'}")
    for o in st.all_orders():
        print(f"{o['order_id']:<6}{o['prefix']:<10}{o['shift']:<6}"
              f"{str(o['code']):<16}{str(o['weight']):<8}{str(o['loc']):<11}"
              f"{str(o['gen']):<4}{o['status']:<18}{str(o['quota_left']):<6}{o['sealed']}")
    print("\nDISPATCH TESTS ALL PASS")
    st.close()
    k.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
