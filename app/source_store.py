"""源告警库访问层：登记 / 改派 / 撤销 / 查询。

所有写操作都在同一个 PostgreSQL 事务里完成“改 alerts + 追加 source_changes”，
因此下游通过出箱读到的每条变更都对应一次已提交的告警状态；
换订快照与变更水位也能在同一个可重复读事务里取得一致视图。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from psycopg.errors import UniqueViolation

from .config import settings
from .db import db_connect
from .errors import NotFound

SEVERITIES = {"info", "warning", "critical"}


def _now_alert_no() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"ALM-{stamp}-{uuid.uuid4().hex[:6].upper()}"


def list_alerts(
    *,
    site: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 500,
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
    sql += " ORDER BY created_at DESC, alert_no DESC LIMIT %s"
    params.append(max(1, min(limit, 2000)))
    with db_connect(settings.source_dsn) as conn:
        return list(conn.execute(sql, params).fetchall())


def list_sites() -> list[str]:
    with db_connect(settings.source_dsn) as conn:
        rows = conn.execute(
            "SELECT DISTINCT site_code FROM alerts ORDER BY site_code"
        ).fetchall()
    return [r["site_code"] for r in rows]


def get_alert(alert_no: str) -> dict[str, Any]:
    with db_connect(settings.source_dsn) as conn:
        row = conn.execute(
            "SELECT * FROM alerts WHERE alert_no = %s", (alert_no,)
        ).fetchone()
    if row is None:
        raise NotFound(f"源告警不存在：{alert_no}")
    return row


def create_alert(
    *,
    site_code: str,
    title: str,
    severity: str = "info",
    alert_no: str | None = None,
) -> dict[str, Any]:
    site_code = site_code.strip()
    title = title.strip()
    if not site_code:
        raise ValueError("site_code 不能为空")
    if not title:
        raise ValueError("title 不能为空")
    if severity not in SEVERITIES:
        raise ValueError(f"severity 必须是 {sorted(SEVERITIES)}")

    candidate = (alert_no.strip() if alert_no and alert_no.strip() else None) or _now_alert_no()
    alert_id = uuid.uuid4()

    with db_connect(settings.source_dsn) as conn:
        try:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO alerts
                        (id, alert_no, site_code, title, severity, status, version)
                    VALUES (%s, %s, %s, %s, %s, 'active', 1)
                    """,
                    (alert_id, candidate, site_code, title, severity),
                )
                conn.execute(
                    """
                    INSERT INTO source_changes (alert_id, alert_no, kind, version)
                    VALUES (%s, %s, 'created', 1)
                    """,
                    (alert_id, candidate),
                )
        except UniqueViolation as exc:
            if alert_no:
                raise ValueError(f"告警编号已存在：{candidate}") from exc
            # 自动编号极小概率碰撞：换一个编号重试一次
            candidate = _now_alert_no()
            alert_id = uuid.uuid4()
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO alerts
                        (id, alert_no, site_code, title, severity, status, version)
                    VALUES (%s, %s, %s, %s, %s, 'active', 1)
                    """,
                    (alert_id, candidate, site_code, title, severity),
                )
                conn.execute(
                    """
                    INSERT INTO source_changes (alert_id, alert_no, kind, version)
                    VALUES (%s, %s, 'created', 1)
                    """,
                    (alert_id, candidate),
                )
    return get_alert(candidate)


def reassign_alert(alert_no: str, new_site: str) -> dict[str, Any]:
    new_site = new_site.strip()
    if not new_site:
        raise ValueError("新站点 site_code 不能为空")

    with db_connect(settings.source_dsn) as conn:
        with conn.transaction():
            row = conn.execute(
                """
                UPDATE alerts
                   SET site_code = %s,
                       version = version + 1,
                       updated_at = now()
                 WHERE alert_no = %s
                RETURNING *
                """,
                (new_site, alert_no),
            ).fetchone()
            if row is None:
                raise NotFound(f"源告警不存在：{alert_no}")
            conn.execute(
                """
                INSERT INTO source_changes (alert_id, alert_no, kind, version)
                VALUES (%s, %s, 'updated', %s)
                """,
                (row["id"], alert_no, row["version"]),
            )
    return row


def revoke_alert(alert_no: str) -> dict[str, Any]:
    """撤销告警。已撤销则幂等返回当前状态，不重复产生变更。"""
    with db_connect(settings.source_dsn) as conn:
        with conn.transaction():
            row = conn.execute(
                """
                UPDATE alerts
                   SET status = 'revoked',
                       revoked_at = now(),
                       version = version + 1,
                       updated_at = now()
                 WHERE alert_no = %s AND status = 'active'
                RETURNING *
                """,
                (alert_no,),
            ).fetchone()
            if row is not None:
                conn.execute(
                    """
                    INSERT INTO source_changes (alert_id, alert_no, kind, version)
                    VALUES (%s, %s, 'revoked', %s)
                    """,
                    (row["id"], alert_no, row["version"]),
                )
                return row
        # 没有更新到：区分“不存在”与“已撤销”
        existing = conn.execute(
            "SELECT * FROM alerts WHERE alert_no = %s", (alert_no,)
        ).fetchone()
        if existing is None:
            raise NotFound(f"源告警不存在：{alert_no}")
        return existing
