# Kế hoạch: aico làm game (Element Slayder) + 2 vai mới "Trùm chơi game" và "Biên kịch"

> Ngày 01/12/2026. Owner yêu cầu: (1) dùng aico để làm nhanh Element Slayder (`VX-Anh/element-slayder`, Godot 4.7.2);
> (2) **giữ nguyên luật "Opus code, Codex review"** của repo game; (3) thêm vai **Trùm chơi game** — mở bản game đang
> xây, chơi thử, góp ý theo các nguyên lý làm game cuốn người chơi; (4) thêm vai **Biên kịch** — nghiên cứu xu hướng,
> giữ cốt truyện hay, có chiều sâu, dễ thu hút.
> Người viết: Claude Opus 5.5 (Fable hết hạn mức tới 04/12). **Bản 3** — bản 2 viết lại theo review Codex lần 1;
> bản 3 sửa theo review lần 2 và lần 3 (bảng cuối file). Trạng thái: **Codex review 3 lần, đã sửa hết; owner duyệt
> 01/12/2026 (mục 7: đồng ý mặc định).** Bắt đầu K1a.

## 0. Hiện trạng đã đọc từ mã (ai-company `0984627`)
1. **Worker không cố định.** `CliAgentRunner` (`src/aico/agents/cli_agent.py` ~198) xoay vòng `role.workers` theo
   `spread`, thử lần lượt, worker bận/lỗi thì sang worker sau. `coder` = `[claude, codex, cursor]`, `reviewer` =
   `[codex, cursor, claude]`. Không có cấu hình theo repo; coder/reviewer cũng gọi thẳng `run_job()`.
2. **Không chọn được model Claude:** `deploy/worker/worker_server.py` ~89 chạy `claude -p …` không `--model`.
3. **Không có bước review plan;** và ticket rủi ro `low` **bỏ qua duyệt plan** (`builder.route_plan()` đi thẳng sang
   code; eval cũng ép `low`). Planner có thể là `static`/`llm` theo cấu hình runtime (`AICO_PLANNER`), không qua CLI.
4. **Plan lưu ở `<ticket_id>.md`**, publish sau các commit code và cập nhật mỗi vòng; luật game đòi
   `docs/plans/<mã mốc>.md` có review Codex **trước** khi code.
5. **Một đồ thị duy nhất `fix_ticket`**; planner/reviewer/vai đầu việc chọn theo nhãn trong `container.py` (`docs`,
   `research`, `retro`). `DocsPlanner` không biết vai mới; parser đổi vai lạ về mặc định.
6. **`aico-shot` gọi thẳng HTTP tới remote runner từ Bash** — không qua `ToolGateway` (không audit theo vai/ticket).
   Ảnh chỉ thu ở mode `review`.
7. **Checks chạy trong container tạm** theo `REMOTE_IMAGES`; `REMOTE_MAX_TIMEOUT` mặc định 1200 s; build nhận
   **archive Git không có `.git`**; prereview chỉ xét exit code; mức `checks` đang `warn` toàn cục, lỗi hạ tầng/hết giờ
   bị bỏ qua.
8. **Repo game chưa nối** (không có trong `constraints.repos`, Jira `ES`, `check_projects`).
9. **Bằng chứng đã đo (01/12/2026):** máy Windows của owner, Godot 4.7.2 stable win64 console, repo game commit
   `e82e0e9` (cây làm việc sạch), lệnh `Godot_v4.7.2-stable_win64_console.exe --headless --path . res://tests/smoke.tscn`
   → `=== 387 PASS, 0 FAIL`, mã thoát 0. Chưa đo trên Linux/máy build.

## 1. Phần A — Cố định vai theo repo ("Opus code, Codex review")
- **A1. Schema:** `SopSpec` (hiện `extra="forbid"`) thêm `repo_policies: dict[str, RepoPolicy]`:
  ```yaml
  repo_policies:
    VX-Anh/element-slayder:
      workers: {tech_lead: [claude], coder: [claude], plan_reviewer: [codex], reviewer: [codex],
                tester: [codex]}   # K4 thêm screenwriter: [claude], fact_checker: [codex]; K5 thêm playtester: [claude]
      claude_model: opus
      plan_review: true
      require_plan_approval: true     # mọi ticket của repo đều chờ owner duyệt plan, kể cả risk low
      plan_file: "docs/plans/{milestone}.md"
      checks_level: block             # mức checks riêng repo này, không đổi mức toàn cục
  ```
  Registry kiểm chéo: vai có trong `roles/`, worker có trong danh sách worker được biết; lúc **khởi động** kiểm worker
  thật sự được cấu hình (`settings.workers`) — thiếu thì không khởi động (thay vì lỗi giữa ticket).
