"""Nạp thư mục company/ thành model và kiểm tra tham chiếu chéo.

Cấu hình sai thì từ chối khởi động: mọi lỗi được gom lại và báo một lần.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from aico.core import ClaudeExportSpec, OrgSpec, PolicySpec, RepoPolicy, RoleSpec, SopSpec

REQUIRED_STEPS = {"fix_ticket": ("triage", "plan", "code", "review", "merge")}

# Phần của company/ quyết định hành vi agent; `rnd/watchlist.yaml` chỉ là nguồn dò công nghệ nên
# không tính (đổi watchlist không được mở một đợt canary mới).
FINGERPRINT_PARTS = ("org.yaml", "roles", "prompts", "sops", "policies")
# Cấu hình bộ đồng bộ sang Claude Code: không vào dấu vân tay (không đổi hành vi agent của aico).
CLAUDE_EXPORT_FILE = "claude_export.yaml"
FINGERPRINT_SUFFIXES = frozenset({".yaml", ".yml", ".md"})


def company_fingerprint(root: str | Path) -> str:
    """Dấu vân tay 12 ký tự của cấu hình công ty (canary: so ticket trước–sau một lần đổi).

    Băm đường dẫn + nội dung theo thứ tự tên; quy CRLF về LF để cùng nội dung trên Windows và
    trong container cho cùng một giá trị. Chỉ tính file cấu hình (*.yaml, *.yml, *.md), bỏ file và
    thư mục ẩn: file tạm của trình soạn thảo (.swp, ~, .DS_Store) không được mở đợt canary mới.
    """
    root = Path(root)
    files: list[Path] = []
    for part in FINGERPRINT_PARTS:
        path = root / part
        found = [path] if path.is_file() else path.rglob("*") if path.is_dir() else []
        files.extend(
            p
            for p in found
            if p.is_file()
            and p.suffix.lower() in FINGERPRINT_SUFFIXES
            and not any(name.startswith(".") for name in p.relative_to(root).parts)
        )
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:12]


class RegistryError(Exception):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("Cấu hình công ty không hợp lệ:\n- " + "\n- ".join(problems))


@dataclass(frozen=True)
class Company:
    root: Path
    org: OrgSpec
    roles: Mapping[str, RoleSpec]
    sops: Mapping[str, SopSpec]
    policy: PolicySpec
    # Dấu vân tay nội dung company/ lúc nạp (company_fingerprint); rỗng khi dựng tay trong test.
    sha: str = ""
    # Bộ đồng bộ sang Claude Code (company/claude_export.yaml, không bắt buộc).
    claude_export: ClaudeExportSpec = ClaudeExportSpec()

    def role(self, role_id: str) -> RoleSpec:
        try:
            return self.roles[role_id]
        except KeyError:
            raise RegistryError([f"không có vai trò '{role_id}'"]) from None

    def sop(self, sop_id: str) -> SopSpec:
        try:
            return self.sops[sop_id]
        except KeyError:
            raise RegistryError([f"không có SOP '{sop_id}'"]) from None

    def prompt_text(self, role_id: str) -> str:
        role = self.role(role_id)
        if role.prompt is None:
            return ""
        return (self.root / role.prompt).read_text(encoding="utf-8")


def _read_yaml(path: Path, problems: list[str]) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        problems.append(f"{path.name}: không tìm thấy file")
    except yaml.YAMLError as exc:
        problems.append(f"{path.name}: YAML lỗi: {exc}")
    return None


def _parse[M: BaseModel](path: Path, model: type[M], problems: list[str], root: Path) -> M | None:
    data = _read_yaml(path, problems)
    if data is None:
        return None
    rel = path.relative_to(root).as_posix()
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "(gốc)"
            problems.append(f"{rel}: {loc}: {err['msg']}")
    return None


def _load_dir[M: BaseModel](
    root: Path, sub: str, model: type[M], problems: list[str]
) -> dict[str, M]:
    items: dict[str, M] = {}
    for path in sorted((root / sub).glob("*.yaml")):
        spec = _parse(path, model, problems, root)
        if spec is None:
            continue
        spec_id = getattr(spec, "id")  # noqa: B009 - mọi spec trong thư mục đều có id
        if spec_id != path.stem:
            problems.append(f"{sub}/{path.name}: id '{spec_id}' phải trùng tên file")
            continue
        items[spec_id] = spec
    return items


def _cross_check(
    root: Path,
    org: OrgSpec,
    roles: dict[str, RoleSpec],
    sops: dict[str, SopSpec],
    policy: PolicySpec,
    problems: list[str],
) -> None:
    dept_ids = {d.id for d in org.departments}
    for dept in org.departments:
        head = roles.get(dept.head)
        if head is None:
            problems.append(
                f"org.yaml: phòng '{dept.id}' có trưởng phòng '{dept.head}' không tồn tại"
            )
        elif head.department != dept.id:
            problems.append(f"org.yaml: trưởng phòng '{dept.head}' không thuộc phòng '{dept.id}'")

    for role in roles.values():
        where = f"roles/{role.id}.yaml"
        if role.department not in dept_ids:
            problems.append(f"{where}: phòng ban '{role.department}' không có trong org.yaml")
        if role.reports_to is not None and role.reports_to not in roles:
            problems.append(f"{where}: reports_to '{role.reports_to}' không tồn tại")
        if role.worker in ("llm", "openhands") and not role.models():
            problems.append(f"{where}: worker '{role.worker}' cần khai báo model")
        if role.worker == "cli" and not role.workers:
            problems.append(f"{where}: worker 'cli' cần khai báo danh sách workers")
        if role.prompt is not None and not (root / role.prompt).is_file():
            problems.append(f"{where}: không tìm thấy prompt '{role.prompt}'")
        for grant in role.tools:
            for tool in grant.allow:
                level = policy.level_of(grant.server, tool)
                if level is None:
                    problems.append(
                        f"{where}: tool '{grant.server}.{tool}' chưa có mức rủi ro trong policy"
                    )
                elif level.rank > role.max_risk.rank:
                    problems.append(
                        f"{where}: tool '{grant.server}.{tool}' mức {level} vượt max_risk "
                        f"{role.max_risk}"
                    )

    policy_owner: dict[str, str] = {}  # repo -> SOP khai báo repo_policies của nó
    for sop in sops.values():
        where = f"sops/{sop.id}.yaml"
        if sop.department not in dept_ids:
            problems.append(f"{where}: phòng ban '{sop.department}' không có trong org.yaml")
        missing = [s for s in REQUIRED_STEPS[sop.graph] if s not in sop.steps]
        if missing:
            problems.append(f"{where}: thiếu bước {', '.join(missing)}")
        for step, role_id in sop.steps.items():
            if role_id not in roles:
                problems.append(
                    f"{where}: bước '{step}' giao cho vai trò '{role_id}' không tồn tại"
                )
        # Một repo chỉ có luật riêng ở một SOP: gộp nhiều SOP thì cái sau ghi đè âm thầm cái trước.
        for project in sop.repo_policies:
            owner = policy_owner.setdefault(project, sop.id)
            if owner != sop.id:
                problems.append(f"{where}: repo {project} đã có repo_policies ở sops/{owner}.yaml")
        for project, repo_policy in sop.repo_policies.items():
            if repo_policy.plan_review and "plan_reviewer" not in roles:
                problems.append(
                    f"{where}: repo {project} bật plan_review nhưng thiếu vai plan_reviewer"
                )
            _check_policy_workers(where, project, repo_policy, roles, problems)


def _check_policy_workers(
    where: str, project: str, policy: RepoPolicy, roles: dict[str, RoleSpec], problems: list[str]
) -> None:
    """Worker theo vai của một repo: vai có thật, dùng CLI, tên worker đã biết."""
    # Tên worker hợp lệ = tên đã dùng ở ít nhất một vai trò (danh sách phòng provider).
    known_workers = {w for role in roles.values() for w in role.workers}
    for role_id, names in policy.workers.items():
        role = roles.get(role_id)
        if role is None:
            problems.append(f"{where}: repo {project}: vai trò '{role_id}' không tồn tại")
            continue
        if role.worker != "cli":
            problems.append(f"{where}: repo {project}: vai trò '{role_id}' không dùng worker CLI")
        unknown = [n for n in names if n not in known_workers]
        if unknown:
            problems.append(
                f"{where}: repo {project}: worker lạ {', '.join(unknown)} cho '{role_id}'"
            )


def load_company(root: str | Path) -> Company:
    root = Path(root)
    problems: list[str] = []
    org = _parse(root / "org.yaml", OrgSpec, problems, root)
    policy = _parse(root / "policies" / "default.yaml", PolicySpec, problems, root)
    roles = _load_dir(root, "roles", RoleSpec, problems)
    sops = _load_dir(root, "sops", SopSpec, problems)
    export_path = root / CLAUDE_EXPORT_FILE
    claude_export: ClaudeExportSpec | None = ClaudeExportSpec()
    if export_path.is_file():
        claude_export = _parse(export_path, ClaudeExportSpec, problems, root)
    if org is not None and policy is not None:
        _cross_check(root, org, roles, sops, policy, problems)
    if claude_export is not None:
        for project, export_policy in claude_export.projects.items():
            _check_policy_workers(CLAUDE_EXPORT_FILE, project, export_policy, roles, problems)
    if problems or org is None or policy is None or claude_export is None:
        raise RegistryError(problems)
    return Company(
        root=root,
        org=org,
        roles=roles,
        sops=sops,
        policy=policy,
        sha=company_fingerprint(root),
        claude_export=claude_export,
    )
