"""再审确认回执业务测试

覆盖：改稿送审生成再审交接单、同源送审幂等、互斥建议的签章范围核准、
审批结论快照不可替换、版本交接撤销待用章申请、两人分办流转复核。
"""
from __future__ import annotations

import os
import pytest

os.environ["WORKBENCH_DB"] = "runtime/test_workbench.sqlite3"

pytestmark = pytest.mark.usefixtures("clean_db")

CLAUSE = "第9条 服务期限与续约"
OTHER_CLAUSE = "第10条 争议解决"


def _make_clause_pair():
    """构造同一合同条款的两版互斥建议：v1初稿、v2新推断稿。"""
    from app.services.replacement import ReplacementService
    svc = ReplacementService()
    v1, missing = svc.create_entry({
        "原文摘录": CLAUSE,
        "风险说明": "自动续约未留退出窗口",
        "修正方案": "届满前30日书面确认后续约",
        "增补条款": "可提前30日通知不续约",
        "登记编号": "REPL-9001",
        "负责人": "张法务",
        "_risk_evidence": {"登记编号": "RISK-9001", "风险类型": "自动续约陷阱", "严重程度": "高风险"},
    })
    assert v1 is not None, missing
    v2, missing = svc.create_entry({
        "原文摘录": CLAUSE,
        "风险说明": "自动续约且费用上浮10%",
        "修正方案": "删除自动续约，续约需重新确认价格",
        "增补条款": "续约价格以补充协议为准",
        "登记编号": "REPL-9002",
        "负责人": "李法务",
        "_risk_evidence": {"登记编号": "RISK-9002", "风险类型": "自动续约陷阱", "严重程度": "高风险"},
    })
    assert v2 is not None, missing
    return svc, v1, v2


def _approval_of(replacement_id):
    from app.store import store
    return next(
        (row for row in store.rows("approval") if row.get("_replacement_id") == replacement_id),
        None,
    )


def _stamp_of(approval_id):
    from app.store import store
    return next(
        (row for row in store.rows("stamp") if row.get("_approval_id") == approval_id),
        None,
    )


# ============================================================
# 测试 1：同条款改稿自动形成互斥版本链
# ============================================================
def test_redraft_version_chain():
    _, v1, v2 = _make_clause_pair()
    assert v1["_clause_key"] == "第9条"
    assert v1["_draft_version"] == 1
    assert v2["_draft_version"] == 2
    assert v2["_supersedes"] == v1["id"]


# ============================================================
# 测试 2：改稿送审生成再审交接单；回传中断后凭原请求幂等
# ============================================================
def test_redraft_submission_idempotent():
    svc, _, v2 = _make_clause_pair()
    entry, msg = svc.run_action(v2["id"], "送审改稿")
    assert entry is not None, msg
    assert entry["status"] == "待确认"

    from app.services.approval import ApprovalService
    from app.store import store
    appr = ApprovalService()
    request_id = f"REQ-{v2['id']:04d}-v2"
    status = appr.get_submission_status(request_id)
    assert status["published"] is True
    assert status["交接单"]

    # 回传中断后凭原请求重复送审：返回已发布结果，不再生成同源审批
    again, msg2 = svc.run_action(v2["id"], "送审改稿")
    assert again is not None, msg2
    assert "不重复生成" in msg2
    handovers = [row for row in store.rows("approval") if row.get("_request_id") == request_id]
    assert len(handovers) == 1
    assert handovers[0]["_review_kind"] == "再审"
    assert handovers[0]["status"] == "待确认"


# ============================================================
# 测试 3：初稿不能走改稿送审
# ============================================================
def test_initial_draft_cannot_submit_redraft():
    svc, v1, _ = _make_clause_pair()
    entry, msg = svc.run_action(v1["id"], "送审改稿")
    assert entry is None
    assert "初稿" in msg