- **A0. Một resolver repo duy nhất** `resolve_project(ticket, deps) -> str` (ticket dùng trường **`project`**; thiếu
  thì lấy repo mặc định ở runtime/`Deps`, không ở `SopSpec`). Policy (A2), graph (A5, D3), prereview (C4, D2) và tool
  (C2) đều gọi đúng hàm này.
- **A2. Điểm áp dụng duy nhất `run_job()`** (cả `CliAgentRunner.run`, coder, reviewer, tester đều đi qua): repo của
  ticket (`resolve_project`) có policy → dùng đúng danh sách worker,
  **bỏ `spread` và `worker_order`**, bận thì chờ (busy_wait) tới hết `timeout`, lỗi thì escalated "worker bắt buộc
  không chạy được". Không có policy → hành vi cũ, không đổi.
- **A3. Chặn đường vòng:** repo có policy mà runtime cấu hình planner `static`/`llm` cho ticket của nó → từ chối ticket
  ở intake với lý do rõ (plan phải do worker CLI claude/opus viết).
- **A4. `--model`:** job thêm `model`; `worker_server.py` thêm `--model <model>` cho `claude`. Event `job` ghi
  `model`; `aico.rnd.metrics` thêm phân nhóm theo model (hiện chỉ theo phòng/prompt_sha).
- **A5. Bước `plan_review`** (vai mới `plan_reviewer`, chỉ đọc, prompt riêng) chèn vào **mọi** đường sau `plan` của repo
  có `plan_review: true`; cùng `require_plan_approval: true` thì đường `low` cũng qua review + owner. State thêm
  `plan_review` (kết luận + phát hiện) và bộ đếm `plan_review_rounds` **tách** khỏi `max_plan_rounds`
  (`max_plan_review_rounds: 2`). CHANGES/REJECT → tech_lead sửa plan theo phát hiện; hết vòng mà còn REJECT → vẫn tới
  owner nhưng interrupt ghi rõ "Codex còn REJECT" (owner quyết, Q1). Payload interrupt `awaiting_plan_approval` gồm
  plan + review; GUI/`aico-ops` hiện cả hai. Port/wiring trong `builder.py`, runner xử lý resume.
- **A6. File plan của repo game:** `Ticket` (`core/models.py`) thêm trường `milestone: str | None` — schema, migration
  Postgres, API `/tickets` (tạo/đọc), `aico-ops create`. Ticket repo có `plan_file` phải có `milestone` (vd `G2-M5`;
  intake đọc từ tiêu đề Jira dạng `G2-M5 — …`, thiếu thì từ chối ticket). Khi owner duyệt plan, **hệ thống** (không phải agent)
  publish qua gateway một commit đầu nhánh `ai/<ticket>`: `docs/plans/G2-M5.md` = plan đã duyệt + mục "Review của Codex"
  (kết luận + bảng phát hiện + phần tech_lead trả lời) — trước mọi commit code. Vòng FIX sau review code không ghi đè
  file này; lệch plan thì coder ghi thêm mục "Lệch plan khi code" (đúng `CLAUDE.md` game).
- **A7. Không đụng rào chắn R&D:** triển khai như thay đổi thường (không qua nhánh `rnd/*`); guardrails giữ nguyên.
  Ghi rõ trong `document/`: thí nghiệm R&D đổi `role.workers` **không có tác dụng** với repo bị policy ghi đè.
- **Test:** policy không xoay vòng/không chuyển worker; `--model` có trong lệnh claude; `plan_review` có khi bật, không
  có khi tắt; ticket `low` của repo policy vẫn chờ owner; resume từ checkpoint cũ (ticket tạo trước khi có field mới);
  intake từ chối thiếu `milestone`, từ chối planner `static/llm`; **hồi quy**: repo không policy, nhãn
  `research`/`retro`/`docs`, eval vẫn không merge.

## 2. Phần B — Nối repo Element Slayder
- **B1.** Thêm `VX-Anh/element-slayder` vào `constraints.repos` các vai cần; `.env` WSL: `GITLAB_PROJECTS`,
  `AICO_JIRA_PROJECTS` thêm `ES`.
