# Kế hoạch: bộ đồng bộ agent aico → Claude Code (`aico export-claude`)

> Ngày 01/12/2026. Owner: "có 1 hướng là luôn làm 1 bộ đồng bộ các agent có trong aico sang claude" → "ok làm bộ đồng
> bộ đi". Mục tiêu: vai trò định nghĩa **một lần** trong `company/` của aico; phiên Claude Code trong repo đích dùng đúng
> các vai đó, giữ luật riêng của repo ("Opus code, Codex review").
> Người viết: Claude Opus 5.5. **Bản 2** sau review Codex lần 1 (REJECT, 1 BLOCKER + 9 MAJOR). Owner đã quyết (01/12/2026):
> **chấp nhận ngoại lệ "chạy trong Claude Code"** (agent dùng quyền Claude Code, không qua guard/gateway) và **đồng ý
> thiết kế gọn** (vai Codex chạy bằng script cố định, không vỏ Haiku; luật repo game trong file riêng của bộ đồng bộ;
> chỉ xoá file thuộc manifest; vai chưa chạy được thì đánh dấu "chưa hỗ trợ"). Trạng thái: **xong** (01/12/2026) — plan qua 2 lần review, code qua 5 lần review (lần 5 APPROVE WITH CHANGES, đã sửa); đã export vào repo game; chưa commit.

## 0. Đã kiểm
- Subagent Claude Code (`code.claude.com/docs/en/sub-agents.md`): `---` dòng 1; bắt buộc `name` (không `:`, không
  bắt đầu `-`) + `description`; `tools` allowlist, `disallowedTools`, `model` (`opus|sonnet|haiku|fable|inherit`); body
  = system prompt; nạp `CLAUDE.md` của project; file mới được nạp trong vài giây. Không giới hạn Bash theo lệnh qua `tools`.
- `codex exec` (CLI máy owner): `-s read-only|workspace-write|danger-full-access`, `-C <dir>`, `-o <file>`, prompt từ
  stdin khi đối số là `-`, `-c key=value` ghi đè `~/.codex/config.toml` (dùng `-c mcp_servers={}` để **không** nạp MCP
  server của máy), `-m <model>`.
- Vai aico (nhánh `game-policy`): CLI = ba, coder, designer, fact_checker, plan_reviewer, research_lead, researcher,
  reviewer, tech_lead, tester; còn lại llm/system.
- `company/` vào dấu vân tay canary qua `loader.FINGERPRINT_PARTS` = `org.yaml, roles, prompts, sops, policies`.

## 1. Ngoại lệ và ranh giới (BLOCKER lần 1)
`AGENTS.md` của ai-company thêm mục **"Chế độ chạy trong Claude Code"**: luật "mọi tool qua guard + gateway (audit)"
áp cho aico chạy tự động. Agent do `aico export-claude` sinh ra chạy trong phiên Claude Code có người trông; quyền là
quyền của Claude Code (owner quyết 01/12/2026). File sinh ra ghi rõ điều này ở đầu. Không có gì trong bộ đồng bộ gọi
backend của aico, không đọc secret của aico.

## 2. Thiết kế
- **Lệnh** `aico export-claude --project <repo> --out <gốc repo đích> [--check]`. Module `src/aico/claude_export.py`:
  `render(company, config, project) -> Bundle` (thuần: các file + báo cáo vai) và `apply(bundle, out, check)`.
- **Cấu hình riêng của bộ đồng bộ** `company/claude_export.yaml` (KHÔNG thuộc `FINGERPRINT_PARTS`, KHÔNG phải SOP —
  không kích `check_repo_policies`, không đổi luồng ticket của aico đang chạy; policy vận hành của repo game vẫn để
  tới K2 của `ke-hoach-game-agents.md`):
  ```yaml
  projects:
    VX-Anh/element-slayder:
      workers: {tech_lead: [claude], coder: [claude], playtester: [claude], screenwriter: [claude],
                plan_reviewer: [codex], reviewer: [codex]}
      claude_model: opus
  ```
  Schema dùng lại `RepoPolicy` (workers, claude_model). Registry nạp file này nếu có và kiểm chéo như `repo_policies`.
  Repo không có trong file: dùng `role.workers`.
