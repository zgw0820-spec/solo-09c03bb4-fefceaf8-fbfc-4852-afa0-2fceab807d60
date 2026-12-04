"""下游清单版号留档与在册回查（只连接下游 PostgreSQL 实例）。

语义
----
1. V1 是“启用留档时下游实存清单”的基线版（reason='baseline'），版号早于 V1
   的在册状态无法核实。
2. 此后每个有净进出变化的成功同步批次产生一个新版号（reason='sync'），
   每次成功换订产生一个新版号（reason='switch'）。没有净变化的批次不分配版号。
3. 留档写入与下游 alerts 清单变更、订阅/水位更新在**同一个数据库事务**里提交；
   留档失败则整笔事务回滚——清单、订阅、同步水位都不变。
4. 撤销但仍在本辖区的告警继续留在 alerts 表中（状态变为 revoked），不产生 exit；
   原样重写（upsert 且未进出）不产生事件；一个批次内同一告警的多次源变更只按
   批内最终归属记一次净 enter/exit，批内中间状态不留痕。
5. 增量留档只对本批涉及的 alert_id 做主键点查，不扫描整张 alerts 清单；
   回查走 roster_membership(alert_no, roster_no) 索引，源库断开/退订后仍可回查。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from .config import settings
from .db import db_connect
from .errors import ArchiveFailed

logger = logging.getLogger("duty.roster")

#: 试跑用故障注入：置位后下一次留档写入在事务内主动失败（验证整体回滚）。
#: 仅一次性生效，触发后自动清除；由进程内锁保护，与同步/换订串行。
_archive_fail_armed = threading.Event()


def arm_archive_failure() -> None:
    """让下一次版号留档在数据库事务内失败（一次性演练钩子）。"""
    _archive_fail_armed.set()


def _consume_archive_failure() -> bool:
    if _archive_fail_armed.is_set():
        _archive_fail_armed.clear()
        return True
    return False


# ---------------- 基础读取 ----------------

def current_roster_no(conn) -> int:
    """当前现行版号；尚未建立基线时返回 0。"""
    row = conn.execute("SELECT COALESCE(MAX(roster_no), 0) AS n FROM roster_versions").fetchone()
    return int(row["n"])


def first_roster_no(conn) -> int:
    """首版版号（正常即 1；表为空返回 0）。"""
    row = conn.execute("SELECT COALESCE(MIN(roster_no), 0) AS n FROM roster_versions").fetchone()
    return int(row["n"])


def _alert_count(conn) -> int:
    return int(conn.execute("SELECT count(*) AS n FROM alerts").fetchone()["n"])


def _insert_version(conn, *, reason: str, trigger_ref: int | None,
                    sites: list[str], alert_count: int,
                    enters: int, exits: int, detail: dict[str, Any]) -> int:
    if _consume_archive_failure():
        raise ArchiveFailed(
            "清单版号留档写入失败（演练注入）：本笔同步/换订事务已整体回滚，"
            "下游清单、订阅与同步水位均未改变。"
        )
    row = conn.execute(
        """
        INSERT INTO roster_versions
            (reason, trigger_ref, site_codes, alert_count, enters, exits, detail)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING roster_no
        """,
        (reason, trigger_ref, sites, alert_count, enters, exits,
         json.dumps(detail, ensure_ascii=False)),
    ).fetchone()
    return int(row["roster_no"])


def _insert_events(conn, *, roster_no: int, reason: str,
                   events: list[dict[str, Any]]) -> None:
    if not events:
        return
    if _consume_archive_failure():
        raise ArchiveFailed(
            "清单进出事件留档失败（演练注入）：本笔同步/换订事务已整体回滚，"
            "下游清单、订阅与同步水位均未改变。"
        )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO roster_membership
                (roster_no, alert_id, alert_no, change_kind, reason, site_code, detail)
            VALUES (%(roster_no)s, %(alert_id)s, %(alert_no)s, %(change_kind)s,
                    %(reason)s, %(site_code)s, %(detail)s)
            """,
            [
                {
                    "roster_no": roster_no,
                    "alert_id": e["alert_id"],
                    "alert_no": e["alert_no"],
                    "change_kind": e["change_kind"],
                    "reason": reason,
                    "site_code": e["site_code"],
                    "detail": json.dumps(e.get("detail", {}), ensure_ascii=False),
                }
                for e in events
            ],
        )


# ---------------- V1 基线 ----------------

