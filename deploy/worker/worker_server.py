"""Worker server: nhận việc từ aico, chạy CLI chính thức của subscription ở chế độ headless.

Chạy trong container worker (chỉ thư viện chuẩn). Mỗi lần một việc; đang bận trả 409.

Biến môi trường:
- WORKER_KIND: claude | codex | cursor
- WORKER_TOKEN_FILE: token chung với aico (header Authorization: Bearer)
- WORKER_PORT (mặc định 8400)

POST /run {prompt, system_prompt?, mcp_url, mcp_token, mode: read|write, timeout_seconds?,
           ticket_id?, role?}
-> {ok, result, usage, duration_seconds} hoặc {ok: false, error, limited?}
GET /status -> trạng thái (idle | working | limited), việc đang làm, lượt chạy, token, hạn mức
  (`usage`: % đã dùng từng cửa sổ hạn mức, đọc từ chính CLI mỗi WORKER_USAGE_TTL giây). Mỗi agent
  con có thêm hoạt động hiện tại, hoạt động gần đây, task và số liệu, đọc từ transcript của CLI
  (activity.py).
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# activity.py nằm cạnh file này (/opt trong image), kể cả khi test nạp file theo đường dẫn.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from activity import ActivityTracker  # noqa: E402

MCP_NAME = "aico"
CLAUDE_READ_ONLY = "--tools="  # tắt mọi tool có sẵn, chỉ còn tool MCP của aico


def _mcp_servers(url: str, token: str) -> dict[str, Any]:
    return {
        "mcpServers": {
            MCP_NAME: {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {token}"}}
        }
    }


CLAUDE_WRITE_TOOLS = "Read,Edit,Write,Glob,Grep,Bash"
CLAUDE_REVIEW_TOOLS = "Read,Glob,Grep,Bash"  # review: đọc và chạy build/test, không sửa file
CLAUDE_WEB_TOOLS = "WebSearch,WebFetch"  # job web=true (Researcher): tìm và đọc trang web
MAX_CHANGED_FILE_BYTES = 1_000_000
# Ảnh aico-shot của reviewer gửi về aico để gắn vào ticket (khớp giới hạn của remote runner).
SHOT_DIR = ".aico-shots"
MAX_SHOTS = 16
MAX_SHOT_BYTES = 4 * 1024 * 1024
# File cấu hình của worker trong thư mục repo: không tính là thay đổi của agent.
LOCAL_EXCLUDES = (".cursor/", ".aico-shots/")  # .aico-shots: ảnh của aico-shot


def build_command(
    job: dict[str, Any], kind: str, workdir: Path, cwd: Path | None = None
) -> tuple[list[str], dict[str, str]]:
    """Dòng lệnh và biến môi trường thêm cho từng CLI.

    workdir: thư mục tạm của job (file phụ như .last-message). cwd: thư mục CLI chạy (repo khi
    job có workspace), nơi Cursor đọc .cursor/.
    """
    system = job.get("system_prompt") or ""
    mode = job.get("mode", "read")  # read | write | review
    read_only = mode == "read"
    web = bool(job.get("web"))
    url, token = job["mcp_url"], job["mcp_token"]
    if kind == "claude":
        extra = {"read": "", "write": CLAUDE_WRITE_TOOLS, "review": CLAUDE_REVIEW_TOOLS}[mode]
        if web:
            extra = f"{extra},{CLAUDE_WEB_TOOLS}" if extra else CLAUDE_WEB_TOOLS
        allowed = f"mcp__{MCP_NAME}" + (f",{extra}" if extra else "")
        cmd = [
            "claude",
            "-p",  # prompt đi qua stdin (prompt_input)
            "--output-format",
            "json",
            "--mcp-config",
            json.dumps(_mcp_servers(url, token)),
            "--strict-mcp-config",
            "--allowedTools",
            allowed,
            # dontAsk: tool ngoài danh sách bị từ chối, không treo chờ người bấm.
            "--permission-mode",
            "dontAsk",
        ]
        if read_only:
            # Chỉ đọc mà có web: chỉ mở hai tool web trong bộ có sẵn, không mở Read/Bash.
            cmd.append(f"--tools={CLAUDE_WEB_TOOLS}" if web else CLAUDE_READ_ONLY)
        if system:
            cmd += ["--append-system-prompt", system]
        model = str(job.get("model") or "")
        if model:
            # Luật riêng repo (repo_policies.claude_model), vd "opus": không dùng mặc định.
            cmd += ["--model", model]
        return cmd, {}
    if kind == "codex":
        cmd = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            # Không --ephemeral: rollout trong ~/.codex/sessions là nguồn hoạt động chi tiết.
            "--sandbox",
            # Sandbox bubblewrap của Codex không tạo được namespace trong Docker. Ghi code và
            # review: container worker (không có secret của aico, thư mục job tạm) là lớp cô lập.
            "read-only" if read_only else "danger-full-access",
            "-o",
            str(workdir / ".last-message"),
            "-c",
            f"mcp_servers.{MCP_NAME}.url={json.dumps(url)}",
            "-c",
            f'mcp_servers.{MCP_NAME}.bearer_token_env_var="AICO_TASK_TOKEN"',
            "-c",
            # Tool của aico đã qua guard + audit: không cần Codex hỏi duyệt từng lời gọi.
            f'mcp_servers.{MCP_NAME}.default_tools_approval_mode="approve"',
        ]
        if web:
            # Mặc định Codex chỉ tra bản cache khi sandbox read-only; job web cần trang mới nhất.
            cmd += ["-c", 'web_search="live"']
        return cmd, {"AICO_TASK_TOKEN": token}  # không có PROMPT: Codex đọc stdin
    if kind == "cursor":
        cursor_dir = (cwd or workdir) / ".cursor"
        cursor_dir.mkdir(exist_ok=True)
        servers = _mcp_servers(url, token)
        servers["mcpServers"][MCP_NAME].pop("type")
        (cursor_dir / "mcp.json").write_text(json.dumps(servers), encoding="utf-8")
        # Cho phép gọi tool MCP của aico mà không hỏi (đã qua guard + audit phía aico).
        permissions = {"permissions": {"allow": [f"Mcp({MCP_NAME}:*)"], "deny": []}}
        (cursor_dir / "cli.json").write_text(json.dumps(permissions), encoding="utf-8")
        cmd = ["cursor-agent", "-p", "--output-format", "json", "--trust", "--approve-mcps"]
        # ask: chỉ đọc. Ghi code: --force cho chạy lệnh (build/test) trong thư mục repo tạm.
        cmd += ["--mode", "ask"] if read_only else ["--force"]
        return cmd, {}
    raise ValueError(f"WORKER_KIND không hỗ trợ: {kind}")


def prompt_input(job: dict[str, Any], kind: str) -> str:
    """Prompt đưa vào CLI qua stdin.

    Không truyền bằng tham số dòng lệnh: một tham số tối đa 128 KB trên Linux, prompt review có
    diff lớn vượt mức đó và cả 3 CLI cùng lỗi "Argument list too long". Claude nhận system prompt
    riêng (--append-system-prompt); Codex và Cursor ghép system prompt vào đầu.
    """
    prompt = job["prompt"]
    system = job.get("system_prompt") or ""
    if kind == "claude" or not system:
        return prompt
    return f"{system}\n\n{prompt}"


def parse_output(kind: str, stdout: str, workdir: Path) -> tuple[bool, str, dict[str, Any]]:
    if kind == "codex":
        last = workdir / ".last-message"
        text = last.read_text(encoding="utf-8").strip() if last.exists() else ""
        return bool(text), text or stdout[-2000:], {}
    try:
        data = json.loads(stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return False, stdout[-2000:], {}
    return (not data.get("is_error", False)), str(data.get("result", "")), data.get("usage") or {}


def token_usage(kind: str, usage: dict[str, Any], stdout: str) -> tuple[int, int]:
    """(input, output) token theo định dạng riêng của từng CLI."""
    if kind == "codex":
        match = re.search(r"tokens used\s*\n?\s*([\d,]+)", stdout)
        return (int(match[1].replace(",", "")) if match else 0), 0
    if kind == "cursor":
        return int(usage.get("inputTokens", 0)), int(usage.get("outputTokens", 0))
    inp = sum(
        int(usage.get(k, 0) or 0)
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    return inp, int(usage.get("output_tokens", 0) or 0)


_LIMIT = re.compile(r"(usage|session|rate|weekly) limit|hit your .*limit|quota", re.IGNORECASE)
_RESETS_AT = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:\(([^)]+)\))?", re.I
)
_TRY_IN = re.compile(r"try again in\s+((?:\d+\s*(?:days?|hours?|minutes?|mins?)[\s,and]*)+)", re.I)


def detect_limit(text: str, now: datetime) -> dict[str, Any] | None:
    """Lỗi hết hạn mức subscription -> {message, resets_at (ISO hoặc None)}."""
    if not text or not _LIMIT.search(text):
        return None
    resets: datetime | None = None
    if match := _RESETS_AT.search(text):
        hour = int(match[1]) % 12 + (12 if match[3].lower() == "pm" else 0)
        try:
            tz = ZoneInfo(match[4]) if match[4] else UTC
        except (ZoneInfoNotFoundError, ValueError):
            tz = UTC
        local = now.astimezone(tz)
        resets = local.replace(hour=hour, minute=int(match[2] or 0), second=0, microsecond=0)
        if resets <= local:
            resets += timedelta(days=1)
    elif match := _TRY_IN.search(text):
        units = {"day": "days", "hour": "hours", "min": "minutes"}
        delta = timedelta()
        for amount, unit in re.findall(r"(\d+)\s*(day|hour|min)", match[1], re.I):
            delta += timedelta(**{units[unit.lower()]: int(amount)})
        resets = now + delta
    return {
        "message": text.strip()[:300],
        "resets_at": resets.astimezone(UTC).isoformat() if resets else None,
        "detected_at": now.isoformat(),
    }


USAGE_TTL = float(os.environ.get("WORKER_USAGE_TTL", "300"))
_CLAUDE_WINDOW = re.compile(
    r"^Current (session|week)(?: \(([^)]+)\))?:\s*(\d+(?:\.\d+)?)% used"
    r"(?:\s*·\s*resets\s+(.+?))?\s*$",
    re.M,
)
_CLAUDE_RESET = re.compile(
    r"([A-Z][a-z]{2}) (\d{1,2}), (\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(([^)]+)\))?", re.I
)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _claude_reset(text: str, now: datetime) -> str | None:
    """ "Oct 20, 7:59pm (UTC)" -> ISO UTC. Không ghi năm: lấy năm gần nhất không quá khứ."""
    match = _CLAUDE_RESET.search(text or "")
    if not match:
        return None
    try:
        tz = ZoneInfo(match[6]) if match[6] else UTC
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
    hour = int(match[3]) % 12 + (12 if match[5].lower() == "pm" else 0)
    local = now.astimezone(tz)
    try:
        at = local.replace(
            month=_MONTHS.index(match[1].lower()) + 1,
            day=int(match[2]),
            hour=hour,
            minute=int(match[4] or 0),
            second=0,
            microsecond=0,
        )
    except ValueError:
        return None
    if at < local - timedelta(days=1):
        at = at.replace(year=at.year + 1)
    return at.astimezone(UTC).isoformat()


def parse_claude_usage(text: str, now: datetime) -> list[dict[str, Any]]:
    """Kết quả lệnh /usage của Claude Code -> các cửa sổ hạn mức."""
    windows: list[dict[str, Any]] = []
    for kind, scope, percent, reset in _CLAUDE_WINDOW.findall(text):
        name = "session" if kind == "session" else f"week{f' ({scope})' if scope else ''}"
        windows.append(
            {
                "name": name,
                "window_minutes": 300 if kind == "session" else 10080,
                "used_percent": float(percent),
                "resets_at": _claude_reset(reset, now),
            }
        )
    return windows


def parse_codex_rate_limits(result: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Kết quả account/rateLimits/read của `codex app-server` -> (cửa sổ, gói)."""
    limits = result.get("rateLimits") or {}
    windows: list[dict[str, Any]] = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if not w:
            continue
        minutes = w.get("windowDurationMins")
        resets = w.get("resetsAt")
        windows.append(
            {
                "name": "5h" if minutes == 300 else ("week" if minutes == 10080 else key),
                "window_minutes": minutes,
                "used_percent": float(w.get("usedPercent") or 0),
                "resets_at": datetime.fromtimestamp(resets, UTC).isoformat() if resets else None,
            }
        )
    return windows, limits.get("planType")


