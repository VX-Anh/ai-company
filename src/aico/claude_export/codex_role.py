"""Chạy một vai review của aico bằng Codex CLI, từ phiên Claude Code trong repo đích.

File này được `aico export-claude` chép vào `<repo>/.claude/aico/codex_role.py`; đừng sửa bản
chép, sửa ở ai-company `src/aico/claude_export/codex_role.py` rồi chạy lại export. Chỉ dùng thư
viện chuẩn.

Dùng: python -I .claude/aico/codex_role.py <vai> <file nhiệm vụ>
Mã thoát: 0 = có kết quả với dòng kết luận hợp lệ; 1 = dùng sai; 2 = không chạy được Codex (không
tìm thấy, lỗi, hết giờ); 3 = kết quả rỗng hoặc thiếu dòng kết luận. Khác 0 = CHƯA có review hợp lệ.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

# abspath, KHÔNG resolve: giải symlink trước khi kiểm thì link ở .claude/.claude/aico sẽ lọt.
HERE = Path(os.path.abspath(__file__)).parent  # <repo>/.claude/aico
REPO = HERE.parent.parent
NPM_CODEX_JS = ("node_modules", "@openai", "codex", "bin", "codex.js")
DEFAULT_TIMEOUT = 1800


def _node() -> str | None:
    node = shutil.which("node")
    if node is None:
        return None
    # node.cmd (volta, nvm-windows shim) lại đi qua cmd.exe: không dùng.
    if os.name == "nt" and Path(node).suffix.lower() != ".exe":
        return None
    return node


def find_codex(explicit: str | None = None, found: str | None = None) -> list[str] | None:
    """Lệnh gọi Codex KHÔNG đi qua cmd.exe.

    Trên Windows `codex` của npm là `codex.cmd`: đối số đi qua trình phân tích batch, đường dẫn
    có `&` chạy được lệnh khác. Vì vậy gọi thẳng `node codex.js` (hoặc file `.exe` thật).
    `AICO_CODEX` cho đường dẫn cụ thể (`.exe`, `codex.js`, hoặc `.py` — Codex giả trong test).
    """
    path = explicit if explicit is not None else os.environ.get("AICO_CODEX")
    if not path:
        path = found if found is not None else shutil.which("codex")
    if not path:
        return None
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix == ".py":
        return [sys.executable, "-I", str(p)]
    if suffix == ".js":
        node = _node()
        return [node, str(p)] if node and p.is_file() else None
    if suffix in (".cmd", ".bat", ".ps1") or (os.name == "nt" and suffix == ""):
        js = p.parent.joinpath(*NPM_CODEX_JS)
        node = _node()
        return [node, str(js)] if node and js.is_file() else None
    return [str(p)]  # .exe, hoặc file thực thi trên Linux/macOS


def has_verdict(text: str, prefix: str, verdicts: list[str]) -> bool:
    """Dòng kết luận `<prefix> <VERDICT>` (bỏ markdown như parse_plan_verdict của aico)."""
    for raw in text.strip().splitlines():
        line = raw.strip().lstrip("#*-> ").replace("*", "").replace("`", "")
        if line.upper().startswith(prefix.upper()):
            rest = " ".join(line[len(prefix) :].upper().split())
            # Khớp nguyên từ: APPROVED, CHANGES_X không phải kết luận hợp lệ.
            if any(re.match(re.escape(v.upper()) + r"(?!\w)", rest) for v in verdicts):
                return True
    return False


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)  # Python >= 3.12
    return path.is_symlink() or bool(is_junction and is_junction())


def _run_dir(role: str) -> Path | None:
    """Thư mục chạy riêng trong `.claude/aico/runs/`; None nếu đường dẫn đi qua symlink/junction
    (không để artifact ghi ra ngoài vùng được phép)."""
    runs = HERE / "runs"
    for p in (REPO / ".claude", HERE, runs):
        if _is_link(p) or (p.exists() and not p.is_dir()):
            print(f"{p} là symlink/junction hoặc không phải thư mục: từ chối ghi", file=sys.stderr)
            return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run = HERE / "runs" / f"{stamp}-{role}-{secrets.token_hex(3)}"
    run.mkdir(parents=True)
    if not run.resolve().is_relative_to(runs.resolve()):
        print(f"{run} trỏ ra ngoài {runs}", file=sys.stderr)
        return None
    return run


class _WinJob:
    """Windows Job Object chứa launcher và mọi tiến trình con của nó (kể cả con mồ côi khi launcher
    đã thoát): hết giờ thì TerminateJobObject; đóng job (KILL_ON_JOB_CLOSE) diệt mọi tiến trình
    còn sót. Tiến trình được tạo ở trạng thái tạm dừng (CREATE_SUSPENDED), gán vào job rồi mới chạy
    tiếp: launcher không kịp sinh con ngoài job."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", Basic),
                ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.OpenThread.restype = wintypes.HANDLE
        k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.ResumeThread.argtypes = [wintypes.HANDLE]
        k32.ResumeThread.restype = wintypes.DWORD  # lỗi = 0xFFFFFFFF (c_int mặc định thành -1)

        class ThreadEntry(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD),
                ("tpBasePri", ctypes.c_long),
                ("tpDeltaPri", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
            ]

        for name in ("Thread32First", "Thread32Next"):
            getattr(k32, name).argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
        self._ctypes = ctypes
        self._thread_entry = ThreadEntry
        self._k32 = k32
        self._job = k32.CreateJobObjectW(None, None)
        if not self._job:
            raise OSError(ctypes.get_last_error(), "CreateJobObject lỗi")
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(self._job, 9, ctypes.byref(info), ctypes.sizeof(info))
        handle = int(getattr(proc, "_handle"))  # noqa: B009 - Popen trên Windows giữ handle ở đây
        if not ok or not k32.AssignProcessToJobObject(self._job, handle):
            err = ctypes.get_last_error()
            self.close()
            raise OSError(err, "không gán được tiến trình Codex vào Job Object")

    def resume(self, pid: int) -> None:
        """Chạy tiếp các luồng của tiến trình tạo bằng CREATE_SUSPENDED (ResumeThread)."""
        ctypes, k32 = self._ctypes, self._k32
        snap = k32.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
        if not snap or snap == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot lỗi")
        resumed = 0
        failed = 0
        try:
            entry = self._thread_entry()
            entry.dwSize = ctypes.sizeof(entry)
            more = k32.Thread32First(snap, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread = k32.OpenThread(0x2, False, entry.th32ThreadID)  # SUSPEND_RESUME
                    if not thread:
                        failed = ctypes.get_last_error()
                    else:
                        if k32.ResumeThread(thread) == 0xFFFFFFFF:
                            failed = ctypes.get_last_error()
                        else:
                            resumed += 1
                        k32.CloseHandle(thread)
                more = k32.Thread32Next(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        if failed or not resumed:
            raise OSError(failed, "không chạy tiếp được tiến trình Codex")

    def terminate(self) -> None:
        if self._job:
            self._k32.TerminateJobObject(self._job, 1)

    def close(self) -> None:
        if self._job:
            self._k32.CloseHandle(self._job)  # KILL_ON_JOB_CLOSE: diệt tiến trình còn sót
            self._job = None


def _kill_tree(proc: subprocess.Popen[str], job: _WinJob | None) -> None:
    """Diệt cả cây tiến trình (node -> codex.exe): diệt mỗi tiến trình cha thì con vẫn giữ pipe."""
    try:
        if job is not None:
            job.terminate()
        elif os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)  # cả nhóm, kể cả con mồ côi
    except OSError:
        pass
    proc.kill()


def _run_codex(args: list[str], prompt: str, timeout: int) -> subprocess.CompletedProcess[str]:
    flags = 0
    if os.name == "nt":  # hằng chỉ có trên Windows
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x4  # 0x4 = CREATE_SUSPENDED
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        cwd=REPO,
        creationflags=flags,
        start_new_session=os.name != "nt",
    )
    job: _WinJob | None = None
    try:
        if os.name == "nt":
            try:
                job = _WinJob(proc)
                job.resume(proc.pid)
            except OSError:
                proc.kill()  # không quản được cây tiến trình thì không chạy
                proc.communicate()
                raise
        try:
            out, err = proc.communicate(prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc, job)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=10)  # thu hồi pipe có giới hạn
            raise
    finally:
        if job is not None:
            job.close()
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")  # console Windows mặc định cp1252
    if len(argv) != 2 or not re.fullmatch(r"[a-z][a-z0-9_]*", argv[0]):
        print("dùng: python -I .claude/aico/codex_role.py <vai> <file nhiệm vụ>", file=sys.stderr)
        return 1
    role, task_file = argv
    spec_path = HERE / "roles" / f"{role}.json"
    if not spec_path.is_file():
        print(f"không có vai Codex '{role}' (xem {HERE / 'roles'})", file=sys.stderr)
        return 1
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    try:
        task = Path(task_file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"không đọc được file nhiệm vụ: {exc}", file=sys.stderr)
        return 1
    if not task.strip():
        print("file nhiệm vụ rỗng", file=sys.stderr)
        return 1
    run = _run_dir(role)
    if run is None:
        return 1
    # Nhiệm vụ chỉ đi qua stdin, không bao giờ vào dòng lệnh hay shell.
    prompt = "\n\n".join([spec["context"], spec["prompt"], f"<nhiem_vu>\n{task}\n</nhiem_vu>"])
    (run / "prompt.md").write_text(prompt, encoding="utf-8")
    cmd = find_codex()
    if cmd is None:
        print("không tìm thấy Codex CLI chạy được mà không qua cmd.exe", file=sys.stderr)
        return 2
    result = run / "result.md"
    args = [*cmd, "exec", "-s", "read-only", "-C", str(REPO), "-c", "mcp_servers={}"]
    args += ["-o", str(result), "-"]
    timeout = int(os.environ.get("AICO_CODEX_TIMEOUT", DEFAULT_TIMEOUT))
    try:
        proc = _run_codex(args, prompt, timeout)
    except subprocess.TimeoutExpired:
        print(f"Codex hết giờ sau {timeout} giây; xem {run}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"không chạy được Codex: {exc}", file=sys.stderr)
        return 2
    (run / "stdout.txt").write_text(proc.stdout or "", encoding="utf-8")
    (run / "stderr.txt").write_text(proc.stderr or "", encoding="utf-8")
    if proc.returncode != 0:
        print(f"Codex thoát mã {proc.returncode}; xem {run / 'stderr.txt'}", file=sys.stderr)
        return 2
    text = result.read_text(encoding="utf-8") if result.is_file() else ""
    print(f"KẾT QUẢ CODEX ({role}): {result}")
    print(text)
    if not text.strip():
        print("Codex trả kết quả rỗng: chưa có review hợp lệ", file=sys.stderr)
        return 3
    if not has_verdict(text, spec["verdict_prefix"], spec["verdicts"]):
        print(f"thiếu dòng '{spec['verdict_prefix']} …': chưa có review hợp lệ", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