- **Bảng năng lực theo vai** (hằng số trong `claude_export.py`, test kiểm đủ mọi vai CLI):
  | Vai | Chế độ Claude Code | Tool / cách chạy |
  |---|---|---|
  | tech_lead, ba, research_lead | Claude, chỉ đọc | `Read, Grep, Glob, Bash` (git log/diff để đọc lịch sử), `disallowedTools: Edit, Write`. Trả nội dung trong câu trả lời; **phiên chính (Opus) ghi** `docs/plans/…`, tài liệu |
  | coder | Claude, ghi | `Read, Grep, Glob, Edit, Write, Bash` — không commit/push khi người dùng chưa bảo |
  | researcher, screenwriter | Claude, ghi tài liệu | thêm `WebFetch, WebSearch`; prompt giới hạn chỗ ghi (`docs/research/`, `docs/story/`) |
  | playtester | Claude, chạy game | `Read, Grep, Glob, Bash, Write` — chạy Godot trên máy owner (cửa sổ thật), script tạm `tests/_play*` xoá sau khi chạy, báo cáo vào `docs/playtest/` |
  | reviewer, plan_reviewer | **Codex qua script** | không sinh subagent; sinh `.claude/aico/roles/<vai>.json` + hướng dẫn gọi script (mục dưới) |
  | tester | chưa hỗ trợ | cần chạy build/app trong bản sao tạm có quyền ghi (Godot ~170 MB); phiên chính chạy test như hiện nay |
  | fact_checker | chưa hỗ trợ | cần kho `aico-knowledge` + `check_cards.py` + web cho Codex |
  | designer | chưa hỗ trợ | chỉ sống nhờ MCP `pixel` |
  | vai llm/system | không áp dụng | |
  Vai "chưa hỗ trợ" in trong báo cáo kèm lý do, không sinh file. Vai không có trong bảng (vai mới về sau) → lỗi, buộc
  khai báo. **Động cơ của vai** = worker đầu tiên trong danh sách hiệu lực (cấu hình export của repo, không có thì
  `role.workers`); bảng cố định động cơ được hỗ trợ cho từng vai (vai Claude chỉ `claude`, vai Codex chỉ `codex`). Danh
  sách hiệu lực mở đầu bằng worker khác (vd `coder: [codex]`, `reviewer: [claude]`) → **lỗi "tổ hợp chưa hỗ trợ"**, không
  âm thầm đổi.