# ============================================================
# 测试 4：互斥建议不能同时持有可执行签章申请；回执核准范围并撤销失格申请
# ============================================================
def test_mutex_stamp_scope_and_handover():
    svc, v1, v2 = _make_clause_pair()
    from app.services.approval import ApprovalService
    from app.services.stamp import StampService
    from app.store import store
    appr = ApprovalService()
    stamp_svc = StampService()

    # 旧流程：v1 采纳 → 审批通过 → 生成待用章申请
    svc.run_action(v1["id"], "采纳建议")
    a1 = _approval_of(v1["id"])
    entry, msg = appr.run_action(a1["id"], "审批通过")
    assert entry is not None, msg
    s1 = _stamp_of(a1["id"])
    assert s1 is not None

    # 无冲突时旧批准的用章申请可执行
    assert stamp_svc.check_executability(s1["id"])["executable"] is True

    # 新推断稿送审 → 再审交接单发布
    svc.run_action(v2["id"], "送审改稿")
    a2 = _approval_of(v2["id"])
    assert a2["_review_kind"] == "再审"

    # 经办立即尝试用章：被拦下并告知当时可办的审批状态
    blocked, bmsg = stamp_svc.run_action(s1["id"], "登记用章")
    assert blocked is None
    assert "再审交接单" in bmsg and a2["登记编号"] in bmsg

    check = stamp_svc.check_executability(s1["id"])
    assert check["executable"] is False
    assert check["审批状态"] == "已确认"

    # 签发再审确认回执 → 版本交接撤销失去资格的待用章申请
    receipt_entry, rmsg = appr.run_action(a2["id"], "签发回执")
    assert receipt_entry is not None, rmsg
    assert receipt_entry["_receipt"]["回执编号"] == f"RCPT-{a2['id']:04d}"
    assert s1["登记编号"] in receipt_entry["_receipt"]["撤销签章申请"]
    s1_after = store.find("stamp", s1["id"])
    assert s1_after["status"] == "已撤回"
    assert s1_after["abnormal"] is True

    # 回执幂等：不重复签发
    again, amsg = appr.run_action(a2["id"], "签发回执")
    assert again is not None and "不重复签发" in amsg

    # 旧用章申请不可再执行
    blocked2, _ = stamp_svc.run_action(s1["id"], "登记用章")
    assert blocked2 is None

    # 新流程审批通过 → 新签章申请可执行
    appr.run_action(a2["id"], "审批通过")
    s2 = _stamp_of(a2["id"])
    done, dmsg = stamp_svc.run_action(s2["id"], "登记用章")
    assert done is not None, dmsg
    assert done["status"] == "已确认"


# ============================================================
# 测试 5：无冲突的独立既有批准仍有效
# ============================================================
def test_independent_approval_remains_valid():
    svc, v1, v2 = _make_clause_pair()
    from app.services.approval import ApprovalService
    from app.services.stamp import StampService
    appr = ApprovalService()

    # 另一条款（第10条）的独立建议与批准
    other, missing = svc.create_entry({
        "原文摘录": OTHER_CLAUSE, "风险说明": "管辖约定不明",
        "修正方案": "明确由乙方所在地法院管辖", "登记编号": "REPL-1001", "负责人": "王法务",
    })
    assert other is not None, missing
    svc.run_action(other["id"], "采纳建议")
    a_other = _approval_of(other["id"])
    appr.run_action(a_other["id"], "审批通过")
    s_other = _stamp_of(a_other["id"])

    # 第9条完成版本交接
    svc.run_action(v1["id"], "采纳建议")
    a1 = _approval_of(v1["id"])
    appr.run_action(a1["id"], "审批通过")
    svc.run_action(v2["id"], "送审改稿")
    a2 = _approval_of(v2["id"])
    appr.run_action(a2["id"], "签发回执")

    # 第10条用章申请不受第9条交接影响
    stamp_svc = StampService()
    assert stamp_svc.check_executability(s_other["id"])["executable"] is True
    done, msg = stamp_svc.run_action(s_other["id"], "登记用章")
    assert done is not None, msg


# ============================================================
# 测试 6：审批结论快照留存原推断稿与原风险证据，发布后不可替换
# ============================================================
def test_approval_conclusion_immutable_snapshot():
    svc, v1, _ = _make_clause_pair()
    from app.services.approval import ApprovalService
    from app.store import store
    appr = ApprovalService()

    svc.run_action(v1["id"], "采纳建议")
    a1 = _approval_of(v1["id"])
    entry, msg = appr.run_action(a1["id"], "审批通过")
    assert entry is not None, msg

    snapshot = entry["_snapshot"]
    assert snapshot["原推断稿"]["登记编号"] == "REPL-9001"
    assert snapshot["原推断稿"]["修正方案"] == "届满前30日书面确认后续约"
    assert snapshot["原推断稿"]["原文摘录"] == CLAUSE
    assert snapshot["原风险证据"]["登记编号"] == "RISK-9001"

    # 版本发布后结论不可替换、不可撤回
    again, msg1 = appr.run_action(a1["id"], "审批通过")
    assert again is None and "不可替换" in msg1
    withdrawn, msg2 = appr.run_action(a1["id"], "撤回记录")
    assert withdrawn is None and "不可替换" in msg2

    # 快照仍可复核
    persisted = store.find("approval", a1["id"])
    assert persisted["_snapshot"]["原推断稿"]["版次"] == 1