def ensure_baseline(conn) -> int | None:
    """若留档尚未建立，则把下游 alerts 现存清单整体记为 V1 基线。

    必须在持有 ops_lock、且与调用方处于同一事务上下文时调用。
    返回建立的基线版号；已存在基线时返回 None。
    """
    if current_roster_no(conn) > 0:
        return None
    rows = conn.execute(
        """
        SELECT id, alert_no, site_code, status
          FROM alerts
         ORDER BY site_code, alert_no
        """
    ).fetchall()
    sub = conn.execute("SELECT site_codes FROM subscription WHERE id = 1").fetchone()
    sites = list(sub["site_codes"]) if sub is not None else []
    roster_no = _insert_version(
        conn,
        reason="baseline",
        trigger_ref=None,
        sites=sites,
        alert_count=len(rows),
        enters=len(rows),
        exits=0,
        detail={"note": "启用留档：以下游实存清单为首版 V1", "baseline_alerts": len(rows)},
    )
    _insert_events(
        conn,
        roster_no=roster_no,
        reason="baseline",
        events=[
            {
                "alert_id": r["id"],
                "alert_no": r["alert_no"],
                "change_kind": "enter",
                "site_code": r["site_code"],
                "detail": {"status": r["status"], "baseline": True},
            }
            for r in rows
        ],
    )
    logger.info("roster baseline V%s archived with %s alerts", roster_no, len(rows))
    return roster_no


# ---------------- 同步批次留档（增量，点查不扫全表） ----------------

def archive_sync_batch(conn, *, sites: list[str], from_cursor: int, to_cursor: int,
                       present_ids: set, applied: list[dict[str, Any]]) -> int | None:
    """为一个同步批次计算净进出并留档。

    ``present_ids`` 是本批涉及 alert_id 在应用变更**之前**是否已在下游清单内
    （一次 ``id = ANY(...)`` 主键点查得到，不扫整张清单）；
    ``applied`` 是批内每个源变更对应告警的最终状态（同 id 已合并为最后一条）。

    返回新版号；本批无净进出时返回 None（不分配版号）。
    """
    events: list[dict[str, Any]] = []
    for alert in applied:
        aid = alert["id"]
        in_scope = alert["site_code"] in sites
        was_present = aid in present_ids
        if in_scope and not was_present:
            events.append({
                "alert_id": aid, "alert_no": alert["alert_no"],
                "change_kind": "enter", "site_code": alert["site_code"],
                "detail": {"cursor": to_cursor, "source_version": alert["version"]},
            })
        elif not in_scope and was_present:
            events.append({
                "alert_id": aid, "alert_no": alert["alert_no"],
                "change_kind": "exit", "site_code": alert["site_code"],
                "detail": {"cursor": to_cursor,
                           "note": "改派后越出当前订阅范围"},
            })
        # 在册且仍在册（含撤销/原样重写/辖区内改派）、或本就不在册且仍越界：
        # 都不产生进出事件。

    if not events:
        return None

    enters = sum(1 for e in events if e["change_kind"] == "enter")
    exits = len(events) - enters
    roster_no = _insert_version(
        conn,
        reason="sync",
        trigger_ref=to_cursor,
        sites=sites,
        alert_count=_alert_count(conn),
        enters=enters,
        exits=exits,
        detail={"from_cursor": from_cursor, "to_cursor": to_cursor},
    )
    _insert_events(conn, roster_no=roster_no, reason="sync", events=events)
    logger.info(
        "roster V%s archived by sync batch cursor %s->%s enters=%s exits=%s",
        roster_no, from_cursor, to_cursor, enters, exits,
    )
    return roster_no


# ---------------- 换订留档（整单替换，按旧/新快照差集） ----------------