- **Script Codex cố định** `.claude/aico/codex_role.py` (sinh ra, Python chuẩn, chạy bằng `python -I`):
  `python -I .claude/aico/codex_role.py <vai> <file nhiệm vụ>`.
  1. Đọc `.claude/aico/roles/<vai>.json` (prompt vai, đoạn chuyển ngữ cảnh, sandbox = `read-only`).
  2. Ghép prompt = chuyển ngữ cảnh + "đọc `CLAUDE.md`/`AGENTS.md` của repo trước khi chấm" + prompt vai + nội dung
     file nhiệm vụ (đọc UTF-8 từ file, **không** nội suy vào shell).
  3. Thư mục chạy riêng `.claude/aico/runs/<UTC thời điểm>-<vai>-<6 ký tự ngẫu nhiên>/` (song song không đè nhau;
     `.claude/aico/runs/` có `.gitignore` riêng).
  4. `subprocess.run([codex, "exec", "-s", "read-only", "-C", <gốc repo>, "-c", "mcp_servers={}", "-o", <run>/result.md,
     "-"], input=prompt, encoding="utf-8", timeout=<giây, mặc định 1800>)` — danh sách đối số, không qua shell; đường
     dẫn tuyệt đối kiểu Windows. **Không gọi `codex.CMD`** (npm trên Windows: đối số đi qua trình phân tích batch, đường
     dẫn có `&` chạy được lệnh khác — Codex đã kiểm chứng): tìm file thực thi thật — `AICO_CODEX` (đường dẫn `codex.js`
     hoặc `.exe`) nếu đặt; không thì `shutil.which("codex")`: là `.exe` thì gọi thẳng, là `.cmd/.bat/.ps1` thì lấy
     `<thư mục>/node_modules/@openai/codex/bin/codex.js` và gọi `[node.exe, codex.js, …]` (`node` cũng phải là `.exe`);
     không tìm được → mã 2 kèm lý do.
  5. Mã thoát: 0 khi Codex thoát 0 **và** `result.md` không rỗng **và** có dòng kết luận đúng định dạng của vai
     (`KẾT LUẬN: ĐẠT|CẦN SỬA`, `KẾT LUẬN KẾ HOẠCH: APPROVE|CHANGES|REJECT`); 2 = Codex lỗi / hết giờ; 3 = kết quả rỗng
     hoặc thiếu kết luận. In đường dẫn `result.md` rồi in nguyên văn nội dung. Lưu cả `prompt.md`, `stderr.txt`.
  6. Không sửa gì trong cây repo ngoài `.claude/aico/runs/` (sandbox read-only của Codex + script chỉ ghi vào run dir).
  Vì review là việc chỉ đọc, build/test do **phiên chính** chạy và đưa log vào file nhiệm vụ (đúng cách làm hiện nay).
- **Quy trình trong repo game** (thêm vào `CLAUDE.md` game, thay đoạn "Codex review" hiện có cho rõ): Opus (phiên chính)
  viết plan vào `docs/plans/<mốc>.md` → `codex_role.py plan_reviewer` (nhiệm vụ = đường dẫn plan) → Opus ghi kết luận +
  bảng phát hiện vào plan, sửa plan → code → chạy import/smoke → `codex_role.py reviewer` (nhiệm vụ = diff + log test) →
  sửa tới khi ĐẠT. **Mã thoát khác 0 = chưa có review hợp lệ → không được đi tiếp.**
- **File sinh ra, quyền sở hữu, an toàn ghi:**
  - Manifest `.claude/aico/manifest.json`: `generator_version`, `company_sha`, `project`, danh sách `{path, sha256}` của
    mọi file sinh ra (agent, `roles/*.json`, `codex_role.py`, `.gitignore`).
  - Ghi: file đích đã tồn tại mà **không** thuộc manifest cũ → dừng, báo xung đột (không ghi đè file người dùng). File
    thuộc manifest cũ nhưng hash hiện tại khác hash trong manifest (bị sửa tay) → dừng, báo. `--force` mới cho ghi đè
    trường hợp sửa tay.
  - Xoá: chỉ file **thuộc manifest cũ và còn đúng hash**, không còn trong bản mới.
  - Mọi đường dẫn phải nằm trong `<out>/.claude/`; từ chối nếu `<out>/.claude` hoặc thư mục con là symlink/junction.
  - Ghi từng file qua file tạm + `os.replace`; manifest ghi **cuối cùng**.
  - `--check`: dựng trong bộ nhớ, so với đĩa và manifest (nội dung, thiếu, thừa, manifest lệch); **không ghi gì**; mã 1
    nếu lệch.
- **Nội dung subagent:** `name: aico-<vai-gạch-ngang>`; `description` = trường mới tuỳ chọn `summary` của `RoleSpec`
  (mặc định `None` — cấu hình cũ hợp lệ) hoặc câu đầu prompt; `model` = `claude_model` của cấu hình export, không có thì
  `inherit`; body = đầu trang (sinh tự động từ ai-company, sửa ở `company/`, chạy lại export; chế độ chạy trong Claude
  Code, quyền là quyền Claude Code) + đoạn chuyển ngữ cảnh (tool aico ↔ tool Claude theo bảng năng lực; không có MCP
  gitlab/knowledge; không commit/push khi chưa được bảo; giữ đúng dòng kết luận) + prompt gốc. Frontmatter sinh bằng
  `yaml.safe_dump` (test đọc lại round-trip).
