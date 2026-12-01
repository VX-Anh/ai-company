"""Bước review_plan (repo bật plan_review): reviewer máy chấm kế hoạch trước người duyệt (K1b)."""

from __future__ import annotations

from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from aico.agents.llm_agent import parse_plan_verdict
from aico.core import RepoPolicy, Ticket, TicketStatus
from aico.governance import InMemoryApprovalStore
from aico.orchestrator import PlanReview
from aico.orchestrator.ports import AgentUnavailable, Planner
from aico.registry import Company
from aico.tickets import InMemoryTicketStore
from aico.tools import ToolGateway
from harness import PROJECT, Harness, make_harness

S = TicketStatus


class RecordingPlanner:
    """Planner giả: ghi lại góp ý nhận được, trả kế hoạch đánh số."""

    def __init__(self) -> None:
        self.feedback: list[str | None] = []

    async def plan(self, ticket: Ticket, feedback: str | None, requirements: str = "") -> str:
        self.feedback.append(feedback)
        return f"Kế hoạch lần {len(self.feedback)}"


class ScriptedPlanReviewer:
    """Reviewer kế hoạch giả: trả lần lượt các kết luận, hết thì APPROVE."""

    def __init__(self, verdicts: list[str], fail: bool = False) -> None:
        self.verdicts = list(verdicts)
        self.plans: list[str] = []
        self.fail = fail

    async def review_plan(self, ticket: Ticket, plan: str, requirements: str = "") -> PlanReview:
        if self.fail:
            raise AgentUnavailable("codex: hết hạn mức")
        self.plans.append(plan)
        verdict = self.verdicts.pop(0) if self.verdicts else "APPROVE"
        return PlanReview(verdict, f"phát hiện của vòng {len(self.plans)}")


def _sop(company: Company, **policy: Any) -> Any:
    base = company.sop("fix_ticket")
    return base.model_copy(update={"repo_policies": {PROJECT: RepoPolicy(**policy)}})


def _harness(
    company: Company,
    reviewer: ScriptedPlanReviewer | None,
    planner: RecordingPlanner,
    **policy: Any,
) -> Harness:
    def factory(_: ToolGateway) -> Planner:
        return planner

    return make_harness(
        company, planner=factory, plan_reviewer=reviewer, sop=_sop(company, **policy)
    )


async def _events(h: Harness, kind: str) -> list[dict[str, Any]]:
    return [e.data for e in await h.tickets.events("T-1") if e.kind == kind]


async def _approval_event(h: Harness) -> dict[str, Any]:
    events = [
        e.data
        for e in await h.tickets.events("T-1")
        if e.kind == "status" and e.data.get("kind") == "plan"
    ]
    assert events, "không có event chờ duyệt kế hoạch"
    return events[-1]


async def test_approved_plan_goes_to_owner_with_review(company: Company) -> None:
    reviewer, planner = ScriptedPlanReviewer(["APPROVE"]), RecordingPlanner()
    h = _harness(company, reviewer, planner, plan_review=True)
    await h.new_ticket()
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL
    assert reviewer.plans == ["Kế hoạch lần 1"]
    reviews = await _events(h, "plan_review")
    assert [(r["round"], r["verdict"]) for r in reviews] == [(1, "APPROVE")]
    shown = await _approval_event(h)
    assert shown["plan_review"]["verdict"] == "APPROVE"
    assert "plan_review_warning" not in shown  # APPROVE: không có cảnh báo


async def test_changes_send_plan_back_to_tech_lead_without_using_owner_rounds(
    company: Company,
) -> None:
    reviewer, planner = ScriptedPlanReviewer(["CHANGES", "APPROVE"]), RecordingPlanner()
    h = _harness(company, reviewer, planner, plan_review=True)
    await h.new_ticket()
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL
    assert reviewer.plans == ["Kế hoạch lần 1", "Kế hoạch lần 2"]
    assert planner.feedback[0] is None
    assert "CHANGES" in (planner.feedback[1] or "") and "vòng 1" in (planner.feedback[1] or "")
    shown = await _approval_event(h)
    assert shown["plan"] == "Kế hoạch lần 2" and shown["round"] == 1  # vòng duyệt của người
    # Người duyệt vẫn còn đủ lượt trả về (max_plan_rounds) dù reviewer máy đã bắt sửa một lần.
    await h.decide("T-1", "revise", "thêm test")
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL
    assert (await _approval_event(h))["round"] == 2


async def test_reject_after_max_rounds_reaches_owner_with_warning(company: Company) -> None:
    reviewer, planner = ScriptedPlanReviewer(["REJECT", "REJECT"]), RecordingPlanner()
    h = _harness(company, reviewer, planner, plan_review=True)
    await h.new_ticket()
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL
    assert len(reviewer.plans) == 2  # max_plan_review_rounds mặc định = 2
    shown = await _approval_event(h)
    assert shown["plan_review"]["verdict"] == "REJECT"
    assert "vẫn kết luận REJECT" in shown["plan_review_warning"]
    # Owner quyết (Q1): duyệt thì vẫn sang code.
    await h.decide("T-1", "approved")
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status not in (S.AWAITING_PLAN_APPROVAL, S.ESCALATED)


