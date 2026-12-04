# 值班台站点换订与告警同步（FastAPI + 双 PostgreSQL 实例）

值班台更换负责站点期间：源告警库照常接收登记 / 改派 / 撤销；下游副本库继续按
**旧辖区**供数；新订阅生效时，下游在**一个事务内整体换成新辖区的完整告警清单**，
切换前已提交的改派与撤销全部体现在清单里；换订失败自动回滚、维持旧订阅；
源库断开时仍可查询下游已收到的告警。

**清单版号留档与在册回查（交班核对）**：给每个有净进出变化的成功同步批次、每次
成功换订分配一个**清单版号**，以启用留档时的下游实存清单为**首版 V1**；网页显示
现行版号，并可输入「告警编号 + 清单版号」回查该版是否在册、列出此前每次进出清单
的版号与原因（同步 / 换订）。留档与清单**同事务生效**，留档失败则整批回滚；
回查只读下游库，**退订或源库断开也能回查**。

- 网页：FastAPI 提供的中文值班台控制台（原生 HTML/JS，无构建步骤）
- 两个互相独立的 PostgreSQL 15 实例：`source-db`（源告警）与 `downstream-db`（下游副本）
- Docker Compose 一键启动两库 + 网页；自带**重叠站点换订样例**
- `scripts/trial_run.py`：74 项断言的端到端试跑，含留档回查、故障注入回滚与真实停源库演练
- 实测结果见 [`docs/TEST_REPORT.md`](docs/TEST_REPORT.md)（74/74 通过）

---

## 1. 样例辖区设计（重叠站点）

| 订阅 | 站点集合 | 含义 |
|---|---|---|
| 旧订阅（初始） | `EAST`（城东）+ `RIVERSIDE`（滨江） | 准备期下游持续同步的旧辖区 |
| 新订阅（换订目标） | `RIVERSIDE`（滨江）+ `WEST`（城西） | 新辖区 |
| **重叠站点** | `RIVERSIDE` | 换订前后都在订阅内，验证重叠辖区数据连续 |

启动时幂等写入 9 条种子告警（`ALM-2026-0001` ~ `0009`），覆盖：

- `0001` EAST：旧辖区独有，换订后应从新清单消失；
- `0002` / `0009` RIVERSIDE：重叠站点且不动，换订前后都在；
- `0003` RIVERSIDE →（准备期改派）→ `WEST`：切换前改派必须反映到新清单；
- `0008` EAST →（准备期改派）→ `WEST`：旧同步先因越界删除，换订快照又按新站点纳入；
- `0005` EAST（准备期撤销）、`0007` RIVERSIDE（准备期撤销）、`0006` WEST（准备期撤销）：
  撤销以 `status=revoked` 镜像保留，换订清单中可查到；
- `0004` WEST：新辖区独有，换订后出现。

试跑脚本还会在准备期登记一条 `ALM-TRIAL-<时间>-NEW`（RIVERSIDE），
在换订后登记一条 `ALM-TRIAL-<时间>-EAST`（验证新范围外不入库）。

---

## 2. 快速开始（Docker Compose）

需要 Docker / Docker Compose v2。

```bash
# 在仓库根目录
docker compose up -d --build

# 等待网页就绪（约 10~30 秒，首次会拉取 postgres:15 与构建镜像）
docker compose ps

# 打开控制台
open http://localhost:8000        # 浏览器访问 http://localhost:8000
# 交互式 API 文档：http://localhost:8000/docs
```

端口映射：

| 服务 | 容器端口 | 宿主机端口 | 用途 |
|---|---|---|---|
| web | 8000 | **8000** | 网页与 API |
| source-db | 5432 | **15432** | 源告警库（`duty/duty`，库名 `source`） |
| downstream-db | 5432 | **15433** | 下游副本库（`duty/duty`，库名 `downstream`） |

数据保存在命名卷 `source-pgdata` / `downstream-pgdata`。重置到样例初始状态：

```bash
docker compose down -v          # 删容器与数据卷
docker compose up -d --build    # 重新播种
```

> 网页启动时会自动建表、幂等播种样例并启动后台同步线程（每 2 秒一轮）。
> Compose 已配置两库 `healthcheck` 与 web 的 `depends_on: service_healthy`。

### 在网页上手动演练

1. 打开 http://localhost:8000，顶部三个健康徽章应全部为绿色。
2. 在「源告警管理」区：登记一条告警、对任意行点「改派」或「撤销」，观察下游表与同步状态变化。
3. 在「更换下游订阅站点」区点 **填入新辖区**（得到 `RIVERSIDE, WEST`），
   可勾选「故障注入演练」先看一次失败回滚；取消勾选后点「执行换订」并确认。
