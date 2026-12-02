"""修正建议领域服务：采纳建议后触发审批流程；新推断稿送审生成再审交接单。"""
from __future__ import annotations

from typing import Any

from app.services.base import (
    BaseModuleService,
    clause_key_of,
    next_draft_info,
    record_history,
)
from app.store import store


class ReplacementService(BaseModuleService):
    MODULE = "replacement"
    ENTITY = "建议条目"
    OPERATION_TERM = "采纳建议"
    LIST_FIELDS = ["原文摘录", "风险说明", "修正方案", "增补条款", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原文摘录", "风险说明", "修正方案"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "采纳建议": "已确认",
        "送审改稿": "待确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        clause_key = clause_key_of(entry.get("原文摘录"))
        entry["_clause_key"] = clause_key
        others = [row for row in store.rows(self.MODULE) if row.get("id") != entry["id"]]
        version, latest = next_draft_info(others, clause_key)
        entry["_draft_version"] = version
        entry["_supersedes"] = latest.get("id") if latest else None
        if values.get("_risk_evidence"):
            entry["_risk_evidence"] = values["_risk_evidence"]
        if latest:
            note = str(entry.get("备注说明") or "").strip()
            entry["备注说明"] = (
                f"{note}\n第{version}版推断稿，接替{latest.get('登记编号', '')}"
                f"（同一条款互斥，不得同时持有可执行签章申请）"
            ).strip()
        record_history(entry, "登记建议", entry.get("负责人", "") or "系统",
                       f"登记编号{entry.get('登记编号', '')}，版次v{version}")
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "采纳建议":
            return self._adopt(entry_id)
        if action == "送审改稿":
            return self._submit_redraft(entry_id)
        with store.edit(self.MODULE):
            entry, msg = self._run_action(entry_id, action)
            if entry:
                record_history(entry, action, entry.get("负责人", ""), msg)
        return entry, msg

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is not None and entry.get("status") == "已确认" and action in ("提交确认", "撤回记录"):
            return None, "建议已确认并进入审批流程，不可再变更"
        return super()._run_action(entry_id, action)

    # ------------------------------------------------------------------
    # 采纳建议：初稿进入审批，同源建议不重复生成审批节点
    # ------------------------------------------------------------------
    def _adopt(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            existing = self._approval_for(entry_id)
            if existing:
                return entry, (f"审批节点 {existing.get('登记编号', '')} 已存在，"
                               f"不重复生成同源审批")
            if entry.get("status") == "已撤回":
                return None, "建议已撤回，不可采纳"
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            record_history(entry, "采纳建议", entry.get("负责人", ""), "建议已采纳，转入审批流程")
        self._create_approval_node(entry)
        return entry, "建议条目已采纳建议"

    # ------------------------------------------------------------------
    # 送审改稿：新推断稿发布再审交接单；凭原请求号幂等，不重复生成同源审批
    # ------------------------------------------------------------------
    def _submit_redraft(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            clause_key = entry.get("_clause_key") or clause_key_of(entry.get("原文摘录"))
            entry["_clause_key"] = clause_key
            version = int(entry.get("_draft_version") or 1)
            request_id = f"REQ-{entry_id:04d}-v{version}"
            published = self._approval_by_request(request_id)
            if published and published.get("status") != "已撤回":
                return entry, (f"本次送审已发布：再审交接单 {published.get('登记编号', '')}"
                               f"（{published.get('status', '')}），凭 {request_id} 可查，不重复生成")
            if entry.get("status") == "已撤回":
                return None, "建议已撤回，不可送审"
            if version < 2:
                return None, "本条目为初稿，请执行采纳建议进入审批；再审交接单仅面向改稿"
            if entry.get("status") != "草稿":
                return None, f"当前状态为{entry.get('status')}，仅完成的草稿可送审"
            entry["status"] = "待确认"
            entry["pending"] = True
            record_history(entry, "送审改稿", entry.get("负责人", ""),
                           f"第{version}版推断稿送审，请求号{request_id}")
        handover = self._create_review_handover(entry, request_id)
        code = handover.get("登记编号", "") if handover else ""
        return entry, f"改稿已送审，再审交接单 {code} 已发布（请求号 {request_id}）"

    def _create_approval_node(self, replacement: dict[str, Any]) -> None:
        """为采纳的修正建议创建审批节点到审批流程模块。"""
        with store.edit("approval"):
            approval_rows = store.rows("approval")
            max_id = max((int(row.get("id", 0)) for row in approval_rows), default=0) + 1
            version = int(replacement.get("_draft_version") or 1)

            approval_record = {
                "id": max_id,
                "审批人": replacement.get("负责人", ""),
                "审批意见": "",
                "审批时间": "",
                "流转状态": "待审批",
                "登记编号": f"APPR-{max_id:04d}",
                "负责人": replacement.get("负责人", ""),
                "生效版本": replacement.get("生效版本", ""),
                "备注说明": f"修正建议「{replacement.get('登记编号', '')}」已采纳，待审批\n"
                           f"修正方案：{replacement.get('修正方案', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_replacement_id": replacement.get("id"),
                "_replacement_code": replacement.get("登记编号", ""),
                "_review_kind": "再审" if version >= 2 else "初审",
                "_request_id": f"REQ-{replacement.get('id'):04d}-v{version}",
                "_clause_key": replacement.get("_clause_key", ""),
                "_draft_version": version,
            }
            record_history(approval_record, "采纳送审", replacement.get("负责人", ""),
                           f"建议 {replacement.get('登记编号', '')} 采纳后生成审批节点")
            approval_rows.append(approval_record)

    def _create_review_handover(self, replacement: dict[str, Any], request_id: str) -> dict[str, Any]:
        """生成再审交接单：改稿送审后在审批流程模块发布。"""
        with store.edit("approval"):
            approval_rows = store.rows("approval")
            max_id = max((int(row.get("id", 0)) for row in approval_rows), default=0) + 1
            version = int(replacement.get("_draft_version") or 1)

            handover = {
                "id": max_id,
                "审批人": replacement.get("负责人", ""),
                "审批意见": "",
                "审批时间": "",
                "流转状态": "再审送审中",
                "登记编号": f"APPR-{max_id:04d}",
                "负责人": replacement.get("负责人", ""),
                "生效版本": replacement.get("生效版本", ""),
                "备注说明": f"再审交接单：修正建议「{replacement.get('登记编号', '')}」第{version}版推断稿已送审\n"
                           f"送审请求号：{request_id}\n"
                           f"前版建议：{self._superseded_code(replacement)}\n"
                           f"修正方案：{replacement.get('修正方案', '')}",
                "status": "待确认",
                "pending": True,
                "abnormal": False,
                "_replacement_id": replacement.get("id"),
                "_replacement_code": replacement.get("登记编号", ""),
                "_review_kind": "再审",
                "_request_id": request_id,
                "_clause_key": replacement.get("_clause_key", ""),
                "_draft_version": version,
            }
            record_history(handover, "改稿送审", replacement.get("负责人", ""),
                           f"再审交接单发布，请求号{request_id}")
            approval_rows.append(handover)
            return handover

    # ------------------------------------------------------------------
    # 查询辅助
    # ------------------------------------------------------------------
    def _approval_for(self, replacement_id: int) -> dict[str, Any] | None:
        for row in store.rows("approval"):
            if row.get("_replacement_id") == replacement_id and row.get("status") != "已撤回":
                return row
        return None

    @staticmethod
    def _approval_by_request(request_id: str) -> dict[str, Any] | None:
        for row in store.rows("approval"):
            if row.get("_request_id") == request_id:
                return row
        return None

    def _superseded_code(self, replacement: dict[str, Any]) -> str:
        superseded_id = replacement.get("_supersedes")
        if not superseded_id:
            return "—"
        row = store.find(self.MODULE, superseded_id)
        return row.get("登记编号", "") if row else "—"

    def get_suggestions_for_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """获取指定合同的所有修正建议。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("原文摘录", ""))
        ]
