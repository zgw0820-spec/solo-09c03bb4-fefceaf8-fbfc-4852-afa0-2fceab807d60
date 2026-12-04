# 交付核对与实测报告

- 日期：2026-12-04（UTC，留档试跑 `run_id=043119`）
- 交付物：在既有「FastAPI 网页 + 双 PostgreSQL 实例同步/换订系统」上新增
  **清单版号留档与在册回查**能力（交班核对下游清单），保留 Docker Compose 一键启动。
- 结论：**端到端试跑 74 项断言全部通过（74 通过 / 0 失败，驱动退出码 0）**，
  其中阶段 7 为新增的 16 项留档断言；另加两个留档专项 33/33、14/14 全通过。
  改派退出、重叠换订、留档失败整批回滚、真实停源库回查均实测通过。
- 原始证据：[`evidence/trial-run-output.txt`](evidence/trial-run-output.txt)（118 行完整输出）、
  [`evidence/trial-result.json`](evidence/trial-result.json)（74 条结构化断言）。

---

## 1. 本次需求与实现

交班时有人反映没看到某条告警，值班长要核对**当班下游清单**。据此实现：

1. **给每次成功的同步批次和换订分配清单版号**：下游库新增 `roster_versions`（版号流水）
   与 `roster_membership`（进出事件流）两张表。以启用留档时下游实存清单为**首版 V1**
   （`reason=baseline`）；有净进出的成功同步批次产生 `sync` 版号；每次成功换订产生
   `switch` 版号。无净变化的同步批次不分配版号。
2. **网页显示现行版号**：顶栏徽章 + 回查卡片头部展示当前 `roster_no` 与清单条数。
3. **输入告警编号 + 清单版号回查**：`GET /api/roster/lookup` 返回该版是否在册，
   并列出该告警此前每次进出清单的版号、进出方向、原因（同步/换订）、站点与时间。
4. **语义约束全部落实**：
   - 早于首版 V1 → `verifiable=false`、`on_roster=null`（无法核实）；
   - 撤销但仍属本辖区 → 状态 `revoked`、行仍在清单，**不算退出**；
   - 原样重写 / 辖区内改派 / 撤销在册 → 不产生进出、不分配版号；
   - 批内同一告警多次变更 → 只按批内最终归属记一次净事件，**批内中间状态不留痕**；
   - 历史与清单**同事务生效**：留档与 `alerts` 变更、`subscription` 水位在同一事务提交，
     留档失败整笔回滚，**下游清单、订阅、同步水位都不变**；
   - 小批增量留档只对本批 `id = ANY(...)` 主键点查，**不扫整张清单**；
   - 回查只连下游库，**退订或源库断开也能回查**。

---

## 2. 验证环境（本沙箱实际情况）

交付路径是 Docker Compose，但本工作沙箱**没有 Docker/Podman，也没有 root/sudo**。
沿用与 Compose 镜像同大版本的**真实 PostgreSQL 15.18** 搭两个独立实例做全量实测：

| 组件 | 版本 / 来源 |
|---|---|
| OS | Debian GNU/Linux 12 (bookworm)，x86_64 |
| Python | 3.11.2（系统）；pip 引导到 `/tmp/duty-lab/pylibs`（`--target` 本地目录，免 root） |
| Web 框架 | fastapi 0.165.1、uvicorn 0.55.0、pydantic 2.14.4、httpx 0.29.0 |
| PG 驱动 | psycopg 3.3.9（`psycopg[binary]`，自带 libpq） |
| PostgreSQL | 15.18（Debian pool 下载 `postgresql-15_15.18-0+deb12u1_amd64.deb` 等 3 个包，
  `dpkg-deb -x` 解包到本地前缀，`initdb` 初始化，**无需 root**） |
| 源库实例 | `127.0.0.1:55432`，库名 `source` |
| 下游实例 | `127.0.0.1:55433`，库名 `downstream` |

网页以与容器内相同的启动命令（`uvicorn app.main:app`）运行，仅用环境变量把 DSN
指向上述实例。Compose 用的 `postgres:15` 与实测 15.18 同属 PG 15 主版本，SQL/行为一致。

静态核对：