- **B2. Image `aico-godot`** (`deploy/docker/godot.Dockerfile`): Godot 4.7.2 Linux x86_64 tải từ release chính thức
  `github.com/godotengine/godot`, **kiểm SHA-512** với `SHA512-SUMS.txt` lúc dựng image; `xvfb`, Mesa (llvmpipe). Đăng
  ký trong `REMOTE_IMAGES`; `check_projects` của repo game và tool chơi thử chọn `image: godot`. Repo game không có
  dependency: **bỏ pha setup** cho image này (không mạng, không nối PostgreSQL dùng chung).
- **B3. Wrapper kiểm trong repo game** `tools/ci/check.sh` (ticket game riêng, theo luật repo game):
  1. import ×2; 2. chụp sha256 mọi `*.tscn` dưới `src/world/rooms/` + `src/world/map/MapData.txt` → dựng phòng → chụp
  lại → khác (kể cả file mới/mất) là FAIL "quên dựng lại phòng" (archive không có `.git`, nên không dùng `git diff`);
  3. smoke `--headless`; 4. **lọc log**: FAIL nếu có `SCRIPT ERROR`, hoặc `ERROR` không nằm trong danh sách lỗi nền đã
  biết (`docs/ARCHITECTURE.md` mục 11 — wrapper đọc danh sách từ một file `tools/ci/known-errors.txt` cùng nội dung),
  hoặc không thấy dòng `=== N PASS, 0 FAIL`. In một dòng tóm tắt cuối.
  `check_projects` chỉ gọi `bash tools/ci/check.sh`. **Test cho wrapper** (trong repo game): log mẫu exit 0 nhưng có
  `SCRIPT ERROR` → FAIL; thiếu dòng tổng → FAIL.
- **B4. Thời gian:** đo trên máy build ở K2 rồi đặt `timeout` ≤ `REMOTE_MAX_TIMEOUT`; cần hơn 1200 s thì nâng giới hạn
  **theo image**, không nâng toàn cục.
- **B5. Mức checks:** `checks_level: block` riêng repo game (A1). Với repo `block`, **mọi** trường hợp không có kết
  quả checks đều dừng: lỗi hạ tầng, hết giờ, **`step_runner` không được tạo lúc khởi động** (`container.py` ~245 —
  hiện `builder.py` ~589 bỏ checks hoàn toàn), hoặc kết quả thiếu. Ticket vào trạng thái mới `awaiting_checks`
  (interrupt, Jira gắn nhãn chờ người), báo owner (Q3); `aico-ops checks-retry <ticket>` chạy lại khi máy build có lại;
  resume tiếp từ cổng trước review. Test: remote hỏng trước khởi động, hỏng giữa chừng, hết giờ, retry thành công.
- **B6. Luật repo game:** thêm `AGENTS.md` = `@CLAUDE.md`; `CLAUDE.md` game ghi rõ ngoại lệ khi chạy trong aico:
  "Codex review plan" = bước `plan_review`; plan publish bởi hệ thống ở A6 — **owner duyệt ngoại lệ này** (Q2).
- **B7. Ticket thử:** G2-M5 (búa, Phi đinh, tương sinh).

## 3. Phần C — Vai "Trùm chơi game" (`playtester`)
**Vai:** người chơi game kỳ cựu, nghiện game, thuộc các nguyên lý làm game cuốn người chơi: vòng lặp lõi/phụ, dòng
chảy (độ khó so với kỹ năng), phần thưởng bất định và lịch thưởng, "juice" (phản hồi hình/tiếng), nhịp độ và đường cong
căng thẳng, dạy chơi không chữ, khám phá và tò mò, làm chủ và cảm giác tiến bộ, lý do "chơi thêm một lượt", điểm rời
bỏ. Góp ý **bằng bằng chứng** từ lượt chơi. *(Game một người chơi, không có tiền trong game: không góp ý kiểu trả
tiền/kéo dài giả tạo.)*

- **C1. Bộ chơi thử trong repo game** (ticket game riêng): `tests/playtest/` — bot bơm phím thật, **kịch bản là file
  dữ liệu** `tests/playtest/scenarios/*.json` (mục tiêu: đi qua phòng, giải câu đố, đánh trùm), ghi nhật ký sự kiện JSON
  (thời gian mỗi phòng, chỗ chết, máu mất, số lần khắc/nuôi/hút, thời gian đứng yên, lần đầu gặp mỗi cơ chế) và ảnh PNG
  theo mốc. Chạy được bằng `xvfb-run godot --rendering-driver opengl3 …` trong image `aico-godot`.
