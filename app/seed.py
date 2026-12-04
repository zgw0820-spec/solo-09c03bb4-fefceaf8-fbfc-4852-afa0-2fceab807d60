"""重叠站点换订样例的幂等种子数据。

辖区（站点）设计
----------------
旧订阅 OLD_SITES = ["EAST", "RIVERSIDE"]   城东片区 + 滨江片区
新订阅 NEW_SITES = ["RIVERSIDE", "WEST"]   滨江片区 + 城西片区
重叠站点 = RIVERSIDE（滨江）—— 换订前后都在订阅内，用于验证重叠辖区的连续性。

种子告警覆盖试跑需要的所有情形：
- 0001 EAST      旧辖区独有，换订后应从下游清单消失
- 0002 RIVERSIDE 重叠站点且全程不动，换订前后都应在
- 0003 RIVERSIDE 准备期改派到 WEST（重叠 -> 新辖区），换订清单必须体现新站点
- 0004 WEST      新辖区独有，换订后出现
- 0005 EAST      准备期撤销（旧辖区内撤销），旧同步先镜像为 revoked
- 0006 WEST      准备期撤销（新辖区内撤销），换订清单中必须是 revoked
- 0007 RIVERSIDE 准备期撤销（重叠站点撤销），换订清单中必须是 revoked
- 0008 EAST      准备期改派到 WEST（旧 -> 新），旧同步会因越界先删除，
                  换订快照又按新站点完整纳入
- 0009 RIVERSIDE 重叠站点，全程不动
"""

from __future__ import annotations

import uuid

from .config import settings
from .db import db_connect

#: 旧辖区站点（初始订阅）
OLD_SITES = ["EAST", "RIVERSIDE"]
#: 新辖区站点（换订目标）
NEW_SITES = ["RIVERSIDE", "WEST"]
#: 重叠站点
OVERLAP_SITES = ["RIVERSIDE"]

NAMESPACE = uuid.UUID("6f3c9d2a-1b4e-4f7a-9c2d-8e5b6a7f8001")

# (alert_no, site_code, title, severity, status)
SEED_ALERTS: list[tuple[str, str, str, str, str]] = [
    ("ALM-2026-0001", "EAST", "城东主干管线压力异常", "warning", "active"),
    ("ALM-2026-0002", "RIVERSIDE", "滨江泵站液位超限", "critical", "active"),
    ("ALM-2026-0003", "RIVERSIDE", "滨江路段井盖移位", "info", "active"),
    ("ALM-2026-0004", "WEST", "城西变电站温度告警", "warning", "active"),
    ("ALM-2026-0005", "EAST", "城东信号灯故障", "info", "active"),
    ("ALM-2026-0006", "WEST", "城西管网流量突变", "critical", "active"),
    ("ALM-2026-0007", "RIVERSIDE", "滨江桥梁振动监测", "warning", "active"),
    ("ALM-2026-0008", "EAST", "城东商圈客流拥堵", "info", "active"),
    ("ALM-2026-0009", "RIVERSIDE", "滨江码头烟火探测", "warning", "active"),
]


def deterministic_id(alert_no: str) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, f"duty-desk:{alert_no}")


def seed_source_if_empty() -> int:
    """源库为空时写入样例告警，并为每条追加 created 变更（供初始同步消费）。

    返回写入的告警条数。已存在数据时不做任何改动（容器重启保留现场）。
    """
    with db_connect(settings.source_dsn) as conn:
        count = conn.execute("SELECT count(*) AS n FROM alerts").fetchone()["n"]
        if count > 0:
            return 0
        # 结束上面的只读隐式事务，使下面的 transaction() 成为真正的外层事务
        conn.commit()
        with conn.transaction():
            for alert_no, site, title, severity, status in SEED_ALERTS:
                alert_id = deterministic_id(alert_no)
                revoked_at = "now()" if status == "revoked" else None
                conn.execute(
                    """
                    INSERT INTO alerts
                        (id, alert_no, site_code, title, severity, status, version,
                         created_at, updated_at, revoked_at)
                    VALUES (%s, %s, %s, %s, %s, %s, 1, now(), now(),
                            CASE WHEN %s THEN now() ELSE NULL END)
                    """,
                    (alert_id, alert_no, site, title, severity, status, status == "revoked"),
                )
                conn.execute(
                    """
                    INSERT INTO source_changes (alert_id, alert_no, kind, version)
                    VALUES (%s, %s, 'created', 1)
                    """,
                    (alert_id, alert_no),
                )
        return len(SEED_ALERTS)


def ensure_downstream_subscription() -> bool:
    """确保下游存在 id=1 的订阅行；没有则写入旧辖区订阅（代次 1，水位 0）。"""
    with db_connect(settings.downstream_dsn) as conn:
        row = conn.execute("SELECT id FROM subscription WHERE id = 1").fetchone()
        if row is not None:
            return False
        conn.commit()  # 结束只读隐式事务
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO subscription (id, site_codes, generation, cursor_change_id,
                                          status, note)
                VALUES (1, %s, 1, 0, 'active', '初始订阅：旧辖区（样例）')
                """,
                (OLD_SITES,),
            )
        return True


def seed_all() -> dict:
    """启动时调用：幂等播种两库。"""
    seeded_alerts = seed_source_if_empty()
    created_sub = ensure_downstream_subscription()
    return {
        "seeded_source_alerts": seeded_alerts,
        "created_subscription": created_sub,
        "old_sites": OLD_SITES,
        "new_sites": NEW_SITES,
        "overlap_sites": OVERLAP_SITES,
    }


def wipe_all_demo_data() -> None:
    """重置演示：清空两库业务数据（含审计表），序列重置。

    仅在 ALLOW_RESET=1 时由 /api/admin/reset 调用。
    """
    with db_connect(settings.source_dsn) as conn:
        with conn.transaction():
            conn.execute("TRUNCATE source_changes, alerts RESTART IDENTITY")
    with db_connect(settings.downstream_dsn) as conn:
        with conn.transaction():
            conn.execute(
                "TRUNCATE roster_membership, roster_versions, sync_log, "
                "switch_history, alerts, subscription RESTART IDENTITY"
            )
