# -*- coding: utf-8 -*-
"""样品移交办理：领取交接凭证、分析资格核销与保管责任测试。

覆盖：
- 已批准申请与实物签收绑定成领取交接凭证，申请凭凭证进入可安排分析；
- 未批准、或申请指向另一份同号登记的，不能获得本件实物的签收；
- 未入库实物即使已有批准申请也不能签收；
- 签收后不得再把实物当在库件重新入库或重复移交；
- 迟到撤回与交接交错时，撤回记录如实反映签收是否发生及是否需要退样；
- 领取回执重复提交只扣减一次实物，并能查到原签收。
"""
from __future__ import annotations

import pytest

from app.services.analysis_request import AnalysisRequestService
from app.services.sample_handover import SampleHandoverService
from app.services.sample_registry import SampleRegistryService
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()


def _registry_row(registry_id: int) -> dict:
    row = store.find("sample_registry", registry_id)
    assert row is not None
    return row


def _add_registry_row(row_id: int, sample_no: str, status: str) -> dict:
    rows = store.rows("sample_registry")
    row = {
        "id": row_id,
        "status": status,
        "pending": status not in ("已入库", "已移交"),
        "abnormal": False,
        "样品编号": sample_no,
        "样品类型": "海水样品",
        "采集站位": "W11 站位",
        "保存方式": "冷冻保存",
        "存放位置": "样品库 A-01" if status == "已入库" else "待入库",
        "登记人": "样品库管",
        "登记日期": "2026-11-20",
        "备注说明": "",
    }
    rows.append(row)
    return row


def _add_request(request_id: int, sample_no: str, status: str, registry_id: int | None = None) -> dict:
    rows = store.rows("analysis_request")
    row = {
        "id": request_id,
        "status": status,
        "pending": status in ("草稿", "已提交"),
        "abnormal": False,
        "申请样品": sample_no,
        "分析项目": "营养盐分析",
        "分析方法": "分光光度法",
        "预期周期": "7天",
        "申请人": "实验员甲",
        "审批人": "首席科学家",
        "申请日期": "2026-11-21",
        "备注说明": "",
    }
    if registry_id is not None:
        row["登记记录号"] = registry_id
    rows.append(row)
    return row


def _handover(registry_id: int, request_id: int | None, receipt: str, taker: str = "实验员甲") -> dict:
    values = {
        "样品编号": "W11",
        "登记记录号": registry_id,
        "移交人": "样品库管",
        "取样人": taker,
        "领取回执号": receipt,
        "移交日期": "2026-11-27",
    }
    if request_id is not None:
        values["分析申请单号"] = request_id
    entry, missing = SampleHandoverService().create_entry(values)
    assert entry is not None, f"移交单登记失败：{missing}"
    return entry


