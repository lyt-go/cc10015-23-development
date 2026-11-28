"""分析申请领域服务：批准分析前需校验样品登记模块中对应样品是否已入库。

分析申请分两种样品来源：
- 登记簿里确有此样品编号（尤其是一号多件）时，必须按登记记录号核对在库状态，
  并由样品移交办理签收后才能进入「可安排分析」；
- 登记簿里查不到该样品编号时，沿用按样品编号放行的既有口径。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def _as_id(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class AnalysisRequestService(BaseModuleService):
    MODULE = "analysis_request"
    ENTITY = "分析申请单"
    OPERATION_TERM = "提交申请"
    LIST_FIELDS = ["申请样品", "分析项目", "分析方法", "预期周期", "申请人", "审批人", "申请日期", "备注说明"]
    REQUIRED_FIELDS = ["申请样品", "分析项目", "分析方法"]
    STATUS_ORDER = ["草稿", "已提交", "已批准", "已驳回", "可安排分析"]
    ACTION_RULES = {"提交申请": "已提交", "批准分析": "已批准", "驳回申请": "已驳回"}
    NEGATIVE_ACTIONS = ["驳回申请"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return entry, missing
        # 样品编号可能一号多件，登记记录号用于把申请绑定到确切的实物。
        registry_id = _as_id(values.get("登记记录号"))
        if registry_id is not None:
            entry["登记记录号"] = registry_id
            row = store.find("sample_registry", registry_id)
            if row is not None:
                entry["申请样品"] = str(row.get("样品编号") or entry.get("申请样品"))
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等检查
        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        if store.is_idempotent(idempotent_key):
            return None, f"动作「{action}」已执行，请勿重复操作"

        with store.operation():
            # 批准分析前校验样品是否已入库
            if action == "批准分析":
                sample_name = entry.get("申请样品", "")
                registry_rows = store.find_by("sample_registry", "样品编号", sample_name)
                if registry_rows:
                    registry_id = _as_id(entry.get("登记记录号"))
                    if registry_id is not None:
                        matched = [r for r in registry_rows if int(r.get("id", 0)) == registry_id]
                        if not matched:
                            return None, (
                                f"分析申请关联的登记记录 {registry_id} 的样品编号不是"
                                f"「{sample_name}」，不能批准"
                            )
                        sample = matched[0]
                    elif len(registry_rows) == 1:
                        sample = registry_rows[0]
                        # 样品编号唯一时把申请绑定到这份登记，避免被另一件实物核销。
                        entry["登记记录号"] = int(sample["id"])
                    else:
                        # 一号多件：只要其中确有在库/已移交的实物即可批准；
                        # 具体由哪件实物签收，在移交办理签收时再绑定。
                        sample = next(
                            (r for r in registry_rows if r.get("status") in ("已入库", "已移交")),
                            registry_rows[0],
                        )
                    if sample.get("status") not in ("已入库", "已移交"):
                        return None, f"样品「{sample_name}」尚未入库（当前状态：{sample.get('status', '未知')}），不能批准分析申请"
                # 如果样品不在登记簿中，也允许批准（可能是其他来源的样品）

            entry["status"] = target
            entry["pending"] = target in ("草稿", "已提交")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS

            if action == "批准分析":
                note = str(entry.get("备注说明") or "")
                if "凭样品移交领取交接凭证" not in note:
                    entry["备注说明"] = (
                        f"{note} | 批准后需凭样品移交领取交接凭证安排分析".strip(" |")
                    )

            store.mark_idempotent(idempotent_key)

        return entry, f"{self.ENTITY}已{action}"