- **C2. Tool MCP qua gateway (sửa BLOCKER):** không làm lệnh Bash gọi HTTP. Thêm tool `playtest_run` vào MCP server
  mới `playtest` sau `ToolGateway`, **allow theo vai** (`playtester`). Hiện guard đọc `args.project`/`branch` và gateway
  không chuyển ngữ cảnh ticket xuống backend (`bridge.py` ~71, `gateway.py` ~192, `guard.py` ~71), nên:
  1. **Agent chỉ gửi `scenario`.** Bridge đã biết `ticket_id` từ token theo task; một **adapter ngữ cảnh tin cậy** trong
     gateway (chạy **trước** guard) tra ticket → `project` (`resolve_project`), nhánh `ai/<ticket>`, và **SHA đầu nhánh**
     (gitlab `branch_head`), rồi **ghi đè** `args.project`, `args.branch`, `args.commit` bằng giá trị đó — tham số cùng
     tên do agent gửi bị từ chối (không âm thầm thay).
  2. Guard kiểm `project` ∈ constraint repos của vai và `branch` khớp `ai/*` như mọi tool khác.
  3. Gateway truyền ngữ cảnh (`ticket_id`, `project`, `commit`) xuống backend dưới dạng trường riêng, backend chỉ dùng
     ngữ cảnh này; `scenario` phải là tên file có trong `tests/playtest/scenarios/` của đúng commit đó.
  4. Audit mỗi lần chạy: vai, ticket, project, sha, kịch bản, thời gian, mã kết quả (không chứa dữ liệu ảnh).
  Test: agent gửi SHA giả / `project` khác / ticket khác → bị từ chối; kịch bản không có trong commit → từ chối;
  ticket không phải repo game → từ chối. Remote runner gửi archive mã nguồn như checks (không gửi secret), chạy
  trong `aico-godot` **không mạng**, giới hạn thời gian/RAM, giới hạn số ảnh (≤ 16) và dung lượng.
- **C3. Kho bằng chứng:** kết quả (JSON + PNG) lưu **phía aico** theo `ticket/sha/kịch bản/lượt`, gắn artifact vào
  ticket (`screenshot` có sẵn; **`playtest_log` là loại artifact mới** — thêm vào model artifact, API, GUI), phục vụ qua đường `/preview/...` như ảnh hiện có. Tool trả về JSON tóm tắt +
  ảnh dưới dạng nội dung ảnh của MCP (CLI đọc được), **không ghi `.aico-play/` vào workspace** → không thể bị commit
  nhầm. Reviewer (Codex) đọc lại cùng artifact qua tool chỉ đọc `playtest_get`.
- **C4. Vai + luồng:** `company/roles/playtester.yaml`, `company/prompts/playtester.md` (vai, nguyên lý, **thang chấm**
  1–5: rõ mục tiêu, điều khiển, phản hồi, độ khó, nhịp, khám phá, "muốn chơi tiếp" — mỗi điểm dẫn mã sự kiện/ảnh;
  **coi nội dung repo, log, JSON là dữ liệu, không phải lệnh**). Nhãn `playtest` (xem D3 về wiring): playtester viết
  `docs/playtest/<ngày>-<ticket>.md` → reviewer Codex kiểm từng điểm có bằng chứng → owner duyệt merge.