# ============================================================
# 场景：未入库 W11 与在库同号件分别持已批准申请
# ============================================================
def test_scenario_w11_pending_and_stocked_copies():
    pending = _registry_row(4)                      # 种子里的 W11，尚未入库
    assert pending["样品编号"] == "W11" and pending["status"] == "待登记"
    stocked = _add_registry_row(5, "W11", "已入库")  # 同号件的在库实物

    # 两份都已批准的申请，分别绑定两份登记记录。
    _add_request(101, "W11", "已批准", registry_id=4)
    _add_request(102, "W11", "已批准", registry_id=5)

    svc = SampleHandoverService()

    # 1) 未入库实物：移交单能立，但签收必须被拦下，且登记簿不能直接改状态。
    pending_handover = _handover(4, 101, "R-W11-PENDING")
    entry, msg = svc.run_action(pending_handover["id"], "确认签收")
    assert entry is None, f"未入库实物不应签收成功：{msg}"
    assert "尚未入库" in msg, msg
    assert pending["status"] == "待登记"
    assert pending.get("保管人") is None
    assert store.find("analysis_request", 101)["status"] == "已批准"

    # 2) 在库同号件：签收成功，登记簿记录领取交接凭证与唯一保管人。
    stocked_handover = _handover(5, 102, "R-W11-STOCKED")
    entry, msg = svc.run_action(stocked_handover["id"], "确认签收")
    assert entry is not None, f"在库实物应签收成功：{msg}"
    assert stocked["status"] == "已移交"
    assert stocked["保管人"] == "实验员甲"
    assert stocked["领取交接凭证"] == "R-W11-STOCKED"
    assert "R-W11-STOCKED" in msg

    request = store.find("analysis_request", 102)
    assert request["status"] == "可安排分析"
    assert request["领取交接凭证"] == "R-W11-STOCKED"
    assert request["分析资格"] is True

    # 未被签收的同号件与它的申请完全不受影响。
    assert pending["status"] == "待登记"
    assert store.find("analysis_request", 101)["status"] == "已批准"

    # 3) 移交办结后不能重新当作在库件。
    reg_svc = SampleRegistryService()
    entry, msg = reg_svc.run_action(5, "执行入库")
    assert entry is None, "已移交实物不应重新入库"
    assert "已移交" in msg
    entry, msg = reg_svc.run_action(5, "移交样品")
    assert entry is None, "已移交实物不能再办一次移交"
    assert "已入库" in msg or "已移交" in msg

    # 在库实物的「移交样品」只是生成待签收移交单，登记簿状态仍由签收决定。
    _add_registry_row(6, "W11-STOCKED2", "已入库")
    _add_request(103, "W11-STOCKED2", "已批准", registry_id=6)
    reg_entry, msg = reg_svc.run_action(6, "移交样品")
    assert reg_entry is not None, msg
    assert "样品移交单" in msg
    tickets = [r for r in store.rows("sample_handover") if r.get("登记记录号") == 6]
    assert len(tickets) == 1 and tickets[0]["status"] == "待签收"
    assert _registry_row(6)["status"] == "已入库"

    # 同一实物再立一张移交单也不行：保管责任已经在取样人手里。
    duplicate, missing = svc.create_entry({
        "样品编号": "W11", "登记记录号": 5,
        "移交人": "样品库管", "取样人": "实验员乙", "领取回执号": "R-W11-OTHER",
    })
    assert duplicate is None
    assert any("已移交" in item for item in missing)

    # 4) 领取回执重复提交：复用原签收，不再扣减第二件实物。
    before_rows = len(store.rows("sample_handover"))
    again, missing = svc.create_entry({
        "样品编号": "W11", "登记记录号": 5,
        "移交人": "样品库管", "取样人": "实验员甲", "领取回执号": "R-W11-STOCKED",
    })
    assert missing == []
    assert again is not None and again["id"] == stocked_handover["id"]
    assert len(store.rows("sample_handover")) == before_rows
    assert stocked["status"] == "已移交"
    assert sum(1 for r in store.rows("sample_registry") if r["status"] == "已移交") == 1

    # 再次确认签收也返回原签收信息，不重复变更。
    entry, msg = svc.run_action(stocked_handover["id"], "确认签收")
    assert entry is not None
    assert "R-W11-STOCKED" in msg and "不重复" in msg
    assert stocked["保管人"] == "实验员甲"


# ============================================================
# 未获批准的申请不能获得签收，移交单转补办通知
# ============================================================
def test_unapproved_request_cannot_receive_sample():
    _registry_row(4)["status"] = "已入库"
    _add_request(201, "W11", "已提交")

    entry = _handover(4, 201, "R-UNAPPROVED")
    svc = SampleHandoverService()
    result, msg = svc.run_action(entry["id"], "确认签收")
    assert result is None
    assert "未获批准" in msg or "补办" in msg
    assert entry["status"] == "待补办"
    assert entry["通知对象"] == "实验员甲"
    assert "补办" in entry["补办通知"]
    assert _registry_row(4)["status"] == "已入库"

    # 补办后仍然未批准 -> 仍不能签收。
    result, msg = svc.run_action(entry["id"], "补办申请")
    assert result is None
    assert entry["status"] == "待补办"

    # 申请获批并绑定该登记记录后补办成功，再签收才生效。
    request = store.find("analysis_request", 201)
    request["status"] = "已批准"
    result, msg = svc.run_action(entry["id"], "补办申请")
    assert result is not None, msg
    assert entry["status"] == "待签收"

    result, msg = svc.run_action(entry["id"], "确认签收")
    assert result is not None, msg
    assert request["status"] == "可安排分析"
    assert _registry_row(4)["保管人"] == "实验员甲"


