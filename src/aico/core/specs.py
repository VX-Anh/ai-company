"""Cấu hình công ty dưới dạng model: vai trò, phòng ban, SOP, policy."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from aico.core.models import ActionLevel

_ID_PATTERN = r"^[a-z][a-z0-9_]*$"


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolConstraints(_Spec):
    repos: tuple[str, ...] = ()
    branch_pattern: str | None = None


class ToolGrant(_Spec):
    server: str
    allow: tuple[str, ...]
    constraints: ToolConstraints = ToolConstraints()

    @field_validator("allow")
    @classmethod
    def _non_empty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("allow không được rỗng")
        return value


class RoleBudget(_Spec):
    per_ticket_usd: float = Field(gt=0)
    monthly_usd: float = Field(gt=0)
    per_ticket_tokens: int | None = Field(default=None, gt=0)


class RoleLimits(_Spec):
    max_iterations: int = Field(default=40, gt=0)
    timeout_minutes: int = Field(default=45, gt=0)


class RoleSpec(_Spec):
    id: str = Field(pattern=_ID_PATTERN)
    department: str = Field(pattern=_ID_PATTERN)
    reports_to: str | None = None
    worker: Literal["llm", "cli", "openhands", "system"]
    # worker: cli — các worker subscription (claude, codex, cursor) theo thứ tự ưu tiên.
    workers: tuple[str, ...] = ()
    # Cho agent CLI dùng tìm kiếm/đọc web có sẵn của CLI (Researcher nghiên cứu thị trường).
    web: bool = False
    model: str | None = None
    allowed_models: tuple[str, ...] = ()
    prompt: str | None = None
    # Một câu mô tả vai (`description` khi sinh subagent Claude Code); None = câu đầu prompt.
    summary: str | None = None
    tools: tuple[ToolGrant, ...] = ()
    max_risk: ActionLevel = ActionLevel.L0
    budget: RoleBudget | None = None
    limits: RoleLimits = RoleLimits()

    def models(self) -> tuple[str, ...]:
        """Các model vai trò được gọi qua model relay."""
        if self.model is None:
            return self.allowed_models
        return (self.model, *[m for m in self.allowed_models if m != self.model])

    def grant_for(self, server: str) -> ToolGrant | None:
        return next((g for g in self.tools if g.server == server), None)


class Department(_Spec):
    id: str = Field(pattern=_ID_PATTERN)
    name: str
    head: str
    enabled: bool = True


class OrgSpec(_Spec):
    company: str
    board: tuple[str, ...] = Field(min_length=1)
    departments: tuple[Department, ...] = Field(min_length=1)


class SopLimits(_Spec):
    max_plan_rounds: int = Field(default=2, ge=1)
    # Số vòng reviewer máy (plan_reviewer) chấm kế hoạch trước khi đưa người duyệt; đếm riêng với
    # max_plan_rounds (số lần người duyệt trả kế hoạch về).
    max_plan_review_rounds: int = Field(default=2, ge=1)
    max_review_rounds: int = Field(default=3, ge=1)
    max_test_rounds: int = Field(default=2, ge=1)
    max_merge_attempts: int = Field(default=2, ge=1)
    approval_deadline_hours: float = Field(default=48, gt=0)


GateMode = Literal["off", "warn", "block"]


class CheckStepSpec(_Spec):
    """Một bước build/test/typecheck của repo, chạy bằng sh trên máy build."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")  # nằm trong dòng đánh dấu của log
    run: str = Field(min_length=1)


class ProjectChecksSpec(_Spec):
    """Lệnh kiểm của một repo cho kiểm tra `checks` của cổng trước review.

    Các bước chạy nối tiếp trong một container của máy build, dừng ở bước đầu tiên hỏng.
    Dependency đã được máy build cài theo lockfile ở pha chuẩn bị (có mạng); các bước chạy không
    có mạng nên không ghi `npm ci`/`pnpm install` ở đây.
    """

    steps: tuple[CheckStepSpec, ...] = Field(min_length=1)
    image: str | None = None  # tên image của máy build (REMOTE_IMAGES); bỏ trống = mặc định
    timeout: float | None = Field(default=None, gt=0)  # giây cho cả lần chạy; bỏ trống = chung

    @field_validator("steps")
    @classmethod
    def _unique_names(cls, steps: tuple[CheckStepSpec, ...]) -> tuple[CheckStepSpec, ...]:
        names = [s.name for s in steps]
        if len(set(names)) != len(names):
            raise ValueError("tên bước bị trùng")
        return steps


