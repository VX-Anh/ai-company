"""Luật riêng repo (repo_policies): cố định worker + model, không xoay vòng, không đổi phòng."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from aico.agents import CliAgentRunner, CliSettings, WorkerUnavailable
from aico.container import check_repo_policies
from aico.core import FALLBACK_PROJECT, Ticket, effective_default_project, resolve_project
from aico.llm_relay import TaskTokens
from aico.registry import Company, RegistryError, load_company
from aico.rnd.metrics import aggregate, ticket_metrics
from aico.settings import Settings
from aico.tickets import InMemoryTicketStore

ROOT = Path(__file__).resolve().parents[1]
GAME = "VX-Anh/element-slayder"
OTHER = "VX-Anh/aico-office"
WORKERS = {
    "claude": "http://claude:8400",
    "codex": "http://codex:8400",
    "cursor": "http://cursor:8400",
}
POLICY = {
    GAME: {
        "workers": {"tech_lead": ["claude"], "coder": ["claude"], "reviewer": ["codex"]},
        "claude_model": "opus",
    }
}


def _with_policy(company_dir: Path, policies: dict[str, Any]) -> None:
    path = company_dir / "sops" / "fix_ticket.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["repo_policies"] = policies
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


@pytest.fixture
def policy_company(company_copy: Path) -> Company:
    _with_policy(company_copy, POLICY)
    return load_company(company_copy)


class FakeWorkers:
    """Worker giả: mỗi phòng trả theo hàng đợi trạng thái (200 = xong, 409 = bận, 500 = lỗi)."""

    def __init__(self, script: dict[str, list[int]] | None = None) -> None:
        self.script = script or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        name = request.url.host
        if request.method == "GET":
            return httpx.Response(200, json={"state": "idle"})
        job = json.loads(request.content)
        self.calls.append((name, job))
        queue = self.script.get(name, [])
        status = queue.pop(0) if queue else 200
        if status == 409:
            return httpx.Response(409, json={"error": "busy"})
        if status != 200:
            return httpx.Response(200, json={"ok": False, "error": f"lỗi {status}"})
        return httpx.Response(200, json={"ok": True, "result": f"xong ở {name}"})

    def rooms(self) -> list[str]:
        return [name for name, _ in self.calls]


def _runner(
    company: Company, workers: FakeWorkers, sink: Any = None, default_project: str | None = None
) -> CliAgentRunner:
    client = httpx.AsyncClient(transport=httpx.MockTransport(workers.handler))
    return CliAgentRunner(
        company,
        TaskTokens(),
        CliSettings(
            WORKERS,
            "worker-secret",
            "http://bridge",
            0.01,
            client,
            default_project=default_project,
        ),
        on_job=sink,
    )


# --- cấu hình -------------------------------------------------------------------------------


def test_policy_loads(policy_company: Company) -> None:
    policy = policy_company.sop("fix_ticket").repo_policies[GAME]
    assert policy.workers["coder"] == ("claude",) and policy.claude_model == "opus"


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        ({GAME: {"workers": {"khong_co": ["claude"]}}}, "vai trò 'khong_co' không tồn tại"),
        ({GAME: {"workers": {"coder": ["gemini"]}}}, "worker lạ gemini"),
        ({GAME: {"workers": {"chief_of_staff": ["claude"]}}}, "không dùng worker CLI"),
    ],
)
def test_bad_policy_is_rejected(company_copy: Path, policy: dict[str, Any], message: str) -> None:
    _with_policy(company_copy, policy)
    with pytest.raises(RegistryError) as err:
        load_company(company_copy)
    assert any(message in p for p in err.value.problems)


@pytest.mark.parametrize(
    "policy",
    [
        {GAME: {"workers": {"coder": []}}},  # danh sách rỗng
        {GAME: {"claude_model": "opus; rm -rf /"}},  # model không phải tên an toàn
        {GAME: {"la": 1}},  # field lạ
    ],
)
def test_malformed_policy_is_rejected(company_copy: Path, policy: dict[str, Any]) -> None:
    _with_policy(company_copy, policy)
    with pytest.raises(RegistryError):
        load_company(company_copy)


def test_policy_for_same_repo_in_two_sops_is_rejected(company_copy: Path) -> None:
    _with_policy(company_copy, POLICY)
    sop = yaml.safe_load((company_copy / "sops" / "fix_ticket.yaml").read_text(encoding="utf-8"))
    sop["id"] = "fix_ticket_khac"
    sop["repo_policies"] = {GAME: {}}  # luật rỗng ở SOP thứ hai không được âm thầm xoá luật đầu
    (company_copy / "sops" / "fix_ticket_khac.yaml").write_text(
        yaml.safe_dump(sop, allow_unicode=True), encoding="utf-8"
    )
    with pytest.raises(RegistryError) as err:
        load_company(company_copy)
    assert any("đã có repo_policies" in p for p in err.value.problems)


def test_effective_default_project_is_shared() -> None:
    assert effective_default_project(None) == FALLBACK_PROJECT
    assert effective_default_project(GAME) == GAME


async def test_policy_on_fallback_project_applies_without_any_default(
    company_copy: Path,
) -> None:
    # Ticket không ghi project và không đặt AICO_DEFAULT_PROJECT: runner phải dùng cùng repo mặc
    # định với graph (FALLBACK_PROJECT), không phải None.
    _with_policy(company_copy, {FALLBACK_PROJECT: POLICY[GAME]})
    company = load_company(company_copy)
    workers = FakeWorkers({"claude": [409]})
    runner = _runner(company, workers, default_project=effective_default_project(None))
    await runner.run_job("coder", Ticket(id="T-1", title="x"), "sửa")
    assert set(workers.rooms()) == {"claude"} and workers.calls[0][1]["model"] == "opus"


def test_resolve_project_uses_ticket_then_default() -> None:
    assert resolve_project(Ticket(id="T-1", title="x", project=GAME), OTHER) == GAME
    assert resolve_project(Ticket(id="T-1", title="x"), OTHER) == OTHER
    assert resolve_project(Ticket(id="T-1", title="x"), None) is None


def test_startup_check_needs_cli_and_configured_workers(policy_company: Company) -> None:
    cli = Settings(
        database_url="x", planner="cli", coder="cli", reviewer="cli", workers=dict(WORKERS)
    )
    check_repo_policies(policy_company, cli)  # đủ điều kiện: không lỗi
    with pytest.raises(RuntimeError, match="AICO_PLANNER"):
        check_repo_policies(
            policy_company,
            Settings(
                database_url="x", planner="llm", coder="cli", reviewer="cli", workers=dict(WORKERS)
            ),
        )
    with pytest.raises(RuntimeError, match="codex"):
        check_repo_policies(
            policy_company,
            Settings(
                database_url="x",
                planner="cli",
                coder="cli",
                reviewer="cli",
                workers={"claude": WORKERS["claude"]},
            ),
        )


def test_startup_check_ignores_company_without_policy(company: Company) -> None:
    check_repo_policies(company, Settings(database_url="x"))  # mặc định static: không lỗi


# --- giao việc --------------------------------------------------------------------------------


async def test_pinned_worker_ignores_spread_and_rank(policy_company: Company) -> None:
    workers = FakeWorkers()
    runner = _runner(policy_company, workers)
    ticket = Ticket(id="T-1", title="x", project=GAME)
    for spread in range(4):
        await runner.run_job("coder", ticket, "sửa", mode="write", spread=spread)
        await runner.run_job("reviewer", ticket, "chấm", mode="review", spread=spread)
    assert workers.rooms() == ["claude", "codex"] * 4


async def test_pinned_worker_waits_when_busy_instead_of_switching(
    policy_company: Company,
) -> None:
    workers = FakeWorkers({"claude": [409, 409]})
    runner = _runner(policy_company, workers)
    body = await runner.run_job("coder", Ticket(id="T-1", title="x", project=GAME), "sửa")
    assert body["worker"] == "claude"
    assert workers.rooms() == ["claude", "claude", "claude"]  # chờ, không sang codex


async def test_pinned_worker_error_escalates_without_fallback(policy_company: Company) -> None:
    workers = FakeWorkers({"codex": [500]})
    runner = _runner(policy_company, workers)
    with pytest.raises(WorkerUnavailable, match="không đổi sang worker khác"):
        await runner.run_job("reviewer", Ticket(id="T-1", title="x", project=GAME), "chấm")
    assert workers.rooms() == ["codex"]  # Claude không tự review


async def test_policy_model_goes_to_job_and_event(policy_company: Company) -> None:
    records: list[dict[str, Any]] = []

    async def sink(ticket_id: str, data: dict[str, Any]) -> None:
        records.append(data)

    workers = FakeWorkers()
    runner = _runner(policy_company, workers, sink)
    ticket = Ticket(id="T-1", title="x", project=GAME)
    await runner.run_job("coder", ticket, "sửa")
    await runner.run_job("reviewer", ticket, "chấm")
    assert workers.calls[0][1]["model"] == "opus"
    assert [(r["room"], r["model"]) for r in records] == [("claude", "opus"), ("codex", None)]


async def test_role_without_policy_entry_keeps_role_workers(policy_company: Company) -> None:
    # tester không có mục trong policy của repo game: vẫn theo workers của vai trò, vẫn xoay vòng.
    workers = FakeWorkers({"codex": [409]})
    runner = _runner(policy_company, workers)
    tester = policy_company.role("tester").workers
    await runner.run_job("tester", Ticket(id="T-1", title="x", project=GAME), "thử")
    assert workers.rooms()[0] == tester[0]


async def test_repo_without_policy_keeps_old_behaviour(policy_company: Company) -> None:
    workers = FakeWorkers({"claude": [409]})
    runner = _runner(policy_company, workers)
    body = await runner.run_job("coder", Ticket(id="T-1", title="x", project=OTHER), "sửa")
    assert body["worker"] == "codex"  # claude bận -> phòng sau, như cũ
    assert "model" not in workers.calls[-1][1]
    rotated = FakeWorkers()
    await _runner(policy_company, rotated).run_job(
        "coder", Ticket(id="T-2", title="x", project=OTHER), "sửa", spread=1
    )
    assert rotated.rooms() == ["codex"]  # spread vẫn xoay với repo không có luật


async def test_ticket_without_project_uses_default_project_policy(
    policy_company: Company,
) -> None:
    workers = FakeWorkers({"claude": [409]})
    runner = _runner(policy_company, workers, default_project=GAME)
    await runner.run_job("coder", Ticket(id="T-1", title="x"), "sửa")
    assert set(workers.rooms()) == {"claude"}


# --- worker server + số liệu ---------------------------------------------------------------------


def _load_worker_server() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_server", ROOT / "deploy" / "worker" / "worker_server.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_worker_passes_model_to_claude_only(tmp_path: Path) -> None:
    ws = _load_worker_server()
    job = {"prompt": "p", "mcp_url": "u", "mcp_token": "t", "mode": "write", "model": "opus"}
    claude, _ = ws.build_command(job, "claude", tmp_path)
    assert claude[claude.index("--model") + 1] == "opus"
    codex, _ = ws.build_command(job, "codex", tmp_path)
    assert "--model" not in codex and "opus" not in codex
    plain, _ = ws.build_command({**job, "model": None}, "claude", tmp_path)
    assert "--model" not in plain


async def test_metrics_group_jobs_by_model() -> None:
    store = InMemoryTicketStore()
    await store.create(Ticket(id="T-1", title="x", project=GAME), actor="t")
    for model in ("opus", None):
        data = {"role": "coder", "room": "claude", "ok": True, "model": model}
        await store.record("T-1", "job", actor="coder", data=data)
    row = ticket_metrics(await store.get("T-1"), await store.events("T-1"))
    agg = aggregate([row])
    assert {k: v["jobs"] for k, v in agg["jobs_by_model"].items()} == {"opus": 1, "mặc định": 1}
