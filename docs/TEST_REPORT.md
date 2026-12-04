# 交付核对与实测报告

- 日期：2026-12-04（UTC，试跑 `run_id=000918`）
- 交付物：FastAPI 网页 + 双 PostgreSQL 实例同步/换订系统 + Docker Compose + 重叠站点样例 + 端到端试跑脚本
- 结论：**端到端试跑 58 项断言全部通过（58 通过 / 0 失败，驱动退出码 0）**；
  换订成功路径、故障注入回滚、真实停源库、源库断供查询、换订后新范围同步均实测通过。
- 原始证据：[`evidence/trial-run-output.txt`](evidence/trial-run-output.txt)（98 行完整输出）、
  [`evidence/trial-result.json`](evidence/trial-result.json)（58 条结构化断言）。

---

## 1. 验证环境（本沙箱实际情况）

任务要求的交付路径是 Docker Compose，但本次工作沙箱**没有安装 Docker / Podman，
也没有 root/sudo**（`docker`、`docker compose`、`podman` 均不存在）。为了不把
“只写代码、不跑通”当作交付，我在 `/tmp/duty-lab` 下用与 Compose 镜像同大版本的
**真实 PostgreSQL 15** 搭了两个独立实例做全量实测：

| 组件 | 版本 / 来源 |
|---|---|
| OS | Debian GNU/Linux 12 (bookworm)，Linux 7.0 内核，x86_64 |
| Python | 3.11.2（系统），pip 26.3（get-pip 引导到 `~/.local`） |
| Web 框架 | fastapi 0.165.1、uvicorn 0.55.0、pydantic 2.14.4、httpx 0.29.0 |
| PG 驱动 | psycopg 3.3.9（`psycopg[binary]`，自带 libpq） |
| PostgreSQL | 15.18（从 `deb.debian.org` 下载 `postgresql-15_15.18-0+deb12u1_amd64.deb`，
  用 `dpkg-deb -x` 解包到本地前缀，`initdb` 初始化，**无需 root**） |
| 源库实例 | `127.0.0.1:55432`，数据目录 `/tmp/duty-lab/pgdata-source`，数据库 `source` |
| 下游实例 | `127.0.0.1:55433`，数据目录 `/tmp/duty-lab/pgdata-down`，数据库 `downstream` |

两个 PG 进程由 `pg_ctl` 常驻；网页以与容器内相同的启动命令
（`python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000`）运行，
仅通过环境变量把 DSN 指向上述两个实例。`requirements.txt` 锁定的正是实测所用版本；
Compose 用的 `postgres:15` 与实测的 15.18 同属 PG 15 主版本，SQL/行为一致。

静态核对：

- `python3 -m py_compile app/*.py scripts/trial_run.py` 全部通过；
- `import app.main` 成功，注册 21 条路由；
- `node --check app/static/app.js` 通过；
- 前端 JS 引用的 43 个元素 ID 与 `index.html` 全部匹配；
- `docker-compose.yml` 通过 PyYAML 解析：3 个服务（`source-db`/`downstream-db`/`web`）、
  2 个命名卷、端口 `8000/15432/15433`；
- 附加 HTTP 抽查：`/docs` → 200；不存在告警撤销 → 404；空站点换订 → 422；
  中文标题搜索 `q=滨江` 正确命中。

---

## 2. 试跑方法

驱动脚本 `/tmp/duty-lab/scripts/run_full_check.sh`（实验室脚本，非交付物）依次：
检查两库 → 启动 uvicorn（`SYNC_INTERVAL_SECONDS=1 ALLOW_RESET=1`）→ 等待健康 →
运行交付的 `scripts/trial_run.py --reset --outage-drill`，并把真实停/启源库的
`pg_ctl` 命令通过 `--stop-cmd/--start-cmd` 传入。试跑脚本只依赖 httpx，
通过 HTTP 驱动网页，所有断言失败即退出码 1。

复现命令（在有 Docker 的交付环境，推荐）：

```bash
docker compose up -d --build
pip install httpx
python3 scripts/trial_run.py --reset --outage-drill
# 不带 --outage-drill 则跳过真实停库，仅做故障注入回滚演练
```

---

## 3. 实测结果（58/58 通过）

按阶段统计断言数：阶段 0 就绪 4 项、阶段 1 基线 3 项、阶段 2 准备期写入 14 项、
阶段 3 注入失败回滚 6 项、阶段 4 真实停源库 7 项、阶段 5 正式重叠换订 13 项、
阶段 6 换订后增量 11 项，合计 **58 项全部 PASS**。

### 阶段 0–1：就绪与旧辖区基线

- `/api/health` → `status=ok`，两库 `ok=true`；首页与 `/static/app.js` → 200；
  `POST /api/admin/reset` → 200（播种 9 条源告警 + 旧订阅 `[EAST, RIVERSIDE]`）。
