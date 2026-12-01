"""Nối các thành phần lại. GĐ0 dùng planner, coder, reviewer giả lập; GĐ1 thay bằng agent thật."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from fastapi import FastAPI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from starlette.applications import Starlette

from aico.agents import (
    CARDS_DIR,
    DOCS_LABEL,
    DOCS_REVIEW_BRIEF,
    DOCS_ROLES,
    REMOTE_BUILD_HINT,
    RESEARCH_LABEL,
    RESEARCH_REVIEW_BRIEF,
    RESEARCH_REVIEW_ROUNDS,
    RESEARCH_ROLES,
    RESEARCH_TEAM,
    RETRO_LABEL,
    SHOT_HINT,
    TEST_BRIEF,
    CliAgentRunner,
    CliCoder,
    CliReviewer,
    CliSettings,
    DocsPlanner,
    LlmAgentRunner,
    LlmAnalyst,
    LlmPlanner,
    LlmPlanReviewer,
    LlmSettings,
    PreviewSettings,
    RemotePreviewer,
    ResearchPlanner,
    RetroPlanner,
    SiteWatcher,
)
from aico.agents.remote import ExecSettings, RemoteExec
from aico.api import ApiDeps
from aico.core import Ticket, effective_default_project, utcnow
from aico.db import create_pool
from aico.governance import PostgresApprovalStore, PostgresAuditLog
from aico.intake import GitLabIssuePoller
from aico.jira import HttpJiraClient, JiraSync
from aico.llm_relay import PostgresBudgetLedger, RelayDeps, TaskTokens, create_relay_app
from aico.observability import LoggingTraceSink
from aico.orchestrator import (
    Deps,
    LabelPlanner,
    LabelReviewer,
    RuleTriage,
    Runner,
    ScriptedCoder,
    ScriptedReviewer,
    StaticPlanner,
    build_fix_ticket,
)
from aico.orchestrator.escalation import merge_escalated, retry_push
from aico.orchestrator.ports import Analyst, Coder, Planner, Reviewer
from aico.orchestrator.workplan import ticket_refs
from aico.registry import Company, load_company
from aico.rnd import KNOWLEDGE_ROLES, KnowledgeStore, Librarian, build_knowledge_server
from aico.rnd.bench import candidates as bench_candidates
from aico.rnd.evalgate import EvalGate, EvalPolicy
from aico.rnd.scheduler import ScanPolicy, ScanScheduler
from aico.rnd.scout import load_watchlist, scan_ticket
from aico.settings import Settings
from aico.tickets.postgres import PostgresTicketStore
from aico.tools import Guard, McpToolClient, ToolGateway, read_whole_file
from aico.tools.bridge import ToolBridge, create_tool_bridge_app

log = logging.getLogger(__name__)


def check_repo_policies(company: Company, settings: Settings) -> None:
    """Kiểm lúc khởi động luật riêng repo (repo_policies): thiếu điều kiện thì không chạy.

    Luật cố định worker chỉ có nghĩa khi plan/code/review đi qua worker CLI và mọi worker bắt
    buộc đã được cấu hình — nếu không, ticket của repo đó sẽ âm thầm đi đường khác.
    """
    policies = {p: pol for sop in company.sops.values() for p, pol in sop.repo_policies.items()}
    if not policies:
        return
    not_cli = [
        name
        for name, value in (
            ("AICO_PLANNER", settings.planner),
            ("AICO_CODER", settings.coder),
            ("AICO_REVIEWER", settings.reviewer),
        )
        if value != "cli"
    ]
    if not_cli:
        raise RuntimeError(
            f"repo_policies ({', '.join(sorted(policies))}) cần worker CLI, nhưng "
            f"{', '.join(not_cli)} không phải 'cli'"
        )
    missing = sorted(
        {w for pol in policies.values() for names in pol.workers.values() for w in names}
        - set(settings.workers)
    )
    if any(pol.plan_review for pol in policies.values()) and (
        "plan_reviewer" not in company.roles or not settings.workers
    ):
        raise RuntimeError("repo_policies bật plan_review nhưng không có vai/worker plan_reviewer")
    if missing:
        raise RuntimeError(
            f"repo_policies dùng worker chưa cấu hình trong AICO_WORKERS: {', '.join(missing)}"
        )


@dataclass(frozen=True)
class Container:
    settings: Settings
    company: Company
    runner: Runner
    # Nhiều vòng runner, mỗi vòng giữ một ticket: các ticket chạy song song ở các phòng provider.
    runners: tuple[Runner, ...]
    poller: GitLabIssuePoller | None
    jira_sync: JiraSync | None
    # Dựng lại bản chính khi main của repo xem trước đổi (cả merge ngoài aico); None khi tắt.
    site_watcher: SiteWatcher | None
    # Tạo ticket dò công nghệ định kỳ khi rảnh (Phòng R&D); None khi tắt (mặc định).
    scan_scheduler: ScanScheduler | None
    # Dựng lại chỉ mục tri thức khi main của kho tri thức đổi; None khi tắt.
    librarian: Librarian | None
    api: ApiDeps
    relay_app: FastAPI
    bridge_app: Starlette
    tickets: PostgresTicketStore


@contextlib.asynccontextmanager
async def build_container(settings: Settings) -> AsyncIterator[Container]:
    company = load_company(settings.company_dir)
    pool = create_pool(settings.database_url)
    # Checkpointer của LangGraph cần autocommit và tắt prepared statement.
    saver_pool: AsyncConnectionPool = AsyncConnectionPool(
        settings.database_url,
        max_size=5,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    headers = (
        {"Authorization": f"Bearer {settings.upstream_llm_key}"}
        if settings.upstream_llm_key
        else {}
    )
    upstream = httpx.AsyncClient(
        base_url=settings.upstream_llm_url.rstrip("/") + "/", headers=headers, timeout=300
    )
    await pool.open()
    await saver_pool.open()
    exit_stack = contextlib.AsyncExitStack()
    try:
        tickets = PostgresTicketStore(pool)
        approvals = PostgresApprovalStore(pool)
        # Kho tri thức (Phòng R&D GĐ2): tool knowledge chạy trong tiến trình, vẫn qua guard/audit.
        knowledge_on = bool(settings.knowledge_project) and "librarian" in company.roles
        knowledge = KnowledgeStore(pool) if knowledge_on else None
        gateway = ToolGateway(
            company,
            Guard(company.policy, approvals),
            McpToolClient(
                {"gitlab": settings.mcp_gitlab_url}
                | ({"pixel": settings.mcp_pixel_url} if settings.mcp_pixel_url else {})
                | ({"rea": settings.mcp_rea_url} if settings.mcp_rea_url else {})
                | ({"research": settings.mcp_research_url} if settings.mcp_research_url else {})
                | ({"knowledge": build_knowledge_server(knowledge)} if knowledge else {})
            ),
            PostgresAuditLog(pool),
        )
        librarian = (
            Librarian(knowledge, gateway, settings.knowledge_project)
            if knowledge is not None and settings.knowledge_project and not settings.eval_instance
            else None
        )
        tokens = TaskTokens()
        relay_app = create_relay_app(
            RelayDeps(
                company=company,
                tokens=tokens,
                ledger=PostgresBudgetLedger(pool),
                upstream=upstream,
                trace=LoggingTraceSink(),
            )
        )
        # Agent trong aico gọi relay ngay trong tiến trình; sandbox (GĐ1) gọi qua mạng.
        relay_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=relay_app), base_url="http://relay", timeout=300
        )
        exit_stack.push_async_callback(relay_client.aclose)
        sop = company.sop("fix_ticket")
        # Tool bridge cho worker CLI: token riêng, không dùng chung với model relay.
        bridge_tokens = TaskTokens()
        bridge_app = create_tool_bridge_app(ToolBridge(gateway, bridge_tokens))
        planner: Planner = StaticPlanner()
        cli_agents: CliAgentRunner | None = None
        uses_cli = "cli" in (settings.planner, settings.coder, settings.reviewer)
        if uses_cli and (not settings.workers or not settings.worker_token):
            raise RuntimeError("worker cli cần AICO_WORKERS và AICO_WORKER_TOKEN_FILE")
        check_repo_policies(company, settings)
        if settings.workers and settings.worker_token:
            worker_client = httpx.AsyncClient()
            exit_stack.push_async_callback(worker_client.aclose)
            cli_agents = CliAgentRunner(
                company,
                bridge_tokens,
                CliSettings(
                    workers=settings.workers,
                    worker_token=settings.worker_token,
                    bridge_url=settings.bridge_url,
                    usage_tight_percent=settings.usage_tight_percent,
                    slow_workers=settings.slow_workers,
                    http_client=worker_client,
                    knowledge=knowledge.prompt_block if knowledge is not None else None,
                    knowledge_roles=KNOWLEDGE_ROLES,
                    deploy_sha=settings.deploy_sha,
                    # Cùng repo mặc định với graph (Deps): ticket không ghi project vẫn đúng luật.
                    default_project=effective_default_project(settings.default_project),
                ),
                on_job=lambda ticket_id, data: tickets.record(
                    ticket_id, "job", actor=str(data.get("role") or "aico"), data=data
                ),
            )
        if settings.planner == "cli" and cli_agents is not None:
            planner = LlmPlanner(cli_agents, role_id=sop.steps["plan"])
        elif settings.planner == "llm":
            agents = LlmAgentRunner(
                company,
                gateway,
                tokens,
                LlmSettings(relay_url="http://relay/v1", http_client=relay_client),
            )
            planner = LlmPlanner(agents, role_id=sop.steps["plan"])
        # BA phân tích yêu cầu bằng cùng loại worker với Tech Lead.
        analyst: Analyst | None = None
        if settings.planner == "cli" and cli_agents is not None and "analyze" in sop.steps:
            analyst = LlmAnalyst(cli_agents, role_id=sop.steps["analyze"])
        by_label: dict[str, Planner] = {}
        if cli_agents is not None and "researcher" in company.roles:
            # Ticket gắn nhãn retro: Researcher hồi cứu lịch sử thay Tech Lead lập kế hoạch.
            by_label[RETRO_LABEL] = RetroPlanner(cli_agents, tickets)
        # Ticket tài liệu: Tech Lead chia việc cho researcher, ba, tech_lead (đủ vai trò mới bật).
        docs_on = cli_agents is not None and all(r in company.roles for r in DOCS_ROLES)
        if docs_on and cli_agents is not None:
            by_label[DOCS_LABEL] = DocsPlanner(cli_agents, role_id=sop.steps["plan"])
        # Ticket nghiên cứu (Phòng R&D): Research Lead chia việc viết thẻ, Fact Checker chấm.
        research_on = cli_agents is not None and all(r in company.roles for r in RESEARCH_TEAM)
        if research_on and cli_agents is not None:
            by_label[RESEARCH_LABEL] = ResearchPlanner(cli_agents)
        if by_label:
            planner = LabelPlanner(planner, by_label)
        remote = await _remote_ready(settings) if settings.worker_token else False
        build_hint = REMOTE_BUILD_HINT if remote else None
        previewer: RemotePreviewer | None = None
        if remote and settings.remote_url and settings.worker_token and settings.preview_projects:
            preview_client = httpx.AsyncClient()
            exit_stack.push_async_callback(preview_client.aclose)
            previewer = RemotePreviewer(
                PreviewSettings(
                    url=settings.remote_url,
                    token=settings.worker_token,
                    http_client=preview_client,
                    projects=settings.preview_projects,
                ),
                gateway,
                tickets,
                role_id=sop.steps["code"],
            )
        # Kiểm tra `checks` của cổng trước review: build/test của repo chạy trên máy build.
        step_runner: RemoteExec | None = None
        gate_cfg = sop.prereview_gate
        if (
            remote
            and settings.remote_url
            and settings.worker_token
            and gate_cfg.enabled
            and gate_cfg.checks != "off"
            and gate_cfg.check_projects
        ):
            exec_client = httpx.AsyncClient()
            exit_stack.push_async_callback(exec_client.aclose)
            step_runner = RemoteExec(
                ExecSettings(settings.remote_url, settings.worker_token, exec_client),
                gateway,
                role_id=sop.steps["code"],  # như các lần gọi Git khác của cổng
            )
        site_watcher: SiteWatcher | None = None
        if previewer is not None and settings.site_watch_seconds > 0 and not settings.eval_instance:
            site_watcher = SiteWatcher(
                previewer, gateway, settings.preview_projects, role_id=sop.steps["code"]
            )
        coder: Coder = ScriptedCoder()
        if settings.coder == "cli" and cli_agents is not None:
            coder = CliCoder(
                cli_agents,
                gateway,
                role_id=sop.steps["code"],
                default_project=settings.default_project,
                build_hint=build_hint,
            )
        reviewer: Reviewer = ScriptedReviewer()
        if settings.reviewer == "cli" and cli_agents is not None:
            reviewer = CliReviewer(
                cli_agents,
                gateway,
                role_id=sop.steps["review"],
                build_hint=build_hint,
                # aico-shot dựng bản xem trước trên máy build: chỉ khi máy build sẵn sàng.
                shot_hint=SHOT_HINT if remote else None,
                shot_projects=settings.preview_projects,
                shot_sink=previewer.publish_shots if previewer is not None else None,
                label_briefs={DOCS_LABEL: DOCS_REVIEW_BRIEF} if docs_on else None,
            )
            if research_on:
                fact_checker = CliReviewer(
                    cli_agents,
                    gateway,
                    role_id="fact_checker",
                    brief=RESEARCH_REVIEW_BRIEF,
                    label="kiểm chứng",
                    plan_rule=None,
                )
                reviewer = LabelReviewer(reviewer, {RESEARCH_LABEL: fact_checker})
        # Tester đi cùng Reviewer thật: không có Reviewer CLI thì không có gì để kiểm thử.
        tester: Reviewer | None = None
        if settings.reviewer == "cli" and cli_agents is not None and "test" in sop.steps:
            tester = CliReviewer(
                cli_agents,
                gateway,
                role_id=sop.steps["test"],
                build_hint=build_hint,
                shot_hint=SHOT_HINT if remote else None,
                shot_projects=settings.preview_projects,
                shot_sink=previewer.publish_shots if previewer is not None else None,
                brief=TEST_BRIEF,
                label="kiểm thử",
            )
        label_item_roles: dict[str, tuple[str, ...]] = {}
        if docs_on:
            label_item_roles[DOCS_LABEL] = DOCS_ROLES
        if research_on:
            label_item_roles[RESEARCH_LABEL] = RESEARCH_ROLES
        deps = Deps(
            sop=sop,
            tickets=tickets,
            approvals=approvals,
            gateway=gateway,
            triage=RuleTriage(company.policy, sop.department),
            planner=planner,
            coder=coder,
            reviewer=reviewer,
            default_project=effective_default_project(settings.default_project),
            item_roles=("coder", "designer"),
            previewer=previewer,
            analyst=analyst,
            analyze_skip_labels=(RETRO_LABEL, DOCS_LABEL),
            tester=tester,
            label_item_roles=label_item_roles,
            test_skip_labels=(DOCS_LABEL, RESEARCH_LABEL),
            label_review_rounds={RESEARCH_LABEL: RESEARCH_REVIEW_ROUNDS} if research_on else {},
            label_scopes={RESEARCH_LABEL: (CARDS_DIR,)} if research_on else {},
            step_runner=step_runner,
            # Reviewer kế hoạch chỉ chạy cho repo bật plan_review (repo_policies của SOP).
            plan_reviewer=(
                LlmPlanReviewer(cli_agents)
                if cli_agents is not None and "plan_reviewer" in company.roles
                else None
            ),
        )

        async def preview_ticket(ticket_id: str, site: bool) -> dict[str, Any]:
            if previewer is None:
                raise ValueError("chưa bật bản xem trước (AICO_PREVIEW_PROJECTS)")
            ticket = await tickets.get(ticket_id)
            branches = [a.ref for a in ticket.artifacts if a.kind == "branch"]
            project = ticket.project or settings.default_project
            if not project or not (branches or site):
                raise ValueError("ticket chưa có branch code")
            if not previewer.enabled_for(project):
                raise ValueError(f"repo {project} không nằm trong AICO_PREVIEW_PROJECTS")
            if site:  # bản chính của repo (branch đích), không phải branch của ticket
                return await previewer.build(ticket_id, project, deps.target_branch, site=True)
            return await previewer.build(ticket_id, project, branches[-1])

        async def merge_escalated_ticket(ticket_id: str, actor: str, comment: str) -> Ticket:
            ticket = await merge_escalated(
                tickets,
                approvals,
                gateway,
                ticket_id,
                actor=actor,
                comment=comment,
                merge_role=sop.steps["merge"],
            )
            # Có site_watcher thì nó tự thấy commit merge trong vòng một chu kỳ; dựng ở đây nữa là
            # dựng hai lần cùng một commit.
            if previewer is not None and site_watcher is None and ticket.project:
                previewer.schedule_site(ticket_id, ticket.project, deps.target_branch)
            return ticket

        async def retry_push_ticket(ticket_id: str, actor: str, comment: str) -> Ticket:
            ticket = await retry_push(
                tickets,
                gateway,
                ticket_id,
                actor=actor,
                comment=comment,
                code_role=sop.steps["code"],
                default_project=settings.default_project,
                target_branch=deps.target_branch,
            )
            mrs = [a for a in ticket.artifacts if a.kind == "merge_request"]
            if previewer is not None and mrs:
                project = mrs[-1].ref.rpartition("!")[0]
                previewer.schedule(ticket_id, project, ticket_refs(ticket).work)
            return ticket

        saver = AsyncPostgresSaver(saver_pool)  # type: ignore[arg-type]
        graph = build_fix_ticket(deps).compile(checkpointer=saver)
        eval_gate: EvalGate | None = None
        if settings.eval_instance:
            if cli_agents is None:
                log.warning("cổng hạn mức chạy lại: không có worker CLI, chỉ áp trần theo tuần")
            # Một cổng dùng chung cho mọi runner của instance: cùng một trần, cùng một lần kiểm.
            eval_gate = EvalGate(
                tickets,
                cli_agents.statuses if cli_agents is not None else None,
                EvalPolicy(
                    weekly_cap=settings.eval_weekly_cap,
                    max_session_percent=settings.eval_max_session_percent,
                    max_week_percent=settings.eval_max_week_percent,
                ),
                utcnow,
                variant=settings.eval_variant,
            )
        runners = tuple(
            Runner(
                graph,
                tickets,
                lease_seconds=settings.lease_seconds,
                eval_only=settings.eval_instance,
                eval_variant=settings.eval_variant,
                new_ticket_gate=eval_gate,
            )
            for _ in range(settings.runner_concurrency)
        )
        runner = runners[0]
        poller = (
            GitLabIssuePoller(
                gateway, tickets, settings.intake_projects, label=settings.intake_label
            )
            if settings.intake_projects and not settings.eval_instance
            else None
        )
        jira_sync = None
        if settings.jira_enabled and not settings.eval_instance:
            assert settings.jira_url and settings.jira_email and settings.jira_token
            jira_client = HttpJiraClient(
                settings.jira_url, settings.jira_email, settings.jira_token
            )
            exit_stack.push_async_callback(jira_client.aclose)

            async def read_repo_file(project: str, path: str) -> str | None:
                return await read_whole_file(gateway, "intake", project, path)

            jira_sync = JiraSync(
                jira_client,
                tickets,
                settings.jira_projects,
                since=settings.jira_since,
                read_file=read_repo_file,
                intake_label=settings.intake_label,
            )

        async def read_mr(project: str, iid: int) -> dict[str, Any]:
            return await gateway.call(
                sop.steps["review"],
                "gitlab",
                "get_merge_request",
                {"project": project, "mr_iid": iid},
                ticket_id=None,
            )

        def scan(days: int) -> dict[str, Any]:
            assert settings.knowledge_project
            watchlist = load_watchlist(settings.company_dir / "rnd" / "watchlist.yaml")
            return scan_ticket(
                watchlist, today=utcnow().date(), days=days, project=settings.knowledge_project
            )

        scan_scheduler: ScanScheduler | None = None
        if (
            settings.rnd_scan_interval_days > 0
            and settings.knowledge_project
            and not settings.eval_instance
        ):
            if cli_agents is None:
                log.warning("bỏ dò công nghệ tự động: cần worker CLI để đọc hạn mức các phòng")
            else:
                scan_scheduler = ScanScheduler(
                    tickets,
                    scan,
                    cli_agents.statuses,
                    ScanPolicy(interval_days=settings.rnd_scan_interval_days),
                    utcnow,
                )

        async def read_merge_base(project: str, base: str, head: str) -> str:
            result = await gateway.call(
                sop.steps["review"],
                "gitlab",
                "merge_base",
                {"project": project, "base": base, "head": head},
                ticket_id=None,
            )
            return str(result["sha"])

        async def bench(days: int) -> list[dict[str, Any]]:
            return await bench_candidates(
                tickets,
                read_mr,
                since=utcnow() - timedelta(days=days),
                read_merge_base=read_merge_base,
            )

        yield Container(
            settings=settings,
            company=company,
            runner=runner,
            runners=runners,
            poller=poller,
            jira_sync=jira_sync,
            site_watcher=site_watcher,
            scan_scheduler=scan_scheduler,
            librarian=librarian,
            api=ApiDeps(
                tickets=tickets,
                approvals=approvals,
                api_token=settings.api_token,
                internal_token=settings.internal_token,
                default_project=settings.default_project,
                workers=cli_agents.statuses if cli_agents is not None else None,
                cors_origins=settings.cors_origins,
                cors_origin_regex=settings.cors_origin_regex,
                merge_escalated=merge_escalated_ticket,
                retry_push=retry_push_ticket,
                preview=preview_ticket if previewer is not None else None,
                bench=bench,
                scan_ticket=scan if settings.knowledge_project else None,
                knowledge=knowledge,
            ),
            relay_app=relay_app,
            bridge_app=bridge_app,
            tickets=tickets,
        )
    finally:
        await exit_stack.aclose()
        await upstream.aclose()
        await saver_pool.close()
        await pool.close()


async def _remote_ready(settings: Settings) -> bool:
    """Máy build từ xa đã cấu hình server chưa; chưa thì agent chạy build/test như cũ."""
    if not settings.remote_url:
        return False
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{settings.remote_url.rstrip('/')}/health")
            return resp.status_code == 200 and bool(resp.json().get("target"))
    except (httpx.HTTPError, ValueError):
        log.warning("không gọi được máy build từ xa %s", settings.remote_url)
        return False


async def setup_checkpointer(database_url: str) -> None:
    async with AsyncPostgresSaver.from_conn_string(database_url) as saver:
        await saver.setup()
