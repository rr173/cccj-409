# 剧场字幕档案（Subtitle Archive）

一个仅使用 Python 标准库的小型 HTTP 服务，用于保存按行排列的剧场字幕、发布不可变版本、按 Unicode 词检索，并把旧版引文迁移到新版。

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
  server.py            # 标准库 ThreadingHTTPServer JSON API
  cli.py               # serve / import-file
  acceptance_data.py   # 确定性验收数据生成
scripts/
  generate_acceptance_data.py
  acceptance_check.py  # 端到端验收、百万行性能计数、SIGKILL 恢复
tests/test_archive.py  # 单元测试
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
