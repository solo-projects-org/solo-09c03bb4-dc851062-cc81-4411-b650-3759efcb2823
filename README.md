# 老试台复核接口（FastAPI + SQLite + Docker Compose）

老试台每轮只保留两类数据：**本轮接入的电表号**和**本轮未应答台数**。
本服务把这些轮次报告变成质检员可直接使用的判定：对每只表，只有当它在
**所有符合各轮计数的状态组合中**应答状态都一致时，才确认「应答」或
「未应答」；状态随可行情形变化的表一律列为「待单测」。

- 技术栈：Python 3.11+ / FastAPI / Pydantic v2 / SQLite（WAL）/ Uvicorn
- 部署：Dockerfile + Docker Compose（数据卷 `./data`）
- 自测：`tests/service_check.py`（服务层 73 项）、`tests/self_test.py`（真实 HTTP 67/65 项，取决于演示延迟配置）、`scripts/demo.sh`（补报/换报/退回剧本）、`scripts/demo_fastpath.sh`（重复合测单/交错换报提速剧本）
- **v1.1 提速**：相同（接入表集合, 未应答台数）的报告分别留档、判定只算一条约束；
  约束集合未变的提交直接沿用/复用判定，不再全批重枚举（见 2.4 节）

---

## 1. 判定模型（与需求逐条对应）

1. 建批时给定 **至多 20 个表号**，构成该批的表全集；表号去重、去空白、限长。
2. 每轮报告包含：轮次号 `round_no`、接入表号列表 `connected_meter_ids`、
   未应答台数 `non_response_count`（约束 `0 ≤ count ≤ 接入表数`，且接入表
   必须属于本批清单）。
3. **同一只表在各轮的应答状态视为不变**：每只表只有一个全局二值状态。
   用位掩码 `x` 表示「未应答表集合」（第 i 位 = 1 表示第 i 只表未应答），
   一轮的计数约束即：

   ```
   popcount(x & connected_mask) == non_response_count
   ```

4. 枚举全部 `2^m`（`m ≤ 20`，最多 1,048,576 个组合）满足所有轮次约束的
   状态，对每只表统计它在可行解中出现过的取值：

   | 所有可行情形中的表现 | 判定 | API 状态码 | 中文标签 |
   |---|---|---|---|
   | 始终应答（从未出现在未应答集合） | 确认应答 | `responded` | 应答 |
   | 始终未应答（从未出现在应答集合） | 确认未应答 | `non_responded` | 未应答 |
   | 两种取值都出现过 | 待单测 | `pending_single_test` | 待单测 |
   | 没有任何可行组合 | 提交无解，整笔退回 | HTTP 409 `NO_SOLUTION` | — |

   建批后尚无轮次约束时，所有表天然两可，第 1 版判定全部为「待单测」。
   从未在任何一轮接入的表同样永远是「待单测」。

**演绎示例（`scripts/demo.sh` 的剧本，5 只表）：**

| 步骤 | 报告 | 可行情形数 | 判定结果 |
|---|---|---:|---|
| 建批 | — | 32 | 5 只全待单测（v1） |
| 补报 R1 | 接入 001/002/003，未应答 1 | 12 | 5 只全待单测（v2） |
| 补报 R2 | 接入 001/002，未应答 1 | 8 | **DDB-003 确认应答**，其余待单测（v3） |
| 换报 R2 | 同号改为接入 001，未应答 0 | 8 | **DDB-001 确认应答**；坏表在 002/003 之间，二者待单测（v4） |
| 补报 R3 | 接入 002，未应答 1 | 4 | 001 应答、**002 未应答**、**003 应答**；004/005 待单测（v5） |
| 退回 R4 | 接入 001/002，未应答 2 | 0 | 409 `NO_SOLUTION`，R4 不写入，判定仍是 v5 |

---

## 2. 做成的功能

### 2.1 批次与报告

- `POST /api/batches`：建批，表号 1–20 个，重复/空/超长返回 422；建批即
  生成第 1 版判定快照。
- `GET /api/batches`：批次列表（表数、轮数、当前版本、判定汇总）。
- `GET /api/batches/{id}`：批次详情，含全部已生效轮次与最近判定。
- `POST /api/batches/{id}/rounds`：**按轮补报或换报**——`round_no` 不存在
  即为补报（响应 `action="added"`），已存在即为换报（`action="replaced"`），
  同号覆盖旧报告并保留变更流水。