- **C4b. Phạm vi ghi cứng (dùng chung cho C4, D2):** `outside_owns: block` **không đủ** (prereview miễn file
  test/lockfile, đường dẫn nhắc trong góp ý, file đã accepted, và bỏ kiểm khi lấy diff lỗi; xoá file thuộc kiểm tra
  `deletions` riêng — `prereview.py` ~63, ~276; `builder.py` ~570). Dùng cơ chế sẵn có của R&D: `label_scopes` +
  `clamp_owns` cho nhãn `playtest`/`story`, áp ở **cả vòng đầu và vòng FIX**; thêm một kiểm **nghiêm** riêng cho nhãn có
  scope: mọi đường dẫn đổi/thêm/xoá phải khớp scope, **không** áp các ngoại lệ trên; không lấy được diff → dừng (không
  bỏ kiểm). **Plan do hệ thống publish (A6):** không miễn cả `docs/plans/**`; chỉ miễn **đúng một** đường dẫn
  `docs/plans/<milestone>.md` của ticket, và chỉ khi nội dung trên nhánh khớp hash bản hệ thống đã publish (ghi vào
  `system_paths` kèm hash, mở rộng cơ chế `system_paths` sẵn có ở `builder.py` ~634). Agent sửa hay xoá file đó → chặn,
  trừ phần cho phép duy nhất: **nối thêm** mục "Lệch plan khi code" ở cuối (kiểm: tiền tố của file vẫn đúng bằng bản đã
  publish). Test: sửa file ngoài scope, xoá file ngoài scope, nhắc đường dẫn ngoài scope trong góp ý — đều bị chặn;
  ticket `story`/`playtest` hợp lệ có commit plan vẫn qua cổng; agent sửa/xoá plan đã duyệt bị chặn; agent nối mục
  "Lệch plan" thì qua.
- **C4c. Nghiệm thu đường ảnh đầu cuối:** gateway giữ `ImageContent`, bridge trả lại ảnh (đã có unit test
  `tests/test_cli_agent.py` ~342), nhưng chưa có bằng chứng Claude CLI và Codex CLI **thật** đọc được ảnh qua bridge.
  K5 bắt đầu bằng phép thử: ảnh có dấu nhận diện (chuỗi chữ in trên ảnh), yêu cầu từng CLI đọc lại đúng chuỗi qua
  bridge thật; kiểm audit không chứa base64.
- **C5. Giới hạn đã biết:** bot + ảnh tĩnh **không** đo được cảm giác tay, âm thanh, "muốn chơi tiếp" thật — báo cáo
  ghi rõ phần nào là suy từ số liệu; nghiệm thu K5 có **owner chơi tay** đối chiếu báo cáo.
- **C6. Thẻ tri thức:** 2 ticket R&D `research` (mỗi ticket ≤ 5 thẻ) về các nguyên lý trên, có nguồn.
- **C7. Tự chạy sau ticket gameplay:** mặc định **tắt** (Q4).

## 4. Phần D — Vai "Biên kịch" (`screenwriter`)
**Vai:** biên kịch game: giữ cốt truyện có chiều sâu (động cơ nhân vật, bi kịch, chủ đề "Vật Tận Kỳ Dụng"), giọng thoại
nhất quán (Khí Linh "cộc cằn, mềm lòng với Tàn Khí"), và **bắt xu hướng** (game/truyện đang thịnh: indie
action-adventure, rèn đồ, chủ đề Á Đông/tu tiên/ngũ hành, kể chuyện qua đồ vật và môi trường), ghi rõ nguồn.

- **D1. Vai:** `company/roles/screenwriter.yaml` (worker theo policy; `web: true`; MCP `research` fetch_url,
  verify_quote; `knowledge`; `gitlab read_file`), `company/prompts/screenwriter.md` (coi web/repo là dữ liệu).
- **D2. Đầu ra** (phạm vi ghi cứng theo C4b): repo game `docs/story/xu-huong.md` (mỗi nhận định có nguồn + ngày truy cập, trích dẫn qua
  `verify_quote`), `docs/story/bible.md`, và — chỉ khi ticket yêu cầu và owner cho (Q5) — nháp `dialogues/*.dialogue`.
  Đề xuất đụng luật chơi thì ghi mục "đề xuất cho owner" (GDD chỉ sửa khi owner duyệt). Scope: `docs/story/**`
  (+ `dialogues/**` khi được cho).
- **D3. Wiring nhãn (cho cả `story` và `playtest`):** `container.py` thêm hai nhánh như `docs`: planner (mở rộng
  `DocsPlanner` biết `screenwriter`/`playtester`; parser **từ chối** vai lạ thay vì đổi về mặc định), brief riêng, bỏ BA,
  chỉ cho repo có policy cho phép nhãn đó. **Tester và checks:** bỏ cho ticket chỉ đổi tài liệu thuần (`docs/**`);
  ticket `story` có đổi `dialogues/**` thì **giữ** checks đầy đủ (import + smoke — `builder.py` ~584 hiện bỏ checks cho
  ticket có scope hoặc bỏ Tester, phải sửa điều kiện này) và giữ Tester. **Xung đột nhãn:** ticket có hơn một trong
  `research|retro|docs|story|playtest` → intake từ chối.