4. 换订结果框会显示新清单条数、代次与**清单版号**；「下游实存告警」表在 5 秒内自动刷新为新辖区清单，
   「换订记录」表出现 `committed` 审计行；顶栏徽章与「清单版号在册回查」卡片显示**现行版号**。
5. 在「清单版号在册回查」卡片输入告警编号（如 `ALM-2026-0001`）和版号（如 `1`、当前版号或 `0`），
   查看该版在册/不在册/无法核实结论，以及该告警此前每次进出清单的版号与原因（同步/换订）。
6. 停掉源库验证断供查询：`docker compose stop source-db`，
   此时仍可在网页查看下游告警、订阅与**在册回查**；`docker compose start source-db` 后同步自动恢复。

---

## 3. 自动化试跑（推荐交付前执行）

试跑脚本通过 HTTP 驱动正在运行的网页，内置 74 项断言，覆盖全部要求场景：

```bash
pip install httpx          # 试跑脚本唯一依赖（Web 镜像内已含全部运行依赖）

# 对全新 Compose 栈：重置样例 + 全场景（故障注入回滚 + 正式重叠换订 + 换订后增量 + 留档回查）
python3 scripts/trial_run.py --reset

# 额外执行“真实停掉源库容器”的故障演练（脚本会调用 docker compose stop/start）
python3 scripts/trial_run.py --reset --outage-drill

# 自定义地址 / 自定义停启命令（例如裸机双 PG 验证）
python3 scripts/trial_run.py --base http://localhost:8000 --reset --outage-drill \
  --stop-cmd "docker compose stop source-db" \
  --start-cmd "docker compose start source-db" \
  --json-out /tmp/trial-result.json
```

脚本阶段与断言见 [`docs/TEST_REPORT.md`](docs/TEST_REPORT.md) 与
[`docs/evidence/trial-run-output.txt`](docs/evidence/trial-run-output.txt)（最近一次实测完整输出，74/74 通过）。
其中**阶段 7** 专测清单版号留档：版号严格递增、V1 基线、逐版进出净变化对账、
撤销不算退出、重叠站点连续、早于首版不可核实、未来版号 404 等。

---

## 4. 后端设计与关键语义

### 4.1 两个实例上的表

**源库 `source`**

- `alerts`：源告警主表（`alert_no` 唯一、`site_code` 站点、`status active/revoked`、
  `version` 单调递增、`updated_at/revoked_at`）。
- `source_changes`：事务型变更出箱（outbox）。每次登记 / 改派 / 撤销都在
  **同一个事务**里写 `alerts` 并追加一行 `source_changes`（自增 `id` 即同步水位序列）。

**下游库 `downstream`**

- `subscription`：单行（`id=1`）当前订阅：`site_codes TEXT[]`、`generation` 代次、
  `cursor_change_id` 已消费水位、`status`、`switched_at`。
- `alerts`：下游实存告警物化清单，始终等于“当前订阅范围”的完整告警状态
  （含 `revoked` 行，用状态过滤区分有效/已撤销）。
- `switch_history`：换订审计（`committed` / `failed`，含旧新站点、快照水位、条数、错误）。
- `sync_log`：每批同步与每次换订的明细日志。
- `roster_versions`：清单版号流水（`baseline` / `sync` / `switch`，含条数与进出数）。
- `roster_membership`：告警进出清单事件流（按 `(alert_no, roster_no)` 索引回查）。

### 4.2 增量同步（准备期与换订后都按当前订阅范围工作）

后台线程每 `SYNC_INTERVAL_SECONDS`（Compose 中 2s）执行一轮，也可
`POST /api/sync/run` 手动触发：

1. 从下游读 `subscription`（站点范围 + 水位）；
2. 从源库按 `source_changes.id > cursor` 分批取变更及告警当前状态；
3. 在下游**一个事务**内逐行应用：
   - 告警当前站点在订阅内 → `INSERT ... ON CONFLICT (id) DO UPDATE` 全量镜像；
   - 告警已改派到订阅外 → 从下游 `alerts` 删除（越界退出）；
   - 推进 `subscription.cursor_change_id` 并写 `sync_log`；
4. 源库不可达时本轮返回 502 并记录错误，后台下轮继续重试；下游已有数据不受影响。

所有关键操作（后台同步 / 手动同步 / 换订 / 重置）由进程内 `RLock` 串行化，
避免切换与同步交叉。

### 4.3 换订的原子性与失败语义（核心要求）

`POST /api/subscription/switch` 分两阶段：

1. **源库一致性快照**：在源库开启 `REPEATABLE READ` 事务，一次性读取
   `site_code = ANY(新站点)` 的全部告警当前行与 `SELECT max(id) FROM source_changes`
   水位。该快照包含换订时刻之前**所有已提交**的登记 / 改派 / 撤销结果。