- 首轮同步：`processed_changes=9, upserted=7, cursor=9`；
  下游初始清单恰为旧范围 7 条：
  `ALM-2026-0001/0002/0003/0005/0007/0008/0009`，重叠站点 `ALM-2026-0002` 在列。

### 阶段 2：准备期源库照常写、下游继续同步旧辖区

试跑用例 `ALM-TRIAL-000918-NEW`（RIVERSIDE 登记）+ 5 个固定动作：
`0003 RIVERSIDE→WEST`、`0008 EAST→WEST`（改派），
`0005 EAST`、`0007 RIVERSIDE`、`0006 WEST`（撤销）。

收敛后下游旧清单**恰好 6 条**且状态正确：

```
ALM-2026-0001  EAST       active
ALM-2026-0002  RIVERSIDE  active
ALM-2026-0005  EAST       revoked   # 旧辖区撤销镜像
ALM-2026-0007  RIVERSIDE  revoked   # 重叠站点撤销镜像
ALM-2026-0009  RIVERSIDE  active
ALM-TRIAL-000918-NEW RIVERSIDE active
```

并验证：改派越界的 `0003/0008` 被增量同步从旧清单删除；新登记告警秒级到达下游。

### 阶段 3：失败演练 A —— 事务内故障注入

`POST /api/subscription/switch` 带 `inject_failure:"downstream_commit"`
（快照已取、下游 `DELETE+INSERT` 已执行、提交前主动抛错）：

- 返回 **HTTP 500**，detail 明确“换订事务已回滚（故障注入演练），下游仍维持旧订阅
  `['EAST','RIVERSIDE']`”；
- 换订后订阅站点仍为旧辖区、`generation` 仍为 1（未 +1）；
- 下游清单仍是准备期 6 条，逐键相等；
- `switch_history` 最新一条为 `result=failed`（代次 2）。

### 阶段 4：失败演练 B —— 真实停掉源库实例

驱动通过 `pg_ctl stop -m fast` 停止 55432 源库（日志：`server stopped`），
健康检查随即反映 `source_db.ok=false`：

- 不带注入的正式换订 → **HTTP 502**，“读取源库新辖区完整清单失败，换订已中止，
  旧订阅 `['EAST','RIVERSIDE']` 保持不变”；
- 源库中断期间 `GET /api/downstream/subscription` 仍返回旧订阅；
- `GET /api/downstream/alerts` → **HTTP 200 且 6 条数据完整**（源库断开也能查下游）；
- `POST /api/sync/run` → **HTTP 502**（同步优雅报错，后台线程不退出）；
- `pg_ctl start` 恢复源库后，健康检查恢复，`POST /api/sync/run` → 200，
  `cursor=15`（准备期 6 个写动作产生的变更水位）。

### 阶段 5：正式重叠换订 `[RIVERSIDE, WEST]`

`POST /api/subscription/switch` → **HTTP 200**：`generation=2`、`alert_count=8`、
`snapshot_cursor=15`。下游清单在一个事务内整体替换为新辖区完整 8 条，
与“切换前已提交状态”的期望映射**逐键一致**：

```
ALM-2026-0002  RIVERSIDE  active      # 重叠站点，连续保留
ALM-2026-0003  WEST      active      # 准备期改派 RIVERSIDE->WEST 已反映
ALM-2026-0004  WEST      active      # 新辖区独有
ALM-2026-0006  WEST      revoked     # 准备期撤销已反映
ALM-2026-0007  RIVERSIDE revoked     # 准备期撤销（重叠站点）已反映
ALM-2026-0008  WEST      active      # 准备期改派 EAST->WEST 已反映
ALM-2026-0009  RIVERSIDE  active      # 重叠站点，连续保留
ALM-TRIAL-000918-NEW RIVERSIDE active # 准备期登记已反映
```

- `?status=active` 计数 6、`?status=revoked` 计数 2；
- 旧辖区独有的 `0001/0005` 不在新清单；重叠站点 `0002/0009` 换订前后均在 RIVERSIDE；
- 订阅行更新为新站点、代次 2；`switch_history` 最新为 `committed`（代次 2）。

### 阶段 6：换订后按新范围增量同步

换订后再做 4 个动作：登记 `ALM-TRIAL-000918-EAST @EAST`、
`0002 RIVERSIDE→WEST`、撤销 `0004`、`0001 EAST→RIVERSIDE`。收敛后下游**恰好 9 条**：

```
ALM-2026-0001  RIVERSIDE  active   # 经改派从旧辖区拉入重叠站点
ALM-2026-0002  WEST       active   # 重叠->新辖区内迁移，同一行 upsert 不重复
ALM-2026-0003  WEST       active
ALM-2026-0004  WEST       revoked   # 换订后撤销已同步
ALM-2026-0006  WEST       revoked
ALM-2026-0007  RIVERSIDE  revoked
ALM-2026-0008  WEST       active
ALM-2026-0009  RIVERSIDE  active
ALM-TRIAL-000918-NEW RIVERSIDE active
```

