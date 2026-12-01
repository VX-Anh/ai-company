"""Bộ đồng bộ vai aico -> subagent Claude Code (aico export-claude)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from aico.claude_export import (
    CAPABILITIES,
    CODEX_SCRIPT,
    MANIFEST,
    ExportError,
    apply,
    check,
    render,
)
from aico.claude_export.codex_role import find_codex, has_verdict
from aico.cli import main as cli_main
from aico.core import ClaudeExportSpec, RepoPolicy
from aico.registry import Company, RegistryError, load_company

GAME = "VX-Anh/element-slayder"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def real() -> Company:
    return load_company(ROOT / "company")


def _link_dir(target: Path, link: Path) -> None:
    """Symlink thư mục; Windows không có quyền symlink thì dùng junction (không cần admin)."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("không tạo được symlink trên máy này")
        import _winapi  # noqa: PLC0415 - chỉ có trên Windows

        _winapi.CreateJunction(str(target), str(link))  # type: ignore[attr-defined]


def _front(text: str) -> dict[str, str]:
    assert text.startswith("---\n")
    head = text.split("---\n", 2)[1]
    data = yaml.safe_load(head)
    assert isinstance(data, dict)
    return data


def _with_export(company: Company, **workers: list[str]) -> Company:
    spec = ClaudeExportSpec(
        projects={GAME: RepoPolicy(workers={k: tuple(v) for k, v in workers.items()})}
    )
    return Company(
        root=company.root,
        org=company.org,
        roles=company.roles,
        sops=company.sops,
        policy=company.policy,
        sha=company.sha,
        claude_export=spec,
    )


# --- render -----------------------------------------------------------------------------------


def test_game_repo_agents(real: Company) -> None:
    files = render(real, GAME).files
    coder = _front(files[".claude/agents/aico-coder.md"])
    assert coder["model"] == "opus"
    assert {"Edit", "Write", "Bash"} <= set(coder["tools"].split(", "))
    lead = _front(files[".claude/agents/aico-tech-lead.md"])
    assert lead["disallowedTools"] == "Edit, Write" and "Edit" not in lead["tools"]
    for role in ("playtester", "screenwriter", "researcher"):
        assert f".claude/agents/aico-{role}.md" in files
    assert "docs/research/" in files[".claude/agents/aico-researcher.md"]
    assert "WebFetch" in _front(files[".claude/agents/aico-screenwriter.md"])["tools"]


def test_codex_roles_are_scripts_not_agents(real: Company) -> None:
    files = render(real, GAME).files
    for role in ("reviewer", "plan_reviewer"):
        assert f".claude/agents/aico-{role.replace('_', '-')}.md" not in files
        spec = json.loads(files[f".claude/aico/roles/{role}.json"])
        assert spec["prompt"] and spec["verdicts"] and "Codex" in spec["context"]
    assert CODEX_SCRIPT in files and files[".claude/aico/.gitignore"] == "runs/\n"


def test_unsupported_and_non_cli_roles_are_reported(real: Company) -> None:
    bundle = render(real, GAME)
    names = " ".join(bundle.files)
    for role in ("tester", "fact_checker", "designer", "research_lead", "chief_of_staff"):
        assert f"aico-{role.replace('_', '-')}.md" not in names
    report = "\n".join(bundle.report)
    assert "chưa hỗ trợ tester" in report and "bỏ chief_of_staff" in report


def test_every_cli_role_has_a_capability(real: Company) -> None:
    cli_roles = {r.id for r in real.roles.values() if r.worker == "cli"}
    assert cli_roles <= set(CAPABILITIES)


def test_unknown_cli_role_is_an_error(real: Company) -> None:
    role = real.roles["coder"].model_copy(update={"id": "vai_moi"})
    company = Company(
        root=real.root,
        org=real.org,
        roles={**real.roles, "vai_moi": role},
        sops=real.sops,
        policy=real.policy,
    )
    with pytest.raises(ExportError, match="vai_moi"):
        render(company, GAME)


def test_repo_without_config_inherits_model(real: Company) -> None:
    files = render(real, "group/khac").files
    assert _front(files[".claude/agents/aico-coder.md"])["model"] == "inherit"
    assert ".claude/aico/roles/reviewer.json" in files  # reviewer theo role.workers: codex đứng đầu