- `python3 -m py_compile app/*.py scripts/trial_run.py` 全部通过；
- `node --check app/static/app.js` 通过；前端 JS 引用的 DOM ID 与 `index.html` 全部匹配；
- `docker-compose.yml` 经 PyYAML 解析：3 服务、2 命名卷、端口 `8000/15432/15433`；
- 大表（合成 100 万行 membership / 20 万行 alerts）`EXPLAIN` 实证回查与增量点查走索引。

---

## 3. 试跑方法与结果（74/74 通过）

复现命令（有 Docker 的交付环境，推荐）：

```bash
docker compose up -d --build
pip install httpx
python3 scripts/trial_run.py --reset --outage-drill
```

本沙箱等价命令（裸机双 PG，用 `pg_ctl` 停/启源库）：

```bash
python3 scripts/trial_run.py --reset --outage-drill \
  --stop-cmd "<prefix>/pg_ctl -D <pgdata-source> stop -m fast" \
  --start-cmd "<prefix>/pg_ctl -D <pgdata-source> -l source.log start"
```

按阶段统计断言数：阶段 0 就绪 4、阶段 1 基线 3、阶段 2 准备期 14、阶段 3 注入失败回滚 6、
阶段 4 真实停源库 7、阶段 5 重叠换订 13、阶段 6 换订后增量 11、**阶段 7 留档回查 16**，
合计 **74 项全部 PASS**。

### 3.1 留档专项（慢同步精确控批，33/33 + 14/14）

主试跑的后台轮询会把多个变更并入不同批次，另用 `SYNC_INTERVAL_SECONDS=3600` 的实例、
以手动 `/api/sync/run` 精确控制批次，跑两个专项（实验室脚本，非交付物）：

- **语义专项 33 项**：V1 基线=实存 7 条；V0 不可核实、未来版号 404；辖区内撤销不出版号；
  改派越界产生 1 exit、拉回产生 1 enter，进出序列 `enter→exit→enter`；
  同批先出界再回界（批内中间状态）净变化为 0、不留痕；辖区内改派（原样在册）不出版号；
  重叠换订只新增 1 个 `switch` 版号、重叠站点 0009 无进出事件连续在册。
- **失败回滚专项 14 项**：武装 `POST /api/admin/archive-failure` 后同步返回 500，
  同步水位、下游清单、订阅站点/代次、清单版号、现行版号**逐项核对均未变**；
  解除后再同步，outbox 变更不丢、水位推进、恰好新增 1 个记录 1 exit 的版号。
  换订路径同样验证：武装后换订 500 且站点/代次/水位/版号/清单全不变。

### 3.2 主试跑阶段 7（留档回查，16 项）实测要点

- 版号从 1 起严格递增无缺号；原因仅 `baseline/sync/switch`；恰有一个基线 V1；
- **全量对账**：`V1.enters + Σ(后续每版 enters − exits) == 现行版号 alert_count == 下游实存条数`（实测 9 == 9）；
- 重叠站点 0009 全程只有基线 enter、从无退出；0001 序列 `enter(V1)→exit(V3 switch)→enter(V4 sync)`；
- 已撤销但仍在辖区的 0004、重叠撤销的 0007 现行版仍在册（撤销不算退出）；
- 从未来过的告警回查为不在册且历史为空；版号 0 返回不可核实；未来版号返回 404。

### 3.3 源库断开仍可回查（实测）

`pg_ctl stop` 停源库后：`/api/health` 报 `source_db.ok=false`、同步返回 502；
而 `/api/roster/lookup`、`/api/roster/current`、`/api/roster/versions` 全部 **200 且数据完整**，
证明留档回查只依赖下游实例。恢复源库后同步自动追平。

### 3.4 增量留档不扫全表（EXPLAIN 实证）

- 增量在册判断 `SELECT id FROM alerts WHERE id = ANY(%s)`：20 万行合成表上走
  **Bitmap Index Scan on 主键**，只命中本批 id；
- 在册回查 `WHERE alert_no=? AND roster_no<=?`：100 万行合成表上走
  **Index Scan using (alert_no, roster_no)**，按告警编号定位、不随清单总量线性增长。
  （小表上规划器选 Seq Scan 属正常成本选择，故用大表实证访问路径。）

---

## 4. 本轮新增/改动的代码