- 新范围外登记的 `ALM-TRIAL-000918-EAST` **未进入**下游；
- 订阅范围在增量过程中始终保持 `[RIVERSIDE, WEST]`（同步不篡改订阅）；
- 手动同步 200，最终水位 `cursor=19`（9 条种子 + 准备期 6 变更 + 换订后 4 变更）。

试跑结束后对仍在运行的服务追加抽查：`?status=revoked` 返回 3 条
（`0004/0006/0007`），与最终状态一致。

---

## 4. 试跑中发现并修复的真实缺陷

本轮“先跑通再交付”确实抓到了 4 个问题，均已修复并被 58 项断言回归覆盖：

1. **同步状态关键字重复（运行即报错）**：成功/跳过路径用
   `_set_status(running=False, ok=True, **result)`，而 `result` 内也含 `ok`，
   触发 `TypeError: got multiple values for keyword argument 'ok'`，
   后台每轮失败。已去掉重复显式参数。
2. **psycopg 3 事务嵌套陷阱导致播种数据被回滚（最关键）**：
   播种逻辑在同一连接上先 `SELECT count(*)`（隐式开启事务），再进入
   `with conn.transaction()`；psycopg 3 此时把后者视为外层事务内的 SAVEPOINT，
   退出只 `RELEASE SAVEPOINT`、不发 `COMMIT`，连接关闭时整笔种子写入回滚——
   表现为接口返回“播种 9 条成功”，但后续连接查不到任何行、同步一直
   `no_subscription`。通过“直连插入标记行 ↔ 服务 API 互见”的跨连接可见性实验和
   最小复现脚本定位。修复：`app/db.py` 的连接上下文在正常退出时对残留
   `INTRANS` 事务做兜底提交；`app/seed.py` 在只读检查后显式 `conn.commit()`，
   让写事务成为真正的外层事务。修复后首轮同步即 `upserted=7`。
3. **换订后 upsert 的 `EXCLUDED` 列名错误**：下游表目标列是 `source_updated_at`，
   而 `ON CONFLICT DO UPDATE` 写成 `EXCLUDED.updated_at`，首轮同步应用即报
   `UndefinedColumn: column excluded.updated_at does not exist`（第一次驱动
   试跑在 reset 处 500）。已改为 `EXCLUDED.source_updated_at`。
4. **下游告警列表漏写 `LIMIT %s` 占位符**：`list_replica_alerts` 追加了 limit 参数
   但 SQL 无占位符，导致 `GET /api/downstream/alerts` 500
   （`the query has 0 placeholders but 1 parameters were passed`）。已补上占位符。

另在静态自查中修正了前端健康徽章状态字符串映射、清理了试跑脚本的冗余轮询。

---

## 5. 交付前改动核对

- 工作区新增完整项目（`git status` 可见未跟踪文件；按惯例**未自动提交 git**，
  如需我可以再创建提交）。
- 交付文件清单见仓库根目录 `README.md` 第 7 节；核心代码位于 `app/`，
  编排为 `docker-compose.yml` + `Dockerfile`，试跑为 `scripts/trial_run.py`。
- 所有 Python 文件编译通过、应用可导入；前端 JS 语法与 DOM ID 一致性通过；
  Compose YAML 结构校验通过。
- 实测使用的应用代码与交付代码为同一份（修复后重启服务跑通全量 58 项）。

## 6. 未完成项 / 限制（如实说明）

1. **未在本机实际执行 `docker compose up`**：沙箱无容器运行时且无 root 安装权限。
   已用同主版本真实 PostgreSQL 15.18 + 锁定版本依赖做了等价的全链路实测，
   Compose 文件仅做了静态校验。请在有 Docker 的环境按 README 第 2/3 节复跑
   `python3 scripts/trial_run.py --reset --outage-drill`（该模式会真实调用
   `docker compose stop/start source-db`）作为最终签收。
2. **未做浏览器可视化自动化测试**（环境无浏览器）；页面 HTML/JS 通过语法检查、
   元素 ID 交叉核对，且前端依赖的全部 API 均由试跑脚本经 HTTP 实测。
3. 同步机制是 **outbox + 定时轮询（秒级）**，不是 PostgreSQL 逻辑复制/CDC；
   延迟约一个轮询周期。
4. 控制台与 API **暂无认证、授权与多用户审计人**，定位为值班内网工具；
   换订串行锁是单进程 `RLock`，Compose 以单 web worker 运行；
   若未来多副本部署，需把互斥下沉为 PostgreSQL 咨询锁或分布式锁。
5. 实测实验室为省资源使用了 trust 认证与 `fsync=off`（仅 `/tmp` 沙箱）；
   Compose 交付配置使用 `duty/duty` 口令与 PostgreSQL 默认持久化设置，
   生产部署应更换口令并按需配置备份/资源限制。