@pytest.mark.parametrize(("role", "workers"), [("coder", ["codex"]), ("reviewer", ["claude"])])
def test_unsupported_engine_combination_is_an_error(
    real: Company, role: str, workers: list[str]
) -> None:
    with pytest.raises(ExportError, match="tổ hợp chưa hỗ trợ"):
        render(_with_export(real, **{role: workers}), GAME)


def test_frontmatter_is_valid(real: Company) -> None:
    for path, text in render(real, GAME).files.items():
        if not path.startswith(".claude/agents/"):
            continue
        front = _front(text)
        assert front["name"].startswith("aico-") and ":" not in front["name"]
        assert front["description"].strip() and "\n" not in front["description"]
        assert Path(path).stem == front["name"]


def test_render_is_deterministic(real: Company) -> None:
    assert render(real, GAME).files == render(real, GAME).files


def test_config_without_export_file_loads(tmp_path: Path) -> None:
    root = tmp_path / "company"
    shutil.copytree(ROOT / "company", root)
    (root / "claude_export.yaml").unlink()
    company = load_company(root)
    assert company.claude_export.projects == {}


def test_bad_export_config_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "company"
    shutil.copytree(ROOT / "company", root)
    (root / "claude_export.yaml").write_text(
        "projects:\n  a/b:\n    workers: {khong_co: [claude], coder: [la]}\n", encoding="utf-8"
    )
    with pytest.raises(RegistryError) as exc:
        load_company(root)
    text = str(exc.value)
    assert "khong_co" in text and "worker lạ la" in text


def test_export_file_not_in_fingerprint(tmp_path: Path) -> None:
    root = tmp_path / "company"
    shutil.copytree(ROOT / "company", root)
    before = load_company(root).sha
    (root / "claude_export.yaml").write_text("projects: {}\n", encoding="utf-8")
    assert load_company(root).sha == before


# --- apply / check ----------------------------------------------------------------------------


def test_apply_twice_is_stable_and_check_passes(real: Company, tmp_path: Path) -> None:
    bundle = render(real, GAME)
    first = apply(bundle, tmp_path)
    assert first.write and not first.delete
    manifest = (tmp_path / MANIFEST).read_bytes()
    second = apply(bundle, tmp_path)
    assert second.write == [] and second.delete == []
    assert (tmp_path / MANIFEST).read_bytes() == manifest
    assert check(bundle, tmp_path) == []


def test_check_reports_drift_without_writing(real: Company, tmp_path: Path) -> None:
    bundle = render(real, GAME)
    apply(bundle, tmp_path)
    coder = tmp_path / ".claude/agents/aico-coder.md"
    coder.write_text("sửa tay", encoding="utf-8")
    (tmp_path / ".claude/agents/aico-tech-lead.md").unlink()
    problems = check(bundle, tmp_path)
    assert "lệch .claude/agents/aico-coder.md" in problems
    assert "thiếu .claude/agents/aico-tech-lead.md" in problems
    assert coder.read_text(encoding="utf-8") == "sửa tay"
    assert not (tmp_path / ".claude/agents/aico-tech-lead.md").exists()


def test_hand_edit_blocks_apply_unless_forced(real: Company, tmp_path: Path) -> None:
    bundle = render(real, GAME)
    apply(bundle, tmp_path)
    coder = tmp_path / ".claude/agents/aico-coder.md"
    coder.write_text("sửa tay", encoding="utf-8")
    with pytest.raises(ExportError, match="sửa tay"):
        apply(bundle, tmp_path)
    assert coder.read_text(encoding="utf-8") == "sửa tay"
    apply(bundle, tmp_path, force=True)
    assert check(bundle, tmp_path) == []


def test_existing_user_file_is_never_overwritten(real: Company, tmp_path: Path) -> None:
    mine = tmp_path / ".claude/agents/aico-coder.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("agent của tôi", encoding="utf-8")
    with pytest.raises(ExportError, match="không do export tạo"):
        apply(render(real, GAME), tmp_path, force=True)
    assert mine.read_text(encoding="utf-8") == "agent của tôi"
    assert not (tmp_path / MANIFEST).exists()  # xung đột: không ghi gì