- **Vai mới trong aico** (định nghĩa một lần): `roles/playtester.yaml` + `prompts/playtester.md` ("Trùm chơi game"),
  `roles/screenwriter.yaml` + `prompts/screenwriter.md` ("Biên kịch"), `workers: [claude]`, tool `gitlab.read_file`
  (+ `research.*`, `web: true` cho biên kịch). Chưa nối vào đồ thị ticket (K4/K5). Prompt theo mục C, D của
  `ke-hoach-game-agents.md`. Đây là thay đổi `roles/`, `prompts/` → **dấu vân tay canary đổi** (nhóm mới trên
  `/rnd/canary` là dự kiến; ghi vào ghi chú deploy).

## 3. Test (`tests/test_claude_export.py`)
- **Render:** repo game: coder → Claude `opus` có `Edit, Write, Bash`; tech_lead → chỉ đọc (`disallowedTools: Edit,
  Write`); reviewer/plan_reviewer → không có subagent, có `roles/*.json` + `codex_role.py`; tester/fact_checker/designer
  → "chưa hỗ trợ" có lý do; vai llm/system bỏ; repo không có trong cấu hình → Claude `inherit`, vai Codex theo
  `role.workers`; mọi vai CLI có trong bảng năng lực (vai lạ → lỗi); frontmatter đọc lại bằng YAML, `name` hợp lệ,
  `description` không rỗng; `summary` mặc định None không làm hỏng cấu hình cũ; `check-config` sạch.
- **Apply:** ghi hai lần giống hệt; `--check` bắt sửa tay, thiếu, thừa, manifest lệch, và không ghi; xung đột với file
  người dùng → dừng; sửa tay file thuộc manifest → dừng, `--force` mới ghi; xoá file cũ đúng hash, giữ agent khác;
  symlink `.claude` → từ chối.
- **Script Codex** (với `codex` giả là script Python trên PATH của test): thành công có kết luận → 0, in nội dung;
  Codex thoát 1 → 2; hết giờ → 2; kết quả rỗng / thiếu kết luận → 3; nhiệm vụ có ký tự Việt, dấu nháy, `$(...)`
  → truyền nguyên văn qua stdin; hai lượt song song → hai run dir khác nhau; cây repo không đổi sau khi chạy; đối số có
  `-s read-only`, `-c mcp_servers={}`; **tìm codex trên Windows**: `codex.cmd` giả + `node_modules/@openai/codex/bin/
  codex.js` giả → gọi `[node, codex.js]`, không qua cmd; thư mục repo có khoảng trắng và `&` → không chạy lệnh lạ.
- **Tổ hợp worker:** cấu hình export `coder: [codex]` hoặc `reviewer: [claude]` → lỗi rõ.
- **Hồi quy:** pytest toàn bộ; cấu hình không có `claude_export.yaml` vẫn nạp được.

## 4. Rủi ro
| Rủi ro | Xử lý |
|---|---|
| Phiên chính bỏ qua review (luật nằm trong `CLAUDE.md`, không bị code ép) | Ngoại lệ owner đã chấp nhận; script trả mã khác 0 khi không có review hợp lệ; `CLAUDE.md` game ghi rõ |
| Vai Claude có Bash đầy đủ | Quyền là của Claude Code (owner duyệt ngoại lệ); owner có thể thêm `permissions.deny` trong settings repo |
| Codex đổi cờ CLI | Test với codex giả cố định đối số; lần đầu chạy thật trong repo game để xác nhận |
| Quên chạy export sau khi sửa vai | `--check`; `CLAUDE.md` game nhắc |