def archive_switch(conn, *, old_rows: list[dict[str, Any]],
                   old_sites: list[str], new_sites: list[str],
                   generation: int, snapshot_cursor: int,
                   snapshot: list[dict[str, Any]]) -> int:
    """换订事务内调用：按旧清单与新快照的差集记录整批进出并分配新版号。

    ``old_rows`` 必须在 DELETE 旧清单之前捕获（id/alert_no/site_code）。
    """
    old_by_id = {r["id"]: r for r in old_rows}
    new_by_id = {a["id"]: a for a in snapshot}

    events: list[dict[str, Any]] = []
    for aid, a in new_by_id.items():
        if aid not in old_by_id:
            events.append({
                "alert_id": aid, "alert_no": a["alert_no"],
                "change_kind": "enter", "site_code": a["site_code"],
                "detail": {"generation": generation, "snapshot_cursor": snapshot_cursor},
            })
    for aid, old in old_by_id.items():
        if aid not in new_by_id:
            events.append({
                "alert_id": aid, "alert_no": old["alert_no"],
                "change_kind": "exit", "site_code": old["site_code"],
                "detail": {"generation": generation,
                           "note": "换订后不在新订阅辖区"},
            })

    enters = sum(1 for e in events if e["change_kind"] == "enter")
    exits = len(events) - enters
    roster_no = _insert_version(
        conn,
        reason="switch",
        trigger_ref=generation,
        sites=new_sites,
        alert_count=len(snapshot),
        enters=enters,
        exits=exits,
        detail={
            "generation": generation,
            "old_sites": old_sites,
            "new_sites": new_sites,
            "snapshot_cursor": snapshot_cursor,
        },
    )
    _insert_events(conn, roster_no=roster_no, reason="switch", events=events)
    logger.info(
        "roster V%s archived by switch G%s enters=%s exits=%s",
        roster_no, generation, enters, exits,
    )
    return roster_no


# ---------------- 回查 API（只读下游库，源库断开仍可用） ----------------

def get_current_roster() -> dict[str, Any] | None:
    with db_connect(settings.downstream_dsn) as conn:
        row = conn.execute(
            "SELECT * FROM roster_versions ORDER BY roster_no DESC LIMIT 1"
        ).fetchone()
        return row


def list_versions(limit: int = 30) -> list[dict[str, Any]]:
    with db_connect(settings.downstream_dsn) as conn:
        return list(conn.execute(
            "SELECT * FROM roster_versions ORDER BY roster_no DESC LIMIT %s",
            (max(1, min(limit, 200)),),
        ).fetchall())


def lookup_membership(alert_no: str, roster_no: int) -> dict[str, Any]:
    """回查某告警在指定清单版号是否在册，并列出其此前每次进出的版号与原因。"""
    alert_no = (alert_no or "").strip()
    if not alert_no:
        raise ValueError("告警编号不能为空")
    try:
        roster_no = int(roster_no)
    except (TypeError, ValueError) as exc:
        raise ValueError("清单版号必须是整数") from exc

    with db_connect(settings.downstream_dsn) as conn:
        first_no = first_roster_no(conn)
        if first_no == 0:
            raise ValueError("留档尚未建立（下游还没有任何清单版号）")
        latest_no = current_roster_no(conn)
        if roster_no > latest_no:
            raise LookupError(f"清单版号 V{roster_no} 尚不存在（现行版号 V{latest_no}）")

        history = list(conn.execute(
            """
            SELECT roster_no, alert_no, change_kind, reason, site_code, detail, created_at
              FROM roster_membership
             WHERE alert_no = %s
             ORDER BY roster_no ASC, id ASC
            """,
            (alert_no,),
        ).fetchall())

        if roster_no < first_no:
            # 首版之前没有任何留档，无法核实
            return {
                "alert_no": alert_no,
                "query_roster_no": roster_no,
                "first_roster_no": first_no,
                "current_roster_no": latest_no,
                "verifiable": False,
                "on_roster": None,
                "message": f"V{roster_no} 早于首版 V{first_no}，该版在册状态无法核实",
                "history": history,
            }

        at_event = conn.execute(
            """
            SELECT * FROM roster_membership
             WHERE alert_no = %s AND roster_no <= %s
             ORDER BY roster_no DESC, id DESC
             LIMIT 1
            """,
            (alert_no, roster_no),
        ).fetchone()

        on_roster = bool(at_event and at_event["change_kind"] == "enter")
        ever_seen = at_event is not None
        if not ever_seen:
            message = f"截至 V{roster_no}，{alert_no} 从未进入过下游清单（不在册）"
        elif on_roster:
            message = f"{alert_no} 在 V{roster_no} 在册（最近一次进出：V{at_event['roster_no']} {at_event['change_kind']}，原因 {at_event['reason']}）"
        else:
            message = f"{alert_no} 在 V{roster_no} 不在册（最近一次进出：V{at_event['roster_no']} {at_event['change_kind']}，原因 {at_event['reason']}）"

        return {
            "alert_no": alert_no,
            "query_roster_no": roster_no,
            "first_roster_no": first_no,
            "current_roster_no": latest_no,
            "verifiable": True,
            "on_roster": on_roster,
            "latest_event_roster_no": at_event["roster_no"] if at_event else None,
            "message": message,
            "history": history,
        }
