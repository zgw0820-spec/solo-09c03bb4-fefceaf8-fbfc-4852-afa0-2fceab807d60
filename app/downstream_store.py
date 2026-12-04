"""下游副本库访问层：订阅配置、实存告警查询、审计记录。

注意：这里的所有查询都只连接下游实例。源库断开时，
网页的“查询下游实存告警 / 当前订阅 / 换订记录”仍然可用。
"""

from __future__ import annotations

from typing import Any

from .config import settings
from .db import db_connect


def get_subscription(conn=None) -> dict[str, Any] | None:
    sql = "SELECT * FROM subscription WHERE id = 1"
    if conn is not None:
        return conn.execute(sql).fetchone()
    with db_connect(settings.downstream_dsn) as c:
        return c.execute(sql).fetchone()


def list_replica_alerts(
    *,
    site: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM alerts WHERE 1=1"
    params: list[Any] = []
    if site:
        sql += " AND site_code = %s"
        params.append(site.strip())
    if status:
        sql += " AND status = %s"
        params.append(status.strip())
    if q:
        sql += " AND (alert_no ILIKE %s OR title ILIKE %s)"
        like = f"%{q.strip()}%"
        params.extend([like, like])
    sql += " ORDER BY site_code, alert_no LIMIT %s"
    params.append(max(1, min(limit, 5000)))
    with db_connect(settings.downstream_dsn) as conn:
        return list(conn.execute(sql, params).fetchall())


def replica_count() -> int:
    with db_connect(settings.downstream_dsn) as conn:
        return conn.execute("SELECT count(*) AS n FROM alerts").fetchone()["n"]


def switch_history(limit: int = 20) -> list[dict[str, Any]]:
    with db_connect(settings.downstream_dsn) as conn:
        return list(
            conn.execute(
                "SELECT * FROM switch_history ORDER BY id DESC LIMIT %s",
                (max(1, min(limit, 100)),),
            ).fetchall()
        )


def sync_log(limit: int = 30) -> list[dict[str, Any]]:
    with db_connect(settings.downstream_dsn) as conn:
        return list(
            conn.execute(
                "SELECT * FROM sync_log ORDER BY id DESC LIMIT %s",
                (max(1, min(limit, 100)),),
            ).fetchall()
        )


def site_counts() -> list[dict[str, Any]]:
    with db_connect(settings.downstream_dsn) as conn:
        return list(
            conn.execute(
                """
                SELECT site_code,
                       count(*) AS total,
                       count(*) FILTER (WHERE status = 'active') AS active,
                       count(*) FILTER (WHERE status = 'revoked') AS revoked
                  FROM alerts
                 GROUP BY site_code
                 ORDER BY site_code
                """
            ).fetchall()
        )