## Review của Codex — lần 1 (01/12/2026): REJECT
| # | Mức | Phát hiện | Xử lý trong bản 2 |
|---|---|---|---|
| 1 | BLOCKER | Bỏ guard/gateway trái `AGENTS.md` | Owner chấp nhận ngoại lệ; mục 1 ghi vào `AGENTS.md` |
| 2 | MAJOR | Vỏ Haiku có Bash toàn quyền, không bảo đảm Codex review, không dừng khi lỗi | Bỏ vỏ Haiku; script Python cố định, mã thoát khác 0 = không đi tiếp |
| 3 | MAJOR | Tech Lead chỉ đọc không ghi được `docs/plans/` | Phiên chính ghi; quy trình ghi rõ trong `CLAUDE.md` game |
| 4 | MAJOR | Sandbox read-only không chạy được Godot; workspace-write cho reviewer sửa nguồn | Reviewer chỉ đọc; build/test do phiên chính chạy, log vào nhiệm vụ; tester "chưa hỗ trợ" |
| 5 | MAJOR | Thiếu giao thức Windows: quote, UTF-8, temp, timeout, exit, rỗng | Script Python: đối số dạng list, stdin UTF-8, run dir riêng, timeout, mã thoát 0/2/3, lưu artifact |
| 6 | MAJOR | Codex thiếu `CLAUDE.md`/ngữ cảnh; MCP kế thừa; fact_checker cần web | Prompt ghép chuyển ngữ cảnh + đọc `CLAUDE.md`/`AGENTS.md`; `-c mcp_servers={}`; fact_checker "chưa hỗ trợ" |
| 7 | MAJOR | Ánh xạ thiếu năng lực (git, ghi tài liệu, playtester, fact_checker) | Bảng năng lực theo vai; Bash cho đọc lịch sử git; playtester chạy Godot tại máy; vai chưa hỗ trợ báo lý do |
| 8 | MAJOR | Thêm policy game vào SOP làm aico đang chạy có thể không khởi động, bật ticket game sớm | Cấu hình riêng `claude_export.yaml`, không phải SOP, không vào fingerprint |
| 9 | MAJOR | Tiền tố không chứng minh sở hữu; ghi/xoá không an toàn | Manifest + hash, xung đột thì dừng, chặn symlink, ghi tạm + replace, `--check` không ghi |
| 10 | MAJOR | Test thiếu ca lỗi launcher, quyền, xung đột; canary | Mục 3 bổ sung; ghi nhận fingerprint đổi do vai mới |

## Review của Codex — lần 2 (01/12/2026): APPROVE WITH CHANGES (không BLOCKER)
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MAJOR | `shutil.which("codex")` trả `codex.CMD`: đối số đi qua trình phân tích batch, đường dẫn có `&` chạy lệnh khác (đã kiểm chứng) | Gọi `[node.exe, codex.js]` hoặc `.exe` thật, không qua cmd; test với launcher npm giả và đường dẫn có khoảng trắng, `&` |
| 2 | MAJOR | Cấu hình worker trái bảng năng lực bị bỏ qua âm thầm | Động cơ = worker đầu danh sách hiệu lực; tổ hợp không hỗ trợ → lỗi rõ; test |

Không gửi review lần 3: hai điểm sửa đúng đề xuất của Codex. Bắt đầu code.

