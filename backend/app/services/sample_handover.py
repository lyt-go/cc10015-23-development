"""样品移交领域服务：把已批准的分析申请与实物签收关联成一份领取交接凭证。

业务约束：
- 只有「已批准」且确实指向本登记记录的申请，才能签收这份实物；
- 实物尚未入库时只能先立移交单，不能签收；
- 签收后样品登记簿记为已移交并记录唯一保管人，不得再按在库件重复入库；
- 实验员撤回与库管签收可能迟到交错：撤回记录必须如实反映签收是否已经发生，
  已签收后撤回的，取样人需要退回实物，直到登记退样保管责任才回到库管；
- 同一领取回执重复提交只扣减一次实物，并返回原签收信息。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _as_id(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class SampleHandoverService(BaseModuleService):
    MODULE = "sample_handover"
    ENTITY = "样品移交单"
    OPERATION_TERM = "办理移交"
    LIST_FIELDS = [
        "移交单号", "样品编号", "登记记录号", "分析申请单号", "移交人", "取样人",
        "领取回执号", "移交日期", "备注说明",
    ]
    REQUIRED_FIELDS = ["移交人", "取样人"]
    # 同一动作的常用说法，便于“办理签收”“退样”等口径都能落到同一处状态流转。
    ACTION_ALIASES = {
        "办理签收": "确认签收",
        "签收": "确认签收",
        "领取签收": "确认签收",
        "撤回": "撤回移交",
        "取消移交": "撤回移交",
        "退样": "登记退样",
        "确认退样": "登记退样",
        "补办": "补办申请",
    }
    # 登记时允许的字段别名：调用方常用简写，归一后再落库。
    VALUE_ALIASES = {
        "登记记录号": ("登记记录号", "登记记录", "登记ID", "登记id", "registry_id"),
        "分析申请单号": ("分析申请单号", "分析申请", "申请单号", "申请ID", "analysis_request_id"),
        "领取回执号": ("领取回执号", "领取回执", "回执号", "receipt_no"),
        "移交单号": ("移交单号", "移交编号", "handover_no"),
        "样品编号": ("样品编号", "sample_no"),
        "移交人": ("移交人", "保管人", "库管"),
        "取样人": ("取样人", "领取人", "领取人姓名"),
        "移交日期": ("移交日期", "交接日期"),
    }
    STATUS_ORDER = ["待签收", "已签收", "待退样", "已退样", "待补办", "已撤回"]
    ACTION_RULES = {
        "确认签收": "已签收",
        "撤回移交": "已撤回",
        "登记退样": "已退样",
        "补办申请": "待签收",
    }
    NEGATIVE_ACTIONS = ["撤回移交"]
    # 创建业务校验失败时，missing 列表里放的是可直接展示的完整提示。
    CREATE_ERROR_VERBATIM = True

    # ------------------------------------------------------------------
    # 登记移交单
    # ------------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = self._normalize_values(values)
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        if not str(values.get("样品编号") or "").strip() and _as_id(values.get("登记记录号")) is None:
            return None, ["请填写样品编号或登记记录号"]

        with store.operation():
            receipt = str(values.get("领取回执号") or "").strip()
            if receipt:
                existing = self.find_receipt(receipt)
                if existing is not None:
                    # 领取回执重复提交：复用原移交/原签收，绝不再扣减一件实物。
                    same_sample = str(existing.get("样品编号") or "") == str(values.get("样品编号") or "").strip()
                    same_record = _as_id(values.get("登记记录号")) in (None, _as_id(existing.get("登记记录号")))
                    if same_sample and same_record:
                        return existing, []
                    return None, [
                        f"领取回执「{receipt}」已用于样品「{existing.get('样品编号')}」的移交单"
                        f" {existing.get('移交单号')}，不能重复用于其他实物"
                    ]

            row, error = self._resolve_registry(values.get("登记记录号"), values.get("样品编号"))
            if row is None:
                return None, [error or "样品编号未在样品登记簿中找到"]

            status = str(row.get("status") or "")
            if status == "已移交":
                return None, [
                    f"样品「{row.get('样品编号')}」已移交，保管责任不在库管，不能重复办理移交"
                ]

            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry: dict[str, Any] = {"id": entry_id}
            entry.update({field: values.get(field) for field in self.LIST_FIELDS})
            entry["登记记录号"] = int(row["id"])
            entry["样品编号"] = str(row.get("样品编号") or "")
            entry["移交单号"] = str(values.get("移交单号") or f"HO-{entry_id:04d}")
            entry["领取回执号"] = receipt
            entry["移交日期"] = values.get("移交日期") or _now()
            entry["status"] = "待签收"
            entry["pending"] = True
            entry["abnormal"] = False
            # 签收事实与退样义务分开记录，撤回时才不会互相覆盖。
            entry["签收状态"] = "未签收"
            entry["签收时间"] = ""
            entry["需退样"] = False
            entry["待退样"] = False
            entry["撤回状态"] = ""
            entry["撤回时间"] = ""
            entry["撤回时签收状态"] = ""
            entry["补办通知"] = ""
            entry["通知对象"] = ""
            entry["待办原因"] = ""

            request, request_error = self._select_request(entry, row)
            entry["analysis_eligible"] = False
            if request is None:
                self._mark_supplement(entry, row, request_error or "未找到可核销的已批准分析申请")
            else:
                entry["分析申请单号"] = str(request.get("id"))
                entry["分析申请状态"] = request.get("status")
                entry["通知对象"] = str(request.get("申请人") or "实验员")
                if str(row.get("status") or "") != "已入库":
                    # 申请已批准，但实物还没入库：先立移交单，签收仍会被拦下。
                    entry["待办原因"] = (
                        f"样品当前状态为「{row.get('status')}」，尚未入库，暂不能签收"
                    )
            rows.append(entry)
            return entry, []

    def _normalize_values(self, values: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(values)
        for canonical, aliases in self.VALUE_ALIASES.items():
            if str(normalized.get(canonical) or "").strip():
                continue
            for alias in aliases:
                candidate = values.get(alias)
                if candidate is not None and str(candidate).strip():
                    normalized[canonical] = candidate
                    break
        return normalized

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        action = self.ACTION_ALIASES.get(action, action)
        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        with store.operation():
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

            if action == "确认签收":
                return self._confirm_receipt(entry)
            if action == "撤回移交":
                return self._withdraw(entry)
            if action == "登记退样":
                return self._return_sample(entry)
            return self._retry_supplement(entry)

    # -- 签收 ----------------------------------------------------------
    def _confirm_receipt(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = str(entry.get("status") or "")
        signed_states = ("已签收", "待退样", "已退样")
        if status in signed_states or entry.get("签收状态") == "已签收":
            # 回执重复提交：返回原签收信息，不再扣减实物。
            return entry, (
                f"领取回执「{entry.get('领取回执号')}」已于 {entry.get('签收时间')} 签收，"
                f"不重复扣减实物；当前状态：{status}"
                + ("，取样人仍需退回实物" if entry.get("需退样") else "")
            )

        if status == "已撤回":
            return None, "该移交单已撤回且签收未发生，不能补签收；如需重新领取请另办移交"
        if status == "待补办":
            return None, entry.get("待办原因") or "分析申请未获批准或无法核销，请实验员补办申请后再签收"
        if status != "待签收":
            return None, f"移交单状态为「{status}」，不能执行签收"

        row, row_error = self._resolve_registry(entry.get("登记记录号"), entry.get("样品编号"))
        if row is None:
            return None, row_error or "移交单关联的样品登记记录不存在"
        if str(row.get("status")) != "已入库":
            reason = (
                f"样品「{row.get('样品编号')}」当前状态为「{row.get('status')}」，"
                "尚未入库或已不在库，不能签收实物"
            )
            if str(row.get("status")) == "已移交":
                reason = (
                    f"样品「{row.get('样品编号')}」已由其他移交单签收，"
                    "实物只有一个有效保管责任，不能重复签收"
                )
            entry["待办原因"] = reason
            return None, reason

        request, request_error = self._validate_request(entry, row)
        if request is None:
            self._mark_supplement(entry, row, request_error or "分析申请无法核销")
            return None, request_error or "分析申请未获批准，不能签收实物"

        receipt = str(entry.get("领取回执号") or "").strip()
        if not receipt:
            receipt = f"RCPT-{entry.get('id'):04d}"
            entry["领取回执号"] = receipt

        occupied = self.find_receipt(receipt, exclude_id=int(entry["id"]))
        if occupied is not None:
            return None, f"领取回执「{receipt}」已被移交单 {occupied.get('移交单号')} 使用，不能重复签收"

        now = _now()
        taker = str(entry.get("取样人") or "")
        entry["status"] = "已签收"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["签收状态"] = "已签收"
        entry["签收时间"] = now
        entry["确认人"] = taker
        entry["需退样"] = False
        entry["待退样"] = False
        entry["待办原因"] = ""
        entry["补办通知"] = ""
        entry["分析资格"] = True

        row["status"] = "已移交"
        row["pending"] = False
        row["保管人"] = taker
        row["领取交接凭证"] = receipt
        row["移交单号"] = entry.get("移交单号")
        row["移交时间"] = now
        row["待退样"] = False

        request["status"] = "可安排分析"
        request["pending"] = False
        request["abnormal"] = False
        request["领取交接凭证"] = receipt
        request["分析资格"] = True
        request["可安排分析"] = True
        request["分析安排时间"] = now
        request["补办通知"] = ""

        return entry, (
            f"样品移交已签收：领取回执 {receipt}，保管人变更为 {taker}；"
            f"分析申请 {request.get('id')} 凭该凭证进入可安排分析状态"
        )

    # -- 撤回 ----------------------------------------------------------
    def _withdraw(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = str(entry.get("status") or "")
        if status == "已退样":
            return None, "移交单已退样办结，撤回已无意义"
        if status == "已撤回":
            return None, "移交单已撤回，请勿重复操作"
        if status == "待退样":
            return entry, "撤回已登记：实物此前已签收，取样人仍需退回样品"
        if status not in ("待签收", "待补办", "已签收"):
            return None, f"移交单状态为「{status}」，不能撤回"

        now = _now()
        entry["撤回状态"] = "已撤回"
        entry["撤回时间"] = now
        entry["撤回时签收状态"] = "已签收" if status == "已签收" else "未签收"

        if status == "已签收" or entry.get("签收状态") == "已签收":
            # 迟到的撤回：签收事实已经发生，撤回只能登记退样义务，不能抹掉签收。
            entry["status"] = "待退样"
            entry["pending"] = True
            entry["abnormal"] = True
            entry["需退样"] = True
            entry["待退样"] = True
            entry["待办原因"] = "撤回发生在签收之后，等待取样人退回实物"

            row, _ = self._resolve_registry(entry.get("登记记录号"), entry.get("样品编号"))
            if row is not None:
                row["待退样"] = True
                row["撤回时间"] = now
                row["撤回时签收状态"] = "已签收"
                row["备注说明"] = (
                    f"{row.get('备注说明', '')} | 签收后撤回，待退样".strip(" |")
                )
            request = self._find_request(entry.get("分析申请单号"))
            if request is not None:
                if request.get("status") == "可安排分析":
                    request["status"] = "已批准"
                request["pending"] = True
                request["分析资格"] = False
                request["可安排分析"] = False
                request["撤回时间"] = now
                request["撤回时签收状态"] = "已签收"
                request["待退样"] = True
            return entry, "撤回已登记：签收已发生，取样人需退回实物，退样前保管责任仍由取样人承担"

        # 签收尚未发生：移交单作废，实物仍在库，没有退样义务。
        entry["status"] = "已撤回"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["需退样"] = False
        entry["待退样"] = False
        entry["待办原因"] = ""
        entry["补办通知"] = ""

        row, _ = self._resolve_registry(entry.get("登记记录号"), entry.get("样品编号"))
        if row is not None:
            # 签收未发生：保管人保持库管（若有），只留下撤回痕迹。
            row["撤回时间"] = now
            row["撤回时签收状态"] = "未签收"
            if str(row.get("status")) == "已移交" and not row.get("保管人"):
                row["status"] = "已入库"

        request = self._find_request(entry.get("分析申请单号"))
        if request is not None:
            if request.get("status") == "可安排分析":
                request["status"] = "已批准"
            request["pending"] = True
            request["分析资格"] = False
            request["可安排分析"] = False
            request["撤回时间"] = now
            request["撤回时签收状态"] = "未签收"
            request["待退样"] = False
        return entry, "撤回已登记：签收尚未发生，取样人无需退回实物"

    # -- 退样 ----------------------------------------------------------
    def _return_sample(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = str(entry.get("status") or "")
        if status == "已退样":
            return entry, "退样已登记，实物保管责任已在库管"
        if status != "待退样":
            return None, f"移交单状态为「{status}」，没有待退样记录"

        row, row_error = self._resolve_registry(entry.get("登记记录号"), entry.get("样品编号"))
        if row is None:
            return None, row_error or "移交单关联的样品登记记录不存在"

        now = _now()
        custodian = str(entry.get("移交人") or "样品库管")
        entry["status"] = "已退样"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["需退样"] = False
        entry["待退样"] = False
        entry["退样时间"] = now
        entry["退样接收人"] = custodian

        row["status"] = "已入库"
        row["pending"] = False
        row["保管人"] = custodian
        row["待退样"] = False
        row["上次领取凭证"] = row.get("领取交接凭证", "")
        row["领取交接凭证"] = ""
        row["退样时间"] = now

        # 再次签收时按这份单子自己的原签收信息回答，不再新增扣减。
        entry["原签收时间"] = entry.get("签收时间") or now

        return entry, f"退样已登记：保管责任回到 {custodian}，样品重新计为在库"

    # -- 补办申请 ------------------------------------------------------
    def _retry_supplement(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = str(entry.get("status") or "")
        if status == "待签收":
            return entry, "移交单已关联可核销的已批准申请，无需补办"
        if status != "待补办":
            return None, f"移交单状态为「{status}」，不能补办申请"

        row, row_error = self._resolve_registry(entry.get("登记记录号"), entry.get("样品编号"))
        if row is None:
            return None, row_error or "移交单关联的样品登记记录不存在"

        request, request_error = self._select_request(entry, row)
        if request is None:
            self._mark_supplement(entry, row, request_error or "仍未找到可核销的已批准分析申请")
            return None, entry.get("待办原因") or "仍未找到可核销的已批准分析申请"

        entry["分析申请单号"] = str(request.get("id"))
        entry["分析申请状态"] = request.get("status")
        entry["status"] = "待签收"
        entry["pending"] = True
        entry["待办原因"] = (
            "" if str(row.get("status")) == "已入库"
            else f"样品当前状态为「{row.get('status')}」，尚未入库，暂不能签收"
        )
        entry["补办通知"] = ""
        entry["通知对象"] = str(request.get("申请人") or "实验员")
        request["需补办"] = False
        request["补办通知"] = ""
        return entry, f"已核销分析申请 {request.get('id')}，移交单进入待签收"

    # ------------------------------------------------------------------
    # 关联校验
    # ------------------------------------------------------------------
    def _resolve_registry(
        self, registry_id: Any, sample_no: Any
    ) -> tuple[dict[str, Any] | None, str | None]:
        """按登记记录号或唯一的样品编号定位实物对应的登记行。"""
        rid = _as_id(registry_id)
        sample_no = str(sample_no or "").strip()
        if rid is not None:
            row = store.find("sample_registry", rid)
            if row is None:
                return None, f"样品登记记录 {rid} 不存在或已归档"
            if sample_no and str(row.get("样品编号")) != sample_no:
                return None, (
                    f"登记记录 {rid} 的样品编号为「{row.get('样品编号')}」，"
                    f"与移交单填写的「{sample_no}」不一致"
                )
            return row, None
        if not sample_no:
            return None, "缺少样品编号或登记记录号"
        rows = store.find_by("sample_registry", "样品编号", sample_no)
        if not rows:
            return None, f"样品编号「{sample_no}」未在样品登记簿中登记"
        if len(rows) > 1:
            return None, (
                f"样品编号「{sample_no}」对应 {len(rows)} 份登记记录，"
                "请填写登记记录号以确定实物"
            )
        return rows[0], None

    def _select_request(
        self, entry: dict[str, Any], row: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """为移交单挑选可核销的已批准申请；显式申请单号优先。"""
        request_id = _as_id(entry.get("分析申请单号"))
        sample_no = str(row.get("样品编号") or "")
        if request_id is not None:
            request = self._find_request(request_id)
            if request is None:
                return None, f"分析申请单 {request_id} 不存在或已归档，请实验员补办申请"
            if str(request.get("申请样品")) != sample_no:
                return None, (
                    f"分析申请 {request_id} 申请的是「{request.get('申请样品')}」，"
                    f"与本件实物「{sample_no}」不一致，请实验员补办申请"
                )
            bound = _as_id(request.get("登记记录号"))
            handover_bound = _as_id(entry.get("登记记录号"))
            if bound is not None and handover_bound is not None and bound != handover_bound:
                return None, (
                    f"分析申请 {request_id} 关联的是登记记录 {bound}，"
                    f"不属于本件实物（登记记录 {handover_bound}），不能签收，请实验员补办申请"
                )
            if bound is None and len(store.find_by("sample_registry", "样品编号", sample_no)) > 1:
                return None, (
                    f"样品编号「{sample_no}」存在多份登记，分析申请 {request_id} "
                    "未指定登记记录号，无法核销，请实验员补办申请"
                )
            if str(request.get("status")) != "已批准":
                return None, (
                    f"分析申请 {request_id} 当前状态为「{request.get('status')}」，"
                    "未获批准，不能签收实物，请实验员补办申请"
                )
            return request, None

        candidates: list[dict[str, Any]] = []
        for request in store.rows("analysis_request"):
            if str(request.get("status")) != "已批准":
                continue
            if str(request.get("申请样品")) != sample_no:
                continue
            bound = _as_id(request.get("登记记录号"))
            if bound is not None:
                if bound == int(row["id"]):
                    candidates.append(request)
                continue
            if len(store.find_by("sample_registry", "样品编号", sample_no)) == 1:
                candidates.append(request)
        if not candidates:
            return None, (
                f"未找到与登记记录 {row['id']}（样品 {sample_no}）匹配的已批准分析申请，"
                "请实验员补办申请"
            )
        if len(candidates) > 1:
            return None, (
                f"样品「{sample_no}」存在多份可核销的已批准申请，"
                "请在移交单中指定分析申请单号"
            )
        return candidates[0], None

    def _validate_request(
        self, entry: dict[str, Any], row: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        request_id = _as_id(entry.get("分析申请单号"))
        if request_id is None:
            return None, "移交单未关联分析申请，不能签收实物，请实验员补办申请"
        return self._select_request(entry, row)

    def _mark_supplement(
        self, entry: dict[str, Any], row: dict[str, Any], reason: str
    ) -> None:
        """无法核销时留痕：移交单待补办，并给实验员留下补办通知。"""
        entry["status"] = "待补办"
        entry["pending"] = True
        entry["abnormal"] = True
        entry["待办原因"] = reason
        request = self._find_request(entry.get("分析申请单号"))
        recipient = str((request or {}).get("申请人") or "实验员")
        entry["通知对象"] = recipient
        entry["补办通知"] = f"已通知{recipient}补办分析申请：{reason}"
        if request is not None:
            request["需补办"] = True
            request["补办通知"] = f"移交单 {entry.get('移交单号')} 无法核销：{reason}"

    def _find_request(self, request_id: Any) -> dict[str, Any] | None:
        rid = _as_id(request_id)
        if rid is None:
            return None
        return store.find("analysis_request", rid)

    def find_receipt(
        self, receipt: str, exclude_id: int | None = None
    ) -> dict[str, Any] | None:
        """按领取回执号查找原签收，供重复提交时复用。"""
        receipt = str(receipt or "").strip()
        if not receipt:
            return None
        for row in store.rows(self.MODULE):
            if exclude_id is not None and int(row.get("id", 0)) == exclude_id:
                continue
            if str(row.get("领取回执号") or "") == receipt:
                return row
        return None
