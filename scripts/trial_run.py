#!/usr/bin/env python3
"""值班台换订场景端到端试跑脚本（只依赖 httpx，通过 HTTP 打正在运行的网页）。

覆盖场景
--------
0. 可选 --reset：调用 /api/admin/reset 把两库恢复成标准重叠样例。
1. 基线：下游按旧辖区 [EAST, RIVERSIDE] 同步 9 条种子中的旧范围 7 条。
2. 准备期写源库（登记 / 改派 / 撤销），验证旧范围持续同步与越界删除。
3. 失败演练 A：换订带 downstream_commit 故障注入 -> 期望 500 且旧订阅/旧清单不变。
4. 失败演练 B（--outage-drill）：停掉源库实例 -> 真实换订期望 502、
   同步期望 502，但下游查询照常；恢复源库后自动追平。
5. 正式重叠换订 [RIVERSIDE, WEST] -> 期望 200，新清单恰好 8 条且
   包含切换前已提交的全部改派/撤销结果，重叠站点 RIVERSIDE 连续。
6. 换订后按新范围增量同步：越界登记不入库、跨范围改派/撤销/拉入均正确。

用法（Docker Compose 起栈后，在仓库根目录）：
    python3 scripts/trial_run.py --reset
    python3 scripts/trial_run.py --reset --outage-drill
    python3 scripts/trial_run.py --base http://localhost:8000 --reset --outage-drill \
        --stop-cmd "docker compose stop source-db" \
        --start-cmd "docker compose start source-db"

裸机本地双 PG 试跑时可传 pg_ctl 的停/启命令（见 docs/TEST_REPORT.md）。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]

OLD_SITES = ["EAST", "RIVERSIDE"]
NEW_SITES = ["RIVERSIDE", "WEST"]

# 准备期变更收敛后，下游旧范围清单（6 条）：
S_PRE: dict[str, tuple[str, str]] = {
    "ALM-2026-0001": ("EAST", "active"),
    "ALM-2026-0002": ("RIVERSIDE", "active"),
    "ALM-2026-0005": ("EAST", "revoked"),
    "ALM-2026-0007": ("RIVERSIDE", "revoked"),
    "ALM-2026-0009": ("RIVERSIDE", "active"),
}

# 正式换订快照的期望清单（8 条，含准备期改派/撤销的最终状态）：
S_NEW: dict[str, tuple[str, str]] = {
    "ALM-2026-0002": ("RIVERSIDE", "active"),
    "ALM-2026-0003": ("WEST", "active"),        # 准备期 RIVERSIDE -> WEST
    "ALM-2026-0004": ("WEST", "active"),
    "ALM-2026-0006": ("WEST", "revoked"),       # 准备期撤销
    "ALM-2026-0007": ("RIVERSIDE", "revoked"),  # 准备期撤销
    "ALM-2026-0008": ("WEST", "active"),        # 准备期 EAST -> WEST
    "ALM-2026-0009": ("RIVERSIDE", "active"),
}

# 换订后又做 4 个增量动作后的最终清单（9 条）：
S_FINAL_EXTRA = {
    "ALM-2026-0001": ("RIVERSIDE", "active"),   # 换订后 EAST -> RIVERSIDE 拉入
    "ALM-2026-0002": ("WEST", "active"),        # 换订后 RIVERSIDE -> WEST
    "ALM-2026-0004": ("WEST", "revoked"),       # 换订后撤销
}


class Report:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.passed = 0
        self.failed = 0

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(cond), "detail": detail})
        if cond:
            self.passed += 1
            print(f"  [PASS] {name}" + (f" —— {detail}" if detail else ""))
        else:
            self.failed += 1
            print(f"  [FAIL] {name}" + (f" —— {detail}" if detail else ""))
        return bool(cond)

    def section(self, title: str) -> None:
        print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")

    def summary(self) -> int:
        print(f"\n{'#' * 72}\n结果：{self.passed} 通过 / {self.failed} 失败")
        if self.failed:
            print("失败项：")
            for c in self.checks:
                if not c["ok"]:
                    print(f"  - {c['name']}: {c['detail']}")
        return 1 if self.failed else 0


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 40.0,
    interval: float = 0.8,
    label: str = "condition",
) -> Any:
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(interval)
    raise TimeoutError(f"等待条件超时：{label}（最后错误：{last_err}）")


def alert_map(items: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    return {a["alert_no"]: (a["site_code"], a["status"]) for a in items}


def run_cmd(cmd: str, label: str) -> None:
    print(f"  $ {cmd}")
    proc = subprocess.run(
        cmd, shell=True, cwd=str(REPO_ROOT),
        capture_output=True, text=True, timeout=120,
    )
    if proc.stdout.strip():
        print("    " + proc.stdout.strip().replace("\n", "\n    "))
    if proc.returncode != 0:
        print("    STDERR: " + proc.stderr.strip())
        raise RuntimeError(f"{label} 失败，退出码 {proc.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser(description="值班台换订场景试跑")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="网页地址")
    parser.add_argument("--reset", action="store_true", help="试跑前调用 /api/admin/reset")
    parser.add_argument("--outage-drill", action="store_true", help="执行停源库故障演练")
    parser.add_argument("--stop-cmd", default=None, help="停源库实例的 shell 命令")
    parser.add_argument("--start-cmd", default=None, help="启源库实例的 shell 命令")
    parser.add_argument("--json-out", default=None, help="把结构化结果写入该 JSON 文件")
    args = parser.parse_args()

    rep = Report()
    run_id = time.strftime("%H%M%S")
    trial_new = f"ALM-TRIAL-{run_id}-NEW"
    trial_east = f"ALM-TRIAL-{run_id}-EAST"
    expected_pre = dict(S_PRE)
    expected_pre[trial_new] = ("RIVERSIDE", "active")
    expected_new = dict(S_NEW)
    expected_new[trial_new] = ("RIVERSIDE", "active")
    expected_final = dict(expected_new)
    expected_final.update(S_FINAL_EXTRA)

    with httpx.Client(base_url=args.base, timeout=20.0) as http:
        # ---------- 0. 等待网页就绪 ----------
        rep.section("阶段 0：等待网页与两库就绪")
        try:
            health = wait_until(
                lambda: http.get("/api/health").json(),
                timeout=60, label="GET /api/health",
            )
            rep.check("网页 /api/health 可访问", True, f"status={health.get('status')}")
        except Exception as exc:  # noqa: BLE001
            rep.check("网页 /api/health 可访问", False, str(exc))
            return rep.summary()

        page = http.get("/")
        rep.check("首页 HTML 可访问", page.status_code == 200 and "值班台" in page.text,
                  f"HTTP {page.status_code}")
        js = http.get("/static/app.js")
        rep.check("前端静态资源 /static/app.js 可访问", js.status_code == 200,
                  f"HTTP {js.status_code}")

        if args.reset:
            r = http.post("/api/admin/reset")
            rep.check("调用 /api/admin/reset 重置样例", r.status_code == 200,
                      f"HTTP {r.status_code} {r.text[:200]}")
            if r.status_code != 200:
                return rep.summary()
            time.sleep(1.5)  # 等重置内的首轮同步与后台线程收敛

        # ---------- 1. 基线：旧辖区同步 ----------
        rep.section("阶段 1：基线 —— 下游按旧辖区 [EAST, RIVERSIDE] 同步")
        try:
            sub = wait_until(
                lambda: http.get("/api/downstream/subscription").json()["subscription"],
                timeout=20, label="下游订阅行",
            )
            rep.check("初始订阅站点为旧辖区", list(sub["site_codes"]) == OLD_SITES,
                      f"sites={sub['site_codes']} generation={sub['generation']}")
            gen_before = int(sub["generation"])

            wait_until(
                lambda: len(http.get("/api/downstream/alerts").json()["items"]) >= 7,
                timeout=30, label="基线告警同步",
            )
            base_items = http.get("/api/downstream/alerts").json()["items"]
            base_map = alert_map(base_items)
            rep.check("旧范围初始清单含 7 条种子告警", len(base_map) == 7,
                      f"实际 {len(base_map)} 条：{sorted(base_map)}")
            rep.check("重叠站点 ALM-2026-0002 已在下游",
                      base_map.get("ALM-2026-0002") == ("RIVERSIDE", "active"),
                      str(base_map.get("ALM-2026-0002")))
        except Exception as exc:  # noqa: BLE001
            rep.check("基线同步", False, str(exc))
            return rep.summary()

        # ---------- 2. 准备期写源库 ----------
        rep.section("阶段 2：准备期源库照常写入（登记/改派/撤销），下游继续同步旧辖区")

        r = http.post("/api/source/alerts", json={
            "alert_no": trial_new, "site_code": "RIVERSIDE",
            "title": "准备期间新登记的滨江告警", "severity": "critical",
        })
        rep.check(f"登记新源告警 {trial_new}", r.status_code == 201,
                  f"HTTP {r.status_code} {r.text[:160]}")

        for no, site in [("ALM-2026-0003", "WEST"), ("ALM-2026-0008", "WEST")]:
            r = http.post(f"/api/source/alerts/{no}/reassign", json={"site_code": site})
            rep.check(f"改派 {no} -> {site}", r.status_code == 200,
                      f"HTTP {r.status_code}")

        for no in ["ALM-2026-0005", "ALM-2026-0007", "ALM-2026-0006"]:
            r = http.post(f"/api/source/alerts/{no}/revoke")
            rep.check(f"撤销 {no}", r.status_code == 200, f"HTTP {r.status_code}")

        # 源库侧最终状态
        src_items = http.get("/api/source/alerts", params={"limit": 2000}).json()["items"]
        src_map = alert_map(src_items)
        rep.check("源库：0003 已改派到 WEST", src_map.get("ALM-2026-0003") == ("WEST", "active"),
                  str(src_map.get("ALM-2026-0003")))
        rep.check("源库：0008 已改派到 WEST", src_map.get("ALM-2026-0008") == ("WEST", "active"),
                  str(src_map.get("ALM-2026-0008")))
        rep.check("源库：0006 已撤销（新辖区站点）",
                  src_map.get("ALM-2026-0006") == ("WEST", "revoked"),
                  str(src_map.get("ALM-2026-0006")))

        # 下游旧范围收敛到 expected_pre
        try:
            pre_map = wait_until(
                lambda: (lambda m: m if m == expected_pre else None)(
                    alert_map(http.get("/api/downstream/alerts").json()["items"])
                ),
                timeout=40, label="准备期旧范围收敛",
            )
            rep.check("准备期后下游旧清单恰为 6 条且状态正确", pre_map == expected_pre,
                      f"实际={json.dumps(pre_map, ensure_ascii=False)}")
            rep.check("改派越界：0003/0008 已从旧范围清单删除",
                      "ALM-2026-0003" not in pre_map and "ALM-2026-0008" not in pre_map)
            rep.check("旧辖区撤销 0005 以 revoked 镜像保留",
                      pre_map.get("ALM-2026-0005") == ("EAST", "revoked"))
            rep.check("重叠撤销 0007 以 revoked 镜像保留",
                      pre_map.get("ALM-2026-0007") == ("RIVERSIDE", "revoked"))
            rep.check("准备期新登记的重叠告警已同步",
                      pre_map.get(trial_new) == ("RIVERSIDE", "active"))
        except Exception as exc:  # noqa: BLE001
            rep.check("准备期下游收敛", False, str(exc))

        # ---------- 3. 失败演练 A：故障注入回滚 ----------
        rep.section("阶段 3：失败演练 A —— 换订事务故障注入，必须回滚并维持旧订阅")
        r = http.post("/api/subscription/switch",
                      json={"site_codes": NEW_SITES, "inject_failure": "downstream_commit"})
        rep.check("注入故障换订返回 500", r.status_code == 500, f"HTTP {r.status_code}")
        detail = r.json().get("detail", "") if r.content else ""
        rep.check("错误信息说明已回滚/旧订阅维持", "回滚" in detail or "旧订阅" in detail, detail[:160])

        sub_after_fail = http.get("/api/downstream/subscription").json()["subscription"]
        rep.check("失败后订阅站点仍是旧辖区", list(sub_after_fail["site_codes"]) == OLD_SITES,
                  f"sites={sub_after_fail['site_codes']}")
        rep.check("失败后代次未增加", int(sub_after_fail["generation"]) == gen_before,
                  f"gen={sub_after_fail['generation']} expected={gen_before}")
        fail_map = alert_map(http.get("/api/downstream/alerts").json()["items"])
        rep.check("失败后下游清单仍是准备期旧清单（6 条）", fail_map == expected_pre,
                  f"实际={json.dumps(fail_map, ensure_ascii=False)}")
        hist = http.get("/api/downstream/switch-history?limit=5").json()["items"]
        rep.check("换订审计记录了 failed", any(h["result"] == "failed" for h in hist),
                  f"latest={[(h['generation'], h['result']) for h in hist[:3]]}")

        # ---------- 4. 失败演练 B：真实停源库 ----------
        if args.outage_drill:
            rep.section("阶段 4：失败演练 B —— 停止源库实例，换订失败但下游可查")
            stop_cmd = args.stop_cmd or "docker compose stop source-db"
            start_cmd = args.start_cmd or "docker compose start source-db"
            try:
                run_cmd(stop_cmd, "停止源库")
                wait_until(
                    lambda: http.get("/api/health").json()["source_db"]["ok"] is False,
                    timeout=20, label="健康检查反映源库断开",
                )
                rep.check("健康检查显示源库断开", True)

                r = http.post("/api/subscription/switch", json={"site_codes": NEW_SITES})
                rep.check("源库断开时换订返回 502", r.status_code == 502,
                          f"HTTP {r.status_code} {r.text[:160]}")

                sub_out = http.get("/api/downstream/subscription").json()["subscription"]
                rep.check("源库中断期间旧订阅保持", list(sub_out["site_codes"]) == OLD_SITES,
                          f"sites={sub_out['site_codes']}")

                r = http.get("/api/downstream/alerts")
                out_map = alert_map(r.json()["items"])
                rep.check("源库断开时下游告警查询仍 200 且数据完整",
                          r.status_code == 200 and out_map == expected_pre,
                          f"HTTP {r.status_code} count={len(out_map)}")

                r = http.post("/api/sync/run")
                rep.check("源库断开时手动同步返回 502", r.status_code == 502,
                          f"HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001
                rep.check("源库中断演练", False, str(exc))
            finally:
                print("  -- 恢复源库实例 --")
                try:
                    run_cmd(start_cmd, "启动源库")
                    wait_until(
                        lambda: http.get("/api/health").json()["source_db"]["ok"] is True,
                        timeout=90, interval=1.0, label="源库恢复",
                    )
                    rep.check("源库已恢复且健康检查通过", True)
                    r = http.post("/api/sync/run")
                    rep.check("源库恢复后同步恢复 200", r.status_code == 200,
                              f"HTTP {r.status_code} {r.text[:160]}")
                except Exception as exc:  # noqa: BLE001
                    rep.check("源库恢复", False, str(exc))
        else:
            print("\n[跳过] 阶段 4 源库中断演练（未传 --outage-drill）")

        # ---------- 5. 正式重叠换订 ----------
        rep.section("阶段 5：正式换订到新辖区 [RIVERSIDE, WEST]（重叠站点 RIVERSIDE）")
        r = http.post("/api/subscription/switch", json={"site_codes": NEW_SITES})
        rep.check("换订请求返回 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:300]}")
        if r.status_code == 200:
            sw = r.json()
            rep.check("响应清单条数=8", sw["alert_count"] == 8, f"count={sw['alert_count']}")
            rep.check("响应代次 = 旧代次+1", int(sw["generation"]) == gen_before + 1,
                      f"gen={sw['generation']} before={gen_before}")
            rep.check("快照水位 > 0", int(sw["snapshot_cursor"]) > 0,
                      f"cursor={sw['snapshot_cursor']}")

        sub_new = http.get("/api/downstream/subscription").json()["subscription"]
        rep.check("订阅行已更新为新站点", list(sub_new["site_codes"]) == NEW_SITES,
                  f"sites={sub_new['site_codes']}")
        rep.check("订阅代次已推进", int(sub_new["generation"]) == gen_before + 1,
                  f"gen={sub_new['generation']}")

        try:
            new_map = wait_until(
                lambda: (lambda m: m if m == expected_new else None)(
                    alert_map(http.get("/api/downstream/alerts").json()["items"])
                ),
                timeout=15, label="换订新清单",
            )
            rep.check("下游清单恰为新辖区完整 8 条", new_map == expected_new,
                      f"实际={json.dumps(new_map, ensure_ascii=False)}")
            rep.check("切换前改派 0003/0008 已体现在新站点",
                      new_map.get("ALM-2026-0003") == ("WEST", "active")
                      and new_map.get("ALM-2026-0008") == ("WEST", "active"))
            rep.check("切换前撤销 0006/0007 已体现为 revoked",
                      new_map.get("ALM-2026-0006") == ("WEST", "revoked")
                      and new_map.get("ALM-2026-0007") == ("RIVERSIDE", "revoked"))
            rep.check("重叠站点连续性：0002/0009 换订后仍在 RIVERSIDE",
                      new_map.get("ALM-2026-0002") == ("RIVERSIDE", "active")
                      and new_map.get("ALM-2026-0009") == ("RIVERSIDE", "active"))
            rep.check("旧辖区独有 0001/0005 不在新清单",
                      "ALM-2026-0001" not in new_map and "ALM-2026-0005" not in new_map)

            active_n = http.get("/api/downstream/alerts", params={"status": "active"}).json()["count"]
            revoked_n = http.get("/api/downstream/alerts", params={"status": "revoked"}).json()["count"]
            rep.check("状态过滤：active=6 / revoked=2", active_n == 6 and revoked_n == 2,
                      f"active={active_n} revoked={revoked_n}")

            hist = http.get("/api/downstream/switch-history?limit=5").json()["items"]
            latest = hist[0] if hist else {}
            rep.check("换订审计最新一条 committed", latest.get("result") == "committed"
                      and int(latest.get("generation", 0)) == gen_before + 1,
                      f"latest={latest.get('generation')} {latest.get('result')}")
        except Exception as exc:  # noqa: BLE001
            rep.check("换订后清单核对", False, str(exc))

        # ---------- 6. 换订后按新范围同步 ----------
        rep.section("阶段 6：换订后按新范围增量同步（越界不入库 / 跨范围正确迁移）")
        r = http.post("/api/source/alerts", json={
            "alert_no": trial_east, "site_code": "EAST",
            "title": "换订后在旧辖区登记（不应进入新下游）", "severity": "info",
        })
        rep.check(f"换订后登记 {trial_east} @EAST", r.status_code == 201, f"HTTP {r.status_code}")
        r = http.post("/api/source/alerts/ALM-2026-0002/reassign", json={"site_code": "WEST"})
        rep.check("换订后改派 0002 RIVERSIDE -> WEST", r.status_code == 200)
        r = http.post("/api/source/alerts/ALM-2026-0004/revoke")
        rep.check("换订后撤销 0004", r.status_code == 200)
        r = http.post("/api/source/alerts/ALM-2026-0001/reassign", json={"site_code": "RIVERSIDE"})
        rep.check("换订后改派 0001 EAST -> RIVERSIDE（应拉入）", r.status_code == 200)

        try:
            final_map = wait_until(
                lambda: (lambda m: m if m == expected_final else None)(
                    alert_map(http.get("/api/downstream/alerts").json()["items"])
                ),
                timeout=40, label="换订后增量收敛",
            )
            rep.check("新范围增量后清单恰为 9 条且状态/站点正确", final_map == expected_final,
                      f"实际={json.dumps(final_map, ensure_ascii=False)}")
            rep.check("新范围外登记的 EAST 告警未进入下游", trial_east not in final_map)
            rep.check("0002 跨站点更新为 WEST（行不重复）",
                      final_map.get("ALM-2026-0002") == ("WEST", "active"))
            rep.check("0004 撤销已同步为 revoked",
                      final_map.get("ALM-2026-0004") == ("WEST", "revoked"))
            rep.check("0001 经改派进入重叠站点并出现在下游",
                      final_map.get("ALM-2026-0001") == ("RIVERSIDE", "active"))

            sub_final = http.get("/api/downstream/subscription").json()["subscription"]
            rep.check("增量同步不改变订阅范围（仍为新辖区）",
                      list(sub_final["site_codes"]) == NEW_SITES,
                      f"sites={sub_final['site_codes']}")

            sync_r = http.post("/api/sync/run")
            rep.check("手动同步一轮成功", sync_r.status_code == 200,
                      f"HTTP {sync_r.status_code} {sync_r.text[:160]}")
        except Exception as exc:  # noqa: BLE001
            rep.check("换订后增量核对", False, str(exc))

        # ---------- 7. 清单版号留档与在册回查 ----------
        rep.section("阶段 7：清单版号留档、在册回查与进出原因（含对账）")
        try:
            cur = http.get("/api/roster/current").json()["current"]
            rep.check("现行版号接口返回有效版号",
                      cur is not None and int(cur["roster_no"]) >= 1,
                      f"current={cur and cur['roster_no']}")
            current_no = int(cur["roster_no"])

            vlist = http.get("/api/roster/versions?limit=200").json()["items"]
            vmap = {int(v["roster_no"]): v for v in vlist}
            nos = sorted(vmap)
            rep.check("版号从 1 起严格递增无缺号", nos == list(range(1, len(nos) + 1)), str(nos))
            reasons = {v["reason"] for v in vlist}
            rep.check("版号原因仅 baseline/sync/switch",
                      reasons <= {"baseline", "sync", "switch"}, str(reasons))
            baseline_versions = [v for v in vlist if v["reason"] == "baseline"]
            rep.check("恰有一个首版基线 V1",
                      len(baseline_versions) == 1 and int(baseline_versions[0]["roster_no"]) == 1
                      and baseline_versions[0]["enters"] >= 1,
                      f"baselines={[v['roster_no'] for v in baseline_versions]}")
            rep.check("存在成功换订产生的 switch 版号",
                      any(v["reason"] == "switch" for v in vlist))

            ds_count = http.get("/api/downstream/alerts").json()["count"]
            rep.check("现行版号清单条数与下游实存一致",
                      int(vmap[current_no]["alert_count"]) == ds_count,
                      f"roster={vmap[current_no]['alert_count']} ds={ds_count}")

            # 全量对账：基线进入数 + 后续每版（进-出）净变化 == 现行清单条数
            reconciled = int(vmap[1]["enters"]) + sum(
                int(v["enters"]) - int(v["exits"]) for n, v in vmap.items() if n > 1
            )
            rep.check("逐版进出净变化对账等于现行条数", reconciled == ds_count,
                      f"reconciled={reconciled} ds_count={ds_count}")

            def hist_of(alert_no: str):
                d = http.get("/api/roster/lookup",
                             params={"alert_no": alert_no, "roster_no": current_no}).json()
                return d

            d9 = hist_of("ALM-2026-0009")  # 重叠站点 RIVERSIDE，全程在册
            rep.check("重叠 0009 现行版在册且从无退出",
                      d9["on_roster"] is True
                      and all(h["change_kind"] == "enter" for h in d9["history"]),
                      str([(h["roster_no"], h["change_kind"]) for h in d9["history"]]))

            d1 = hist_of("ALM-2026-0001")  # 基线在册 -> 换订退出 -> 改派回界进入
            kinds1 = [h["change_kind"] for h in d1["history"]]
            rep.check("0001 进出序列为 enter->exit->enter（原因含 baseline/switch/sync）",
                      kinds1 == ["enter", "exit", "enter"]
                      and {h["reason"] for h in d1["history"]} <= {"baseline", "switch", "sync"},
                      str([(h["roster_no"], h["change_kind"], h["reason"]) for h in d1["history"]]))
            rep.check("0001 现行版在册（改派回 RIVERSIDE 后）", d1["on_roster"] is True)

            d4 = hist_of("ALM-2026-0004")  # 换订进入，随后撤销，仍在 WEST 辖区
            rep.check("已撤销但仍在辖区的 0004 现行版在册", d4["on_roster"] is True,
                      d4["message"])
            d7 = hist_of("ALM-2026-0007")  # 重叠站点撤销
            rep.check("重叠撤销的 0007 仍在册（撤销不算退出）", d7["on_roster"] is True)

            d_never = http.get("/api/roster/lookup",
                               params={"alert_no": "ALM-NEVER-EXIST-999",
                                       "roster_no": current_no}).json()
            rep.check("从未来过的告警回查为不在册且历史为空",
                      d_never["verifiable"] is True and d_never["on_roster"] is False
                      and d_never["history"] == [], d_never["message"])

            d0 = http.get("/api/roster/lookup",
                          params={"alert_no": "ALM-2026-0009", "roster_no": 0}).json()
            rep.check("版号 0 早于首版 -> 不可核实",
                      d0["verifiable"] is False and d0["on_roster"] is None, d0["message"])

            r_future = http.get("/api/roster/lookup",
                                params={"alert_no": "ALM-2026-0009",
                                        "roster_no": current_no + 1})
            rep.check("尚不存在的未来版号返回 404", r_future.status_code == 404,
                      f"HTTP {r_future.status_code}")

            # 回查只依赖下游库：响应里能给出首版/现行版号等元信息
            rep.check("回查结果含首版与现行版号元信息",
                      d9["first_roster_no"] == 1 and d9["current_roster_no"] == current_no)
        except Exception as exc:  # noqa: BLE001
            rep.check("清单版号留档回查", False, str(exc))

    rc = rep.summary()
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps({"run_id": run_id, "passed": rep.passed, "failed": rep.failed,
                        "checks": rep.checks}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n结构化结果已写入 {args.json_out}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