2. **下游单事务整体替换**：
   `DELETE FROM alerts` → 批量插入快照行 → 更新 `subscription`
   （新站点 / `generation+1` / 快照水位）→ 写 `switch_history(committed)` 与日志，
   然后提交。

- 其他事务在提交前读到的是完整旧清单，提交后读到完整新清单——**一次换成新辖区完整清单**。
- 阶段 1 失败（如源库断开）：不碰下游，记录 `failed` 审计，返回 502，旧订阅原样保留。
- 阶段 2 失败（如下游错误，或请求带 `inject_failure:"downstream_commit"` 演练钩子）：
  事务整体回滚（DELETE/INSERT/UPDATE 全部撤销），记录 `failed` 审计，返回 500，
  `subscription` 仍是旧行、`alerts` 仍是旧清单，后台同步继续按旧范围运行。
- 快照水位写入新订阅，换订后增量只消费快照之后的新变更，不重不漏。

### 4.4 源库断开仍可查下游

所有 `GET /api/downstream/*` 与 `/api/downstream/subscription` 只连接下游实例，
使用短连接；源库故障只影响 `/api/source/*`、同步与换订快照，不影响下游查询。
健康检查 `/api/health` 分别报告两库状态。

### 4.5 清单版号留档与在册回查（交班核对）

下游库新增两张只属于下游实例的留档表：

- `roster_versions`：清单版号流水。每行一个版号，记录产生原因
  （`baseline` / `sync` / `switch`）、当时辖区、清单条数、进/出数与触发引用。
- `roster_membership`：告警进出清单的事件流，按 `(alert_no, roster_no)` 建索引，
  记录每个版号里该告警是 `enter` 还是 `exit` 及原因。

**版号分配规则**

| 触发 | reason | 何时分配 |
|---|---|---|
| 启用留档时下游实存清单 | `baseline` | 首版 **V1**，把当时清单整体记为进入 |
| 成功同步批次 | `sync` | 仅当本批有**净进出变化**时分配；纯原样重写/撤销在册不分配 |
| 成功换订 | `switch` | 每次成功换订都分配（显式辖区边界，含 0 进 0 出的同辖区换订） |

关键语义：

1. **以启用时下游实存清单为首版 V1**：启动/重置引导先完成首轮同步让实存清单成形，
   再在独立事务里落 V1；版号**早于首版无法核实**（回查返回 `verifiable=false`）。
2. **撤销但仍属本辖区不算退出**：撤销只把状态改为 `revoked`，行仍在 `alerts` 与清单内。
3. **原样重写不算进出**：辖区内 upsert、辖区内改派、撤销在册都不产生事件、不分配版号。
4. **批内中间状态不算进出**：同一告警在一个同步批次里的多条源变更只按批内最终归属
   记一次净 enter/exit（如先改派出界、同批又改回界内 → 净变化为 0，不留痕）。
5. **历史与清单同批生效**：留档写入与 `alerts` 变更、`subscription` 水位推进在
   **同一个下游事务**内提交；留档失败（含 `POST /api/admin/archive-failure` 演练钩子）
   会让整笔事务回滚——**下游清单、订阅、同步水位都不改变**，outbox 变更保留，
   下一轮重试不丢。
6. **小批增量留档不扫整张清单**：每批只对本批 `alert_id` 做一次
   `id = ANY(...)` 主键点查判断在册与否，再按最终归属算差集；回查走
   `(alert_no, roster_no)` 索引，不随清单总量线性增长。
7. **退订或源库断开也能回查**：`/api/roster/*` 全部只连下游实例，留档是下游自有数据。

回查 `GET /api/roster/lookup?alert_no=...&roster_no=N` 的判定：取该告警
**版号 N 及之前最近一条进出事件**——最近是 `enter` 即在册、是 `exit` 即不在册、
无任何事件即从未来过；同时返回完整进出历史（版号 + 进出 + 原因 + 站点 + 时间）。

---

