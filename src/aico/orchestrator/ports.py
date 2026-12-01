"""Cổng tới các bước do agent làm. GĐ0 dùng bản giả lập; GĐ1 thay bằng agent thật."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from aico.core import PolicySpec, Ticket, TicketRisk
from aico.orchestrator.workplan import WorkItem


@dataclass(frozen=True)
class TriageResult:
    department: str
    risk: TicketRisk
    reason: str = ""


@dataclass(frozen=True)
class FileChange:
    path: str
    content: str = ""
    action: str = "update"  # create | update | delete
    encoding: str = "text"  # text | base64 (file nhị phân)

    @classmethod
    def from_arg(cls, arg: dict[str, Any]) -> FileChange:
        encoding = "base64" if arg.get("encoding") == "base64" else "text"
        return cls(arg["path"], arg.get("content", ""), arg["action"], encoding)

    def to_arg(self) -> dict[str, Any]:
        arg: dict[str, Any] = {"path": self.path, "action": self.action}
        if self.action != "delete":
            arg["content"] = self.content
            if self.encoding == "base64":
                arg["encoding"] = "base64"
        return arg

    def data(self) -> bytes:
        if self.encoding == "base64":
            return base64.b64decode(self.content)
        return self.content.encode("utf-8")


@dataclass(frozen=True)
class CodeResult:
    changes: tuple[FileChange, ...]
    summary: str


# Đầu việc chạy xong nhưng không để lại thay đổi nào trong owns (agent thấy không cần sửa, hoặc
# owns của kế hoạch sai). Cổng trước review phân biệt lỗi này với lỗi worker.
NO_CHANGE_ERROR = "không sửa file nào trong phạm vi"


@dataclass(frozen=True)
class ItemResult:
    """Kết quả một đầu việc trong kế hoạch có cấu trúc."""

    item_id: str
    title: str
    status: str  # xong | lỗi | bỏ qua
    changes: tuple[FileChange, ...] = ()
    summary: str = ""
    worker: str = ""
    error: str = ""
    rejected: tuple[str, ...] = ()  # file sửa ngoài phạm vi owns, đã bỏ

    def doc_row(self) -> dict[str, Any]:
        return {
            "id": self.item_id,
            "title": self.title,
            "status": self.status if not self.error else f"{self.status}: {self.error[:120]}",
            "worker": self.worker,
            "rejected": list(self.rejected),
        }


@dataclass(frozen=True)
class ReviewResult:
    passed: bool
    notes: str = ""


class BudgetExhausted(Exception):
    """Agent hết ngân sách giữa chừng: ticket dừng và hỏi người, không coi là lỗi."""


class AgentUnavailable(Exception):
    """Không worker nào làm được việc (hết hạn mức subscription, lỗi, bận quá lâu): hỏi người."""


class Triage(Protocol):
    async def triage(self, ticket: Ticket) -> TriageResult: ...


class Analyst(Protocol):
    async def analyze(self, ticket: Ticket) -> str:
        """Yêu cầu và tiêu chí nghiệm thu (BA) để Tech Lead lập kế hoạch, Tester kiểm thử."""
        ...


class Planner(Protocol):
    async def plan(self, ticket: Ticket, feedback: str | None, requirements: str = "") -> str: ...


PLAN_VERDICTS = ("APPROVE", "CHANGES", "REJECT")


@dataclass(frozen=True)
class PlanReview:
    """Kết luận của reviewer máy về một kế hoạch: APPROVE | CHANGES | REJECT, kèm phát hiện."""

    verdict: str
    notes: str = ""


class PlanReviewer(Protocol):
    async def review_plan(self, ticket: Ticket, plan: str, requirements: str = "") -> PlanReview:
        """Chấm kế hoạch trước khi người duyệt (vd Codex review plan của repo game)."""
        ...


class Coder(Protocol):
    async def code(self, ticket: Ticket, plan: str, feedback: str | None) -> CodeResult: ...


@runtime_checkable
class ItemCoder(Protocol):
    """Coder chạy được nhiều đầu việc song song theo cây phụ thuộc (worker CLI)."""

    async def run_items(
        self, ticket: Ticket, plan: str, items: list[WorkItem], feedback: str | None
    ) -> list[ItemResult]: ...


class Reviewer(Protocol):
    async def review(
        self, ticket: Ticket, mr: dict[str, Any], plan: str = "", requirements: str = ""
    ) -> ReviewResult:
        """plan: kế hoạch đã duyệt, là chuẩn để chấm (yêu cầu ngoài kế hoạch chỉ là gợi ý).

        requirements: tiêu chí nghiệm thu của BA (rỗng nếu ticket không qua bước phân tích).
        Reviewer và Tester dùng chung cổng này, khác nhau ở vai trò và chỉ dẫn.
        """
        ...


class StepRunError(RuntimeError):
    """Máy build không chạy được lệnh (lỗi hạ tầng, hết slot, không phản hồi): không phải kết quả
    của bài làm."""


class StepRun(Protocol):
    """Kết quả một lần chạy các bước trên máy build."""

    @property
    def sha(self) -> str: ...

    # tên bước -> {exit_code, output, duration_seconds}; bước chưa chạy không có mặt.
    @property
    def steps(self) -> dict[str, dict[str, Any]]: ...


class StepRunner(Protocol):
    """Chạy các lệnh nối tiếp trên mã nguồn của một ref ở máy build (vd RemoteExec); lỗi hạ tầng
    ném StepRunError."""

    async def run(
        self,
        ticket_id: str | None,
        project: str,
        ref: str,
        commands: Mapping[str, str],
        *,
        image: str | None = None,
        timeout_seconds: float | None = None,
    ) -> StepRun: ...


class Previewer(Protocol):
    """Dựng bản xem trước của branch MR (chạy nền, lỗi không ảnh hưởng luồng)."""

    def schedule(self, ticket_id: str, project: str, branch: str) -> None: ...

    def schedule_site(self, ticket_id: str, project: str, ref: str) -> None: ...


class RuleTriage:
    """Phân loại rủi ro bằng luật trong policy (GĐ0–GĐ1). Luật đầu tiên khớp được dùng."""

    def __init__(self, policy: PolicySpec, department: str) -> None:
        self._policy = policy
        self._department = department

    async def triage(self, ticket: Ticket) -> TriageResult:
        text = f"{ticket.title}\n{ticket.body}".lower()
        labels = {label.lower() for label in ticket.labels}
        for rule in self._policy.risk_rules:
            if rule.projects and ticket.project not in rule.projects:
                continue
            if labels & {label.lower() for label in rule.labels}:
                return TriageResult(self._department, TicketRisk(rule.risk), "khớp nhãn")
            if any(k.lower() in text for k in rule.keywords):
                return TriageResult(self._department, TicketRisk(rule.risk), "khớp từ khóa")
        return TriageResult(self._department, TicketRisk(self._policy.default_risk), "mặc định")


class LabelPlanner:
    """Chọn planner theo nhãn ticket (`retro` cho Researcher); không khớp thì dùng mặc định."""

    def __init__(self, default: Planner, by_label: dict[str, Planner]) -> None:
        self._default = default
        self._by_label = {label.lower(): p for label, p in by_label.items()}

    def pick(self, ticket: Ticket) -> Planner:
        for label in ticket.labels:
            if (planner := self._by_label.get(label.lower())) is not None:
                return planner
        return self._default

    async def plan(self, ticket: Ticket, feedback: str | None, requirements: str = "") -> str:
        return await self.pick(ticket).plan(ticket, feedback, requirements)


class LabelReviewer:
    """Chọn reviewer theo nhãn ticket (`research`: Fact Checker); không khớp thì dùng mặc định."""

    def __init__(self, default: Reviewer, by_label: Mapping[str, Reviewer]) -> None:
        self._default = default
        self._by_label = {label.lower(): r for label, r in by_label.items()}

    def pick(self, ticket: Ticket) -> Reviewer:
        for label in ticket.labels:
            if (reviewer := self._by_label.get(label.lower())) is not None:
                return reviewer
        return self._default

    async def review(
        self, ticket: Ticket, mr: dict[str, Any], plan: str = "", requirements: str = ""
    ) -> ReviewResult:
        return await self.pick(ticket).review(ticket, mr, plan, requirements)


class StaticPlanner:
    async def plan(self, ticket: Ticket, feedback: str | None, requirements: str = "") -> str:
        lines = [f"Kế hoạch cho {ticket.id}: {ticket.title}", "1. Sửa code", "2. Chạy test"]
        if requirements:
            lines.append(f"Theo yêu cầu: {requirements}")
        if feedback:
            lines.append(f"Đã tính tới góp ý: {feedback}")
        return "\n".join(lines)


class ScriptedCoder:
    """Coder giả: ghi một file ghi chú. Dùng để chạy hết luồng trước khi có OpenHands."""

    async def code(self, ticket: Ticket, plan: str, feedback: str | None) -> CodeResult:
        content = f"# {ticket.id}\n\n{plan}\n"
        if feedback:
            content += f"\nSửa theo review: {feedback}\n"
        change = FileChange(path=f"notes/{ticket.id}.md", content=content, action="create")
        return CodeResult(changes=(change,), summary=f"Giả lập sửa {ticket.id}")


@dataclass
class ScriptedReviewer:
    """Reviewer giả: trả lần lượt các kết quả cho trước, hết thì luôn đạt."""

    results: list[ReviewResult] = field(default_factory=list)
    requirements_seen: list[str] = field(default_factory=list)

    async def review(
        self, ticket: Ticket, mr: dict[str, Any], plan: str = "", requirements: str = ""
    ) -> ReviewResult:
        self.requirements_seen.append(requirements)
        if self.results:
            return self.results.pop(0)
        return ReviewResult(passed=True, notes="đạt")