- `GET /api/batches/{id}/rounds`：当前有效轮次（按轮号排序）。
- `GET /api/batches/{id}/rounds/history`：轮次变更流水
  （`added` / `replaced` / `deleted`，带关联判定版本与时间戳）。
- `DELETE /api/batches/{id}/rounds/{round_no}`：删除一轮并原子重算。
- `POST /api/batches/{id}/recompute`：按当前全部有效报告重新复核并发布新版本。

### 2.2 判定与查询

- 每次成功提交返回本次判定（每只表的状态码、中文标签、两种取值是否可能、
  判定理由、可行情形总数、三态汇总），并带 `solve_mode`
  （`enumerated` / `reused_current` / `reused_cached`，见 2.4）、
  `constraint_count`（去重后约束条数）与 `round_count`（生效轮次数）。
- `GET /health` 返回 `solve_enumerations`：本进程实际执行全枚举的累计次数，
  复用路径不计入，用于核对求解次数；另返回 `solve_delay_ms`
  （`REVIEW_SOLVE_DELAY_MS`，演示/确定性并发测试用的人工枚举延迟，默认 0）。
- `GET /api/batches/{id}/judgments`：**直接取最近生效的判定版本**；
  加 `?version=N` 可查历史版本，响应含 `is_current`。
- `GET /api/batches/{id}/judgment-versions`：版本链
  （建批 / 轮次提交 / 重算 / 删除轮次，含触发轮号与可行情形数）。
- 交互式文档：启动后访问 `http://localhost:8000/docs`（Swagger UI）。

### 2.3 一致性、事务与并发（本任务的关键约束）

- **新报告和判定一起生效**：一次提交在单个 SQLite 事务内完成
  `round_reports`  upsert + `round_report_history` 流水 + 新
  `judgment_versions` + 全部 `judgments` 行 + 推进 `batches.current_version`
  指针，随后 `COMMIT`。读者在 WAL 下要么看到旧版本、要么看到完整新版本。
- **无解退回**：锁外先基于「当前已生效轮次 + 本笔提交」精确求解；发布事务内
  用版本守卫确认期间无并发变更后才落库；若合并约束无解，`ROLLBACK` 并返回
  `409 NO_SOLUTION`（含矛盾轮号、提案内容、已生效轮号清单），已生效报告与
  判定原样保留。
- **保存失败退回**：任何 SQL 异常都触发事务回滚并向上抛出（HTTP 映射为
  `500 SAVE_FAILED`），本笔提交不留报告、流水、版本痕迹。已用触发器制造
  `judgments` 插入失败的方式实测验证（见第 7 节）。
- **重算期间别轮可先完成换报、查询取最近判定**：耗时的枚举求解在写事务
  之外完成，不持有 SQLite 写锁；发布时 `BEGIN IMMEDIATE` + 乐观版本号守卫，
  若期间同批其他轮次已提交（`current_version` 变化），则放弃陈旧结果、基于
  最新报告重新求解后重试（最多 8 次）。查询永远读 `current_version` 指向的
  已提交快照。确定性并发交错测试证明了「A 重算中 → B 先提交 v2 → 期间查询
  读到 v2 → A 重试发布 v3 且最终判定与全部报告一致」。
- SQLite 启用 `WAL`、`busy_timeout=8000`、外键约束；每个请求使用独立连接。

### 2.4 重复约束去重与求解复用（v1.1 提速）

判定结果只取决于**去重后的约束集合**（约束 =（接入表集合, 未应答台数），
与轮号、备注、提交顺序无关；接入 0 台且计数 0 的恒真约束不计）。
同组电表的未应答台数已经报过、再交一份相同的合测单时，不再重枚举全批。
补报 / 换报 / 删报按以下顺序决策（回执的 `solve_mode` 字段可见）：

| 情形 | `solve_mode` | 行为 |
|---|---|---|
| 合并后约束集合 == 现行已生效集合 | `reused_current` | 沿用现行判定：复制当前版本内容发布新版本，不枚举 |
| 合并后约束集合 == 本笔已求解的集合 | `reused_cached` | 复用本笔求解结果：即使别笔提交已改变现行约束（只改了流水），也不再枚举 |
| 其余情况 | `enumerated` | 锁外重新全枚举（同批其他提交仍可先生效） |