class PrereviewGateSpec(_Spec):
    """Cổng trước review (kiểm tất định giữa bước code và review).

    Mỗi kiểm tra có mức riêng: `off` không kiểm; `warn` ghi vi phạm vào event `gate` (kèm
    `would_block`) rồi vẫn cho tới review, không gửi gì cho coder; `block` trả về bước code.
    Mặc định `warn`: đo tỷ lệ chặn nhầm trên ticket thật trước khi owner bật `block`.
    """

    enabled: bool = True
    deletions: GateMode = "warn"  # xoá file không thuộc phạm vi đầu việc
    outside_owns: GateMode = "warn"  # sửa/thêm file ngoài owns của kế hoạch
    unfinished_items: GateMode = "warn"  # còn đầu việc lỗi/bỏ qua
    stale_base: Literal["off", "warn"] = "warn"  # nhánh không chứa đầu nhánh đích: chỉ ghi chú
    # Chạy build/test/typecheck của repo trên đầu nhánh qua máy build (một lần mỗi lượt qua cổng).
    checks: GateMode = "warn"
    checks_timeout: float = Field(default=900, gt=0)  # giây, khi repo không đặt timeout riêng
    # Ticket mang nhãn này không chạy `checks` (không phải ticket code).
    checks_skip_labels: tuple[str, ...] = ("research", "docs", "retro")
    # repo -> lệnh kiểm; repo không có ở đây thì bỏ kiểm tra `checks`.
    check_projects: dict[str, ProjectChecksSpec] = {}
    max_rounds: int = Field(default=2, ge=0)  # số lần trả về bước code liên tiếp trước khi escalate
    skip_labels: tuple[str, ...] = ()  # ticket mang nhãn này không qua cổng

    @field_validator(
        "deletions", "outside_owns", "unfinished_items", "stale_base", "checks", mode="before"
    )
    @classmethod
    def _yaml_bool(cls, value: object) -> object:
        # YAML đọc `off`/`on` trần thành bool: `off` phải tắt thật, `on` thì bắt viết rõ mức.
        if value is False:
            return "off"
        if value is True:
            raise ValueError("ghi rõ mức: off | warn | block")
        return value


class RepoPolicy(_Spec):
    """Luật riêng của một repo, ghi đè cấu hình chung của vai trò cho ticket thuộc repo đó.

    `workers`: vai trò -> danh sách worker bắt buộc. Có mục cho vai trò thì job của vai trò đó chỉ
    chạy trên đúng các worker này, theo đúng thứ tự, không xoay vòng, không xếp theo hạn mức, không
    rơi sang worker khác khi bận hoặc lỗi (vd repo game: "Opus code, Codex review" là luật của
    owner, không phải ưu tiên). Vai trò không có mục thì dùng `workers` của vai trò như cũ.
    `claude_model`: model truyền cho CLI claude (`--model`) ở mọi job của repo này.
    """

    workers: dict[str, tuple[str, ...]] = {}
    claude_model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]+$")
    # Bước `review_plan`: vai plan_reviewer chấm kế hoạch (tối đa max_plan_review_rounds vòng, kết
    # luận CHANGES/REJECT thì Tech Lead sửa) trước khi kế hoạch tới người duyệt.
    plan_review: bool = False
    # Mọi ticket của repo đều chờ người duyệt kế hoạch, kể cả rủi ro low (vốn đi thẳng sang code).
    # Ticket chạy lại của R&D (eval) vẫn bỏ duyệt như cũ: nó không bao giờ merge.
    require_plan_approval: bool = False

    @field_validator("workers")
    @classmethod
    def _non_empty_workers(cls, value: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        empty = [role for role, names in value.items() if not names]
        if empty:
            raise ValueError(f"danh sách worker rỗng cho vai trò: {', '.join(empty)}")
        return value


class SopSpec(_Spec):
    id: str = Field(pattern=_ID_PATTERN)
    department: str
    graph: Literal["fix_ticket"]
    steps: dict[str, str]
    limits: SopLimits = SopLimits()
    prereview_gate: PrereviewGateSpec = PrereviewGateSpec()
    # repo (vd VX-Anh/element-slayder) -> luật riêng của repo đó.
    repo_policies: dict[str, RepoPolicy] = {}


class ClaudeExportSpec(_Spec):
    """Cấu hình bộ đồng bộ vai aico -> subagent Claude Code (`company/claude_export.yaml`).

    Không phải SOP: không đổi luồng ticket của aico, không vào dấu vân tay canary.
    `projects`: repo -> worker theo vai + model Claude khi sinh agent cho repo đó
    (cùng schema RepoPolicy).
    """

    projects: dict[str, RepoPolicy] = {}


class ModelPrice(_Spec):
    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)


class RiskRule(_Spec):
    """Luật phân loại rủi ro ticket theo nhãn hoặc từ khóa (GĐ0–GĐ1)."""

    risk: Literal["low", "medium", "high"]
    labels: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    # Chỉ áp cho ticket của các repo này (rỗng: mọi repo). Vd `research = low` chỉ đúng ở kho tri
    # thức: ở repo khác nhãn đó không được dùng để bỏ bước duyệt kế hoạch.
    projects: tuple[str, ...] = ()


class PolicySpec(_Spec):
    tool_levels: dict[str, ActionLevel]
    model_prices: dict[str, ModelPrice] = Field(default_factory=dict)
    default_risk: Literal["low", "medium", "high"] = "medium"
    risk_rules: tuple[RiskRule, ...] = ()

    def level_of(self, server: str, tool: str) -> ActionLevel | None:
        return self.tool_levels.get(f"{server}.{tool}")