def _codex_rate_limits(timeout: float = 30) -> dict[str, Any]:
    """Hỏi `codex app-server` qua JSON-RPC stdio. Server thoát khi stdin đóng nên giữ mở tới khi
    có câu trả lời."""
    proc = subprocess.Popen(
        ["codex", "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def send(msg: dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
            proc.stdin.flush()

        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "aico", "version": "1"}},
            }
        )
        sent = False
        for line in proc.stdout:
            with contextlib.suppress(json.JSONDecodeError):
                msg = json.loads(line)
                if msg.get("id") == 1 and not sent:
                    send({"method": "initialized"})
                    send({"id": 2, "method": "account/rateLimits/read"})
                    sent = True
                elif msg.get("id") == 2:
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"])[:200])
                    return msg["result"]
        raise RuntimeError("codex app-server không trả hạn mức")
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()


def read_usage(kind: str, now: datetime) -> dict[str, Any]:
    """Hạn mức subscription lấy từ chính CLI (không tốn lượt, không gọi API ngoài client)."""
    out: dict[str, Any] = {"checked_at": now.isoformat(), "windows": [], "plan": None}
    try:
        if kind == "claude":
            proc = subprocess.run(
                ["claude", "-p", "/usage", "--output-format", "json"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=60,
                cwd=tempfile.gettempdir(),
            )
            text = str(json.loads(proc.stdout).get("result") or "")
            out.update(source="claude /usage", windows=parse_claude_usage(text, now))
        elif kind == "codex":
            windows, plan = parse_codex_rate_limits(_codex_rate_limits())
            out.update(
                source="codex app-server account/rateLimits/read", windows=windows, plan=plan
            )
        elif kind == "cursor":
            proc = subprocess.run(
                ["cursor-agent", "about", "--format", "json"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=60,
            )
            about = json.loads(proc.stdout)
            plan = next((v for k, v in about.items() if "tier" in k.lower()), None)
            # Cursor CLI không công bố phần hạn mức đã dùng; chỉ biết gói và lỗi khi chạm hạn mức.
            out.update(source="cursor-agent about", plan=plan, note="CLI không công bố hạn mức")
        if not out["windows"] and kind != "cursor":
            out["error"] = "không đọc được hạn mức từ CLI"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return out


def usage_limited_until(usage: dict[str, Any] | None, now: datetime) -> str | None:
    """Cửa sổ nào đã dùng 100% và chưa tới giờ reset -> giờ mở lại (muộn nhất)."""
    until: str | None = None
    for w in (usage or {}).get("windows") or []:
        resets = w.get("resets_at")
        if w.get("used_percent", 0) >= 100 and resets and datetime.fromisoformat(resets) > now:
            until = max(until or resets, resets)
    return until


class UsageProbe:
    """Đọc hạn mức định kỳ ở luồng nền (mặc định 5 phút; sau mỗi lần chạy thì đọc sớm hơn)."""

    def __init__(self, kind: str, ttl: float = USAGE_TTL) -> None:
        self.kind = kind
        self.ttl = ttl
        self.latest: dict[str, Any] | None = None
        self._wake = threading.Event()

    def poke(self) -> None:
        self._wake.set()

    def loop(self) -> None:
        while True:
            self.latest = read_usage(self.kind, _now())
            self._wake.wait(self.ttl)
            if self._wake.is_set():
                self._wake.clear()
                time.sleep(20)  # gom nhiều lần chạy xong liên tiếp thành một lần đọc


class WorkerStats:
    """Thống kê của worker, lưu trong volume home để giữ qua restart. Dùng cho GUI."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {
            "runs_ok": 0,
            "runs_failed": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "day": "",
            "runs_today": 0,
            "tokens_today": 0,
            "last_run_at": None,
            "last_duration_seconds": None,
            "last_error": None,
            "limit": None,
        }
        with contextlib.suppress(OSError, json.JSONDecodeError):
            self.data.update(json.loads(path.read_text(encoding="utf-8")))
        # Agent con đang chạy trong phòng provider này: id -> {role, ticket_id, mode, started_at}
        self.agents: dict[str, dict[str, Any]] = {}
        self._seq = 0

    def limited_until(self, now: datetime) -> str | None:
        limit = self.data.get("limit")
        if not limit or not limit.get("resets_at"):
            return None
        return limit["resets_at"] if datetime.fromisoformat(limit["resets_at"]) > now else None

    def start(self, job: dict[str, Any], now: datetime) -> str:
        with self._lock:
            self._seq += 1
            agent_id = f"{job.get('role') or 'agent'}-{self._seq}"
            self.agents[agent_id] = {
                "id": agent_id,
                "ticket_id": job.get("ticket_id"),
                "role": job.get("role"),
                "mode": job.get("mode", "read"),
                "started_at": now.isoformat(),
            }
            return agent_id

    def update(self, agent_id: str, activity: dict[str, Any]) -> None:
        """Gộp hoạt động mới (ActivityTracker) vào agent đang chạy."""
        with self._lock:
            if agent_id in self.agents:
                self.agents[agent_id] = {**self.agents[agent_id], **activity}

    def finish(
        self, agent_id: str, result: dict[str, Any], tokens: tuple[int, int], now: datetime
    ) -> None:
        with self._lock:
            self.agents.pop(agent_id, None)
            d = self.data
            today = now.date().isoformat()
            if d["day"] != today:
                d.update(day=today, runs_today=0, tokens_today=0)
            d["runs_ok" if result["ok"] else "runs_failed"] += 1
            d["runs_today"] += 1
            d["input_tokens"] += tokens[0]
            d["output_tokens"] += tokens[1]
            d["tokens_today"] += sum(tokens)
            d["last_run_at"] = now.isoformat()
            d["last_duration_seconds"] = result.get("duration_seconds")
            d["last_error"] = None if result["ok"] else str(result.get("error", ""))[:300]
            limit = None if result["ok"] else detect_limit(str(result.get("error", "")), now)
            if result["ok"] or limit is not None:
                d["limit"] = limit  # chạy được là hết bị giới hạn
            with contextlib.suppress(OSError):
                self._path.write_text(json.dumps(d), encoding="utf-8")

    def snapshot(
        self, kind: str, slots: int, now: datetime, usage: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Trạng thái phòng provider: hạn mức chung, các agent con đang chạy, thống kê."""
        with self._lock:
            agents = sorted(self.agents.values(), key=lambda a: a["started_at"])
            limited = self.limited_until(now) or usage_limited_until(usage, now)
            state = "limited" if limited else ("working" if agents else "idle")
            snap: dict[str, Any] = {
                "kind": kind,
                "state": state,
                "slots": slots,
                "agents": agents,
                "current": agents[0] if agents else None,  # tương thích GUI cũ
                **self.data,
                "usage": usage,
            }
            if limited and not self.limited_until(now):
                # Hạn mức đọc từ CLI đã chạm 100%: báo như khi một lần chạy bị từ chối.
                snap["limit"] = {"message": "hạn mức đã dùng hết (theo CLI)", "resets_at": limited}
            return snap


def extract_workspace(archive_b64: str, target: Path) -> None:
    """Giải nén tar.gz của repo (GitHub/GitLab có một thư mục gốc) vào target.

    Bỏ thư mục gốc; chỉ nhận file và thư mục thường; từ chối đường dẫn thoát ra ngoài.
    """
    data = base64.b64decode(archive_b64)
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            parts = Path(member.name).parts[1:]
            if not parts or not (member.isfile() or member.isdir()):
                continue
            dest = (target / Path(*parts)).resolve()
            if not dest.is_relative_to(root):
                raise ValueError(f"đường dẫn không hợp lệ trong archive: {member.name}")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is not None:
                dest.write_bytes(src.read())


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=aico", "-c", "user.email=aico@localhost", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def snapshot_repo(repo: Path) -> None:
    """Commit gốc để sau này so ra thay đổi của agent (tôn trọng .gitignore của repo)."""
    _git(repo, "init", "-q")
    (repo / ".git" / "info" / "exclude").write_text("\n".join(LOCAL_EXCLUDES) + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")


def collect_changes(repo: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Thay đổi so với commit gốc: [{path, action, content[, encoding]}] và file bỏ qua.

    File nhị phân (ảnh, font...) gửi dạng base64 kèm encoding = "base64".
    """
    _git(repo, "add", "-A")
    changes: list[dict[str, Any]] = []
    skipped: list[str] = []
    for line in _git(
        repo, "diff", "--cached", "--name-status", "--no-renames", "HEAD"
    ).splitlines():
        status, _, path = line.partition("\t")
        if status.startswith("D"):
            changes.append({"path": path, "action": "delete"})
            continue
        file = repo / path
        if file.stat().st_size > MAX_CHANGED_FILE_BYTES:
            skipped.append(f"{path} (quá lớn)")
            continue
        action = "create" if status.startswith("A") else "update"
        data = file.read_bytes()
        try:
            changes.append({"path": path, "action": action, "content": data.decode("utf-8")})
        except UnicodeDecodeError:
            content = base64.b64encode(data).decode("ascii")
            changes.append(
                {"path": path, "action": action, "content": content, "encoding": "base64"}
            )
    return changes, skipped


IDLE_SECONDS = float(os.environ.get("WORKER_IDLE_SECONDS", "360"))
CHECK_EVERY = 30.0
MIN_CPU_PROGRESS = 0.5  # giây CPU tối thiểu trong một khoảng kiểm tra để coi là đang làm


class AgentStalled(RuntimeError):
    """Agent không dùng CPU và không đổi file trong IDLE_SECONDS: coi là treo."""


def collect_shots(repo: Path) -> list[dict[str, str]]:
    """Ảnh PNG agent chụp bằng aico-shot (mới nhất trước), base64; bỏ file quá lớn."""
    shot_dir = repo / SHOT_DIR
    if not shot_dir.is_dir():
        return []
    files = [p for p in shot_dir.glob("*.png") if p.is_file() and not p.is_symlink()]
    files.sort(key=lambda p: (-p.stat().st_mtime, p.name))
    shots: list[dict[str, str]] = []
    for path in files:
        if len(shots) >= MAX_SHOTS:
            break
        data = path.read_bytes()
        if len(data) <= MAX_SHOT_BYTES:
            shots.append({"name": path.name, "data": base64.b64encode(data).decode("ascii")})
    return sorted(shots, key=lambda s: s["name"])


def _tree_cpu_seconds(pid: int) -> float | None:
    """Tổng CPU (user + system) của tiến trình và mọi tiến trình con; None nếu không đọc được."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    children: dict[int, list[int]] = {}
    cpu: dict[int, float] = {}
    tick = os.sysconf("SC_CLK_TCK")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        fields = stat.rsplit(")", 1)[1].split()  # bỏ "pid (tên)" vì tên có thể chứa dấu cách
        child = int(entry.name)
        children.setdefault(int(fields[1]), []).append(child)
        cpu[child] = (int(fields[11]) + int(fields[12])) / tick
    total, stack = 0.0, [pid]
    while stack:
        current = stack.pop()
        total += cpu.get(current, 0.0)
        stack.extend(children.get(current, []))
    return total


def _latest_mtime(root: Path) -> float:
    """mtime mới nhất trong thư mục làm việc (không đi sâu vào .git, node_modules)."""
    latest = root.stat().st_mtime
    stack = [root]
    while stack:
        with contextlib.suppress(OSError), os.scandir(stack.pop()) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    latest = max(latest, entry.stat(follow_symlinks=False).st_mtime)
                    if entry.is_dir(follow_symlinks=False) and entry.name not in (
                        ".git",
                        "node_modules",
                    ):
                        stack.append(Path(entry.path))
    return latest


def _beat(path: Path | None) -> float:
    try:
        return path.stat().st_mtime if path is not None else 0.0
    except OSError:
        return 0.0


def _terminate(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(OSError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()


def run_agent(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    idle_seconds: float = IDLE_SECONDS,
    check_every: float = CHECK_EVERY,
    heartbeat: Path | None = None,
    stdin: str | None = None,
) -> tuple[int, str, str]:
    """Chạy CLI và giám sát: quá timeout -> TimeoutExpired; treo -> AgentStalled.

    Tiến triển = CPU của cây tiến trình tăng, có file trong cwd đổi, hoặc file heartbeat được
    chạm (aico-remote chạm khi chờ build trên server, lúc đó máy này không tốn CPU). Không có
    tiến triển suốt idle_seconds thì dừng cả nhóm tiến trình. stdin: prompt ghi vào CLI.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        # Không có prompt thì stdin rỗng, để CLI không treo chờ đọc.
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    started = last_progress = time.monotonic()
    last_cpu = _tree_cpu_seconds(proc.pid) or 0.0
    last_mtime = _latest_mtime(cwd)
    last_beat = _beat(heartbeat)
    pending = stdin  # communicate() chỉ nhận input ở lần gọi đầu
    while True:
        try:
            stdout, stderr = proc.communicate(input=pending, timeout=check_every)
            return proc.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            pass
        pending = None
        now = time.monotonic()
        cpu = _tree_cpu_seconds(proc.pid)
        mtime = _latest_mtime(cwd)
        beat = _beat(heartbeat)
        busy = cpu is not None and cpu - last_cpu >= MIN_CPU_PROGRESS
        if busy or mtime > last_mtime or beat > last_beat:
            last_progress = now
        last_beat = max(beat, last_beat)
        last_cpu, last_mtime = cpu if cpu is not None else last_cpu, max(mtime, last_mtime)
        if now - started > timeout:
            _terminate(proc)
            raise subprocess.TimeoutExpired(cmd, timeout)
        if now - last_progress > idle_seconds:
            _terminate(proc)
            raise AgentStalled(f"agent không hoạt động {int(now - last_progress)} giây (treo)")


def prune_codex_sessions(home: Path, days: float = 7, now: float | None = None) -> None:
    """Xoá rollout Codex cũ hơn `days` ngày (worker bỏ --ephemeral nên rollout tích lại)."""
    cutoff = (now if now is not None else time.time()) - days * 86400
    for path in (home / ".codex" / "sessions").glob("*/*/*/rollout-*.jsonl"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()


def run_job(
    job: dict[str, Any],
    kind: str,
    on_activity: Callable[[dict[str, Any]], None] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix="job-"))
    started = time.monotonic()
    repo: Path | None = None
    tracker: ActivityTracker | None = None
    home = home or Path.home()
    try:
        if job.get("workspace"):
            repo = workdir / "repo"
            extract_workspace(job["workspace"]["data"], repo)
            snapshot_repo(repo)
        cmd, extra_env = build_command(job, kind, workdir, repo)
        heartbeat = workdir / ".heartbeat"
        if on_activity is not None:
            if kind == "codex":
                prune_codex_sessions(home)
            tracker = ActivityTracker(
                kind,
                home,
                repo or workdir,
                on_activity,
                secrets=[job.get("mcp_token") or ""],
                heartbeat=heartbeat,
            ).start()
        returncode, stdout, stderr = run_agent(
            cmd,
            cwd=repo or workdir,
            env={
                **os.environ,
                **extra_env,
                "AICO_HEARTBEAT_FILE": str(heartbeat),
                # aico-shot đặt tên bản xem trước theo ticket (dựng lại thì ghi đè).
                "AICO_TICKET_ID": str(job.get("ticket_id") or ""),
            },
            timeout=float(job.get("timeout_seconds", 1800)),
            heartbeat=heartbeat,
            stdin=prompt_input(job, kind),
        )
        ok, result, usage = parse_output(kind, stdout, workdir)
        if returncode != 0:
            ok = False
            result = result or stderr[-2000:]
        out: dict[str, Any] = {
            "ok": ok,
            "result": result if ok else "",
            "error": "" if ok else (result or stderr[-2000:] or f"exit {returncode}"),
            "usage": usage,
            "tokens": token_usage(kind, usage, stdout),
            "duration_seconds": round(time.monotonic() - started, 1),
        }
        if repo is not None and ok and job.get("mode") == "write":
            out["changes"], out["skipped"] = collect_changes(repo)
        if repo is not None and ok and job.get("mode") == "review":
            out["shots"] = collect_shots(repo)
        return out
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "hết thời gian", "result": "", "usage": {}, "tokens": (0, 0)}
    except AgentStalled as exc:
        return {"ok": False, "error": str(exc), "result": "", "usage": {}, "tokens": (0, 0)}
    except (subprocess.CalledProcessError, tarfile.TarError, OSError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        error = f"chuẩn bị workspace lỗi: {detail}"[:500]
        return {"ok": False, "error": error, "result": "", "usage": {}, "tokens": (0, 0)}
    finally:
        if tracker is not None:
            tracker.stop()
        shutil.rmtree(workdir, ignore_errors=True)


class _Handler(BaseHTTPRequestHandler):
    kind = ""
    token = ""
    slots = 2  # số agent con chạy song song trong phòng provider
    seats = threading.BoundedSemaphore(2)
    stats = WorkerStats(Path("/dev/null"))
    usage = UsageProbe("")

    def _reply(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        got = self.headers.get("Authorization", "")
        return hmac.compare_digest(got.encode(), f"Bearer {self.token}".encode())

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._reply(200, {"kind": self.kind, "agents": len(self.stats.agents)})
        elif self.path == "/status":
            if not self._authorized():
                self._reply(401, {"error": "unauthorized"})
                return
            self._reply(200, self.stats.snapshot(self.kind, self.slots, _now(), self.usage.latest))
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/run":
            self._reply(404, {"error": "not found"})
            return
        if not self._authorized():
            self._reply(401, {"error": "unauthorized"})
            return
        if not self.seats.acquire(blocking=False):
            self._reply(409, {"error": "phòng đã đủ agent"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            job = json.loads(self.rfile.read(length))
            now = _now()
            if until := self.stats.limited_until(now) or usage_limited_until(
                self.usage.latest, now
            ):
                # Chưa tới giờ mở lại hạn mức: từ chối ngay, không gọi CLI.
                self._reply(
                    200, {"ok": False, "limited": True, "error": f"hết hạn mức tới {until}"}
                )
                return
            agent_id = self.stats.start(job, _now())
            result = run_job(job, self.kind, lambda a: self.stats.update(agent_id, a))
            # tokens giữ trong kết quả để aico ghi event `job` (đo token theo vai trò, phòng).
            self.stats.finish(agent_id, result, tuple(result["tokens"]), _now())
            self.usage.poke()
            self._reply(200, {**result, "agent_id": agent_id})
        except (ValueError, KeyError) as exc:
            self._reply(400, {"error": str(exc)})
        finally:
            self.seats.release()


def _now() -> datetime:
    return datetime.now(UTC)


def main() -> None:
    _Handler.kind = os.environ["WORKER_KIND"]
    _Handler.token = Path(os.environ["WORKER_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    _Handler.slots = max(1, int(os.environ.get("WORKER_SLOTS", "2")))
    _Handler.seats = threading.BoundedSemaphore(_Handler.slots)
    _Handler.stats = WorkerStats(
        Path(os.environ.get("WORKER_STATS_FILE", Path.home() / ".aico-worker-stats.json"))
    )
    _Handler.usage = UsageProbe(_Handler.kind)
    if USAGE_TTL > 0:
        threading.Thread(target=_Handler.usage.loop, daemon=True).start()
    port = int(os.environ.get("WORKER_PORT", "8400"))
    ThreadingHTTPServer(("0.0.0.0", port), _Handler).serve_forever()


if __name__ == "__main__":
    main()