# ============================================================
# 测试 7：两人分办（旧审批通过、新推断稿送审）的流转复核
# ============================================================
def test_two_operator_circulation_review():
    svc, v1, v2 = _make_clause_pair()
    from app.services.approval import ApprovalService
    from app.services.stamp import StampService
    from app.store import store
    appr = ApprovalService()

    # 张法务：旧审批通过
    svc.run_action(v1["id"], "采纳建议")
    a1 = _approval_of(v1["id"])
    appr.run_action(a1["id"], "审批通过")

    # 李法务：新推断稿送审
    svc.run_action(v2["id"], "送审改稿")
    a2 = _approval_of(v2["id"])

    # 经办立即尝试用章 → 核对当时可办的审批状态
    s1 = _stamp_of(a1["id"])
    stamp_svc = StampService()
    check = stamp_svc.check_executability(s1["id"])
    assert check["executable"] is False
    assert "再审交接单" in check["message"]

    # 回执核准范围，完成版本交接
    appr.run_action(a2["id"], "签发回执")

    # 查两次办理如何完成流转
    circulation = appr.get_clause_circulation("第9条")
    assert len(circulation["修正建议"]) == 2
    assert len(circulation["审批节点"]) == 2
    actions = [item["action"] for item in circulation["timeline"]]
    assert "审批通过" in actions
    assert "送审改稿" in actions
    assert "签发回执" in actions
    assert "版本交接撤销" in actions

    # 旧用章申请在版本交接中被撤销，旧审批结论仍保留
    assert store.find("stamp", s1["id"])["status"] == "已撤回"
    assert store.find("approval", a1["id"])["status"] == "已确认"


# ============================================================
# 测试 8：旧审批在新版交接后点通过，签章申请登记即失去资格
# ============================================================
def test_late_old_approval_stamp_revoked_on_creation():
    svc, v1, v2 = _make_clause_pair()
    from app.services.approval import ApprovalService
    appr = ApprovalService()

    svc.run_action(v1["id"], "采纳建议")
    svc.run_action(v2["id"], "送审改稿")
    a2 = _approval_of(v2["id"])
    appr.run_action(a2["id"], "签发回执")

    # 旧审批仍可在原页面点通过（结论保留）
    a1 = _approval_of(v1["id"])
    entry, msg = appr.run_action(a1["id"], "审批通过")
    assert entry is not None, msg
    assert entry["status"] == "已确认"

    # 但其签章申请登记即失去用章资格
    s1 = _stamp_of(a1["id"])
    assert s1["status"] == "已撤回"


# ============================================================
# 测试 9：再审查询接口（送审发布、条款流转、用章核对）
# ============================================================
def test_review_query_endpoints():
    svc, v1, v2 = _make_clause_pair()
    from app.services.approval import ApprovalService
    appr = ApprovalService()

    svc.run_action(v1["id"], "采纳建议")
    a1 = _approval_of(v1["id"])
    appr.run_action(a1["id"], "审批通过")
    svc.run_action(v2["id"], "送审改稿")

    from app.routers.review import clause_circulation, stamp_executability, submission_status

    request_id = f"REQ-{v2['id']:04d}-v2"
    submission = submission_status(request_id)
    assert submission["published"] is True
    assert submission["交接单"]

    missing = submission_status("REQ-9999-v1")
    assert missing["published"] is False

    circulation = clause_circulation("第9条")
    assert len(circulation["审批节点"]) == 2
    assert circulation["timeline"]

    s1 = _stamp_of(a1["id"])
    executability = stamp_executability(s1["id"])
    assert executability["executable"] is False
    assert executability["审批状态"] == "已确认"
