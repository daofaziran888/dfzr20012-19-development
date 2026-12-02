"""签章管理领域服务：审批通过后签章登记；用章前核对再审确认回执核准的批准范围。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, record_history
from app.store import store


class StampService(BaseModuleService):
    MODULE = "stamp"
    ENTITY = "签章记录"
    OPERATION_TERM = "登记用章"
    LIST_FIELDS = ["签章类型", "用章时间", "用章人员", "审批单号", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["签章类型", "用章时间", "用章人员"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记用章": "已确认", "确认登记": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    EXECUTE_ACTIONS = ("登记用章", "确认登记")

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "核对用章":
            result = self.check_executability(entry_id)
            if result.get("error"):
                return None, result["error"]
            return store.find(self.MODULE, entry_id), result["message"]
        if action in self.EXECUTE_ACTIONS:
            result = self.check_executability(entry_id)
            if result.get("error"):
                return None, result["error"]
            if not result["executable"]:
                return None, result["message"]
        with store.edit(self.MODULE):
            entry, msg = super()._run_action(entry_id, action)
            if entry:
                record_history(entry, action, self._actor(entry), msg)
        return entry, msg

    # ------------------------------------------------------------------
    # 用章核对：经办尝试用章时，核对当时可办的审批状态
    # ------------------------------------------------------------------
    def check_executability(self, stamp_id: int) -> dict[str, Any]:
        """核对用章申请当前是否可执行，并给出当时可办的审批状态。"""
        stamp = store.find(self.MODULE, stamp_id)
        if stamp is None:
            return {"error": f"{self.ENTITY} {stamp_id} 不存在或已归档"}
        approval = self._source_approval(stamp)
        info: dict[str, Any] = {
            "stamp_id": stamp_id,
            "登记编号": stamp.get("登记编号", ""),
            "status": stamp.get("status", ""),
            "审批单号": stamp.get("审批单号", ""),
            "审批状态": approval.get("status") if approval else "未关联审批",
            "executable": False,
            "reasons": [],
        }
        if stamp.get("status") == "已确认":
            info["reasons"].append("已用章，不可重复登记")
        if stamp.get("status") == "已撤回":
            info["reasons"].append("申请已撤销，失去用章资格")
        if approval is None:
            info["reasons"].append("未关联审批结论，无法核对批准范围")
        elif approval.get("status") != "已确认":
            info["reasons"].append(
                f"关联审批 {approval.get('登记编号', '')} 当前为{approval.get('status', '')}，尚未批准")
        else:
            blocker = self._review_blocker(approval)
            if blocker:
                info["reasons"].append(blocker)
        info["executable"] = not info["reasons"]
        info["message"] = (
            f"签章申请 {info['登记编号']} 当前可执行用章（审批状态：{info['审批状态']}）"
            if info["executable"]
            else f"签章申请 {info['登记编号']} 暂不可执行：{'；'.join(info['reasons'])}"
        )
        return info

    @staticmethod
    def _source_approval(stamp: dict[str, Any]) -> dict[str, Any] | None:
        approval_id = stamp.get("_approval_id")
        if approval_id is not None:
            found = store.find("approval", approval_id)
            if found is not None:
                return found
        code = stamp.get("审批单号")
        if code:
            return next(
                (row for row in store.rows("approval") if row.get("登记编号") == code),
                None,
            )
        return None

    @staticmethod
    def _review_blocker(approval: dict[str, Any]) -> str:
        """同一条款存在更新版本的已发布再审交接单时，旧版用章申请待回执核准范围。"""
        clause_key = str(approval.get("_clause_key") or "")
        if not clause_key:
            return ""
        version = int(approval.get("_draft_version") or 1)
        for row in store.rows("approval"):
            if row.get("_clause_key") != clause_key or row.get("status") in ("草稿", "已撤回"):
                continue
            if int(row.get("_draft_version") or 1) <= version:
                continue
            receipt = row.get("_receipt") or {}
            if receipt:
                return (f"{clause_key}第{row.get('_draft_version')}版推断稿已经再审确认回执 "
                        f"{receipt.get('回执编号', '')} 核准范围，本申请失去用章资格")
            return (f"{clause_key}已有第{row.get('_draft_version')}版推断稿送审"
                    f"（再审交接单 {row.get('登记编号', '')}，{row.get('status', '')}），"
                    f"待再审确认回执核准范围")
        return ""

    # ------------------------------------------------------------------
    # 查询辅助
    # ------------------------------------------------------------------
    def get_stamps_by_approval(self, approval_code: str) -> list[dict[str, Any]]:
        """获取某审批单号下的所有签章记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if row.get("审批单号") == approval_code
        ]

    def get_pending_stamps(self) -> list[dict[str, Any]]:
        """获取所有待签章的记录。"""
        rows = store.rows(self.MODULE)
        return [row for row in rows if row.get("pending")]

    @staticmethod
    def _actor(entry: dict[str, Any]) -> str:
        return entry.get("用章人员") or entry.get("负责人") or "系统"