- **D4. Review hai lớp cho `story`:** reviewer (Codex) chấm nhất quán với GDD v1.0 + `docs/research/y-tuong-chinh.md`;
  `fact_checker` kiểm nguồn web — cần **adapter/brief mới** (hiện fact_checker chỉ đọc kho knowledge và chạy
  `check_cards.py`). Tổng hợp: **cả hai** đạt mới qua; một bên trả lại thì về screenwriter.

## 5. Thứ tự làm và nghiệm thu (chỉ sang mốc sau khi mốc trước đạt)
| Mốc | Nội dung | Nghiệm thu |
|---|---|---|
| K1a | A0–A4: resolver `project`, schema `repo_policies` + kiểm khởi động, áp ở `run_job`, `--model`, metrics theo model | pytest + ruff + pyright sạch; test policy/không xoay vòng/`--model`; hồi quy repo không policy |
| K1b | A5: bước `plan_review`, `require_plan_approval`, state + payload + resume | test đường `low`, vòng review, REJECT tới owner, resume từ checkpoint cũ |
| K1c | A6 + B5 phần aico: `milestone`, publish plan trước code, `awaiting_checks` | test publish trước commit code; hồi quy research/retro/docs, eval không merge; deploy khi owner cho |
| K2 | Phần B (image `aico-godot`, wrapper trong game, checks) | trên một nhánh thử của game: `check.sh` xanh trên máy build, đo thời gian; nhánh cố ý có `SCRIPT ERROR` → FAIL; nhánh quên dựng phòng → FAIL |
| K3 | Ticket thật G2-M5 qua aico | event `job`: plan claude/opus, plan_review codex, code claude/opus, review codex; `docs/plans/G2-M5.md` có review trước commit code; owner merge |
| K4 | Phần D (thêm vai `screenwriter`, adapter `fact_checker`, policy tương ứng) | ticket `story` đầu: `xu-huong.md` + `bible.md`, fact_checker xác nhận nguồn; ghi ngoài owns bị chặn |
| K5 | Phần C (phép thử ảnh C4c → bộ chơi thử → tool `playtest_run` + adapter ngữ cảnh → vai `playtester`) | test C2 (SHA giả, sai repo, sai ticket); audit mỗi lần chạy; báo cáo có điểm + bằng chứng; owner chơi tay đối chiếu |

## 6. Rủi ro
| Rủi ro | Xử lý |
|---|---|
| Ép một worker: claude hết hạn mức → ticket đứng | Chờ tới `timeout` rồi escalated rõ lý do; owner quyết |
| `--model opus` tốn hạn mức nhanh | `/rnd/metrics` theo model (A4); owner xem sau K3 |
| Godot dưới Xvfb/llvmpipe chậm, ảnh khác máy thật | Ảnh chỉ để nhận xét bố cục/độ rõ; nhịp và độ khó lấy từ JSON |
| Máy build ít RAM | Đo ở K2; giới hạn RAM container chơi thử; `REMOTE_CONCURRENCY` cho image godot = 1 nếu cần |
| Góp ý cảm tính | Thang chấm bắt buộc dẫn bằng chứng; reviewer trả lại điểm không có bằng chứng |
| Biên kịch kéo lệch ý tưởng chính | Đề xuất đổi GDD chỉ là mục "đề xuất cho owner"; review đối chiếu `y-tuong-chinh.md` |
| Thay đổi `sops/` làm canary nhận là cấu hình mới | Đúng ý (fingerprint gồm `sops/`); ghi chú khi đọc `/rnd/canary` sau deploy |