配套约定：

- **分别留档**：内容相同的报告仍各自写入 `round_reports` 与流水
  （`round_report_history`），只是判定时只算一条约束
  （回执 `constraint_count` 为去重后的约束条数，`round_count` 为生效轮次数）。
- **计入最新生效轮次**：发布时版本号在实际入库事务内推进
  （`new_version = 当前最新生效版本 + 1`），流水与回执记录该版本。
- **操作类型按实际入库时判定**：`added` / `replaced` 在写事务内用
  `SELECT` 按当时轮次状态确定，回执与流水一致（版本守卫保证读时与入库时
  状态一致；不一致则放弃重试）。
- **可核对求解次数**：`GET /health` 返回 `solve_enumerations`（本进程实际
  执行全枚举的累计次数），复用路径不计入；`solver.enumeration_count()`
  供服务层测试直接断言。
- **交错场景可确定性复现**：环境变量 `REVIEW_SOLVE_DELAY_MS`（默认 0）
  在轮次提交/删除/重算的全枚举求解前插入人工延迟（睡眠期间释放 GIL），
  把枚举窗口拉长，便于演示「枚举期间别笔提交先生效、本笔重试复用求解」；
  `GET /health` 的 `solve_delay_ms` 可读取当前配置。`docker-compose.yml`
  演示环境已配 300ms，生产可改为 0 或删除。`demo_fastpath.sh` 与
  `self_test.py` 会在延迟 >= 200ms 时按严格模式核对 `reused_cached`
  与精确枚举次数，否则按尽力而为模式核对。
- 人工复核入口 `POST /recompute` 语义不变：始终重新枚举
  （`solve_mode="enumerated"`）。
- 无解或写入失败的退回语义不变：继续用最近生效的报告和判定。

### 2.5 部署与试跑

- `Dockerfile`（`python:3.12-slim`，非 root 友好的健康检查）+
  `docker-compose.yml`（端口 `8000:8000`，`./data:/data` 持久化数据库，
  `restart: unless-stopped`，健康检查）。
- `scripts/demo.sh`：一键试跑建批 → 补报 → 换报 → 补报 → **矛盾提交退回**
  → 核对旧判定不变，全程打印 HTTP 状态与判定表，结尾带断言。
- `scripts/demo_fastpath.sh`：一键试跑**重复合测单 → 跨轮相同约束 →
  交错换报（慢枚举期间重复约束先生效、本笔复用求解）→
  矛盾退回 → 删报提速**，逐步核对 `/health` 枚举计数，全程带断言。
- `scripts/selfcheck.sh`：依次跑服务层测试与（服务在运行时的）HTTP 端到端测试。
- `scripts/run_local.sh`：无 Docker 时的本地启动脚本（自动使用工作区内
  `/.pydeps` 或系统已装依赖）。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── config.py          # 路径、上限、重试次数等配置（REVIEW_DB_PATH 可覆盖）
