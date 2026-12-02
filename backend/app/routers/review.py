"""再审确认回执查询接口：送审发布状态、条款流转复核、用章可执行核对。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.services import service_for
from app.services.approval import ApprovalService
from app.services.stamp import StampService

router = APIRouter(prefix="/api/review", tags=["再审确认回执"])


def _approval_service() -> ApprovalService:
    service = service_for("approval")
    assert isinstance(service, ApprovalService)
    return service


def _stamp_service() -> StampService:
    service = service_for("stamp")
    assert isinstance(service, StampService)
    return service


@router.get("/submissions/{request_id}")
def submission_status(request_id: str) -> dict:
    """凭原送审请求号查询本次送审是否发布；回传中断后据此避免重复生成同源审批。"""
    return _approval_service().get_submission_status(request_id)


@router.get("/clauses/{clause_key}/circulation")
def clause_circulation(clause_key: str) -> dict:
    """按条款分组键复核两次办理（旧审批通过、新推断稿送审）如何完成流转。"""
    result = _approval_service().get_clause_circulation(clause_key)
    if not result["审批节点"] and not result["修正建议"]:
        raise HTTPException(status_code=404, detail=f"条款 {clause_key} 无流转记录")
    return result


@router.get("/stamps/{stamp_id}/executability")
def stamp_executability(stamp_id: int) -> dict:
    """经办用章前核对当时可办的审批状态。"""
    result = _stamp_service().check_executability(stamp_id)
    if result.get("error"):
        raise HTTPException(status_code=404, detail=result["error"])
    return result
