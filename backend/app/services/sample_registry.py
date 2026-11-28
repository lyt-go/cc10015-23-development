"""样品登记领域服务：样品全生命周期管理，接受采样、拖网、沉积物等模块自动登记。

实物的移交不再由登记簿直接改状态：签收、退样和保管人变更统一走
`sample_handover`（样品移交办理），登记簿只维护在库状态和唯一保管责任。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class SampleRegistryService(BaseModuleService):
    MODULE = "sample_registry"
    ENTITY = "样品登记簿"
    OPERATION_TERM = "确认登记"
    LIST_FIELDS = ["样品编号", "样品类型", "采集站位", "保存方式", "存放位置", "登记人", "登记日期", "备注说明"]
    REQUIRED_FIELDS = ["样品编号", "样品类型", "采集站位"]
    STATUS_ORDER = ["待登记", "已登记", "已入库", "已移交"]
    ACTION_RULES = {"确认登记": "已登记", "执行入库": "已入库", "移交样品": "已移交"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        with store.operation():
            status = str(entry.get("status") or "")

            # 样品移交必须走移交办理：由已批准分析申请与实物签收共同生成领取交接凭证。
            if action == "移交样品":
                return self._handover_via_receipt(entry)

            # 已移交的实物在保管人手里，退样登记前不能重新当作在库件。
            # 这条判断放在幂等检查之前：即便此前合法入过库，移交后也不能按在库件处理。
            if action == "执行入库" and status == "已移交":
                return None, (
                    f"样品「{entry.get('样品编号')}」已移交，保管责任不在库管，"
                    "不能重新执行入库；需先办理退样"
                )

            # 幂等检查
            idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
            if store.is_idempotent(idempotent_key):
                return None, f"动作「{action}」已执行，请勿重复操作"

            if action == "确认登记" and status != "待登记":
                return None, f"样品当前状态为「{status}」，不能确认登记"

            if action == "执行入库":
                if status == "已入库":
                    return None, f"样品「{entry.get('样品编号')}」已在库，无需重复入库"
                if status not in ("待登记", "已登记"):
                    return None, f"样品当前状态为「{status}」，不能执行入库"

            entry["status"] = target
            entry["pending"] = target in ("待登记", "已登记")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS

            store.mark_idempotent(idempotent_key)

        return entry, f"{self.ENTITY}已{action}"

    def _handover_via_receipt(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """登记簿的「移交样品」不再直接改状态，而是转交样品移交办理。

        登记簿上没有取样人信息，先用登记人作为默认取样人生成待签收移交单；
        真正生效仍需在移交单上完成实物签收。
        """
        status = str(entry.get("status") or "")
        if status != "已入库":
            return None, (
                f"样品「{entry.get('样品编号')}」当前状态为「{status}」，"
                "只有已入库实物才能办理移交"
            )
        from app.services.sample_handover import SampleHandoverService

        handover, missing = SampleHandoverService().create_entry({
            "样品编号": entry.get("样品编号"),
            "登记记录号": entry.get("id"),
            "移交人": entry.get("登记人") or "样品库管",
            "取样人": entry.get("登记人") or "实验员",
        })
        if handover is None:
            return None, "移交单登记失败：" + "；".join(str(item) for item in missing)
        return entry, (
            f"已生成样品移交单 {handover.get('移交单号')}（{handover.get('status')}），"
            "请在样品移交办理中完成签收"
        )

    def is_sample_checked_in(self, sample_no: str) -> bool:
        """检查样品是否已入库。"""
        existing = store.find_one_by(self.MODULE, "样品编号", sample_no)
        if existing and existing.get("status") == "已入库":
            return True
        return False

    def get_samples_by_station(self, station: str) -> list[dict[str, Any]]:
        """获取某站位下的所有样品。"""
        return store.find_by(self.MODULE, "采集站位", station)
