"""审批流程领域服务：审批通过后触发签章流程；再审交接单与再审确认回执核准签章范围。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, now_iso, record_history
from app.store import store


class ApprovalService(BaseModuleService):
    MODULE = "approval"
    ENTITY = "审批节点"
    OPERATION_TERM = "审批通过"
    LIST_FIELDS = ["审批人", "审批意见", "审批时间", "流转状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["审批人", "审批意见", "审批时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审批通过": "已确认", "签发回执": "待确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------
    # 动作入口
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "审批通过":
            return self._approve(entry_id)
        if action == "签发回执":
            return self._issue_receipt(entry_id)
        with store.edit(self.MODULE):
            entry, msg = self._run_action(entry_id, action)
            if entry:
                record_history(entry, action, self._actor(entry), msg)
        return entry, msg

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is not None and entry.get("status") == "已确认":
            return None, "审批结论已生效并随版本发布，不可替换或撤回"
        return super()._run_action(entry_id, action)

    # ------------------------------------------------------------------
    # 审批通过：结论快照留存原推断稿与原风险证据，版本发布后不可替换
    # ------------------------------------------------------------------
    def _approve(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") == "已确认":
                return None, "审批结论已生效并随版本发布，不可替换"
            if entry.get("status") == "已撤回":
                return None, "审批节点已撤回，不可审批通过"
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["流转状态"] = "已审批"
            self._snapshot_conclusion(entry)
            record_history(entry, "审批通过", self._actor(entry),
                           "审批结论已确认，快照留存原推断稿与原风险证据")
            clause_key = str(entry.get("_clause_key") or "")
            version = int(entry.get("_draft_version") or 1)
            actor = self._actor(entry)
        # 跨模块写入在 edit 上下文外进行
        revoked = self._perform_version_handover(clause_key, version, actor) if clause_key else []
        stamp = self._create_stamp_record(entry)
        extra = ""
        if stamp and self._is_superseded(entry):
            self._revoke_stamp_rows(
                [stamp["id"]], "对应条款已由更新版推断稿交接生效，登记即失去用章资格", actor)
            extra = f"；签章申请 {stamp.get('登记编号', '')} 对应条款已有更新版本生效，登记为撤销"
        if revoked:
            extra += f"；版本交接撤销待用章申请：{'、'.join(revoked)}"
        self._close_source_replacement(entry)
        return entry, f"审批节点已审批通过{extra}"

    def _snapshot_conclusion(self, entry: dict[str, Any]) -> None:
        """审批结论快照：留存原推断稿与原风险证据，版本发布后不被替换。"""
        replacement = None
        repl_id = entry.get("_replacement_id")
        if repl_id is not None:
            replacement = store.find("replacement", repl_id)
        snapshot: dict[str, Any] = {
            "结论时间": now_iso(),
            "登记编号": entry.get("登记编号", ""),
            "原推断稿": None,
            "原风险证据": None,
        }
        if replacement:
            snapshot["原推断稿"] = {
                "登记编号": replacement.get("登记编号", ""),
                "版次": replacement.get("_draft_version", 1),
                "原文摘录": replacement.get("原文摘录", ""),
                "风险说明": replacement.get("风险说明", ""),
                "修正方案": replacement.get("修正方案", ""),
                "增补条款": replacement.get("增补条款", ""),
            }
            evidence = replacement.get("_risk_evidence")
            snapshot["原风险证据"] = evidence or {
                "登记编号": replacement.get("_linked_risk", ""),
                "风险说明": replacement.get("风险说明", ""),
            }
        entry["_snapshot"] = snapshot

    # ------------------------------------------------------------------
    # 签发再审确认回执：核实改稿送审后的流转状态，核准可执行的签章范围
    # ------------------------------------------------------------------
    def _issue_receipt(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("_review_kind") != "再审":
                return None, "仅再审交接单可签发再审确认回执"
            if entry.get("status") == "已撤回":
                return None, "再审交接单已撤回，不可签发回执"
            existing = entry.get("_receipt")
            if existing:
                return entry, (f"再审确认回执 {existing.get('回执编号', '')} 已签发，"
                               f"核准范围：{existing.get('核准范围', '')}，不重复签发")
            if entry.get("status") not in ("待确认", "已确认"):
                return None, "再审交接单尚未送审发布，不可签发回执"
            clause_key = str(entry.get("_clause_key") or "")
            version = int(entry.get("_draft_version") or 1)
            actor = self._actor(entry)
            receipt = {
                "回执编号": f"RCPT-{entry_id:04d}",
                "签发时间": now_iso(),
                "送审请求号": entry.get("_request_id", ""),
                "核实流转": self._circulation_status(entry),
                "核准范围": (
                    f"{clause_key or '本条款'}以第{version}版推断稿"
                    f"（{entry.get('_replacement_code', '')}）为可执行批准范围，"
                    f"旧版待用章申请随版本交接撤销"
                ),
                "撤销签章申请": [],
            }
            entry["_receipt"] = receipt
            if entry.get("status") != "已确认":
                entry["流转状态"] = "回执已签发"
            record_history(entry, "签发回执", actor,
                           f"再审确认回执 {receipt['回执编号']} 签发，核准签章范围")
        # 版本交接：撤销已经失去资格的待用章申请
        revoked = self._perform_version_handover(clause_key, version, actor) if clause_key else []
        if revoked:
            with store.edit(self.MODULE):
                current = store.find(self.MODULE, entry_id)
                current["_receipt"]["撤销签章申请"] = revoked
                record_history(current, "版本交接", actor,
                               f"撤销失去资格的待用章申请：{'、'.join(revoked)}")
            entry["_receipt"]["撤销签章申请"] = revoked
        msg = f"再审确认回执 {receipt['回执编号']} 已签发，核准范围：{receipt['核准范围']}"
        if revoked:
            msg += f"；撤销待用章申请：{'、'.join(revoked)}"
        return entry, msg

    def _circulation_status(self, entry: dict[str, Any]) -> dict[str, Any]:
        """核实改稿送审后的流转状态：改稿本身与同条款其他审批的当前状态。"""
        replacement = None
        repl_id = entry.get("_replacement_id")
        if repl_id is not None:
            replacement = store.find("replacement", repl_id)
        clause_key = str(entry.get("_clause_key") or "")
        others = [
            {
                "登记编号": row.get("登记编号", ""),
                "状态": row.get("status", ""),
                "流转状态": row.get("流转状态", ""),
                "版次": row.get("_draft_version", 1),
            }
            for row in store.rows(self.MODULE)
            if clause_key and row.get("_clause_key") == clause_key and row.get("id") != entry.get("id")
        ]
        return {
            "交接单状态": entry.get("status", ""),
            "改稿状态": replacement.get("status", "") if replacement else "未关联",
            "改稿版次": entry.get("_draft_version", 1),
            "同条款其他审批": others,
        }

    # ------------------------------------------------------------------
    # 版本交接：撤销同一条款旧版本下已失去资格的待用章申请
    # ------------------------------------------------------------------
    def _perform_version_handover(self, clause_key: str, new_version: int, actor: str) -> list[str]:
        superseded_ids = {
            row.get("id")
            for row in store.rows(self.MODULE)
            if row.get("_clause_key") == clause_key
            and int(row.get("_draft_version") or 1) < new_version
            and row.get("status") != "已撤回"
        }
        if not superseded_ids:
            return []
        with store.edit("stamp"):
            targets = [
                row for row in store.rows("stamp")
                if row.get("_approval_id") in superseded_ids
                and row.get("status") in ("草稿", "待确认")
            ]
            for stamp in targets:
                self._revoke(stamp, f"第{new_version}版推断稿交接生效，本申请失去用章资格", actor)
        return [row.get("登记编号", "") for row in targets]

    def _revoke_stamp_rows(self, stamp_ids: list[int], reason: str, actor: str) -> None:
        with store.edit("stamp"):
            for stamp_id in stamp_ids:
                stamp = store.find("stamp", stamp_id)
                if stamp is None or stamp.get("status") == "已撤回":
                    continue
                self._revoke(stamp, reason, actor)

    @staticmethod
    def _revoke(stamp: dict[str, Any], reason: str, actor: str) -> None:
        stamp["status"] = "已撤回"
        stamp["pending"] = False
        stamp["abnormal"] = True
        note = str(stamp.get("备注说明") or "").strip()
        stamp["备注说明"] = f"{note}\n版本交接撤销：{reason}".strip()
        record_history(stamp, "版本交接撤销", actor, reason)

    def _is_superseded(self, approval: dict[str, Any]) -> bool:
        """同一条款存在更新版本且已生效（已确认或已签发回执）的审批时，本批准被接替。"""
        clause_key = str(approval.get("_clause_key") or "")
        if not clause_key:
            return False
        version = int(approval.get("_draft_version") or 1)
        for row in store.rows(self.MODULE):
            if row.get("id") == approval.get("id") or row.get("status") == "已撤回":
                continue
            if row.get("_clause_key") != clause_key:
                continue
            if int(row.get("_draft_version") or 1) <= version:
                continue
            if row.get("status") == "已确认" or row.get("_receipt"):
                return True
        return False

    def _close_source_replacement(self, entry: dict[str, Any]) -> None:
        """审批通过后，将送审中的来源建议条目结案。"""
        repl_id = entry.get("_replacement_id")
        if repl_id is None:
            return
        with store.edit("replacement"):
            replacement = store.find("replacement", repl_id)
            if replacement and replacement.get("status") == "待确认":
                replacement["status"] = "已确认"
                replacement["pending"] = False
                record_history(replacement, "审批通过", self._actor(entry),
                               f"审批 {entry.get('登记编号', '')} 已确认，建议结案")

    def _create_stamp_record(self, approval: dict[str, Any]) -> dict[str, Any] | None:
        """审批通过后自动创建签章记录到签章管理模块；同源申请不重复生成。"""
        with store.edit("stamp"):
            stamp_rows = store.rows("stamp")
            for row in stamp_rows:
                if row.get("_approval_id") == approval.get("id") and row.get("status") != "已撤回":
                    return row
            max_id = max((int(row.get("id", 0)) for row in stamp_rows), default=0) + 1

            stamp_record = {
                "id": max_id,
                "签章类型": "合同专用章",
                "用章时间": approval.get("审批时间", ""),
                "用章人员": approval.get("审批人", ""),
                "审批单号": approval.get("登记编号", ""),
                "登记编号": f"STAM-{max_id:04d}",
                "负责人": approval.get("审批人", ""),
                "生效版本": approval.get("生效版本", ""),
                "备注说明": f"审批通过后自动生成签章申请\n"
                           f"关联审批：{approval.get('登记编号', '')}\n"
                           f"原修正建议：{approval.get('_replacement_code', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_approval_id": approval.get("id"),
                "_approval_code": approval.get("登记编号", ""),
                "_clause_key": approval.get("_clause_key", ""),
                "_draft_version": approval.get("_draft_version", 1),
            }
            record_history(stamp_record, "生成签章申请", "系统",
                           f"审批 {approval.get('登记编号', '')} 通过后生成")
            stamp_rows.append(stamp_record)
            return stamp_record

    # ------------------------------------------------------------------
    # 查询：送审发布状态、条款流转复核、审批链
    # ------------------------------------------------------------------
    def get_submission_status(self, request_id: str) -> dict[str, Any]:
        """凭原送审请求号查询本次送审是否发布，避免回传中断后重复生成同源审批。"""
        for row in store.rows(self.MODULE):
            if row.get("_request_id") == request_id:
                return {
                    "request_id": request_id,
                    "published": row.get("status") != "已撤回",
                    "交接单": row.get("登记编号", ""),
                    "status": row.get("status", ""),
                    "流转状态": row.get("流转状态", ""),
                    "回执": (row.get("_receipt") or {}).get("回执编号", ""),
                }
        return {"request_id": request_id, "published": False}

    def get_clause_circulation(self, clause_key: str) -> dict[str, Any]:
        """按条款分组键汇总两次办理（旧审批通过、新推断稿送审）的完整流转。"""
        replacements = [row for row in store.rows("replacement") if row.get("_clause_key") == clause_key]
        approvals = [row for row in store.rows(self.MODULE) if row.get("_clause_key") == clause_key]
        approval_ids = {row.get("id") for row in approvals}
        stamps = [row for row in store.rows("stamp") if row.get("_approval_id") in approval_ids]

        timeline: list[dict[str, Any]] = []
        for label, rows in (("修正建议", replacements), ("审批节点", approvals), ("签章记录", stamps)):
            for row in rows:
                for item in row.get("_history", []):
                    timeline.append({"模块": label, "登记编号": row.get("登记编号", ""), **item})
        timeline.sort(key=lambda item: item.get("time", ""))

        return {
            "clause_key": clause_key,
            "修正建议": [
                {
                    "id": row.get("id"),
                    "登记编号": row.get("登记编号", ""),
                    "版次": row.get("_draft_version", 1),
                    "原文摘录": row.get("原文摘录", ""),
                    "修正方案": row.get("修正方案", ""),
                    "status": row.get("status", ""),
                    "history": row.get("_history", []),
                }
                for row in replacements
            ],
            "审批节点": [
                {
                    "id": row.get("id"),
                    "登记编号": row.get("登记编号", ""),
                    "类型": row.get("_review_kind", "初审"),
                    "版次": row.get("_draft_version", 1),
                    "送审请求号": row.get("_request_id", ""),
                    "流转状态": row.get("流转状态", ""),
                    "status": row.get("status", ""),
                    "回执": row.get("_receipt"),
                    "结论快照": row.get("_snapshot"),
                    "history": row.get("_history", []),
                }
                for row in approvals
            ],
            "签章记录": [
                {
                    "id": row.get("id"),
                    "登记编号": row.get("登记编号", ""),
                    "审批单号": row.get("审批单号", ""),
                    "status": row.get("status", ""),
                    "history": row.get("_history", []),
                }
                for row in stamps
            ],
            "timeline": timeline,
        }

    def get_approval_chain(self, replacement_id: int) -> list[dict[str, Any]]:
        """获取某个修正建议的审批流转链。"""
        rows = store.rows(self.MODULE)
        return sorted(
            [row for row in rows if row.get("_replacement_id") == replacement_id],
            key=lambda r: r.get("id", 0),
        )

    @staticmethod
    def _actor(entry: dict[str, Any]) -> str:
        return entry.get("审批人") or entry.get("负责人") or "系统"