## 5. HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | 中文控制台页面 |
| `GET` | `/docs` | FastAPI 交互式 API 文档 |
| `GET` | `/api/health` | 两库连通性 + 最近同步状态 |
| `GET` | `/api/meta/sample` | 重叠样例站点常量 |
| `GET` | `/api/source/alerts?site=&status=&q=` | 查询源告警（读源库） |
| `GET` | `/api/source/sites` | 源库出现过的站点 |
| `POST` | `/api/source/alerts` | 登记源告警（`alert_no` 可留空自动生成） |
| `POST` | `/api/source/alerts/{alert_no}/reassign` | 改派：body `{"site_code":"WEST"}` |
| `POST` | `/api/source/alerts/{alert_no}/revoke` | 撤销（幂等） |
| `GET` | `/api/downstream/alerts?site=&status=&q=` | **查询下游实存告警（只依赖下游库）** |
| `GET` | `/api/downstream/subscription` | 当前订阅 + 各站点计数 |
| `GET` | `/api/downstream/switch-history` | 换订审计 |
| `GET` | `/api/downstream/sync-log` | 同步/换订日志 |
| `GET` | `/api/roster/current` | **现行清单版号**（网页顶部显示，只读下游库） |
| `GET` | `/api/roster/versions` | 清单版号流水（V1 基线 + 同步/换订） |
| `GET` | `/api/roster/lookup?alert_no=&roster_no=` | **在册回查**：该版是否在册 + 此前每次进出的版号与原因 |
| `POST` | `/api/admin/archive-failure` | 演练：下一次留档在事务内失败（仅 `ALLOW_RESET=1`） |
| `POST` | `/api/subscription/switch` | 原子换订：`{"site_codes":["RIVERSIDE","WEST"],"inject_failure":null}` |
| `POST` | `/api/sync/run` | 立即同步一轮 |
| `GET` | `/api/sync/status` | 最近同步结果/错误 |
| `POST` | `/api/admin/reset` | 清空两库并重播样例（仅 `ALLOW_RESET=1`） |

错误码：请求校验失败 `422`；告警不存在 `404`；版号尚不存在 `404`；
源库不可达 `502`；换订/留档事务失败回滚 `500`；重置/演练接口未启用 `403`。

---

## 6. 配置（环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SOURCE_DSN` | `postgresql://duty:duty@source-db:5432/source?connect_timeout=5` | 源库 DSN |
| `DOWNSTREAM_DSN` | `postgresql://duty:duty@downstream-db:5432/downstream?connect_timeout=5` | 下游库 DSN |
| `SYNC_INTERVAL_SECONDS` | `2` | 后台同步轮询间隔 |
| `SEED_ON_START` | `1` | 启动时幂等播种样例 |
| `ALLOW_RESET` | `0`（Compose 中设为 `1`） | 开放 `/api/admin/reset` |

---

## 7. 目录结构

```
.
├── docker-compose.yml        # 两 PG15 实例 + web（健康检查/卷/端口）
├── Dockerfile                # python:3.11-slim + requirements + uvicorn
├── requirements.txt
├── app/
│   ├── main.py               # FastAPI 路由、lifespan、异常处理、静态页
│   ├── config.py             # 环境变量配置
│   ├── db.py                 # 短连接与事务约定、健康 ping
│   ├── schema.py             # 两库 DDL（幂等）
│   ├── seed.py               # 重叠站点样例与重置
│   ├── source_store.py       # 源告警登记/改派/撤销 + outbox
│   ├── downstream_store.py   # 下游查询/订阅/审计只读访问
│   ├── roster.py             # 清单版号留档、净进出计算、在册回查（只读下游库）
│   ├── sync.py               # 增量同步、原子换订、V1 引导、后台线程、串行锁
│   └── static/               # 控制台 index.html / app.js / styles.css
├── scripts/
│   └── trial_run.py          # 74 项断言端到端试跑（含留档回查与停源库演练）
└── docs/
    ├── TEST_REPORT.md        # 交付核对与实测报告
    └── evidence/             # 最近一次实测完整输出与结构化结果
```

---

## 8. 本地裸机开发（无 Docker 时）

代码与容器无关，可用任意两个 PostgreSQL 15 实例验证：

```bash
python3 -m pip install -r requirements.txt

export SOURCE_DSN="postgresql://user:pass@127.0.0.1:55432/source?connect_timeout=5"
export DOWNSTREAM_DSN="postgresql://user:pass@127.0.0.1:55433/downstream?connect_timeout=5"
export SYNC_INTERVAL_SECONDS=1 ALLOW_RESET=1 SEED_ON_START=1
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000

python3 scripts/trial_run.py --base http://127.0.0.1:8000 --reset
```

本仓库的实测就是在一个没有 Docker 的沙箱里，用解包的 PostgreSQL 15.18 二进制
在 55432/55433 起了两个真实实例完成的，细节见 `docs/TEST_REPORT.md`。

## 9. 已知边界（详见测试报告“未完成项”）

- 同步采用 outbox + 轮询（秒级延迟），不是 PostgreSQL 逻辑复制；
- 控制台与 API 暂无登录/多租户与权限控制（演示/值班内网工具定位）；
- 换订串行锁为单进程内锁，Compose 中 web 以单 worker 运行；多副本部署需改用
  下游库咨询锁或分布式锁；
- 本沙箱无容器运行时，`docker compose up` 未在本机实际执行（YAML/Dockerfile 已校验，
  应用已在同版本 PostgreSQL 15 上完整实测）。