│   ├── db.py              # SQLite 连接/WAL/建表 schema
│   ├── solver.py          # 位掩码枚举求解器与三态判定
│   ├── schemas.py         # Pydantic 请求模型与入参校验
│   ├── service.py         # 业务逻辑、原子事务、乐观并发重试、版本化判定
│   └── main.py            # FastAPI 路由、异常映射、CORS、lifespan 建表
├── scripts/
│   ├── demo.sh            # 可试跑的补报/换报/退回剧本（curl）
│   ├── demo_fastpath.sh   # 可试跑的重复合测单/交错换报/删报提速剧本（curl）
│   ├── pretty.py          # demo 脚本使用的 JSON 取值/判定表打印工具（标准库）
│   ├── run_local.sh       # 本地 uvicorn 启动
│   └── selfcheck.sh       # 一键自测入口
├── tests/
│   ├── service_check.py   # 服务层：演绎/退回/并发交错/去重提速/交错复用（73 项）
│   └── self_test.py       # HTTP 端到端：校验/剧本/版本/并发突发/提速计数（67/65 项）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt       # 锁定实测版本
├── .dockerignore
├── .gitignore
└── README.md
```

运行期数据默认在 `./data/review.db`（Compose 中为容器内 `/data/review.db`，
绑定挂载到宿主机 `./data`）。

---

## 4. 快速开始

### 4.1 Docker Compose（推荐交付方式）

```bash
cd /workspace
docker compose up -d --build      # 构建并启动；首次会拉 python:3.12-slim 并装依赖
docker compose ps                 # 健康状态应为 healthy
curl http://127.0.0.1:8000/health
bash scripts/demo.sh              # 试跑补报/换报/退回（需要宿主机有 python3）
bash scripts/demo_fastpath.sh     # 试跑重复合测单/交错换报提速并核对枚举计数
docker compose logs -f            # 看服务日志
docker compose down               # 停止；数据保留在 ./data
```

自定义端口或地址：`BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh`。
Compose 演示环境已在 `docker-compose.yml` 配置 `REVIEW_SOLVE_DELAY_MS=300`
（全枚举前的人工延迟），用于确定性演示交错换报；生产部署可改为 `"0"` 或删除。

### 4.2 本地直接运行（无 Docker）

要求 Python 3.11+：

```bash
cd /workspace
python3 -m pip install -r requirements.txt
./scripts/run_local.sh            # 默认 127.0.0.1:8000，DB 在 ./data/review.db
# 或：REVIEW_DB_PATH=/tmp/review.db PYTHONPATH=.pydeps python3 -m uvicorn app.main:app --port 8000
# 确定性演示交错换报（全枚举前加 300ms 人工延迟）：
#   REVIEW_SOLVE_DELAY_MS=300 ./scripts/run_local.sh
```

本沙箱在 `/workspace/.pydeps` 内已用 `pip --target` 安装好锁定依赖
（fastapi 0.165.0 / uvicorn 0.55.0 / pydantic 2.14.4，Python 3.11），
`run_local.sh` 会自动把它加入 `PYTHONPATH`。该目录已被 `.gitignore` 与
`.dockerignore` 排除，不影响镜像构建。

---

## 5. 可试跑的 API 请求（补报与退回）

完整带断言的剧本见 `scripts/demo.sh`（可直接 `bash scripts/demo.sh`）。
核心请求如下：

```bash
BASE=http://127.0.0.1:8000/api

# 1) 建批（至多 20 个表号）
curl -X POST "$BASE/batches" -H 'Content-Type: application/json' -d '{
  "name": "试跑示例批",
  "meter_ids": ["DDB-001","DDB-002","DDB-003","DDB-004","DDB-005"]
}'
# -> 201，记下返回的 id（下文用 $BID）

# 2) 补报第 1 轮：接入 001/002/003，未应答 1 台
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 1,
  "connected_meter_ids": ["DDB-001","DDB-002","DDB-003"],
  "non_response_count": 1
}'

# 3) 补报第 2 轮
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 2,
  "connected_meter_ids": ["DDB-001","DDB-002"],
  "non_response_count": 1
}'

# 4) 换报第 2 轮（round_no 相同即覆盖；action 变为 replaced）
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 2,
  "connected_meter_ids": ["DDB-001"],
  "non_response_count": 0,
  "note": "第二轮换报"
}'

# 5) 补报第 3 轮：DDB-002 未应答，全部可确认表落定
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 3,
  "connected_meter_ids": ["DDB-002"],
  "non_response_count": 1
}'

# 6) 退回演示：与已生效的 R2([DDB-001],0) 矛盾 -> 409 NO_SOLUTION，提交不生效
curl -i -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 4,
  "connected_meter_ids": ["DDB-001","DDB-002"],
  "non_response_count": 2
}'
# HTTP/1.1 409 Conflict
# {"detail":{"code":"NO_SOLUTION", "message":"第 4 轮……合起来无解；本笔提交已退回……", ...}}

