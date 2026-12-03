# 剧场字幕档案（Subtitle Archive）

一个仅使用 Python 标准库的小型 HTTP 服务，用于保存按行排列的剧场字幕、发布不可变版本、按 Unicode 词检索，并把旧版引文迁移到新版。

在档案能力之上，服务还内置了一套**剧场放映控制（Projection）**子系统：登记一经固定的放映提示单（指定演出、已发布字幕版、屏幕集合与毫秒区间内的连续字幕行），开设放映场次并用请求模拟演出时钟与屏幕；推进/跳转/预约切单会按画面变化时刻生成不可变帧，屏幕可分页补读并按画面编号确认，控台可核对每帧每屏的确认情况。全部状态落在同一个 SQLite 数据库中，服务重启、档案发布新版或断线后，原画面、续读位置与补交确认仍然可用。详见下文「[剧场放映控制 API](#8-剧场放映控制提示单--场次--帧--确认)」。

核心约束已经在实现和验收脚本中覆盖：

- 词是 NFC 规范化后、按 Unicode 字母/数字连续串切分的比较键；比较再做 Unicode case folding。
- 同一行中同一个词出现多次，只返回一次。
- 行号从 `1` 开始；返回结果包含行号和存档中的逐字原文。
- 每个已发布版本不可变；旧版正文、旧分页和旧引文始终可读。
- 纠正是“暂存 correction → 原子发布新版本”两步。进程在两步之间退出后，恢复只能看到完整旧版；发布事务原子提交，不会出现半个新版本。
- 插入一行导致后续行号整体移动时，不重写百万行索引：索引引用不可变行块和稳定行 UID，版本布局块负责把旧块内坐标映射为当前版行号。
- 删除后原样插回相同文字会创建新的行出现记录和新 UID，因此旧引文判定失效；新查询仍能命中新行。
- 稀有词一页（≤50 行）的实测逻辑记录读取为 4 条（1 条索引、1 条正文、2 条布局/版本元数据），远低于 512 条预算。
- 一处插入一行的纠正+发布实测只触达 20 条逻辑记录，远低于 4096 条预算。

## 目录

```text
src/subtitle_archive/
  tokenize.py          # NFC、casefold、Unicode 字母/数字串切分、行切分
  meter.py             # 独立逻辑记录读写计数
  store.py             # SQLite 记录存储、版本布局、检索、引文迁移、发布事务
  projection.py        # 放映提示单、场次时钟、帧生成、幂等控制、屏幕续读与确认
  tour.py              # 巡演登记、设备接单/取消、领用交接清单与开场事务求解
  finance.py           # 版税固定合同、整场出账/补差、付款指令、银行结果与退款对账
  server.py            # 标准库 ThreadingHTTPServer JSON API（档案 + 放映 + 财务）
  cli.py               # serve / import-file
  acceptance_data.py   # 确定性验收数据生成
scripts/
  generate_acceptance_data.py
  acceptance_check.py  # 端到端验收、百万行性能计数、SIGKILL 恢复
  projection_check.py  # 放映功能 72 项端到端检查（含重启与并发）
  tour_check.py        # 巡演调度 56 项端到端检查（含重启与并发）
  finance_check.py     # 版税分账 55 项端到端检查（含重启与并发）
tests/
  test_archive.py          # 档案单元测试
  test_projection.py       # 放映领域/并发/持久化单元测试（30 项）
  test_projection_http.py   # 放映真实 HTTP 测试（5 项）
  test_tour.py             # 巡演领域测试（24 项）
  test_tour_http.py        # 巡演真实 HTTP 测试（15 项，含重启与并发）
  test_finance.py          # 版税分账领域/并发/持久化单元测试（17 项）
  test_finance_http.py     # 版税分账真实 HTTP 测试（5 项，含重启与并发）
examples/sample_subtitles.txt
main.py                # 无需安装的启动入口
run.sh                 # 启动包装脚本
```

## 快速运行

要求 Python 3.10+，不需要安装第三方依赖。

```bash
cd /workspace/subtitle-archive

# 导入示例字幕为 play=sample 的 version 1
./run.sh --db data/sample.db import-file examples/sample_subtitles.txt \
  --play-id sample --title '示例剧场'

# 启动 HTTP 服务
./run.sh --db data/sample.db serve --host 127.0.0.1 --port 8080
```

也可以不使用包装脚本：

```bash
PYTHONPATH=src python3 -m subtitle_archive.cli --db data/sample.db serve \
  --host 127.0.0.1 --port 8080
```

健康检查：

```bash
curl -s http://127.0.0.1:8080/health
```

## HTTP API

所有请求和响应均为 UTF-8 JSON（除初始导入也可由 CLI 读取文本文件）。路径中的 `{play_id}` 只允许字母、数字、`_`、`.`、`-`，长度 1–64；省略时服务生成 `play_...`。

### 1. 初始导入并发布 version 1

```bash
curl -sS -X POST http://127.0.0.1:8080/plays \
  -H 'Content-Type: application/json' \
  -d '{
    "play_id": "hamlet",
    "title": "哈姆雷特",
    "text": "第一行 开场\n第二行 演出 开始\n第三行 晚安 剧场"
  }'
```

也可以传 `"lines": ["第一行", "第二行"]`。文本中的 `\r\n` 和 `\r` 会归一化为换行；末尾单个换行视为行结束符，不产生额外空行。

### 2. 查询某版本中的词

```bash
curl -sS 'http://127.0.0.1:8080/plays/hamlet/versions/1/search?q=%E6%BC%94%E5%87%BA&limit=50'
```

查询参数：

- `q`：一个词运行串；服务端按同样规则切分、NFC、casefold。例如 `q=HELLO` 可命中 `Hello`。
- `limit`：1–50，默认 50。
- `cursor`：上一页响应中的 `next_cursor`，用于高效键集分页。
- `after_line`：可选的版本行号锚点，返回严格大于该行的命中。
- `page` / `offset`：可选偏移分页；深翻页会按实际跳过的索引项计数。推荐使用 `cursor`。

响应示例：

```json
{
  "play_id": "hamlet",
  "version": 1,
  "query": "演出",
  "normalized_query": "演出",
  "limit": 50,
  "offset": 0,
  "results": [
    {
      "line": 2,
      "text": "第二行 演出 开始",
      "line_uid": "bimp_....:2"
    }
  ],
  "returned": 1,
  "has_more": false,
  "next_cursor": null,
  "next_offset": null
}
```

`line_uid` 是不可变行出现记录 ID；客户端通常只需保存 `version + line + text` 作为引文。

### 3. 读取旧版正文行 / 原引文

```bash
curl -sS http://127.0.0.1:8080/plays/hamlet/versions/1/lines/2
```

即使已经发布到 version 3，version 1 的该行仍可读取。

### 4. 暂存一处连续行纠正

纯插入（在旧版第 100 行之前插入一行）：

```bash
curl -sS -X POST http://127.0.0.1:8080/plays/acceptance/corrections \
  -H 'Content-Type: application/json' \
  -d '{
    "operation": "insert",
    "base_version": 1,
    "before_line": 100,
    "text": "插入提示 请安静 入场"
  }'
```

替换连续旧行 `[start_line, end_line]`：

```bash
curl -sS -X POST http://127.0.0.1:8080/plays/hamlet/corrections \
  -H 'Content-Type: application/json' \
  -d '{
    "operation": "replace",
    "base_version": 1,
    "start_line": 100,
    "end_line": 102,
    "lines": ["新的第一行", "新的第二行"]
  }'
```

`text` 按行拆分；`lines` 可直接给数组。替换为空数组可表示删除连续区间。暂存只写 correction 记录，不改变 `current_version`，旧版照常服务。

查询暂存/历史纠正：

```bash
curl -sS http://127.0.0.1:8080/plays/hamlet/corrections
curl -sS http://127.0.0.1:8080/corrections/corr_...
```

### 5. 原子发布新版本

```bash
curl -sS -X POST http://127.0.0.1:8080/corrections/corr_.../publish
```

也支持嵌套路径：

```bash
curl -sS -X POST http://127.0.0.1:8080/plays/hamlet/corrections/corr_.../publish
```

发布在一个 SQLite 事务中完成：写新行块和索引、构造新版布局块、写 version、推进 `plays.current_version`、更新 correction 状态。成功后 `GET /plays/hamlet/versions` 会同时看到旧版和新版。

### 6. 校验/迁移旧引文

```bash
curl -sS -X POST http://127.0.0.1:8080/plays/acceptance/citations/verify \
  -H 'Content-Type: application/json' \
  -d '{
    "old_version": 1,
    "line": 500000,
    "quote": "第 500000 行 演出 字幕 编号 500000",
    "target_version": 2
  }'
```

成功迁移：

```json
{
  "verification": {
    "valid": true,
    "reason": "same_line_present",
    "old_citation": {
      "version": 1,
      "line": 500000,
      "text": "第 500000 行 演出 字幕 编号 500000",
      "line_uid": "bimp_...:500000"
    },
    "target_version": 2,
    "quote_match": true,
    "target_line": 500001,
    "target_text": "第 500000 行 演出 字幕 编号 500000",
    "target_line_uid": "bimp_...:500000"
  }
}
```

旧行已被删除（包括删除后用相同文字新建一行）时：

```json
{
  "valid": false,
  "reason": "line_occurrence_removed",
  "target_line": null,
  "target_text": null
}
```

`quote` 与旧版存档原文不一致时返回 `reason: "quote_mismatch"`。省略 `target_version` 时校验当前最新版。

### 7. 记录计数

```bash
curl -sS http://127.0.0.1:8080/admin/metrics
curl -sS -X POST http://127.0.0.1:8080/admin/metrics/reset
```

计数按逻辑记录累加：

- `index_reads`：读取的 posting/index 行；
- `body_reads`：读取的字幕正文行；
- `metadata_reads`：version、layout chunk、correction、play 等记录；
- 对应 `*_writes`；
- `total_records = reads + writes`。

计数包含批量操作中的每条记录和分页结果中的每个索引项；初始导入允许完整扫描，不计入纠正预算。验收脚本在重启后的新服务进程上先 reset，再分别测量稀有词查询和“暂存+发布”纠正。

### 8. 剧场放映控制（提示单 / 场次 / 帧 / 确认）

在档案服务上新增了一套用请求模拟演出时钟与屏幕的放映子系统（纯标准库，状态在同一个 SQLite 库中）。它不连接任何真实设备：控台用 JSON 请求推进/跳转时钟、预约切单；模拟屏幕用 GET 补读帧、用 POST 确认帧。完整可运行的端到端脚本见 `scripts/projection_check.py`（72 项检查，含真实子进程重启与并发），领域与 HTTP 测试见 `tests/test_projection.py`、`tests/test_projection_http.py`。

#### 8.1 概念与不变量

- **提示单（cue sheet）**：一次登记即固定，不可修改、不可删除。它指定 `play_id`（档案中的一场演出）、`version`（一个**已发布**字幕版）和本次使用的屏幕编号集合 `screens`。场次始终钉住提示单及其版本；此后档案发布新版本不会自动切换。
- **提示（cue）**：每条提示有单内唯一 `cue_id`、所属屏幕 `screen`、半开毫秒区间 `[start_ms, end_ms)`（时间为非负整数，`start < end`）和该版本的一段**连续行** `[start_line, end_line]`（均为版本行号，从 1 开始，不得超过该版行数）。同一屏幕的区间可以首尾相接（`prev.end == next.start`），不得重叠；跨屏幕互不约束。没有任何提示覆盖的时刻，该屏幕画面为空。
- **场次（session）**：用一张提示单开设，时钟 `clock_ms` 从 `0` 开始，控制版号 `control_version` 初始为 `0`，帧号 `frame_seq` 从 1 开始按演出发生顺序单调递增。场次的屏幕集合固定为开场提示单的集合；预约切换的目标提示单必须属于同一场演出且屏幕集合完全相同。
- **帧（frame）**：每一帧是**所有屏幕**在该时刻的完整画面（含整屏留空的屏幕）。帧内每条字幕都带 `cue_id`、`sheet_id`、`version`、`line`、`text`（逐字原文，另附 `line_uid`）。帧一旦生成即不可变，画面内容以快照存入数据库。
- **帧生成时刻**：
  - 开场生成 1 帧（`reason:"open"`，时刻 0）；
  - 控台**跳转**任意非负毫秒（可倒退）只生成 1 帧（`reason:"jump"`），并撤销未执行的预约、在当前提示单下重新定位；
  - 预约的切单在推进跨过切换点 `T` 时生效，生成 1 帧（`reason:"switch"`，时刻 `T`，按新单在 `T` 的状态渲染）；
  - **推进**只允许向前：它为经过的每个“画面变化时刻”（当前所用提示单全部提示区间端点的并集）各生成 1 帧（`reason:"advance"`）；同一毫秒上多屏的变化合并为同一帧。端点按左闭右开语义属于新状态（例如 `[0,3000)` 与 `[3000,6000)` 在 3000 合并为一帧）。
  - 一次推进跨过切换点时：**严格早于** `T` 的端点按旧单出帧；`T` 本身的切单帧按新单渲染（新单在 `T` 的端点变化自然并入该帧）；`T` 之后的端点按新单出帧。推进终点若不是变化时刻，则不额外产生帧（当前画面仍是最近一帧）。
  - 跳转倒退后再次推进会在旧时刻上**追加新帧**：`at_ms` 可以重复，帧号严格递增、顺序即发生顺序。
- **控台并发协议**：每个控台写操作（advance/jump/reserve）都带本场 `request_id` 与所见 `control_version`（也可用请求头 `X-Request-Id` / `X-Control-Version`）。
  - 新请求的 `control_version` 必须等于当前值；成功后 `control_version + 1`（预约不产生帧，但同样增号）。过期版本返回 `409 ConflictError`。
  - 同一 `(session_id, request_id)` 且规范化参数完全相同的重送，返回**首次成功的响应体**（帧号等完全一致），即使控制版号已经变化；响应头带 `X-Idempotent-Replay: 1`。
  - 同号但参数不同返回 `409`；失败的操作在单个 SQLite 事务内回滚，不留下请求记录、版号增长或半批帧。
  - 进程内以每存储实例的串行锁 + `BEGIN IMMEDIATE` 事务保证并发结果等价于某个串行提交顺序；跨进程由 SQLite 写锁与 `busy_timeout` 保证。
- **屏幕读取与确认**：屏幕读取当前帧及不透明续读游标 `resume_cursor`；可用 `cursor` 或 `after_frame=<帧号>` 分页补读之后的每一帧（`limit` 1–200，默认 50）。游标编码所属场次与帧号，异场/伪造/越界位置返回 `422`；迟到读者用 `after_frame=0` 即可从头核对。
  - 屏幕按本场**帧号** `frame_seq` 确认自己应用过该帧；确认记录主键为 `(session_id, frame_seq, screen_id)`，重送只计一次（返回 `duplicate:true` 与首次确认时间），允许迟到补报。
  - 确认旧帧不会改变当前画面；跳转后碰巧同一毫秒的另一帧拥有不同帧号，确认不会串计。控台可用矩阵接口查看每帧每屏的确认情况。
- **持久性**：提示单、场次状态、控制请求审计、全部帧快照与确认都在服务同一个 SQLite 文件中。发布新档案版、切换提示单、客户端断线或服务重启后，原帧仍可读取、游标仍可续读、旧帧仍可补交确认。

所有放映接口也支持统一前缀 `/projection/...`（例如 `/projection/sessions/{id}/frames`）。路径中的屏幕/提示/编号使用与 `play_id` 相同的 ASCII token 规则（字母数字开头，可含 `_ . : -`，长度 ≤64）；JSON 中的整数屏幕号会归一化为字符串（`1` 与 `"1"` 是同一屏幕）。

#### 8.2 登记提示单

```bash
curl -sS -X POST http://127.0.0.1:8080/cue-sheets \
  -H 'Content-Type: application/json' \
  -d '{
    "sheet_id": "main-a",
    "play_id": "hamlet",
    "version": 1,
    "title": "第一幕主提示单",
    "screens": ["S1", "S2"],
    "cues": [
      {"cue_id": "c01", "screen": "S1", "start_ms": 0,    "end_ms": 4000,
       "start_line": 1, "end_line": 2},
      {"cue_id": "c02", "screen": "S1", "start_ms": 4000, "end_ms": 9000,
       "start_line": 3, "end_line": 4},
      {"cue_id": "c03", "screen": "S2", "start_ms": 1200, "end_ms": 5000,
       "start_line": 5, "end_line": 5}
    ]
  }'
```

`201` 返回 `{"sheet": {"sheet_id": ..., "play_id": ..., "version": 1,
"screen_ids": ["S1","S2"], "cues": [...]}}`。也可嵌套到演出路径：`POST
/plays/hamlet/cue-sheets`（路径中的 play_id 必须与 body 一致）。`sheet_id`
省略时服务生成 `sheet_...`。常用字段别名：`screen_id/screen_no`、
`start/begin_ms`、`end/finish_ms`、`line_start/from_line`、
`line_end/to_line`、`cue_id/id`、`screens/screen_ids/screen_numbers`。

查询：

```bash
curl -sS http://127.0.0.1:8080/cue-sheets
curl -sS http://127.0.0.1:8080/cue-sheets/main-a
```

校验失败：未知演出/版本 `404 NotFoundError`；区间重叠、行号越界、屏幕不在集合内、空屏幕集合、区间长度为 0 等 `422 ValidationError`（消息中给出具体 cue/屏幕/时刻）；重复 `sheet_id` 或单内重复 `cue_id` 为 `409 ConflictError`。

#### 8.3 开设场次

```bash
curl -sS -X POST http://127.0.0.1:8080/sessions \
  -H 'Content-Type: application/json' \
  -d '{"session_id": "show-2026-0101", "sheet_id": "main-a"}'
```

`201` 返回：

```json
{
  "created": true,
  "session": {
    "session_id": "show-2026-0101",
    "play_id": "hamlet",
    "sheet_id": "main-a",
    "current_sheet_id": "main-a",
    "screen_ids": ["S1", "S2"],
    "clock_ms": 0,
    "control_version": 0,
    "frame_count": 1,
    "pending_switch": null
  },
  "frame": {
    "frame_seq": 1,
    "frame_id": "show-2026-0101:1",
    "at_ms": 0,
    "reason": "open",
    "sheet_id": "main-a",
    "picture": {
      "at_ms": 0,
      "sheet_id": "main-a",
      "screens": {
        "S1": {"screen_id": "S1", "active": true, "cue_id": "c01",
               "sheet_id": "main-a", "version": 1,
               "interval": {"start_ms": 0, "end_ms": 4000},
               "lines": [
                 {"cue_id": "c01", "sheet_id": "main-a", "version": 1,
                  "line": 1, "text": "第一行 开场", "line_uid": "bimp_...:1"}
               ]},
        "S2": {"screen_id": "S2", "active": false, "cue_id": null,
               "lines": []}
      }
    },
    "confirmations": {"S1": null, "S2": null}
  }
}
```

`session_id` 可省略（生成 `sess_...`）。同一 `session_id` 用同一提示单重复开设返回 `200` 且 `created:false`（仍是开场帧）；用不同提示单则 `409`。

查询场次状态/列表：`GET /sessions/{session_id}`、`GET /sessions`。

#### 8.4 控台操作（推进 / 跳转 / 预约切单）

所有写操作 body 必须含 `request_id` 与 `control_version`。三个端点：

```bash
# 推进 2500ms（相对增量；不能使时钟倒退）
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/clock/advance \
  -H 'Content-Type: application/json' \
  -d '{"request_id": "op-0001", "control_version": 0, "delta_ms": 2500}'

# 或绝对推进到某毫秒（to_ms；必须 >= 当前 clock_ms）
#   {"request_id": "op-0002", "control_version": 1, "to_ms": 9000}

# 跳转到任意非负毫秒（可倒退；撤销未执行预约；恰好产生 1 帧）
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/clock/jump \
  -H 'Content-Type: application/json' \
  -d '{"request_id": "op-0003", "control_version": 2, "to_ms": 1200}'

# 预约在 T=8000 切换到同场、同屏幕集合的另一张提示单 main-b
# （T 必须严格晚于当前时钟；后一次预约替换前一次；不产生帧）
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/switch/reserve \
  -H 'Content-Type: application/json' \
  -d '{"request_id": "op-0004", "control_version": 3,
       "switch_at_ms": 8000, "sheet_id": "main-b"}'
# 等价别名路径：POST /sessions/{id}/reservations，
# 字段别名 at_ms / target_sheet_id
```

成功响应示例（推进）：

```json
{
  "session_id": "show-2026-0101",
  "request_id": "op-0001",
  "operation": "advance",
  "control_version": 1,
  "clock_ms": 2500,
  "generated_frames": 1,
  "frames": [ { "frame_seq": 2, "at_ms": 1200, "reason": "advance", "...": "..." } ],
  "session": { "control_version": 1, "clock_ms": 2500, "frame_count": 2,
                "current_sheet_id": "main-a", "pending_switch": null }
}
```

跨切换点的一次推进可能在 `frames` 中按时间顺序包含若干 `advance` 帧、一个
`reason:"switch"` 帧和新单的后续 `advance` 帧；响应里的 `session` 已反映提交后的
时钟、现用提示单与预约状态。重送同一请求（同 body）得到与首次完全相同的 JSON，
并带响应头 `X-Idempotent-Replay: 1`。控台可随时审计全部请求：
`GET /sessions/{id}/requests`（含规范化参数与首次响应）。

#### 8.5 屏幕补读当前画面与历史帧

```bash
# 屏幕读当前帧 + 续读游标
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/screens/S1/current

# 从开头分页补读每一帧（迟到读者）
curl -sS 'http://127.0.0.1:8080/sessions/show-2026-0101/frames?after_frame=0&limit=50'

# 用上次响应的 next_cursor 续读
curl -sS 'http://127.0.0.1:8080/sessions/show-2026-0101/frames?cursor=eyJzIjoic2hvdy0...&limit=50'

# 仅某块屏幕视角的分页（同样返回完整帧，额外回显 screen_id）
curl -sS 'http://127.0.0.1:8080/sessions/show-2026-0101/screens/S2/frames?limit=20'

# 单帧 / 当前帧
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/frames/3
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/frames/current
```

分页响应：`{"session_id", "screen_ids", "frames":[...], "returned",
"after_frame", "has_more", "next_cursor", "next_after_frame"}`。每个帧对象含
`frame_seq`、`frame_id`、`at_ms`、`reason`、`sheet_id`、`request_id`、
`created_at`、`picture`（全屏幕完整画面）与 `confirmations`（该帧各屏确认状态）。

#### 8.6 屏幕确认与控台核对

```bash
# 屏幕 S1 确认已应用第 2 号帧（首次 201；重送 200 且 duplicate:true，只计一次）
curl -sS -X POST \
  http://127.0.0.1:8080/sessions/show-2026-0101/screens/S1/confirmations \
  -H 'Content-Type: application/json' -d '{"frame_seq": 2}'

# 等价写法：
#   POST /sessions/{id}/confirmations            {"screen_id":"S1","frame_seq":2}
#   POST /sessions/{id}/frames/2/confirm         {"screen_id":"S1"}
```

确认响应：

```json
{"confirmation": {"session_id": "show-2026-0101", "frame_seq": 2,
                  "screen_id": "S1", "confirmed": true,
                  "confirmed_at": "2026-12-02T21:00:00.123456+00:00",
                  "created": true, "duplicate": false}}
```

控台查看每帧各屏幕确认情况：

```bash
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/confirmations
```

返回 `{"session_id", "screen_ids",
"frames":[{"frame_seq","at_ms","reason","sheet_id","confirmations":
{"S1":{"confirmed":true,"confirmed_at":"..."},"S2":null}}],
"records":[{"frame_seq","screen_id","created_at"}]}`。确认不存在的帧号/屏幕/场次返回 `404`。

#### 8.7 放映功能的测试与验收

```bash
# 放映领域 + 真实 HTTP 测试（已包含在 unittest discover 中）
PYTHONPATH=src python3 -m unittest tests.test_projection tests.test_projection_http -v

# 72 项端到端检查：真实子进程服务、完整演出时间线、8 线程同号并发、
# 12 线程过期版本竞争、SIGTERM 后同库重启续读与补交确认、发布 v2 不切场
python3 scripts/projection_check.py --work-dir acceptance-run/projection

# scripts/verify.sh 已把上述投影检查与巡演检查纳入一键验收
scripts/verify.sh
```

`projection_check.py` 的报告写入 `<work-dir>/projection-report.json`，服务日志为
`server-1.log` / `server-2.log`。

## 9. 巡演调度（登记 / 接单 / 取消 / 领用）

巡演会在几个场馆之间共用一批字幕屏。放映子系统负责「怎么演」，本节新增
的巡演调度负责「这场能不能接、开场该交接哪几台实物」。两者共用同一 SQLite
数据库，接单绑定现有提示单，领用则直接生成现有放映场次和开场画面。

### 9.1 概念

- **巡演登记（tour registration）**：一次登记整段巡演的场馆集合、场馆间
  **单向**线路与其**正整数**运输分钟数、以及每台设备的编号和第 0 分钟所在
  场馆。登记在巡演期间固定：同一内容重送返回 `created:false`，任何改动返回
  `409 ConflictError`。
- **接单（booking）**：一条接单有唯一 `booking_id`、一张**已登记**的提示单、
  一个场馆，和一个半开区间 `[start, end)`。所有时间都是同一巡演的非负整数
  分钟，`start < end`，与放映时钟完全无关。开场所用提示单由接单确定。
- **承诺**：接单成功即承诺所有**未取消**演出（新旧一起）都能按约使用设备。
  同一场演出的每块逻辑屏幕使用不同设备；一台设备在整个占用区间内留在该场馆；
  从第 0 分钟所在场馆到首次使用、以及同一设备的两次使用之间，都要留足沿
  单向线路的运输时间。线路可以经其他场馆中转，取最短路径；**恰好到达也算
  可用**；同馆交接无需运输时间。**尚未领用**的演出可以被重新分配设备以腾出
  空间；已经领用的演出设备固定。若不存在完整可行的安排，接单返回
  `409 ConflictError`，且不写入任何记录。
- **每屏可用设备**：接单响应的 `screens` 对每块逻辑屏幕给出 `devices` /
  `device_ids` / `available` 列表。列出的设备都满足「把该屏钉在这台设备上后，
  全部未取消演出仍存在可行安排」。列表是逐屏的：跨屏组合由完整求解器保证。
  接单还会给出一个当前可行的 `assignment` 见证。
- **取消（cancel）**：只有**未领用**的接单可以取消，取消会释放其设备承诺；
  重复取消幂等。已领用的接单不能取消（`409`）。
- **领用（pickup / 交接）**：为已接单且未取消的演出确定每块屏幕的实物设备，
  返回交接清单（`manifest` / `devices`）和对应放映场次（`session_id`），并在
  **同一个 SQLite 事务**中生成现有放映场次与开场帧。领用选择的设备必须仍让
  其余所有未取消接单保持可安排。每场演出只有一次领用开场；重送返回首次的
  交接清单与场次（`200`）。交接清单一经发出便固定，后续接单、领用、控台
  跳转 / 切提示单都不会更改它。
- **直接开场**：原来的 `POST /sessions` 继续可用，直接开设的放映场次不占用
  任何巡演设备。
- **并发与持久性**：接单、取消、领用都在进程内串行锁 + `BEGIN IMMEDIATE`
  事务中完成，结果等价于某个串行顺序；失败的操作整体回滚，不会留下独立于
  领用结果的半成品场次或首帧。登记、接单状态、交接清单和放映场次都写入同一
  个 SQLite 文件，服务重启后设备承诺与领用结果仍然有效。

所有时间与设备编号都是普通字符串/整数 token；场馆、设备、接单编号沿用与
`play_id` 相同的 ASCII token 规则（字母数字开头，可含 `_ . : -`，长度 ≤64）。
场馆可以写成字符串，也可写 `{"venue_id": "..."}`；设备可写
`{"device_id": "...", "venue_id": "..."}`、`["D1", "V1"]` 或 `"D1@V1"`；
线路可写 `{"from": "V1", "to": "V2", "minutes": 4}`、`["V1", "V2", 4]`，
也可用嵌套映射 `{"V1": {"V2": 4}}`。

### 9.2 登记巡演（每段巡演一次，固定）

```bash
curl -sS -X POST http://127.0.0.1:8080/tour \
  -H 'Content-Type: application/json' \
  -d '{
    "tour_id": "east-road",
    "venues": ["V1", "V2", "V3"],
    "routes": [
      {"from": "V1", "to": "V2", "minutes": 4},
      {"from": "V2", "to": "V1", "minutes": 4},
      {"from": "V2", "to": "V3", "minutes": 2},
      {"from": "V3", "to": "V2", "minutes": 2}
    ],
    "devices": [
      {"device_id": "dev-01", "venue_id": "V1"},
      {"device_id": "dev-02", "venue_id": "V1"},
      {"device_id": "dev-03", "venue_id": "V2"},
      {"device_id": "dev-04", "venue_id": "V3"}
    ]
  }'
```

`201` 返回 `{"tour": {...}, "created": true}`；`tour` 含 `venues`、`routes`、
`devices`、`device_ids`，以及由线路计算出的全对最短运输时间 `distance`
（不可达为 `null`，同馆为 `0`）。同一内容重送返回 `200` 且 `created:false`，
内容有任何变化返回 `409`。查询：`GET /tour`（别名 `/tour/registration`）。
校验失败（零/负分钟、未知场馆、重复设备号、非正区间等）返回 `422`。

### 9.3 接单

```bash
curl -sS -X POST http://127.0.0.1:8080/bookings \
  -H 'Content-Type: application/json' \
  -d '{
    "booking_id": "show-main",
    "sheet_id": "main-a",
    "venue_id": "V2",
    "interval": [40, 50]
  }'
```

`interval` 也可写 `{"start": 40, "end": 50}`，或直接给 `start` / `end`
（也接受 `start_min` / `end_min` 等别名）。`201` 返回：

```json
{
  "booking": {
    "booking_id": "show-main",
    "sheet_id": "main-a",
    "play_id": "hamlet",
    "venue_id": "V2",
    "interval": {"start": 40, "end": 50},
    "status": "booked",
    "screen_ids": ["S1", "S2"],
    "screens": [
      {"screen_id": "S1", "devices": ["dev-01", "dev-02"],
       "device_ids": ["dev-01", "dev-02"], "assigned_device": "dev-01"},
      {"screen_id": "S2", "devices": ["dev-03", "dev-04"],
       "device_ids": ["dev-03", "dev-04"], "assigned_device": "dev-03"}
    ],
    "assignment": {"S1": "dev-01", "S2": "dev-03"},
    "manifest": null,
    "session_id": null,
    "status": "booked"
  },
  "created": true
}
```

- 同一 `booking_id` + 完全相同参数重送返回 `200` 且 `created:false`；同号不同
  参数返回 `409`。
- 无可行设备安排返回 `409 ConflictError`（消息以 `booking rejected:` 开头），
  不写记录、不影响既有接单。
- 提示单未知 `404`，场馆未知 / 区间非法 `422`，未登记巡演时接单 `409`。

查询与列表：

```bash
curl -sS http://127.0.0.1:8080/bookings/show-main          # 含状态、清单、场次
curl -sS http://127.0.0.1:8080/bookings?venue=V2&status=booked
```

`GET /bookings/{id}`（别名 `/tour/bookings/{id}`、`.../status`、`.../manifest`）返回
`{"booking": {...}}`，其 `status` 为 `booked` / `picked_up` / `cancelled`，
`manifest` 在领用后为 `{"S1": "dev-01", ...}`。

### 9.4 取消

```bash
curl -sS -X POST http://127.0.0.1:8080/bookings/show-old/cancel
```

`200` 返回 `{"booking": {...}, "cancelled": true}`。只能取消未领用的接单；
已领用返回 `409`。取消释放设备承诺，之后的接单可以重新使用这些设备。

### 9.5 领用并开场

```bash
curl -sS -X POST http://127.0.0.1:8080/bookings/show-main/pickup \
  -H 'Content-Type: application/json' -d '{"session_id": "show-main"}'
```

`session_id` 可省略（生成 `sess_...`）；若显式给出且该放映场次已存在则 `409`。
嵌套路径 `/tour/bookings/{id}/pickup` 与 `/bookings/{id}/pickup` 等价。
首次领用返回 `201`：

```json
{
  "booking": {"booking_id": "show-main", "status": "picked_up", "...": "..."},
  "pickup": {
    "booking_id": "show-main",
    "session_id": "show-main",
    "venue_id": "V2",
    "start": 40, "end": 50,
    "screens": [
      {"screen_id": "S1", "device_id": "dev-01", "session_id": "show-main"},
      {"screen_id": "S2", "device_id": "dev-03", "session_id": "show-main"}
    ],
    "devices": {"S1": "dev-01", "S2": "dev-03"},
    "manifest": {"S1": "dev-01", "S2": "dev-03"}
  },
  "session_id": "show-main",
  "session": {"session_id": "show-main", "sheet_id": "main-a",
              "frame_count": 1, "clock_ms": 0, "...": "..."},
  "frame": {"frame_seq": 1, "reason": "open", "picture": {"...": "..."}},
  "screens": [...],
  "devices": {"S1": "dev-01", "S2": "dev-03"},
  "manifest": {"S1": "dev-01", "S2": "dev-03"},
  "created": true
}
```

顶层 `session_id` / `session` / `frame` / `manifest` 与 `pickup` 内字段等价，
方便直接取用。生成的场次就是普通放映场次，可继续用第 8 节的
`/sessions/{id}/clock/advance|jump`、`/sessions/{id}/switch/reserve`、
`/sessions/{id}/frames` 和确认接口；控台跳转或切提示单不会改变交接清单。
再次领用同一接单返回 `200`、`created:false`，交接清单、场次与开场帧与首次
完全一致。领用会重新求解全部未取消接单，选择的设备必须保持其余演出可安排；
无可行安排时 `409`，且不创建场次或首帧（与放映场次的创建在同一事务中）。

### 9.6 巡演调度的测试与验收

```bash
# 巡演领域与 HTTP 测试（real ThreadingHTTPServer、重启、并发）
PYTHONPATH=src python3 -m unittest tests.test_tour tests.test_tour_http -v

# 56 项端到端检查：真实服务子进程、登记固定、运输/同馆规则、换设备、
# 取消释放、领用开场与清单固定、直接开场不占设备、并发接单、重启保留
python3 scripts/tour_check.py --work-dir acceptance-run/tour
```

报告写入 `<work-dir>/tour-report.json`，日志为 `server-1.log` /
`server-2.log`。`scripts/verify.sh` 已纳入该检查。

## 10. 字幕版税分账（固定合同 / 整场出账 / 补差 / 付款对账）

在放映子系统之上新增财务子系统（`src/subtitle_archive/finance.py`，纯标准
库，状态写入同一个 SQLite 文件）。剧场与字幕版权方按一笔固定版税预算分账：
财务先为已有放映场次登记固定合同，再按控台实播时长与屏幕确认逐行计权、整场
出账，并通过模拟银行结果和退款到账凭证完成付款对账。领域规则与 HTTP 测试见
`tests/test_finance.py`（17 项）、`tests/test_finance_http.py`（5 项），真实
子进程端到端检查见 `scripts/finance_check.py`（55 项，含重启与并发）。

### 10.1 概念与不变量

- **固定合同**：每个放映场次至多登记一次，给出正整数「分」预算和字幕行到版权方
  的归属。归属用**已出版版号 + 行号**指定，服务解析为不可变行 UID 并附在档案的
  行身份上：该行在别的版本移动行号后仍归原版权方；删除后原样插回相同文字会生成
  新 UID，新行没有归属。同一行不能归给两家；未登记归属的行永远不分账。
- **实播时长**：只承认控台成功推进（advance）走过的毫秒。一次推进 `a→b` 计入
  半开区间 `[a,b)`；边界时刻换成新帧，未生成新帧时沿用此前画面。跳转
  （jump）与预约本身没有时长；跳转后再次推进经过同一位置，在新帧号下另计一次。
- **首次出账即锁定**：锁定当时已提交的放映进度（时钟、控制版号、帧号）。原放映
  可以继续操作，但之后走过的时长永远不进入这场账。之后可以重新出账，把锁定范围
  内**迟到的屏幕确认**计入；锁定范围本身永不改变。
- **确认与去重**：按场次、帧号和屏幕读取确认，只有已确认的屏幕才提供该帧字幕。
  同一毫秒内同一行出现在多块已确认屏幕上只记一次；不同的行分别计。版权方权重是
  其所有归属行被计入毫秒数之和（每行在其出现的每个帧段累计）。
- **整数分分配**：每次出账都按全部有效权重分**完整**预算：先取各方按比例份额的
  整数分（向下取整），剩余的分按余数从大到小、同余数按版权方编号字典序逐分补完。
  全场权重为零时预算暂不分配（账单保留，份额全为 0）。
- **账单不可变**：每份账单留存当次采用的画面快照、逐屏确认依据、各方权重、应得分
  和相对上一份账单的带符号差额（首份与零比较）。历史账单不会因补报、切单或档案
  更新而改变。
- **付款指令**：金额为正整数分，不得超过「最新应得 − 净实付 − 在途」后的正余额，
  开出即占用额度。模拟银行对整笔指令确认成功或失败，结果定下来后不能翻转；在途
  指令始终等待原银行结果，补差降低应得后迟到的成功仍按原金额记账。**净实付 =
  成功指令金额 − 已到账退款**；净实付超过最新应得时差额显示为应追回额，允许分次
  录入不超过当前应追回额的实际退款。任何在途款都不算已到账或已退回。可付与应追回
  最低均为零。
- **幂等与并发**：每个财务写操作带场次内 `request_id`；重发已成功的编号且业务内容
  相同则取回第一次的结果（响应头 `X-Idempotent-Replay: 1`），改了操作或参数返回
  `409`。出账、屏幕确认与资金操作在进程内串行锁 + `BEGIN IMMEDIATE` 事务下等价于
  某一顺序逐笔办完。所有状态在 SQLite 中，服务重启后接着办账并处理补报。

### 10.2 登记固定合同

```bash
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/royalty-contract \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "ctr-1",
    "budget_cents": 1000,
    "assignments": [
      {"owner_id": "A", "lines": [
        {"version": 1, "line": 1}, {"version": 1, "line": 2},
        {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
      {"owner_id": "B", "lines": [{"version": 1, "line": 5}]}
    ]
  }'
```

`assignments` 也接受 `{"A": [{"version":1,"line":2}], "B": [...]}` 映射形式；
`lines` 里可直接给整数行号（默认取当前最新版）或 `{"version","line"}` 对象，也支持
`start_line/end_line` 连续区间。响应 `201` 返回
`{"contract": {"session_id","play_id","budget_cents","owner_ids",
"ownership":[{"owner_id","version","line","line_uid","text"}],"lock":null},
"created":true}`，其中 `line_uid` 即归属所附着的不可变行身份。同内容重发返回
`200` 且 `created:false`；改动预算或归属、一行归两家、非正预算分别得到 `409/422`。

### 10.3 整场出账与补差

```bash
# 首次出账：锁定当前放映进度并按当时已收到的确认分完整预算
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/royalty-bills \
  -H 'Content-Type: application/json' -d '{"request_id": "bill-1"}'

# 屏幕补交迟到确认后重新出账（同一锁定范围，计入迟到确认）
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/royalty-bills \
  -H 'Content-Type: application/json' -d '{"request_id": "bill-2"}'
```

账单对象含 `bill_seq`、`budget_cents`、`allocated`、`total_weight`、`lock`
（锁定的控制版号/时钟/帧号）、按版权方排列的 `owners[].weight/share_cents/delta_cents`
以及汇总映射 `weights`、`shares_cents`、`deltas_cents`，和 `basis` 依据：

- `basis.segments`：逐帧还原的半开毫秒段 `[{start_ms,end_ms,frame_seq}]`；
- `basis.frames`：锁定范围内每一帧的 `active_ms`、逐屏 `confirmations`、
  `confirmed_screens`、完整 `picture` 快照和该帧实际计数的 `counted_line_uids`；
- `basis.lines`：每条归属行的 `counted_ms` 与所属版权方。

### 10.4 付款指令、模拟银行结果与退款凭证

```bash
# 开出一笔付款指令（金额不超过当前正余额；可带 instruction_id）
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/payments \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"pay-1","owner_id":"A","amount_cents":800,
       "instruction_id":"pay-1"}'

# 录入模拟银行的整笔结果（succeeded / failed），定案后不可翻转
curl -sS -X POST \
  http://127.0.0.1:8080/sessions/show-2026-0101/payments/pay-1/bank-result \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"bk-1","result":"succeeded","bank_reference":"BNK-0001"}'

# 录入退款到账凭证（分次，每次不超过当前应追回额）
curl -sS -X POST http://127.0.0.1:8080/sessions/show-2026-0101/refunds \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"ref-1","owner_id":"A","amount_cents":60,
       "refund_id":"ref-1","reference":"VOUCHER-1"}'
```

写响应都附带该版权方的最新 `owner_totals`：`entitlement_cents`（最新应得）、
`in_flight_cents`（在途）、`succeeded_cents`、`refunded_cents`、`net_paid_cents`
（净实付）、`payable_cents`（可付，最低 0）、`recoverable_cents`（应追回，最低 0）。

### 10.5 重开账单、查看指令与付款对账

```bash
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/royalty-contract
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/royalty-bills
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/royalty-bills/2
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/payments
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/payments/pay-1
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/refunds
curl -sS http://127.0.0.1:8080/sessions/show-2026-0101/reconciliation
```

`reconciliation` 返回预算、锁定信息、账单摘要，以及每家版权方当前的应得、在途、
成功实付、已退款、净实付、可付、应追回，并列出全部指令与退款凭证。所有财务接口也
支持统一前缀 `/finance/sessions/{id}/...` 和常用别名（`bills`、`contract`、
`payment-instructions`、`refund-vouchers` 等）。

### 10.6 财务功能的测试与验收

```bash
# 财务领域 + 真实 HTTP 测试
PYTHONPATH=src python3 -m unittest tests.test_finance tests.test_finance_http -v

# 55 项端到端检查：真实服务子进程、合同固定、半开时长与逐屏确认、首次锁定与
# 迟到补差、整数分分配、在途占用、不可逆银行结果、迟到成功按原额记账、
# 应追回与分次退款、幂等冲突、同库重启续办
python3 scripts/finance_check.py --work-dir acceptance-run/finance
```

报告写入 `<work-dir>/finance-report.json`，日志为 `server-1.log` /
`server-2.log`。`scripts/verify.sh` 已纳入该检查。

## 生成验收数据

生成 2,000 行快速数据：

```bash
python3 scripts/generate_acceptance_data.py \
  --output-dir acceptance-data/small --lines 2000
```

生成百万行数据：

```bash
python3 scripts/generate_acceptance_data.py \
  --output-dir acceptance-data/million --lines 1000000
```

输出包括：

- `corpus.txt`：确定性字幕；
- `expected.json` / `corpus.txt.expected.json`：锚点行、稀有词行、引文映射和预期行号；
- `insert_line.txt`、`reinsert_line.txt`。

百万行数据的关键场景（`--lines 1000000`）：

- 每行都包含公共词 `演出`，因此该词有百万个行命中；
- 稀有词 `星尘琥珀` 只在 v1 第 `777777` 行；
- 常见字幕在 v1 第 `100` 行，包含可核对词 `晚安`；
- 在第 100 行前插入 `插入提示 请安静 入场`：v2 中插入行位于第 100，原常见字幕变为 101，原第 500000 行变为 500001，稀有行变为 777778；
- v3 把 v2 第 101 行的常见字幕删除并以完全相同文字替换：v3 第 101 行仍显示该原文且可由 `晚安` 查到，但 v1/v2 对该常见行的旧引文均判定 `line_occurrence_removed`，因为新行是新的 UID；
- v4 再把 v2 第 100 行的插入行删除并原样替换：v4 第 100 行可由 `请安静` 新查到，而 v2 第 100 行旧引文失效；
- v1–v4 旧正文、旧分页和原引文仍可访问；无关的 v1 第 500000 行引文在 v4 仍映射到第 500001 行。

验收脚本还单独用一个 100 行小库执行 `SIGKILL` 恢复测试：在 correction 已暂存但未发布时杀死服务，重启后只有 v1，旧版分页正常，暂存 correction 可继续发布为 v2。

## 运行完整验收

一键运行单元测试和快速端到端验收：

```bash
scripts/verify.sh
```

运行单元测试：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

其中 `tests/test_projection.py`（30 项领域/并发/持久化测试）与
`tests/test_projection_http.py`（5 项真实 HTTP 测试）覆盖放映功能的全部规则。

快速放映端到端检查（真实 HTTP 子进程、72 项断言、含重启与并发）：

```bash
python3 scripts/projection_check.py --work-dir acceptance-run/projection
```

快速端到端（2,000 行，含真实 HTTP 子进程和 SIGKILL 恢复）：

```bash
python3 scripts/acceptance_check.py \
  --lines 2000 \
  --work-dir acceptance-run/small
```

百万行性能与完整场景：

```bash
python3 scripts/acceptance_check.py \
  --million \
  --work-dir acceptance-run/million
```

最近一次在本环境的百万行验收结果为 `43/43 passed`，总耗时约 65 秒（含百万行生成、导入、两轮 HTTP 服务、四个版本的场景和崩溃恢复）。完整输出与计数报告保存在：

- `docs/evidence/million-acceptance.log`
- `docs/evidence/million-acceptance-report.json`

关键计数：

```text
rare query:
  index_reads=1 body_reads=1 metadata_reads=2 total_records=4

insert stage+publish:
  metadata_reads=8 index_writes=3 body_writes=1 metadata_writes=8
  total_records=20
```

验收脚本还会写入 `acceptance-run/million/acceptance-report.json` 和各服务日志 `server-*.log`。

## 设计说明

### 为什么移动行号不需要重写百万索引

初始导入生成一个不可变 `import` 行块，每行有 `block_id:local_line` UID，posting 按 `(block_id, normalized_token, local_line)` 存储。每个版本保存有序 `layout_chunks`：

```text
version line number -> chunk -> block + local line range
```

插入/替换发布时，只把旧布局在编辑边界切成前缀/后缀 chunk，复用旧 block 的局部范围；新行写入一个小的 replacement block，并增加一个新 chunk。后续版本用行号区间定位 chunk，再映射到 block 内坐标。检索按版本布局顺序做键集分页，因此一次稀有词首页只读取少量 chunk、posting 和正文记录。

### 同版一致性

检索在一个 SQLite 读事务中读取 version、layout、posting 和 line；所有已发布版本及其布局/行块均不可变，发布只插入新版本和新布局。旧版分页不会被后续发布改写。

### 崩溃恢复

- 初始导入和每次发布都是事务；
- correction 先以 `staged` 提交，发布时在 `BEGIN IMMEDIATE` 中原子写入新版本及所有布局/索引变更；
- 进程在 staging 后、publish 提交前被杀死时，SQLite 回滚未完成事务，重新打开数据库后 `plays.current_version` 仍指向上一个完整版本；
- 已暂存 correction 保留，恢复后可以继续发布；
- 验收脚本用 `SIGKILL` 验证这一路径。

## 数据文件与部署

默认数据库路径是当前目录下的 `data/subtitle_archive.db`，可用 `--db` 或环境变量 `SUBTITLE_DB` 覆盖。数据库是单个 SQLite 文件（使用 rollback journal、`synchronous=FULL`）。服务默认绑定 `127.0.0.1`；如需对外提供，请放在反向代理之后并按需增加认证/限流。

本项目没有第三方依赖，Python 标准库版本为 3.10+（开发验证环境为 Python 3.11 + SQLite 3.40）。
