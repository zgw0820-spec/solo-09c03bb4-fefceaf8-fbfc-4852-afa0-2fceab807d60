"""增量同步 + 换订原子切换。

一致性与失败语义
----------------
1. 源库每条告警写操作与 source_changes 出箱行在同一事务提交；
   同步线程按 change id 水位分批消费，把当前状态 upsert 进下游，
   或在告警已不属于当前订阅范围时从下游清单删除。
2. 换订分两个阶段：
   a. 在源库开启 REPEATABLE READ 事务，一次性读取新站点集合的完整告警
      快照与变更水位 max(change id) —— 切换前已提交的改派/撤销全部在快照内；
   b. 在下游单个事务内 DELETE 全表 -> 批量插入快照 -> 更新 subscription
      （新站点/新代次/新水位）-> 写换订审计。事务提交后新订阅一次性生效，
      其他读者在提交前后看到的都是完整的旧清单或完整的新清单。
3. 任一阶段失败：源快照失败则不碰下游；下游事务失败由数据库回滚，
   subscription 仍是旧行、alerts 仍是旧清单，旧订阅继续由后台循环同步。
4. ops_lock 让“后台同步 / 手动同步 / 换订 / 重置”串行，避免切换与同步交叉。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

import psycopg

from . import downstream_store, roster, seed
from .config import settings
from .db import db_connect
from .errors import DutyError, SourceUnavailable, SwitchFailed

logger = logging.getLogger("duty.sync")

#: 跨线程串行化所有写下游/读源水位的关键操作
ops_lock = threading.RLock()

#: 最近一次同步状态（供网页轮询）
_last_sync_lock = threading.Lock()
LAST_SYNC: dict[str, Any] = {
    "running": False,
    "ok": None,
    "at": None,
    "processed_changes": 0,
    "upserted": 0,
    "deleted": 0,
    "cursor": None,
    "batches": 0,
    "error": None,
    "interval_seconds": settings.sync_interval,
}

SNAPSHOT_SQL = """
    SELECT id, alert_no, site_code, title, severity, status, version,
           created_at, updated_at, revoked_at
      FROM alerts
     WHERE site_code = ANY(%s)
     ORDER BY alert_no