# 7) 核对：轮次仍是 1/2/3，判定仍是退回前的 v5
curl "$BASE/batches/$BID/rounds"
curl "$BASE/batches/$BID/judgments"
curl "$BASE/batches/$BID/judgment-versions"
curl "$BASE/batches/$BID/rounds/history"
```

错误约定：422 入参校验失败（Pydantic 或服务端语义校验）；404 批次/版本/
轮次不存在；409 `NO_SOLUTION` 无解退回；503 `CONCURRENT_CONFLICT` 极端并发
重试耗尽（可重试）；500 `SAVE_FAILED` 保存失败（事务已回滚）。

### 5.1 重复合测单与交错换报（v1.1 提速）

完整带断言的剧本见 `scripts/demo_fastpath.sh`（可直接
`bash scripts/demo_fastpath.sh`）。核心请求如下（沿用上文 $BID，剧本内为
20 表批次；提交回执均带 `solve_mode` / `constraint_count` / `round_count`）：

```bash
# 8) 重复合测单：同轮次、同接入集合、同未应答台数再交一份
#    -> action=replaced, solve_mode=reused_current，枚举计数不变
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 1,
  "connected_meter_ids": ["DDB-001","DDB-002","DDB-003"],
  "non_response_count": 1,
  "note": "重复合测单"
}'

# 9) 跨轮相同约束：另一轮号、相同（接入集合, 台数）
#    -> action=added，分别留档；solve_mode=reused_current，constraint_count 不变
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 5,
  "connected_meter_ids": ["DDB-003","DDB-002","DDB-001"],
  "non_response_count": 1,
  "note": "与第 1 轮同约束的另一组合测单"
}'

# 10) 交错换报：A 提交新约束（枚举耗时长）期间，B 提交重复约束先入库生效；
#     A 重试时合并约束集合与本笔已求解集合相同 -> solve_mode=reused_cached。
#     确定性复现需服务器配置 REVIEW_SOLVE_DELAY_MS>=200（compose 演示环境已配）；
#     完整编排与计数断言见 scripts/demo_fastpath.sh 第 5 节。
( curl -sS -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' \
    -d '{"round_no": 6, "connected_meter_ids": ["DDB-004"], "non_response_count": 1}' &
  sleep 0.05
  curl -sS -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' \
    -d '{"round_no": 7, "connected_meter_ids": ["DDB-001","DDB-002","DDB-003"], "non_response_count": 1}'
  wait )

# 11) 删报提速：删除的轮次若约束仍由别轮保留 -> solve_mode=reused_current
curl -X DELETE "$BASE/batches/$BID/rounds/5"