def test_removed_role_deleted_other_agents_kept(real: Company, tmp_path: Path) -> None:
    apply(render(real, GAME), tmp_path)
    other = tmp_path / ".claude/agents/cua-toi.md"
    other.write_text("---\nname: cua-toi\n---\n", encoding="utf-8")
    roles = {k: v for k, v in real.roles.items() if k != "playtester"}
    smaller = Company(
        root=real.root,
        org=real.org,
        roles=roles,
        sops=real.sops,
        policy=real.policy,
        sha=real.sha,
        claude_export=real.claude_export,
    )
    bundle = render(smaller, GAME)
    assert "thừa .claude/agents/aico-playtester.md (vai đã bỏ)" in check(bundle, tmp_path)
    plan = apply(bundle, tmp_path)
    assert plan.delete == [".claude/agents/aico-playtester.md"]
    assert not (tmp_path / ".claude/agents/aico-playtester.md").exists()
    assert other.exists()


def test_symlinked_claude_dir_is_refused(real: Company, tmp_path: Path) -> None:
    target = tmp_path / "noi_khac"
    target.mkdir()
    out = tmp_path / "repo"
    out.mkdir()
    _link_dir(target, out / ".claude")
    with pytest.raises(ExportError, match="symlink"):
        apply(render(real, GAME), out)
    assert list(target.iterdir()) == []


def test_cli_export_and_check(tmp_path: Path) -> None:
    args = ["export-claude", "--project", GAME, "--out", str(tmp_path)]
    args += ["--company", str(ROOT / "company")]
    assert cli_main(args) == 0
    assert cli_main([*args, "--check"]) == 0
    (tmp_path / ".claude/agents/aico-coder.md").write_text("x", encoding="utf-8")
    assert cli_main([*args, "--check"]) == 1


# --- script Codex -----------------------------------------------------------------------------

FAKE_CODEX = r"""
import json, os, sys, time
args = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")
log = os.environ.get("FAKE_CODEX_LOG")
if log:
    with open(log, "w", encoding="utf-8") as f:
        json.dump({"args": args, "stdin": prompt, "cwd": os.getcwd()}, f, ensure_ascii=False)
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
out = args[args.index("-o") + 1]
if mode == "fail":
    sys.exit(1)
if mode == "sleep":
    time.sleep(30)
if mode == "orphan":  # launcher thoát ngay, con mồ côi giữ stdout và ghi pid
    import subprocess
    pid_file = os.environ["FAKE_CODEX_PIDFILE"]
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(pid_file, "w") as f:
        f.write(str(child.pid))
    sys.exit(0)
if mode == "child":
    import subprocess
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"])  # giữ stdout/stderr
    time.sleep(40)
text = {"ok": "ổn\nKẾT LUẬN: ĐẠT\n", "empty": "", "noverdict": "ổn nhưng quên kết luận\n",
        "plan": "**KẾT LUẬN KẾ HOẠCH: CHANGES**\n"}[mode]
with open(out, "w", encoding="utf-8") as f:
    f.write(text)
"""


@pytest.fixture
def game(real: Company, tmp_path: Path) -> Path:
    repo = tmp_path / "repo có dấu cách & ký tự"
    repo.mkdir()
    (repo / "CLAUDE.md").write_text("luật repo", encoding="utf-8")
    apply(render(real, GAME), repo)
    return repo