## 7. Câu hỏi cho owner — **owner trả lời "đồng ý mặc định" cho Q1–Q7 ngày 01/12/2026**
| # | Câu hỏi | Mặc định |
|---|---|---|
| Q1 | Codex review plan hết 2 vòng mà vẫn REJECT: cho code nếu owner duyệt, hay bắt buộc sửa tới khi Codex hết REJECT? | Owner quyết từng lần (plan tới owner kèm cảnh báo "Codex còn REJECT") |
| Q2 | Duyệt ngoại lệ quy trình khi chạy trong aico: plan do hệ thống publish vào `docs/plans/<mốc>.md` (agent không tự commit), Codex review plan = bước `plan_review`? | Duyệt |
| Q3 | Checks của game ở mức chặn; máy build hỏng/hết giờ thì ticket chờ và báo owner (không bỏ qua)? | Đồng ý |
| Q4 | Trùm chơi game tự chạy sau mỗi ticket gameplay (chỉ cảnh báo) hay chỉ khi tạo ticket `playtest`? | Chỉ khi tạo ticket; bật tự động sau K5 nếu owner muốn |
| Q5 | Biên kịch được viết nháp thoại thẳng vào `dialogues/` (file game chạy) khi ticket yêu cầu? | Được, owner sửa trước khi merge |
| Q6 | Chơi tay nghiệm thu K5: owner chơi bản `.exe` cùng kịch bản và đánh dấu báo cáo đúng/sai từng điểm? | Đồng ý |
| Q7 | Máy build cho Godot: server 14 (qua VPN) hay máy build cục bộ trên PC? | Theo `REMOTE_BACKEND` đang dùng lúc làm K2 |

## Review của Codex — lần 1 (01/12/2026): REJECT
| # | Mức | Phát hiện | Xử lý trong bản 2 |
|---|---|---|---|
| 1 | MAJOR | Ticket `low` bỏ qua duyệt plan; chưa có state/port/payload/resume cho review plan | A5: `require_plan_approval`, chèn review mọi đường, bộ đếm tách, payload gồm review, test resume |
| 2 | MAJOR | `SopSpec` cấm field lạ; áp policy chỉ ở `CliAgentRunner.run` bỏ sót `run_job`; planner static/llm | A1 schema + kiểm chéo + kiểm khởi động; A2 áp ở `run_job`; A3 từ chối static/llm |
| 3 | MAJOR | Plan file `<ticket>.md`, publish sau code; agent tự commit | A6: trường `milestone`, hệ thống publish `docs/plans/<mốc>.md` trước code; B6 + Q2 owner duyệt ngoại lệ |
| 4 | MAJOR | Không có đồ thị docs cho `story`; parser đổi vai lạ; fact_checker chưa hợp | D3 wiring cả `story`/`playtest`, parser từ chối vai lạ, xung đột nhãn; D4 adapter fact_checker + tổng hợp hai kết luận |
| 5 | BLOCKER | Công cụ chơi thử đi vòng gateway | C2: tool MCP `playtest_run` sau gateway, allow theo vai, constraint repo, audit, kịch bản chỉ là tên file trong repo |
| 6 | MAJOR | Godot cài host không đủ; thiếu image/REMOTE_IMAGES; timeout vượt giới hạn; pha setup có mạng | B2 image `aico-godot`, bỏ setup; B4 timeout theo image |
| 7 | MAJOR | `git diff` không chạy trên archive | B3 so sha256 trước/sau dựng phòng |
| 8 | MAJOR | Exit 0 chưa đủ chuẩn "sạch"; mức checks toàn cục | B3 lọc log + test wrapper; B5 `checks_level` theo repo, hạ tầng hỏng không bỏ qua |
| 9 | MAJOR | Bằng chứng chơi thử mất hoặc bị commit nhầm; phạm vi báo cáo chỉ dặn bằng prompt | C3 kho bằng chứng phía aico, không ghi workspace, `playtest_get`; C4 `outside_owns: block` |
| 10 | MAJOR | Nghiệm thu thiếu hồi quy repo cũ, R&D, eval, resume; metrics theo model; guardrails | Test ở A; A4 metrics theo model; A7 không qua `rnd/*`, ghi chú thí nghiệm workers |
| 11 | MINOR | Hiện trạng thiếu đường `low`, bằng chứng 387 PASS chưa tái lập được; C5 > 5 thẻ; bot không đo cảm giác | Mục 0.3, 0.9; C6 chia 2 ticket; C5 giới hạn + owner chơi tay |
| 12 | MINOR | Câu hỏi thiếu/thừa | Mục 7 viết lại (bỏ Q1/Q4 cũ, thêm REJECT, checks, thoại, chơi tay, chọn một backend) |

## Review của Codex — lần 2 (01/12/2026): REJECT
Codex xác nhận các điểm 1, 4, 6, 7, 10–12 của lần 1 đã xử lý hợp lý; đường ảnh qua MCP khả thi về mã.