| 文件 | 改动 |
|---|---|
| `app/schema.py` | 下游库新增 `roster_versions`、`roster_membership` 两表及 `(alert_no, roster_no)` 索引 |
| `app/roster.py` | **新增**：V1 基线、同步批次净进出留档、换订差集留档、在册回查、一次性故障注入钩子 |
| `app/sync.py` | 同步批次事务内嵌留档；换订事务内嵌差集留档；新增 `bootstrap_first_roster()` 引导 V1；修复事务嵌套 |
| `app/errors.py` | 新增 `ArchiveFailed`（500，留档失败整批回滚） |
| `app/main.py` | 新增 `/api/roster/current|versions|lookup` 与 `/api/admin/archive-failure`；启动引导 V1 |
| `app/seed.py` | 重置时一并清空留档两表（先子表后父表，RESTART IDENTITY） |
| `app/static/*` | 顶栏现行版号徽章、在册回查卡片（表单 + 结论 + 进出历史 + 版号流水）及样式 |
| `scripts/trial_run.py` | 新增阶段 7（16 项留档断言，含全量对账） |

---

## 5. 本轮实测中发现并修复的真实缺陷

1. **psycopg3 隐式事务嵌套导致失败审计被静默回滚（最关键）**：换订前为留档新增的
   `SELECT`（`current_roster_no`、捕获旧清单）在连接上开启了隐式事务，使阶段 2 的
   `with ds.transaction()` 退化为 **SAVEPOINT**；注入失败回滚后连接仍处 INTRANS，
   `_record_failed_switch` 的插入只进 savepoint、从未 COMMIT，连接关闭时随外层事务回滚
   （表现为换订正确返回 500、旧订阅保留，但 `switch_history` 没有 failed 行）。
   通过最小复现脚本与事务状态追踪定位。修复：所有只读 SELECT 后显式 `ds.commit()`，
   让批次/换订写事务成为真正的顶层事务；同步批次路径同样补提交。修复后失败审计正常落库。
2. **psycopg3 无 `Connection.executemany`**：批量写进出事件首跑即报
   `AttributeError`，改为 `with conn.cursor() as cur: cur.executemany(...)`。
3. **V1 基线时机**：初版在首个同步批次事务内、应用变更前建基线，全新部署时会得到
   「空 V1」。重构为 `bootstrap_first_roster()`：先首轮同步让实存清单成形、再独立事务落 V1；
   并保留「基线缺失时在批次事务内补建」的防御路径，保证首版即启用时实存清单。
4. **早于首版的回查被参数校验拦截**：`roster_no` 原本带 `Query(ge=1)`，使 V0 返回 422
   而非业务要求的「无法核实」。放宽为 `Query()`，把判断下沉到业务层返回 `verifiable=false`。

---

## 6. 未完成项 / 限制（如实说明）

1. **未在本机实际执行 `docker compose up`**：沙箱无容器运行时且无 root。
   已用同主版本真实 PostgreSQL 15.18 + 锁定版本依赖做等价全链路实测（74/74），
   Compose 文件仅静态校验。请在有 Docker 的环境按 README 复跑
   `python3 scripts/trial_run.py --reset --outage-drill` 作最终签收。
2. **未做浏览器可视化自动化测试**（环境无浏览器）；页面 HTML/JS 通过语法检查与
   DOM ID 交叉核对，前端依赖的全部 API 均由试跑脚本经 HTTP 实测。
3. 同步机制仍是 **outbox + 定时轮询（秒级）**，不是 PostgreSQL 逻辑复制/CDC。
4. 控制台与 API **暂无认证授权与多租户**，定位为值班内网工具；串行锁是单进程 `RLock`，
   Compose 以单 web worker 运行；多副本部署需把互斥下沉为 PG 咨询锁或分布式锁。
5. 留档表会随版号与进出事件持续增长，当前未做分区/归档/保留期策略；
   长期运行应按 `roster_no` 或时间分区并制定留存策略。
6. 实测实验室为省资源使用 trust 认证与 `fsync=off`（仅 `/tmp` 沙箱）；
   Compose 交付配置使用 `duty/duty` 口令与 PG 默认持久化设置，生产应更换口令并配置备份。
