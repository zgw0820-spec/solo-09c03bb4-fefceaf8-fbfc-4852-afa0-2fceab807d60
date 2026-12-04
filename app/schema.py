"""两个 PostgreSQL 实例的表结构（启动时幂等创建）。

源库 source-db
--------------
alerts          源告警主表（登记 / 改派 site_code / 撤销 status=revoked）
source_changes  事务型变更出箱（outbox）：每条告警写入与告警变更同一事务追加，
                增量同步按 id 顺序消费，保证不丢、不乱序。

下游库 downstream-db
--------------------
subscription    单行表（id=1）：当前生效的订阅站点集合、代次 generation、
                增量同步水位 cursor_change_id。换订的原子提交与旧订阅保留
                都围绕这一行与 alerts 的整体替换完成。
alerts          下游实存告警：始终是“当前订阅范围”的物化清单，
                换订时在一个事务内 DELETE + 批量 INSERT 整体替换。
switch_history  换订审计（成功/失败都记录）。
sync_log        同步批次与换订动作日志。
"""

from __future__ import annotations

from .config import settings
from .db import db_connect

SOURCE_DDL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS alerts (
        id           UUID PRIMARY KEY,
        alert_no     TEXT NOT NULL UNIQUE,
        site_code    TEXT NOT NULL,
        title        TEXT NOT NULL,
        severity     TEXT NOT NULL DEFAULT 'info'
                     CHECK (severity IN ('info','warning','critical')),
        status       TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active','revoked')),
        version      BIGINT NOT NULL DEFAULT 1,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        revoked_at   TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_source_alerts_site ON alerts (site_code)",
    "CREATE INDEX IF NOT EXISTS idx_source_alerts_status ON alerts (status)",
    """
    CREATE TABLE IF NOT EXISTS source_changes (
        id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        alert_id    UUID NOT NULL,
        alert_no    TEXT NOT NULL,
        kind        TEXT NOT NULL,
        version     BIGINT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_source_changes_id ON source_changes (id)",
    "CREATE INDEX IF NOT EXISTS idx_source_changes_alert ON source_changes (alert_id)",
]

DOWNSTREAM_DDL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS subscription (
        id                 INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        site_codes         TEXT[] NOT NULL,
        generation         BIGINT NOT NULL DEFAULT 1,
        cursor_change_id   BIGINT NOT NULL DEFAULT 0,
        status             TEXT NOT NULL DEFAULT 'active',
        note               TEXT,
        created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
        switched_at        TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alerts (
        id                UUID PRIMARY KEY,
        alert_no          TEXT NOT NULL UNIQUE,
        site_code         TEXT NOT NULL,
        title             TEXT NOT NULL,
        severity          TEXT NOT NULL,
        status            TEXT NOT NULL,
        version           BIGINT NOT NULL,
        source_updated_at TIMESTAMPTZ,
        synced_at         TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ds_alerts_site ON alerts (site_code)",
    "CREATE INDEX IF NOT EXISTS idx_ds_alerts_status ON alerts (status)",
    """
    CREATE TABLE IF NOT EXISTS switch_history (
        id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        generation      BIGINT NOT NULL,
        old_sites       TEXT[] NOT NULL,
        new_sites       TEXT[] NOT NULL,
        snapshot_cursor BIGINT NOT NULL DEFAULT 0,
        alert_count     INTEGER NOT NULL DEFAULT 0,
        result          TEXT NOT NULL,
        stage           TEXT,
        error           TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_log (
        id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        direction   TEXT NOT NULL DEFAULT 'sync',
        action      TEXT NOT NULL,
        detail      TEXT,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
]


def init_source_schema() -> None:
    with db_connect(settings.source_dsn) as conn:
        for statement in SOURCE_DDL:
            conn.execute(statement)
        conn.commit()


def init_downstream_schema() -> None:
    with db_connect(settings.downstream_dsn) as conn:
        for statement in DOWNSTREAM_DDL:
            conn.execute(statement)
        conn.commit()


def init_all_schemas() -> None:
    init_source_schema()
    init_downstream_schema()