async def test_owner_revise_restarts_machine_review_rounds(company: Company) -> None:
    reviewer = ScriptedPlanReviewer(["APPROVE", "CHANGES", "APPROVE"])
    planner = RecordingPlanner()
    h = _harness(company, reviewer, planner, plan_review=True)
    await h.new_ticket()
    await h.runner.run_until_idle()
    await h.decide("T-1", "revise", "đổi cách làm")
    await h.runner.run_until_idle()
    reviews = await _events(h, "plan_review")
    assert [(r["round"], r["verdict"]) for r in reviews] == [
        (1, "APPROVE"),
        (1, "CHANGES"),  # lượt kế hoạch mới: đếm lại từ 1
        (2, "APPROVE"),
    ]
    assert planner.feedback[1] == "đổi cách làm"


@pytest.mark.parametrize("required", [True, False])
async def test_low_risk_ticket_waits_for_owner_only_when_required(
    company: Company, required: bool
) -> None:
    reviewer, planner = ScriptedPlanReviewer([]), RecordingPlanner()
    h = _harness(company, reviewer, planner, plan_review=True, require_plan_approval=required)
    await h.new_ticket(labels=["low-risk"])
    await h.runner.run_until_idle()
    status = (await h.tickets.get("T-1")).status
    assert len(reviewer.plans) == 1  # rủi ro low vẫn qua reviewer máy
    if required:
        assert status is S.AWAITING_PLAN_APPROVAL
    else:
        assert status is not S.AWAITING_PLAN_APPROVAL


async def test_require_approval_without_machine_review(company: Company) -> None:
    planner = RecordingPlanner()
    h = _harness(company, None, planner, require_plan_approval=True)
    await h.new_ticket(labels=["low-risk"])
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL
    assert await _events(h, "plan_review") == []


async def test_policy_without_plan_reviewer_escalates(company: Company) -> None:
    h = _harness(company, None, RecordingPlanner(), plan_review=True)
    await h.new_ticket()
    await h.runner.run_until_idle()
    ticket = await h.tickets.get("T-1")
    assert ticket.status is S.ESCALATED


async def test_reviewer_unavailable_escalates(company: Company) -> None:
    h = _harness(company, ScriptedPlanReviewer([], fail=True), RecordingPlanner(), plan_review=True)
    await h.new_ticket()
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.ESCALATED


async def test_repo_without_policy_keeps_old_flow(company: Company) -> None:
    reviewer, planner = ScriptedPlanReviewer([]), RecordingPlanner()
    h = make_harness(company, planner=lambda _: planner, plan_reviewer=reviewer)
    await h.new_ticket()
    await h.runner.run_until_idle()
    assert (await h.tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL
    assert reviewer.plans == []
    h2 = make_harness(company, planner=lambda _: RecordingPlanner(), plan_reviewer=reviewer)
    await h2.new_ticket(labels=["low-risk"])
    await h2.runner.run_until_idle()
    assert (await h2.tickets.get("T-1")).status is not S.AWAITING_PLAN_APPROVAL


async def test_resume_checkpoint_from_before_policy(company: Company) -> None:
    """Ticket dừng ở duyệt kế hoạch trước khi có policy/khoá state mới vẫn chạy tiếp được."""
    tickets, approvals, checkpointer = (
        InMemoryTicketStore(),
        InMemoryApprovalStore(),
        InMemorySaver(),
    )
    old = make_harness(company, tickets=tickets, approvals=approvals, checkpointer=checkpointer)
    await old.new_ticket()
    await old.runner.run_until_idle()
    assert (await tickets.get("T-1")).status is S.AWAITING_PLAN_APPROVAL

    new = make_harness(
        company,
        tickets=tickets,
        approvals=approvals,
        checkpointer=checkpointer,
        gitlab=old.gitlab,
        plan_reviewer=ScriptedPlanReviewer([]),
        sop=_sop(company, plan_review=True, require_plan_approval=True),
    )
    await new.decide("T-1", "approved")
    await new.runner.run_until_idle()
    assert (await tickets.get("T-1")).status not in (S.AWAITING_PLAN_APPROVAL, S.ESCALATED)


def test_parse_plan_verdict() -> None:
    assert parse_plan_verdict("ổn\nKẾT LUẬN KẾ HOẠCH: APPROVE") == PlanReview("APPROVE", "ổn")
    assert parse_plan_verdict("x\n**KẾT LUẬN KẾ HOẠCH: reject**").verdict == "REJECT"
    assert parse_plan_verdict("- KẾT LUẬN KẾ HOẠCH: CHANGES (2 MAJOR)").verdict == "CHANGES"
    missing = parse_plan_verdict("quên kết luận")
    assert missing.verdict == "CHANGES" and "không ghi dòng" in missing.notes