def _run(
    repo: Path, tmp_path: Path, role: str, task: str, mode: str = "ok", timeout: str = "20"
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    fake = tmp_path / "fake_codex.py"
    fake.write_text(FAKE_CODEX, encoding="utf-8")
    log = tmp_path / f"log-{threading.get_ident()}-{mode}.json"
    task_file = tmp_path / f"task-{mode}.md"
    task_file.write_text(task, encoding="utf-8")
    env = {
        **os.environ,
        "AICO_CODEX": str(fake),
        "FAKE_CODEX_MODE": mode,
        "FAKE_CODEX_LOG": str(log),
        "AICO_CODEX_TIMEOUT": timeout,
        "FAKE_CODEX_PIDFILE": str(tmp_path / "orphan.pid"),
    }
    script = repo / CODEX_SCRIPT
    proc = subprocess.run(
        [sys.executable, "-I", str(script), role, str(task_file)],
        capture_output=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    data = json.loads(log.read_text(encoding="utf-8")) if log.is_file() else {}
    return proc, data


def _tree(repo: Path) -> dict[str, bytes]:
    return {
        p.relative_to(repo).as_posix(): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file() and "runs" not in p.relative_to(repo).parts
    }


def test_codex_success_prints_result(game: Path, tmp_path: Path) -> None:
    before = _tree(game)
    task = 'Chấm diff: "nháy" `$(rm -rf /)` & echo X'
    proc, data = _run(game, tmp_path, "reviewer", task)
    assert proc.returncode == 0, proc.stderr
    assert "KẾT LUẬN: ĐẠT" in proc.stdout
    assert task in str(data["stdin"])  # nhiệm vụ đi nguyên văn qua stdin
    assert "Codex" in str(data["stdin"]) and "KẾT LUẬN" in str(data["stdin"])
    args = list(data["args"])  # type: ignore[call-overload]
    assert args[:3] == ["exec", "-s", "read-only"]
    assert args[args.index("-C") + 1] == str(game)
    assert "mcp_servers={}" in args and args[-1] == "-"
    assert _tree(game) == before  # không sửa gì ngoài runs/
    runs = list((game / ".claude/aico/runs").iterdir())
    assert len(runs) == 1 and (runs[0] / "result.md").is_file()


def test_codex_plan_verdict(game: Path, tmp_path: Path) -> None:
    proc, _ = _run(game, tmp_path, "plan_reviewer", "plan", mode="plan")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(("mode", "code"), [("fail", 2), ("empty", 3), ("noverdict", 3)])
def test_codex_failures(game: Path, tmp_path: Path, mode: str, code: int) -> None:
    proc, _ = _run(game, tmp_path, "reviewer", "việc", mode=mode)
    assert proc.returncode == code


def test_codex_timeout(game: Path, tmp_path: Path) -> None:
    proc, _ = _run(game, tmp_path, "reviewer", "việc", mode="sleep", timeout="2")
    assert proc.returncode == 2 and "hết giờ" in proc.stderr


def test_codex_bad_usage(game: Path, tmp_path: Path) -> None:
    proc, _ = _run(game, tmp_path, "coder", "việc")  # coder không phải vai Codex
    assert proc.returncode == 1


def test_codex_parallel_runs_get_own_dirs(game: Path, tmp_path: Path) -> None:
    results: list[int] = []

    def go() -> None:
        results.append(_run(game, tmp_path, "reviewer", "việc")[0].returncode)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [0, 0]
    assert len(list((game / ".claude/aico/runs").iterdir())) == 2


def test_find_codex_never_uses_cmd(tmp_path: Path) -> None:
    npm = tmp_path / "npm có & dấu"
    js = npm / "node_modules/@openai/codex/bin/codex.js"
    js.parent.mkdir(parents=True)
    js.write_text("", encoding="utf-8")
    cmd = npm / "codex.cmd"
    cmd.write_text("@echo off", encoding="utf-8")
    found = find_codex(explicit="", found=str(cmd))
    if shutil.which("node") is None:
        assert found is None
        return
    assert found is not None and found[-1] == str(js)
    assert not found[0].lower().endswith((".cmd", ".bat"))
    assert find_codex(explicit="", found=str(tmp_path / "khong" / "codex.cmd")) is None


@pytest.mark.skipif(shutil.which("node") is None, reason="cần node")
def test_npm_launcher_path_with_ampersand_runs_no_extra_command(tmp_path: Path) -> None:
    npm = tmp_path / "npm & echo PWNED"
    js = npm / "node_modules/@openai/codex/bin/codex.js"
    js.parent.mkdir(parents=True)
    js.write_text("process.stdout.write(JSON.stringify(process.argv.slice(2)))", encoding="utf-8")
    (npm / "codex.cmd").write_text("@echo off", encoding="utf-8")
    cmd = find_codex(explicit="", found=str(npm / "codex.cmd"))
    assert cmd is not None
    proc = subprocess.run(
        [*cmd, "-C", str(tmp_path / "a & echo PWNED2")], capture_output=True, encoding="utf-8"
    )
    # Đối số đến nguyên vẹn: không có lệnh `echo` nào chạy (stdout chỉ là JSON).
    assert json.loads(proc.stdout) == ["-C", str(tmp_path / "a & echo PWNED2")]


def test_has_verdict() -> None:
    assert has_verdict("x\n**KẾT LUẬN: CẦN SỬA**", "KẾT LUẬN:", ["ĐẠT", "CẦN SỬA"])
    assert not has_verdict("KẾT LUẬN: TỐT", "KẾT LUẬN:", ["ĐẠT", "CẦN SỬA"])
    assert has_verdict("- KẾT LUẬN KẾ HOẠCH: reject", "KẾT LUẬN KẾ HOẠCH:", ["REJECT"])
    plan = ["APPROVE", "CHANGES", "REJECT"]
    assert has_verdict("KẾT LUẬN KẾ HOẠCH: CHANGES (2 MAJOR)", "KẾT LUẬN KẾ HOẠCH:", plan)
    for near in ("APPROVED", "REJECTED", "CHANGES_NOT_REQUIRED"):
        assert not has_verdict(f"KẾT LUẬN KẾ HOẠCH: {near}", "KẾT LUẬN KẾ HOẠCH:", plan)
    assert not has_verdict("KẾT LUẬN: ĐẠTX", "KẾT LUẬN:", ["ĐẠT", "CẦN SỬA"])


# --- an toàn ghi/xoá (review code lần 1) --------------------------------------------------------


def _tamper_manifest(out: Path, path: str) -> None:
    manifest = out / MANIFEST
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["files"].append({"path": path, "sha256": "0" * 64})
    manifest.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    "bad",
    [
        ".claude/..\\..\\outside.txt",
        ".claude/D:\\outside.txt",
        ".claude/../outside.txt",
        "/etc/passwd",
        "C:/outside.txt",
        ".claude//x",
    ],
)
def test_malicious_manifest_path_is_refused(real: Company, tmp_path: Path, bad: str) -> None:
    out = tmp_path / "repo"
    out.mkdir()
    victim = tmp_path / "outside.txt"
    victim.write_text("giữ", encoding="utf-8")
    apply(render(real, GAME), out)
    _tamper_manifest(out, bad)
    with pytest.raises(ExportError, match="không hợp lệ"):
        apply(render(real, GAME), out)
    with pytest.raises(ExportError):
        check(render(real, GAME), out)
    assert victim.read_text(encoding="utf-8") == "giữ"


def test_stale_temp_file_and_symlink_are_not_written_through(real: Company, tmp_path: Path) -> None:
    out = tmp_path / "repo"
    agents = out / ".claude/agents"
    agents.mkdir(parents=True)
    stale = agents / ".aico-coder.md.aico-tmp"
    stale.write_text("cũ", encoding="utf-8")
    outside = tmp_path / "ngoai.txt"
    outside.write_text("ngoài", encoding="utf-8")
    with contextlib.suppress(OSError):  # không tạo được symlink: vẫn kiểm file tạm cũ
        os.symlink(outside, agents / ".aico-tech-lead.md.aico-tmp")
    apply(render(real, GAME), out)
    assert stale.read_text(encoding="utf-8") == "cũ"
    assert outside.read_text(encoding="utf-8") == "ngoài"
    assert not list(agents.glob(".aico-*.tmp"))


def test_directory_in_place_of_target_writes_nothing(real: Company, tmp_path: Path) -> None:
    out = tmp_path / "repo"
    (out / ".claude/agents/aico-tech-lead.md").mkdir(parents=True)
    with pytest.raises(ExportError, match="không phải file thường"):
        apply(render(real, GAME), out)
    files = [p for p in (out / ".claude").rglob("*") if p.is_file()]
    assert files == []


def test_file_in_place_of_parent_dir_writes_nothing(real: Company, tmp_path: Path) -> None:
    out = tmp_path / "repo"
    (out / ".claude").mkdir(parents=True)
    (out / ".claude/aico").write_text("file", encoding="utf-8")
    with pytest.raises(ExportError, match="không phải thư mục"):
        apply(render(real, GAME), out)
    assert not (out / ".claude/agents").exists()


def test_identical_unowned_file_is_not_adopted(real: Company, tmp_path: Path) -> None:
    bundle = render(real, GAME)
    out = tmp_path / "repo"
    path = out / ".claude/agents/aico-coder.md"
    path.parent.mkdir(parents=True)
    path.write_text(bundle.files[".claude/agents/aico-coder.md"], encoding="utf-8", newline="\n")
    with pytest.raises(ExportError, match="không do export tạo"):
        apply(bundle, out)


def test_force_never_deletes_hand_edited_removed_file(real: Company, tmp_path: Path) -> None:
    out = tmp_path / "repo"
    out.mkdir()
    apply(render(real, GAME), out)
    edited = out / ".claude/agents/aico-playtester.md"
    edited.write_text("ghi chú của owner", encoding="utf-8")
    smaller = Company(
        root=real.root,
        org=real.org,
        roles={k: v for k, v in real.roles.items() if k != "playtester"},
        sops=real.sops,
        policy=real.policy,
        sha=real.sha,
        claude_export=real.claude_export,
    )
    plan = apply(render(smaller, GAME), out, force=True)
    assert plan.delete == [] and plan.kept
    assert edited.read_text(encoding="utf-8") == "ghi chú của owner"


def test_codex_runs_dir_symlink_is_refused(game: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "docs"
    elsewhere.mkdir()
    _link_dir(elsewhere, game / ".claude/aico/runs")
    proc, _ = _run(game, tmp_path, "reviewer", "việc")
    assert proc.returncode == 1 and "symlink" in proc.stderr
    assert list(elsewhere.iterdir()) == []


def test_codex_timeout_kills_child_processes(game: Path, tmp_path: Path) -> None:
    import time

    start = time.monotonic()
    proc, _ = _run(game, tmp_path, "reviewer", "việc", mode="child", timeout="2")
    assert proc.returncode == 2 and "hết giờ" in proc.stderr
    assert time.monotonic() - start < 20  # không chờ tiến trình cháu (40 giây)


@pytest.mark.parametrize("linked", [".claude", ".claude/aico"])
def test_codex_refuses_linked_claude_dirs(real: Company, tmp_path: Path, linked: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    apply(render(real, GAME), repo)
    real_dir = tmp_path / "that"
    shutil.move(str(repo / linked), real_dir)
    _link_dir(real_dir, repo / linked)
    proc, _ = _run(repo, tmp_path, "reviewer", "việc")
    assert proc.returncode == 1 and "symlink" in proc.stderr
    assert not (real_dir / "runs").exists() and not (real_dir / "aico/runs").exists()


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, encoding="utf-8"
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_codex_timeout_kills_orphaned_child(game: Path, tmp_path: Path) -> None:
    import time

    proc, _ = _run(game, tmp_path, "reviewer", "việc", mode="orphan", timeout="3")
    assert proc.returncode == 2 and "hết giờ" in proc.stderr
    pid = int((tmp_path / "orphan.pid").read_text(encoding="utf-8"))
    deadline = time.monotonic() + 10
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _alive(pid), "tiến trình con mồ côi của Codex vẫn chạy"


@pytest.mark.skipif(os.name != "nt", reason="Job Object chỉ có trên Windows")
def test_win_job_resume_failure_raises() -> None:
    from aico.claude_export.codex_role import _WinJob

    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x4,  # tạm dừng
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    job = _WinJob(proc)
    try:
        with pytest.raises(OSError):
            job.resume(0)  # pid không có luồng nào: phải báo lỗi, không im lặng
        # Lỗi thật của ResumeThread phải là 0xFFFFFFFF (thiếu restype DWORD thì thành -1 và
        # bị đếm là thành công).
        assert job._k32.ResumeThread(None) == 0xFFFFFFFF  # type: ignore[attr-defined]
        job.resume(proc.pid)
        assert proc.wait(timeout=30) == 0
    finally:
        job.close()


def test_run_codex_does_not_touch_windows_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trên POSIX không có subprocess.CREATE_NEW_PROCESS_GROUP: không được truy cập."""
    from aico.claude_export import codex_role

    if os.name == "nt":
        pytest.skip("kiểm nhánh POSIX")
    monkeypatch.delattr(subprocess, "CREATE_NEW_PROCESS_GROUP", raising=False)
    result = codex_role._run_codex([sys.executable, "-c", "print('ok')"], "", 30)
    assert result.returncode == 0 and "ok" in result.stdout