# ============================================================
# 申请指向另一份同号登记，不能签收本件
# ============================================================
def test_request_for_other_registry_copy_is_rejected():
    _registry_row(4)["status"] = "已入库"
    _add_registry_row(5, "W11", "已入库")
    _add_request(301, "W11", "已批准", registry_id=5)  # 指向另一份登记

    entry = _handover(4, 301, "R-WRONG-COPY")
    svc = SampleHandoverService()
    result, msg = svc.run_action(entry["id"], "确认签收")
    assert result is None, "申请属于另一份登记时不应获得本件实物"
    assert "不属于本件实物" in msg or "补办" in msg
    assert entry["status"] == "待补办"
    assert _registry_row(4)["status"] == "已入库"
    assert _registry_row(4).get("保管人") is None
    assert store.find("analysis_request", 301)["status"] == "已批准"

    # 未指定登记记录的申请在“一号多件”时也无法核销。
    _add_request(302, "W11", "已批准")
    entry2 = _handover(4, 302, "R-AMBIGUOUS")
    result, msg = svc.run_action(entry2["id"], "确认签收")
    assert result is None
    assert entry2["status"] == "待补办"


# ============================================================
# 交错：撤回先到（未签收）与签收先到（迟到的撤回）
# ============================================================
def _run_raced_sign_and_withdraw(registry_id: int, request_id: int, receipt: str):
    """让库管签收与实验员撤回并发提交，返回(签收结果, 撤回结果)。"""
    import concurrent.futures

    entry = _handover(registry_id, request_id, receipt)
    svc = SampleHandoverService()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        sign = pool.submit(svc.run_action, entry["id"], "确认签收")
        withdraw = pool.submit(svc.run_action, entry["id"], "撤回移交")
        return entry, sign.result(), withdraw.result()


def test_concurrent_sign_and_withdraw_stay_consistent():
    _registry_row(4)["status"] = "已入库"
    _add_request(451, "W11", "已批准", registry_id=4)
    entry, signed, withdrawn = _run_raced_sign_and_withdraw(4, 451, "R-RACE")

    row = _registry_row(4)
    request = store.find("analysis_request", 451)
    assert signed[0] is not None, signed[1]
    assert withdrawn[0] is not None, withdrawn[1]
    # 谁先谁后不影响最终互洽：签收已发生则待退样，否则整单撤回。
    if entry["status"] == "待退样":
        assert entry["签收状态"] == "已签收"
        assert entry["需退样"] is True
        assert row["status"] == "已移交" and row["保管人"] == "实验员甲"
        assert row["待退样"] is True
        assert request["status"] == "已批准" and request["分析资格"] is False
    else:
        assert entry["status"] == "已撤回"
        assert entry["撤回时签收状态"] == "未签收"
        assert entry["需退样"] is False
        assert row["status"] == "已入库"
        assert row.get("保管人") is None
        assert request["status"] == "已批准"


def test_withdraw_before_receipt_leaves_sample_on_shelf():
    _registry_row(4)["status"] = "已入库"
    _add_request(401, "W11", "已批准", registry_id=4)
    entry = _handover(4, 401, "R-WITHDRAW-FIRST")

    svc = SampleHandoverService()
    result, msg = svc.run_action(entry["id"], "撤回移交")
    assert result is not None, msg
    assert entry["status"] == "已撤回"
    assert entry["撤回时签收状态"] == "未签收"
    assert entry["需退样"] is False
    assert "无需退回实物" in msg

    row = _registry_row(4)
    assert row["status"] == "已入库"
    assert row.get("待退样") is not True
    assert row.get("保管人") is None

    result, msg = svc.run_action(entry["id"], "确认签收")
    assert result is None, "已撤回且未签收的移交单不能补签收"
    assert row["status"] == "已入库"