# 12) 核对求解次数：复用路径不计入；进程重启后归零
curl "http://127.0.0.1:8000/health"   # -> {"solve_enumerations": N, ...}
```

---

## 6. 数据库模型（SQLite）

- `batches`：`id`、`name`、`meter_ids`（JSON 数组，保序）、时间戳、
  `current_version`（最近生效判定版本指针）。
- `round_reports`：`(batch_id, round_no)` 复合主键，当前有效轮次报告
  （`connected_meter_ids` JSON、`non_response_count`、`note`、时间戳）。
- `round_report_history`：每笔补报/换报/删除的流水，含 `action` 与当时发布的
  判定版本号。
- `judgment_versions`：`(batch_id, version)` 主键，触发类型
  （`batch_created`/`round_submit`/`recompute`/`round_delete`）、触发轮号、
  可行情形数、时间。
- `judgments`：`(batch_id, version, meter_id)` 主键，每版每表一行：
  `status`、`possible_responded`、`possible_non_responded`、理由；
  外键级联删除。

每次成功提交产生一个**不可变的新版本判定快照**，批次指针原子前移；查询默认
读指针版本，因此「查询直接取最近生效的判定」且历史可追溯。

---

## 7. 自测与实测结果（本环境真实执行）

> 执行环境：Linux 沙箱，Python 3.11.2；依赖按 `requirements.txt` 锁定版本
> 安装（fastapi 0.165.0、uvicorn 0.55.0、pydantic 2.14.4）。服务以 uvicorn
> 在 `127.0.0.1:8000` 实跑（两种配置：`REVIEW_SOLVE_DELAY_MS=300` 的演示
> 模式与默认 0 的生产模式），数据库为全新临时 SQLite 及沿用旧卷的重启验证。
> 以下均为本轮交付前的实际输出。

### 7.1 自动化测试

| 套件 | 命令 | 结果 |
|---|---|---|
| 服务层测试 | `python3 tests/service_check.py` | **PASS=73 FAIL=0**，退出码 0 |
| HTTP 端到端（演示模式，延迟 300ms） | `REVIEW_SOLVE_DELAY_MS=300` 启动后 `python3 tests/self_test.py` | **PASS=67 FAIL=0**，退出码 0（连续 4 次全过） |
| HTTP 端到端（生产模式，延迟 0） | `python3 tests/self_test.py` | **PASS=65 FAIL=0**，退出码 0（交错改按尽力而为核对） |
| 一键自检 | `bash scripts/selfcheck.sh` | 退出码 0（服务层 + HTTP 依次通过） |
| 试跑剧本 | `bash scripts/demo.sh` | 退出码 0，所有内置断言 `[OK]` |
| 提速剧本（演示模式） | `bash scripts/demo_fastpath.sh` | 退出码 0，24 项 `[OK]`（含枚举计数逐项核对） |
| 提速剧本（生产模式） | `bash scripts/demo_fastpath.sh` | 退出码 0，交错节自动降级为尽力而为核对 |
| 语法检查 | `python3 -m py_compile app/*.py tests/*.py scripts/pretty.py`、`bash -n scripts/*.sh` | 全部通过 |
| Compose 配置校验 | PyYAML 解析 + 结构断言（端口/卷/环境变量/健康检查/restart） | 全部 PASS（新增 `REVIEW_SOLVE_DELAY_MS=300` 演示配置） |

`service_check.py` 在原有 31 项（求解器演绎、无解退回、保存失败退回、
确定性并发交错）之外新增两节 42 项：

- **[5] 重复约束去重与求解复用提速（补报/换报/删报）**：重复合测单
  （同轮同内容）→ `replaced + reused_current` 且枚举计数不变、判定内容
  与上一版一致；跨轮相同约束 → `added + reused_current` 且
  `constraint_count=1`、两份报告分别留档；换报/删报在约束集合不变时
  均 `reused_current`，约束集合变化时均 `enumerated` 且计数精确 +1；
  流水完整留档（3 added / 3 replaced / 3 deleted）。
- **[6] 交错换报复用**：用一次性延迟求解器构造确定性交错——A 锁外求解
  期间 B（与现行约束相同的重复约束）先提交生效；断言 B 为
  `reused_current`、B 生效时枚举计数未动、A 重试后 `reused_cached`、
  A 全程只枚举 1 次、A 的版本紧随 B、最终判定与独立求解一致、
  流水按实际入库顺序记录 R1/R3(B)/R2(A)。

`self_test.py` 在原有 42 项之外新增 **[4] 重复合测单提速 + 交错换报复用
（HTTP，核对求解次数）**：建批/新约束各计 1 次枚举；重复合测单与跨轮相同
约束均 `reused_current` 且计数不变；交错场景在 `REVIEW_SOLVE_DELAY_MS=300`
下确定性复现——B（重复约束）在 A 枚举期间先生效 `reused_current`，A 重试
`reused_cached`，**交错全程枚举恰好 +1（仅 A 的首轮求解）**，A 版本紧随 B；
删报（约束仍由别轮保留）`reused_current`；矛盾提交 409 且为判定无解
只需 1 次枚举、退回后判定不变。延迟为 0 时交错节自动降级为尽力而为
（A 可能先提交，65 项版本），其余断言不变。

并发突发（原有 6 笔同约束并发）因复用提速从约 3.67s 降至 **1.2–1.6s**：
首笔提交枚举后，其余 5 笔重试均命中 `reused_current` 不再枚举，
版本仍严格唯一（2..7），最终判定与独立求解一致。

服务运行日志中 `Traceback/error/exception` 计数为 0（409 为预期业务响应）。

### 7.2 demo_fastpath.sh 实测关键输出（演示模式，末次运行 exit=0）

- 建批 20 表计 1 次枚举；R1 新约束 `enumerated`（计数 +1）。
- R1 重复合测单：`replaced + reused_current`，枚举计数不变，仍发布新版本。
- R2 跨轮相同约束：`added + reused_current`，`constraint_count=1`，R1/R2 分别留档。
- 交错换报（R3 新约束慢枚举，R4 重复约束窗口内提交）：
  R4 `reused_current` 先生效（v5），R3 `reused_cached` 紧随（v6），
  **交错全程枚举恰好 +1（仅 R3 首轮求解）**；
  版本链 `(5,round_submit,4) → (6,round_submit,3)` 与流水
  `(4,added,v5) → (3,added,v6)` 证明操作按实际入库轮次记录。
- 矛盾 R5（同接入集合计数 0 vs 1）：`409 NO_SOLUTION`，判定无解只计 1 次
  枚举，退回后判定版本不变。
- 删 R2（约束仍由 R1 保留）：`deleted + reused_current`，计数不变。
- 最终：轮次 `[1,3,4]` 分别留档，判定 v7 与独立求解一致；
  全程枚举计数 4（建批 1 + R1 新约束 1 + R3 首轮 1 + R5 无解判定 1）。

### 7.3 demo.sh 实测关键输出（干净库，末次运行 exit=0）

- 建批 `HTTP 201`；R1/R2补报/换报/R3 均 `HTTP 200`；矛盾 R4 `HTTP 409`。
- 各版可行情形数与判定汇总：v2（R1）12 情形全待单测；v3（R2 补）8 情形
  DDB-003 应答；v4（R2 换）8 情形 DDB-001 应答、DDB-003 转待单测；
  v5（R3 补）4 情形 001 应答、002 未应答、003 应答、004/005 待单测。
- 退回后 `GET /judgments` 仍为 `v5`、内容与退回前一致；轮次仍为
  `[(1,[001,002,003],1), (2,[001],0), (3,[002],1)]`。

### 7.4 沿用现有 SQLite 数据卷（重启验证）

schema 本轮未做任何变更，旧卷直接可用。实测：服务在含历史数据的
`/tmp/review-test.db` 上重启后，批次/轮次/判定原样可读；对旧批再交一份
重复合测单返回 `replaced + reused_current`（v6），新进程枚举计数保持 0。

### 7.5 性能观感

- 单次全枚举（20 表、2 条约束、2^20 掩码）在本机约 **0.13s**；
  约束集合未变的提交为毫秒级（只读现行版本并复制快照）。
- 6 笔同约束并发突发墙钟 **1.20s**（复用前 3.67s），期间查询不受阻塞。
- 最坏情况（20 表全新约束）仍是 2^20 精确枚举，单请求亚秒级。

---

## 8. 需求对照

| 需求 | 实现位置 | 实测 |
|---|---|---|
| FastAPI 复核接口 | `app/main.py`（10 个路径模板 / 11 个方法） | `/docs` 200，67 项 HTTP 断言 |
| SQLite 保存报告和判定 | `app/db.py`、`app/service.py` 五张表 + WAL | 全新库自动建表；**旧卷重启后数据原样可用** |
| 建批至多 20 个表号 | `schemas.BatchCreate` + `service.normalize_meter_ids` | 21 表 422、重复/空 422 |
| 同表各轮状态不变 | `solver.py` 全局二值位掩码 + 跨轮约束合取 | 演绎剧本与独立求解比对一致 |
| 按轮补报 / 换报 | `POST .../rounds` 按 `(batch_id, round_no)` upsert，`action` 区分 | demo 中 added→replaced 断言通过 |
| 所有符合计数情形下一致才确认，否则待单测 | 枚举全部可行解 + 位并集分类 | 三态断言、历史版本断言 |
| **相同（接入集合, 台数）分别留档、判定只算一条约束** | `solver.build_constraints` 去重 + `service.constraint_signature` | `constraint_count=1` 断言；R1/R2 相同报告均留档 |
| **约束集合同现行 → 沿用现行判定** | `submit_round`/`delete_round` 的 `reused_current` 分支 | 重复合测单/跨轮重复/删重复约束均 0 枚举 |
| **同本笔已求解集合 → 复用本笔结果（别笔改现行也算）** | 重试循环内 `solved_sig` 缓存的 `reused_cached` 分支 | 服务层确定性交错 + HTTP 延迟窗口交错均断言通过 |
| **其余情况重算；枚举期间别笔可先生效** | 锁外求解 + `BEGIN IMMEDIATE` 版本守卫重试 | 6 并发突发 + 交错测试 |
| **回执/流水按实际入库时记录操作类型，报告+流水+判定一起生效** | 写事务内 `SELECT` 判定 added/replaced + 单事务提交 | 流水 `(4,added,v5)→(3,added,v6)` 按入库顺序 |
| **无解/写入失败沿用最近生效报告和判定** | 求解不可行或 SQL 异常 → ROLLBACK → 409/500 | demo R4、触发器注入失败实测 |
| **可核对求解次数** | `solver.enumeration_count()` + `/health.solve_enumerations` + 回执 `solve_mode` | 交错全程恰好 +1 等逐项计数断言 |
| 重算期间别轮可先完成换报、查询取最近判定 | 锁外求解 + 版本守卫重试 + 版本指针 | 确定性交错测试 + 并发突发 + 轮询版本集合 |
| 新报告和判定一起生效 | 单事务写报告/流水/版本/判定/指针后提交 | 版本号严格唯一；失败用例无残留 |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml`（新增 `REVIEW_SOLVE_DELAY_MS=300` 演示配置） | 结构校验 PASS；**镜像未在本沙箱实建（见第 9 节）** |
| 附重复合测单和交错换报的 API 请求 | `scripts/demo_fastpath.sh` + 本文 5.1 节 curl | `demo_fastpath.sh` exit 0 |
| 交付前核对改动并自测、写明功能/结果/待办 | 本 README + 两套测试 + 两剧本 | 见第 7、9 节 |

---

## 9. 待完成的工作 / 已知限制

1. **容器实跑冒烟待在有 Docker 的环境执行**：本交付沙箱内没有 `docker`
   二进制与容器守护进程（也无 root/sudo），因此只做了 Compose 配置结构校验
   （PyYAML 解析 + 端口/卷/环境变量/健康检查断言）和与容器内同一份代码/
   同一锁定依赖的 uvicorn 实测（演示/生产两种 `REVIEW_SOLVE_DELAY_MS`
   配置均全量通过）。建议交付环境执行：`docker compose up -d --build &&
   bash scripts/demo.sh && bash scripts/demo_fastpath.sh`，确认镜像构建与
   健康检查通过。
2. **枚举计数为进程内指标**：`solve_enumerations` 随进程重启归零，多副本
   部署时各副本独立计数；如需长期观测可再把计数落库或接 Prometheus。
3. **无鉴权与操作人审计**：接口当前面向内网/质检工位，未加登录与权限；
   变更流水记录了动作、版本、时间和备注，但没有操作人字段。如需多人使用，
   建议加 API Key/OAuth 与 `actor` 列。
4. **无图形质检看板**：目前提供 Swagger UI、JSON API 和 curl 剧本；若质检员
   需要页面，可在 `app/` 外补一个静态页（批次/判定表 + 单测清单导出 CSV）。
5. **求解器为精确全枚举**：`m ≤ 20` 已满足题目上限且实测够用（单次约
   0.13s）；若未来表数上调或约束规模显著增大，建议改为 DFS + 计数约束
   传播/早期分类，或把求解结果按约束签名持久化缓存（当前 `reused_cached`
   只覆盖单次请求的重试窗口，`reused_current` 只覆盖现行版本）。
6. **SQLite 单机定位**：适合单试台/单班组与 Compose 单实例；若要多副本
   水平扩展或多工位并发写入，需迁移到 PostgreSQL（SQL 基本兼容，替换
   `app/db.py` 连接层即可）。
7. **未提供批量导入**：表号与轮次目前通过 JSON 提交；如需从老试台导出文件
   （CSV/Excel）直接导入，可再加导入端点与格式校验。
8. `.pydeps/` 是本沙箱为无 pip/无 root 环境安装的本地依赖目录（已被
   `.gitignore` 与 `.dockerignore` 排除）；在标准 Docker 或已
   `pip install -r requirements.txt` 的环境中不需要它。

---

## 10. 复现实验的最短路径

```bash
# 终端 A：启动服务（Docker 或本地二选一）
docker compose up -d --build        # 方式一
./scripts/run_local.sh              # 方式二（本机已装依赖时）

# 终端 B：自测与试跑
bash scripts/selfcheck.sh           # 73 + 67 项自动化断言
bash scripts/demo.sh                # 补报/换报/退回全剧本
bash scripts/demo_fastpath.sh       # 重复合测单/交错换报提速 + 枚举计数核对
curl -s http://127.0.0.1:8000/health
```