"""

REPLICA_INSERT_SQL = """
    INSERT INTO alerts
        (id, alert_no, site_code, title, severity, status, version,
         source_updated_at, synced_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
"""

REPLICA_UPSERT_SQL = """
    INSERT INTO alerts
        (id, alert_no, site_code, title, severity, status, version,
         source_updated_at, synced_at)
    VALUES (%(id)s, %(alert_no)s, %(site_code)s, %(title)s, %(severity)s,
            %(status)s, %(version)s, %(updated_at)s, now())
    ON CONFLICT (id) DO UPDATE SET
        alert_no = EXCLUDED.alert_no,
        site_code = EXCLUDED.site_code,
        title = EXCLUDED.title,
        severity = EXCLUDED.severity,
        status = EXCLUDED.status,
        version = EXCLUDED.version,
        source_updated_at = EXCLUDED.source_updated_at,
        synced_at = now()
"""


def _set_status(**patch: Any) -> None:
    with _last_sync_lock:
        LAST_SYNC.update(patch)


def get_sync_status() -> dict[str, Any]:
    with _last_sync_lock:
        return dict(LAST_SYNC)


def normalize_sites(raw: Any) -> list[str]:
    """校验并规范化订阅站点列表：去空白、去空项、保序去重。"""
    if not isinstance(raw, list):
        raise DutyError("site_codes 必须是站点编码数组")
    sites: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise DutyError("站点编码必须是字符串")
        code = item.strip()
        if not code:
            raise DutyError("站点编码不能为空")
        if len(code) > 64:
            raise DutyError(f"站点编码过长（最多 64 字符）：{code[:20]}...")
        if code not in seen:
            seen.add(code)
            sites.append(code)
    if not sites:
        raise DutyError("订阅至少需要一个站点")
    if len(sites) > 20:
        raise DutyError("一次最多订阅 20 个站点")
    return sites


def sync_once() -> dict[str, Any]:
    """执行一轮增量同步（加锁）。供后台线程与 /api/sync/run 调用。"""
    with ops_lock:
        return _sync_once_locked()


def _sync_once_locked() -> dict[str, Any]:
    _set_status(running=True, error=None)
    started = time.monotonic()
    try:
        with db_connect(settings.downstream_dsn) as ds:
            sub = downstream_store.get_subscription(ds)
            ds.commit()  # 结束上面的只读隐式事务，后续写事务更干净
            if sub is None:
                result = {"ok": True, "skipped": "no_subscription",
                          "processed_changes": 0, "upserted": 0, "deleted": 0,
                          "cursor": 0, "batches": 0}
                _set_status(running=False, at=_now_iso(), **result)
                return result

            sites = list(sub["site_codes"])
            cursor = int(sub["cursor_change_id"])
            last_cursor = cursor
            processed = upserted = deleted = batches = roster_versions = 0
            baseline_pending = roster.current_roster_no(ds) == 0

            while True:
                # 1) 从源库读出本批变更及其当前状态（源库不可达在这里显式转义）
                try:
                    with db_connect(settings.source_dsn) as src:
                        changes = src.execute(
                            """
                            SELECT id, alert_id, alert_no, kind, version, created_at
                              FROM source_changes
                             WHERE id > %s
                             ORDER BY id ASC
                             LIMIT %s
                            """,
                            (cursor, settings.batch_size),
                        ).fetchall()
                        if not changes:
                            break
                        ids = [c["alert_id"] for c in changes]
                        alert_rows = src.execute(
                            """
                            SELECT id, alert_no, site_code, title, severity, status,
                                   version, created_at, updated_at, revoked_at
                              FROM alerts
                             WHERE id = ANY(%s)
                            """,
                            (ids,),
                        ).fetchall()
                except psycopg.OperationalError as exc:
                    raise SourceUnavailable(
                        "源库不可达，本轮增量同步中止；下游继续保留此前已收到的告警。"
                        f"原因：{exc}"
                    ) from exc

                state = {a["id"]: a for a in alert_rows}

                # 1.5) 留档增量点查：只查本批涉及的告警在应用前是否已在下游清单，
                #      不扫描整张 alerts。同一 alert_id 一批内多条变更只保留最终状态。
                present_rows = ds.execute(
                    "SELECT id FROM alerts WHERE id = ANY(%s)", (ids,)
                ).fetchall()
                present_ids = {r["id"] for r in present_rows}
                applied_final: dict[Any, dict[str, Any]] = {}
                for change in changes:
                    alert = state.get(change["alert_id"])
                    if alert is not None:
                        applied_final[change["alert_id"]] = alert
                    else:
                        applied_final.pop(change["alert_id"], None)
                # 结束上面只读 SELECT 开启的隐式事务，使下面的批次写事务成为
                # 真正的顶层事务（否则会退化为 SAVEPOINT，失败时无法整体回滚）。
                ds.commit()

                batch_from_cursor = cursor

                # 2) 下游单事务应用整批、推进水位并留档（任一失败整体回滚）
                with ds.transaction():
                    # 2.0 防御路径：正常启动/重置已由 bootstrap 在首轮同步后建立 V1。
                    #     若基线仍缺失（如启动时源库不可达、引导未建成），本批先把
                    #     “应用本批后的下游实存清单”整体记为 V1 基线，本批不再单独
                    #     留进出事件，保证首版即启用时实存清单。
                    if baseline_pending:
                        for change in changes:
                            alert = state.get(change["alert_id"])
                            if alert is None:
                                cur = ds.execute(
                                    "DELETE FROM alerts WHERE id = %s",
                                    (change["alert_id"],),
                                )
                                deleted += cur.rowcount or 0
                            elif alert["site_code"] in sites:
                                ds.execute(REPLICA_UPSERT_SQL, alert)
                                upserted += 1
                            else:
                                cur = ds.execute(
                                    "DELETE FROM alerts WHERE id = %s",
                                    (alert["id"],),
                                )
                                deleted += cur.rowcount or 0
                        new_cursor = int(changes[-1]["id"])
                        ds.execute(
                            "UPDATE subscription SET cursor_change_id = %s, "
                            "updated_at = now() WHERE id = 1",
                            (new_cursor,),
                        )
                        ds.execute(
                            "INSERT INTO sync_log (direction, action, detail) "
                            "VALUES ('sync', 'batch', %s)",
                            (json.dumps(
                                {"from_cursor": cursor, "to_cursor": new_cursor,
                                 "changes": len(changes), "scope_sites": sites,
                                 "baseline_built": True},
                                ensure_ascii=False),),
                        )
                        roster.ensure_baseline(ds)
                        baseline_pending = False
                        cursor = new_cursor
                        last_cursor = new_cursor
                        processed += len(changes)
                        batches += 1
                        if len(changes) < settings.batch_size:
                            break
                        continue

                    for change in changes:
                        alert = state.get(change["alert_id"])
                        if alert is None:
                            # 源端已不存在（本项目不做硬删除，这里仅作防御）
                            cur = ds.execute(
                                "DELETE FROM alerts WHERE id = %s",
                                (change["alert_id"],),
                            )
                            deleted += cur.rowcount or 0
                            continue
                        if alert["site_code"] in sites:
                            ds.execute(REPLICA_UPSERT_SQL, alert)
                            upserted += 1
                        else:
                            # 改派后越出当前订阅范围：从物化清单移除
                            cur = ds.execute(
                                "DELETE FROM alerts WHERE id = %s",
                                (alert["id"],),
                            )
                            deleted += cur.rowcount or 0

                    new_cursor = int(changes[-1]["id"])
                    ds.execute(
                        """
                        UPDATE subscription
                           SET cursor_change_id = %s, updated_at = now()
                         WHERE id = 1
                        """,
                        (new_cursor,),
                    )
                    ds.execute(
                        """
                        INSERT INTO sync_log (direction, action, detail)
                        VALUES ('sync', 'batch', %s)
                        """,
                        (json.dumps(
                            {
                                "from_cursor": cursor,
                                "to_cursor": new_cursor,
                                "changes": len(changes),
                                "scope_sites": sites,
                            },
                            ensure_ascii=False,
                        ),),
                    )
                    # 2.1 版号留档：只记录本批净进出；无净变化则不分配新版号。
                    #     留档写入失败会抛出，整个事务（清单/水位/日志）一起回滚。
                    new_roster_no = roster.archive_sync_batch(
                        ds,
                        sites=sites,
                        from_cursor=batch_from_cursor,
                        to_cursor=new_cursor,
                        present_ids=present_ids,
                        applied=list(applied_final.values()),
                    )
                    if new_roster_no is not None:
                        roster_versions += 1

                cursor = new_cursor
                last_cursor = new_cursor
                processed += len(changes)
                batches += 1
                if len(changes) < settings.batch_size:
                    break

            result = {
                "ok": True,
                "processed_changes": processed,
                "upserted": upserted,
                "deleted": deleted,
                "cursor": last_cursor,
                "batches": batches,
                "roster_versions_created": roster_versions,
                "current_roster_no": roster.current_roster_no(ds),
                "scope_sites": sites,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
            _set_status(running=False, at=_now_iso(), error=None, **result)
            logger.info("sync round done: %s", result)
            return result
    except Exception as exc:
        _set_status(
            running=False,
            ok=False,
            at=_now_iso(),
            error=f"{type(exc).__name__}: {exc}",
        )
        logger.warning("sync round failed: %s", exc)
        raise


def _record_failed_switch(
    ds: psycopg.Connection,
    *,
    generation: int,
    old_sites: list[str],
    new_sites: list[str],
    alert_count: int,
    error: str,
) -> None:
    """换订失败也留审计；审计写入本身失败（如下游宕机）则静默放弃。"""
    try:
        with ds.transaction():
            ds.execute(
                """
                INSERT INTO switch_history
                    (generation, old_sites, new_sites, snapshot_cursor,
                     alert_count, result, stage, error)
                VALUES (%s, %s, %s, 0, %s, 'failed', 'switch', %s)
                """,
                (generation, old_sites, new_sites, alert_count, error[:1000]),
            )
    except Exception:  # noqa: BLE001 - 审计失败不能掩盖原始换订错误
        logger.exception("failed to record switch failure history")


def switch_subscription(
    new_sites_raw: Any,
    *,
    inject_failure: str | None = None,
) -> dict[str, Any]:
    """把下游订阅整体切换到新站点集合。失败时旧订阅与旧清单原样保留。"""
    sites = normalize_sites(new_sites_raw)
    if inject_failure not in (None, "downstream_commit"):
        raise DutyError(f"不支持的故障注入类型：{inject_failure!r}")

    with ops_lock:
        with db_connect(settings.downstream_dsn) as ds:
            sub = downstream_store.get_subscription(ds)
            ds.commit()
            if sub is None:
                raise DutyError(
                    "下游还没有订阅行，请先完成启动播种或调用 /api/admin/reset"
                )

            old_sites = list(sub["site_codes"])
            new_generation = int(sub["generation"]) + 1
            # 换订前捕获旧清单（供留档差集使用；事务内 alerts 会被整体 DELETE）
            old_rows = ds.execute(
                "SELECT id, alert_no, site_code FROM alerts"
            ).fetchall()
            ds.commit()
            # 留档基线可能尚未建立（例如启用后从未跑过同步就直接换订）：先补 V1。
            # 注意：current_roster_no 的 SELECT 会开启隐式事务，结束后必须显式
            # commit，否则下面的 with ds.transaction() 会退化为 SAVEPOINT，
            # 失败回滚后审计写入无法独立提交。
            if roster.current_roster_no(ds) == 0:
                with ds.transaction():
                    roster.ensure_baseline(ds)
            ds.commit()

            # ---- 阶段 1：源库一致性快照（REPEATABLE READ）----
            try:
                with db_connect(settings.source_dsn) as src:
                    src.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                    with src.transaction():
                        snapshot = src.execute(SNAPSHOT_SQL, (sites,)).fetchall()
                        max_cursor = int(
                            src.execute(
                                "SELECT COALESCE(MAX(id), 0) AS m FROM source_changes"
                            ).fetchone()["m"]
                        )
            except SourceUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一转成“换订中止”
                _record_failed_switch(
                    ds,
                    generation=new_generation,
                    old_sites=old_sites,
                    new_sites=sites,
                    alert_count=0,
                    error=f"source_snapshot {type(exc).__name__}: {exc}",
                )
                raise SourceUnavailable(
                    "读取源库新辖区完整清单失败，换订已中止，"
                    f"旧订阅 {old_sites} 保持不变。原因：{type(exc).__name__}: {exc}"
                ) from exc

            # ---- 阶段 2：下游单事务原子整体替换 ----
            try:
                with ds.transaction():
                    # 2.1 旧清单整体清空（事务内，提交前其他会话仍看到旧数据）
                    ds.execute("DELETE FROM alerts")
                    # 2.2 写入新辖区完整清单（含已撤销状态的告警）
                    for alert in snapshot:
                        ds.execute(
                            REPLICA_INSERT_SQL,
                            (
                                alert["id"],
                                alert["alert_no"],
                                alert["site_code"],
                                alert["title"],
                                alert["severity"],
                                alert["status"],
                                int(alert["version"]),
                                alert["updated_at"],
                            ),
                        )
                    # 2.3 故障注入演练：在提交前主动失败，验证整事务回滚
                    if inject_failure == "downstream_commit":
                        raise RuntimeError(
                            "inject_failure=downstream_commit："
                            "模拟下游换订事务在提交前失败"
                        )
                    # 2.4 切换订阅指针：新站点 + 新代次 + 快照水位
                    ds.execute(
                        """
                        UPDATE subscription
                           SET site_codes = %s,
                               generation = %s,
                               cursor_change_id = %s,
                               status = 'active',
                               switched_at = now(),
                               updated_at = now(),
                               note = %s
                         WHERE id = 1
                        """,
                        (
                            sites,
                            new_generation,
                            max_cursor,
                            f"换订：{old_sites} -> {sites}",
                        ),
                    )
                    ds.execute(
                        """
                        INSERT INTO switch_history
                            (generation, old_sites, new_sites, snapshot_cursor,
                             alert_count, result, stage)
                        VALUES (%s, %s, %s, %s, %s, 'committed', 'atomic_swap')
                        """,
                        (new_generation, old_sites, sites, max_cursor, len(snapshot)),
                    )
                    ds.execute(
                        """
                        INSERT INTO sync_log (direction, action, detail)
                        VALUES ('switch', 'commit', %s)
                        """,
                        (json.dumps(
                            {
                                "generation": new_generation,
                                "old_sites": old_sites,
                                "new_sites": sites,
                                "cursor": max_cursor,
                                "alert_count": len(snapshot),
                                "injected_failure": inject_failure,
                            },
                            ensure_ascii=False,
                        ),),
                    )
                    # 2.5 清单版号留档：按旧/新清单差集记整批进出，分配新版号。
                    #     留档失败同样让整笔换订事务回滚，旧订阅与旧清单保持不变。
                    roster_no = roster.archive_switch(
                        ds,
                        old_rows=old_rows,
                        old_sites=old_sites,
                        new_sites=sites,
                        generation=new_generation,
                        snapshot_cursor=max_cursor,
                        snapshot=list(snapshot),
                    )
            except Exception as exc:  # noqa: BLE001 - 回滚已由事务上下文完成
                _record_failed_switch(
                    ds,
                    generation=new_generation,
                    old_sites=old_sites,
                    new_sites=sites,
                    alert_count=len(snapshot),
                    error=f"downstream_swap {type(exc).__name__}: {exc}",
                )
                if inject_failure == "downstream_commit":
                    raise SwitchFailed(
                        "换订事务已回滚（故障注入演练），下游仍维持旧订阅 "
                        f"{old_sites} 与旧清单。原始错误：{type(exc).__name__}: {exc}"
                    ) from exc
                raise SwitchFailed(
                    "下游换订失败并已回滚，旧订阅 "
                    f"{old_sites} 与旧清单保持不变。原因：{type(exc).__name__}: {exc}"
                ) from exc

            logger.info(
                "switch committed gen=%s roster=V%s %s -> %s alerts=%s cursor=%s",
                new_generation, roster_no, old_sites, sites, len(snapshot), max_cursor,
            )
            return {
                "ok": True,
                "generation": new_generation,
                "roster_no": roster_no,
                "old_sites": old_sites,
                "new_sites": sites,
                "alert_count": len(snapshot),
                "snapshot_cursor": max_cursor,
                "injected_failure": inject_failure,
                "alerts": snapshot,
                "message": (
                    f"换订生效：下游已在一个事务内替换为新辖区 {sites} 的 "
                    f"{len(snapshot)} 条告警完整清单（代次 {new_generation}，"
                    f"清单版号 V{roster_no}）"
                ),
            }


def bootstrap_first_roster() -> dict[str, Any]:
    """启动/重置引导：先完成一轮同步让下游实存清单成形，再把它记为 V1 基线。

    - 全新部署：首轮同步把订阅范围内的告警物化进下游，随后基线即为该实存清单；
    - 已有留档（容器重启）：首轮同步正常跑增量，基线已存在则不重建；
    - 源库暂不可达：同步抛错时由调用方决定是否兜底建立空基线（后台恢复后
      再由同步批次产生后续版号，历史仍可回查）。
    """
    with ops_lock:
        sync_result: dict[str, Any] | None = None
        sync_error: str | None = None
        try:
            sync_result = _sync_once_locked()
        except Exception as exc:  # noqa: BLE001 - 启动阶段源库故障不应阻断进程
            sync_error = f"{type(exc).__name__}: {exc}"
            logger.warning("bootstrap sync failed, will baseline current state: %s", exc)
        with db_connect(settings.downstream_dsn) as ds:
            if roster.current_roster_no(ds) == 0:
                # current_roster_no 的 SELECT 已开启隐式事务，先提交再开顶层写事务，
                # 避免 ensure_baseline 退化为 SAVEPOINT。
                ds.commit()
                with ds.transaction():
                    created = roster.ensure_baseline(ds)
            else:
                created = None
            ds.commit()
            roster_no = roster.current_roster_no(ds)
        return {
            "sync": sync_result,
            "sync_error": sync_error,
            "baseline_created": created,
            "current_roster_no": roster_no,
        }


def reset_demo_and_sync() -> dict[str, Any]:
    """清空两库并重新播种样例，然后立即完成首轮旧辖区同步并建立 V1 基线。"""
    with ops_lock:
        wiped = True
        seed.wipe_all_demo_data()
        seed_info = seed.seed_all()
        bootstrap = bootstrap_first_roster()
        return {"wiped": wiped, "seed": seed_info, **bootstrap}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------- 后台同步线程 ----------------

_stop_event: threading.Event | None = None
_loop_thread: threading.Thread | None = None


def _sync_loop(stop_event: threading.Event) -> None:
    # 启动后立即跑一轮，之后按间隔轮询
    while not stop_event.is_set():
        try:
            sync_once()
        except Exception:  # noqa: BLE001 - 后台循环绝不能因单轮失败退出
            logger.exception("background sync iteration failed")
        stop_event.wait(max(0.5, settings.sync_interval))


def start_background_sync() -> None:
    global _stop_event, _loop_thread
    if _loop_thread is not None and _loop_thread.is_alive():
        return
    _stop_event = threading.Event()
    _loop_thread = threading.Thread(
        target=_sync_loop,
        args=(_stop_event,),
        name="downstream-sync-loop",
        daemon=True,
    )
    _loop_thread.start()
    logger.info("background sync loop started (interval=%ss)", settings.sync_interval)


def stop_background_sync() -> None:
    if _stop_event is not None:
        _stop_event.set()