## Review code của Codex — lần 1 (01/12/2026): REJECT
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MAJOR | Đường dẫn manifest `..\`, `D:\` lọt kiểm traversal (Windows) → có thể xoá file ngoài repo | Regex chỉ cho `.claude/` + ký tự an toàn, `/`; chặn `.`/`..`; kiểm `resolve()` nằm trong `.claude/`; manifest cũ được kiểm từng đường dẫn; test 6 dạng độc hại |
| 2 | MAJOR | File tạm tên cố định, ghi xuyên symlink | `tempfile.mkstemp` (O_EXCL, tên ngẫu nhiên) + `os.replace`; test file tạm cũ + symlink |
| 3 | MAJOR | Đích là thư mục bị coi như chưa có → ghi dở rồi mới lỗi | Kiểm loại mọi đích và thư mục cha trong preflight (trước khi ghi); test cây đĩa không đổi |
| 4 | MAJOR | `runs/` là symlink → artifact ghi ra ngoài | Script kiểm `.claude`, `.claude/aico`, `runs` không phải symlink/junction, run dir nằm trong `runs/`; test bằng junction |
| 5 | MAJOR | File lạ trùng nội dung bị nhận vào manifest; `--force` xoá file đã sửa tay | File có sẵn không thuộc manifest luôn là xung đột; `--force` chỉ ghi đè, không bao giờ xoá file đã sửa (báo "GIỮ") |
| 6 | MAJOR | research_lead, researcher bị bỏ trái kế hoạch | researcher: agent Claude ghi `docs/research/` + web, chỉ mục "Nghiên cứu trên web". **research_lead giữ "chưa hỗ trợ" — lệch kế hoạch có chủ ý:** toàn bộ prompt là chia việc viết thẻ cho kho aico-knowledge bằng MCP knowledge, không có ở repo khác |
| 7 | MINOR | Kết luận khớp `startswith` nhận `APPROVED` | Khớp nguyên từ (`(?!\w)`); test các chuỗi gần giống |
Chạy thật: `codex_role.py plan_reviewer` với Codex CLI thật trong repo git thử → Codex đọc `CLAUDE.md`, trả `KẾT LUẬN KẾ HOẠCH: APPROVE`, mã 0 (`-c mcp_servers={}` được chấp nhận). Thư mục không phải git: Codex từ chối ("Not inside a trusted directory"), script trả mã 2 — đúng thiết kế.

## Review code của Codex — lần 2 (01/12/2026): REJECT
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MAJOR | `HERE` gọi `resolve()` trước khi kiểm link → link ở `.claude`/`.claude/aico` lọt | `HERE` dùng `abspath` (không giải link); test junction ở cả `.claude` và `.claude/aico` |
| 2 | MAJOR | Hết giờ chỉ diệt tiến trình trực tiếp; `node → codex.exe` giữ pipe, chờ vô hạn | `Popen` nhóm tiến trình riêng; hết giờ diệt cả cây (`taskkill /T /F` trên Windows, `killpg` trên POSIX), thu hồi pipe tối đa 10 giây; test tiến trình cháu giữ stdout |

## Review code của Codex — lần 3 (01/12/2026): REJECT
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MAJOR | Launcher thoát sớm, con mồ côi giữ pipe: `taskkill /T` không tìm được, Codex vẫn chạy | Windows Job Object (KILL_ON_JOB_CLOSE): tạo tiến trình CREATE_SUSPENDED, gán job rồi mới chạy tiếp (không có khe tranh chấp — đã gặp thật với trampoline `python.exe` của venv); hết giờ TerminateJobObject; đóng job diệt mọi tiến trình còn sót kể cả khi Codex thoát bình thường; không tạo được job → không chạy. Test: con mồ côi ghi pid, xác nhận không còn sống sau hết giờ. Chạy lại Codex thật: APPROVE, mã 0 |

## Review code của Codex — lần 4 (01/12/2026): REJECT
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MAJOR | `subprocess.CREATE_NEW_PROCESS_GROUP` truy cập cả trên POSIX → AttributeError | Chỉ tính cờ Windows trong nhánh `os.name == "nt"`; test POSIX (bỏ hằng) + chạy thử trong WSL: chạy thường và hết giờ có tiến trình cháu đều đúng |
| 2 | MINOR | `ResumeThread` thiếu `restype` → lỗi bị đếm là thành công | `restype = DWORD`, lưu `GetLastError`, lỗi → `OSError`; test resume pid không có luồng phải báo lỗi |

## Review code của Codex — lần 5 (01/12/2026): APPROVE WITH CHANGES
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MINOR | Test `resume(0)` không bắt được lỗi thiếu `restype` | Thêm kiểm `ResumeThread(None) == 0xFFFFFFFF`; đã xác nhận test hỏng khi bỏ `restype`, qua khi có |