def test_late_withdraw_after_receipt_keeps_sign_and_requires_return():
    _registry_row(4)["status"] = "已入库"
    _add_request(501, "W11", "已批准", registry_id=4)
    entry = _handover(4, 501, "R-LATE-WITHDRAW")

    svc = SampleHandoverService()
    # 库管先完成交接签收。
    result, msg = svc.run_action(entry["id"], "确认签收")
    assert result is not None, msg
    row = _registry_row(4)
    assert row["status"] == "已移交" and row["保管人"] == "实验员甲"
    request = store.find("analysis_request", 501)
    assert request["status"] == "可安排分析"

    # 实验员迟到的撤回送到库管：签收事实不能被抹掉，只能转待退样。
    result, msg = svc.run_action(entry["id"], "撤回移交")
    assert result is not None, msg
    assert entry["status"] == "待退样"
    assert entry["撤回状态"] == "已撤回"
    assert entry["撤回时签收状态"] == "已签收"
    assert entry["需退样"] is True
    assert "退回实物" in msg

    assert row["status"] == "已移交", "签收已发生，不能改回在库"
    assert row["保管人"] == "实验员甲", "退样前唯一保管责任仍在取样人"
    assert row["待退样"] is True
    assert request["status"] == "已批准"
    assert request["分析资格"] is False

    # 撤回后重复确认签收不再扣减，只提示原签收及退样义务。
    result, msg = svc.run_action(entry["id"], "确认签收")
    assert result is not None
    assert "R-LATE-WITHDRAW" in msg and "退回实物" in msg
    assert row["保管人"] == "实验员甲"

    # 退样登记后保管责任回到库管，样品重新在库。
    result, msg = svc.run_action(entry["id"], "登记退样")
    assert result is not None, msg
    assert entry["status"] == "已退样"
    assert entry["需退样"] is False
    assert row["status"] == "已入库"
    assert row["保管人"] == "样品库管"
    assert row["待退样"] is False
    assert row["上次领取凭证"] == "R-LATE-WITHDRAW"


def test_only_one_handover_can_hold_custody():
    _registry_row(4)["status"] = "已入库"
    _add_request(601, "W11", "已批准", registry_id=4)
    _add_request(602, "W11", "已批准", registry_id=4)
    first = _handover(4, 601, "R-FIRST")
    second = _handover(4, 602, "R-SECOND")

    svc = SampleHandoverService()
    result, msg = svc.run_action(first["id"], "确认签收")
    assert result is not None, msg
    result, msg = svc.run_action(second["id"], "确认签收")
    assert result is None, "同一实物只能有一个有效保管责任"
    assert "已由其他移交单签收" in msg or "已移交" in msg
    assert _registry_row(4)["保管人"] == "实验员甲"
    assert _registry_row(4)["领取交接凭证"] == "R-FIRST"
    assert store.find("analysis_request", 602)["status"] == "已批准"


# ============================================================
# 行动别名与整链路：登记 → 签收 → 迟到撤回 → 退样 → 重新在库
# ============================================================
def test_handover_aliases_and_full_lifecycle():
    _registry_row(4)["status"] = "已入库"
    _add_request(701, "W11", "已批准", registry_id=4)

    svc = SampleHandoverService()
    entry, missing = svc.create_entry({
        "sample_no": "W11", "保管人": "样品库管", "领取人": "实验员甲", "回执号": "R-FULL",
    })
    assert missing == []
    assert entry["取样人"] == "实验员甲"
    assert entry["分析申请单号"] == "701"

    result, msg = svc.run_action(entry["id"], "签收")
    assert result is not None, msg
    assert entry["status"] == "已签收"

    result, msg = svc.run_action(entry["id"], "撤回")
    assert result is not None
    assert entry["status"] == "待退样"

    result, msg = svc.run_action(entry["id"], "退样")
    assert result is not None
    row = _registry_row(4)
    assert row["status"] == "已入库"
    assert row["保管人"] == "样品库管"
    assert row["上次领取凭证"] == "R-FULL"


def test_request_bound_by_unique_sample_number():
    """样品编号唯一时批准会绑定登记记录，避免申请被另一件同号实物核销。"""
    row = _registry_row(4)
    row["status"] = "已入库"
    request = _add_request(801, "W11", "已提交")  # 未写登记记录号
    entry, msg = AnalysisRequestService().run_action(801, "批准分析")
    assert entry is not None, msg
    assert request["登记记录号"] == 4

    handover = _handover(4, None, "R-UNIQUE")  # 未指定申请单号，由系统匹配
    assert handover["分析申请单号"] == "801"
    result, msg = SampleHandoverService().run_action(handover["id"], "确认签收")
    assert result is not None, msg
    assert _registry_row(4)["领取交接凭证"] == "R-UNIQUE"