| # | Mức | Phát hiện | Xử lý trong bản 3 |
|---|---|---|---|
| 1 | BLOCKER | Guard đọc `args.project`/`branch`; tool chỉ nhận `scenario, commit` bị chặn; gateway không truyền ngữ cảnh ticket xuống backend | C2: adapter ngữ cảnh tin cậy trước guard (ticket → project, nhánh, SHA đầu nhánh), ghi đè args, từ chối args agent tự gửi, truyền ngữ cảnh xuống backend; test SHA giả/sai repo/sai ticket |
| 2 | MAJOR | Ticket dùng `project`, không có `repo`; repo mặc định ở runtime; thiếu `milestone`, `playtest_log` trong model | A0 resolver dùng chung; A6 thêm `milestone` (schema, migration, API); C3 thêm loại artifact |
| 3 | MAJOR | `outside_owns: block` có nhiều ngoại lệ, bỏ kiểm khi diff lỗi | C4b: `label_scopes` + `clamp_owns`, kiểm nghiêm không ngoại lệ, thiếu diff thì dừng, cả vòng FIX |
| 4 | MAJOR | Runner vắng lúc khởi động thì checks bị bỏ hoàn toàn | B5: repo `block` dừng mọi trường hợp thiếu kết quả, trạng thái `awaiting_checks`, retry, test |
| 5 | MAJOR | Sửa `dialogues/**` mà bỏ Tester và checks | D3: chỉ miễn tài liệu thuần; có `dialogues/**` thì giữ checks + Tester |
| 6 | MAJOR | K1 phụ thuộc ngược (vai chưa có) và quá rộng | Policy thêm vai mới ở K4/K5; tách K1a/K1b/K1c |
| 7 | MINOR | Chưa chứng minh CLI thật đọc ảnh qua MCP | C4c phép thử đầu cuối đầu K5 + audit không có base64 |

## Review của Codex — lần 3 (01/12/2026): REJECT (1 MAJOR, không còn BLOCKER)
| # | Mức | Phát hiện | Xử lý |
|---|---|---|---|
| 1 | MAJOR | Kiểm scope nghiêm chặn chính file plan hệ thống publish (`docs/plans/<mốc>.md` nằm ngoài scope `story`/`playtest`) | C4b: chỉ miễn đúng một đường dẫn plan của ticket khi khớp hash bản hệ thống publish (mở rộng `system_paths`); agent chỉ được nối mục "Lệch plan"; test hợp lệ và trái phép |

Codex xác nhận các điểm lần 2 đã xử lý, không còn BLOCKER. Không gửi review lần 4: điểm còn lại được sửa đúng theo đề xuất
của Codex.

## Tiến độ
- **K1a — xong 01/12/2026** (worktree `aico-game`, nhánh `game-policy`, **chưa commit**): `RepoPolicy` trong `SopSpec`
  (workers theo vai + `claude_model`), registry kiểm chéo (vai có thật, vai dùng CLI, worker đã biết, một repo chỉ có
  luật ở một SOP), `core/projects.py` (`resolve_project`, `effective_default_project`, `FALLBACK_PROJECT` — graph,
  runner, escalation dùng chung), `run_job` áp luật (đúng danh sách worker, không xoay vòng, không xếp hạng, không đổi
  phòng; bận thì chờ; lỗi thì escalate với lý do rõ), `check_repo_policies` lúc khởi động (cần planner/coder/reviewer
  `cli` và đủ worker), `--model` cho CLI claude, event `job` ghi `model`, `/rnd/metrics` có `jobs_by_model`.
  21 test mới (`tests/test_repo_policy.py`). ruff, format, pyright sạch; pytest 396 đạt, 1 trượt **có sẵn trên main**
  (`test_prereview_checks.py::test_company_check_projects_and_spec_validation`: test chưa cập nhật checks của
  sieu-tien-tri). `test_remote` có một lần trượt lẻ khi chạy cả bộ, chạy riêng 3 lần đều đạt.
  Codex review code: lần 1 REJECT (2 MAJOR: policy trùng repo giữa các SOP; repo mặc định runner khác graph) → sửa →
  lần 2 APPROVE.
  Lệch plan: A3 làm ở **lúc khởi động** (planner/coder/reviewer phải là `cli` khi có repo_policies) thay vì từ chối
  ticket ở intake — chặn sớm hơn và đơn giản hơn; cấu hình `repo_policies` của repo game chưa thêm vào
  `company/sops/fix_ticket.yaml` (thêm ở K2 cùng phần nối repo).
