"""FastAPI 网页与 JSON API。

页面：GET /            值班台换订控制台（static/index.html）
源告警：/api/source/*  登记、改派、撤销、查询（写源库）
下游：  /api/downstream/* 查询下游实存告警 / 订阅 / 审计（只读下游库）
换订：  POST /api/subscription/switch   原子整体换订
同步：  POST /api/sync/run、GET /api/sync/status
运维：  GET /api/health、POST /api/admin/reset（ALLOW_RESET=1）
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import downstream_store, source_store, sync
from .config import settings
from .db import ping
from .errors import DutyError
from .schema import init_all_schemas
from .seed import NEW_SITES, OLD_SITES, OVERLAP_SITES, seed_all

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("duty.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 容器场景下 compose 的 healthcheck 已保证两库就绪；这里再做有限重试，
    # 方便裸机/本地直接 uvicorn 启动。
    for name, dsn in (("source", settings.source_dsn),
                      ("downstream", settings.downstream_dsn)):
        last = None
        for attempt in range(30):
            ok, detail = ping(dsn, timeout=3.0)
            if ok:
                logger.info("%s PostgreSQL reachable", name)
                break
            last = detail
            logger.warning("waiting for %s PostgreSQL (%s)", name, detail)
            time.sleep(1)
        else:
            logger.error("%s PostgreSQL unreachable after retries: %s", name, last)

    init_all_schemas()
    if settings.seed_on_start:
        info = seed_all()
        logger.info("seed ensured: %s", info)
    sync.start_background_sync()
    logger.info("duty-desk web ready")
    try:
        yield
    finally:
        sync.stop_background_sync()


app = FastAPI(
    title="值班台站点换订与告警同步",
    version="1.0.0",
    description="双 PostgreSQL 实例：源告警库 + 下游副本库；支持重叠站点原子换订与失败回滚。",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------- 异常处理 ----------------

@app.exception_handler(DutyError)
async def _duty_error_handler(_: Request, exc: DutyError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.exception_handler(ValueError)
async def _value_error_handler(_: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# ---------------- 请求模型 ----------------

class AlertCreateIn(BaseModel):
    alert_no: str | None = Field(default=None, max_length=40)
    site_code: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    severity: Literal["info", "warning", "critical"] = "info"

    @field_validator("alert_no")
    @classmethod
    def _clean_no(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class ReassignIn(BaseModel):
    site_code: str = Field(min_length=1, max_length=64)

    @field_validator("site_code")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class SwitchIn(BaseModel):
    site_codes: list[str] = Field(min_length=1, max_length=20)
    inject_failure: Literal["downstream_commit"] | None = None


# ---------------- 页面 ----------------

@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


# ---------------- 健康 / 元信息 ----------------

@app.get("/api/health", tags=["ops"])
def health() -> dict[str, Any]:
    source_ok, source_detail = ping(settings.source_dsn)
    downstream_ok, downstream_detail = ping(settings.downstream_dsn)
    return {
        "status": "ok" if (source_ok and downstream_ok) else "degraded",
        "source_db": {"ok": source_ok, "detail": source_detail},
        "downstream_db": {"ok": downstream_ok, "detail": downstream_detail},
        "sync": sync.get_sync_status(),
        "allow_reset": settings.allow_reset,
    }


@app.get("/api/meta/sample", tags=["meta"])
def sample_meta() -> dict[str, Any]:
    return {
        "old_sites": OLD_SITES,
        "new_sites": NEW_SITES,
        "overlap_sites": OVERLAP_SITES,
        "description": "旧辖区 EAST+RIVERSIDE，新辖区 RIVERSIDE+WEST，RIVERSIDE 为重叠站点",
    }


# ---------------- 源告警 ----------------

@app.get("/api/source/alerts", tags=["source"])
def source_list_alerts(
    site: str | None = Query(default=None),
    status: str | None = Query(default=None, pattern="^(active|revoked)$"),
    q: str | None = Query(default=None),
) -> dict[str, Any]:
    items = source_store.list_alerts(site=site, status=status, q=q)
    return {"count": len(items), "items": items}


@app.get("/api/source/sites", tags=["source"])
def source_list_sites() -> dict[str, Any]:
    return {"sites": source_store.list_sites()}


@app.post("/api/source/alerts", status_code=201, tags=["source"])
def source_create_alert(body: AlertCreateIn) -> dict[str, Any]:
    alert = source_store.create_alert(
        alert_no=body.alert_no,
        site_code=body.site_code,
        title=body.title,
        severity=body.severity,
    )
    return {"ok": True, "alert": alert,
            "message": f"源告警 {alert['alert_no']} 已登记（变更已入出箱，等待同步）"}


@app.post("/api/source/alerts/{alert_no}/reassign", tags=["source"])
def source_reassign(alert_no: str, body: ReassignIn) -> dict[str, Any]:
    alert = source_store.reassign_alert(alert_no, body.site_code)
    return {"ok": True, "alert": alert,
            "message": f"源告警 {alert_no} 已改派到 {body.site_code}"}


@app.post("/api/source/alerts/{alert_no}/revoke", tags=["source"])
def source_revoke(alert_no: str) -> dict[str, Any]:
    alert = source_store.revoke_alert(alert_no)
    return {"ok": True, "alert": alert,
            "message": f"源告警 {alert_no} 已撤销"}


# ---------------- 下游查询（只依赖下游实例） ----------------

@app.get("/api/downstream/subscription", tags=["downstream"])
def downstream_subscription() -> dict[str, Any]:
    sub = downstream_store.get_subscription()
    if sub is None:
        return {"subscription": None, "site_counts": []}
    return {"subscription": sub, "site_counts": downstream_store.site_counts()}


@app.get("/api/downstream/alerts", tags=["downstream"])
def downstream_list_alerts(
    site: str | None = Query(default=None),
    status: str | None = Query(default=None, pattern="^(active|revoked)$"),
    q: str | None = Query(default=None),
) -> dict[str, Any]:
    items = downstream_store.list_replica_alerts(site=site, status=status, q=q)
    return {"count": len(items), "items": items,
            "note": "数据全部来自下游 PostgreSQL 实例；源库断开时本接口仍可查询"}


@app.get("/api/downstream/switch-history", tags=["downstream"])
def downstream_switch_history(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    return {"items": downstream_store.switch_history(limit)}


@app.get("/api/downstream/sync-log", tags=["downstream"])
def downstream_sync_log(limit: int = Query(default=30, ge=1, le=100)) -> dict[str, Any]:
    return {"items": downstream_store.sync_log(limit)}


# ---------------- 换订与同步 ----------------

@app.post("/api/subscription/switch", tags=["switch"])
def switch_subscription(body: SwitchIn) -> dict[str, Any]:
    return sync.switch_subscription(
        body.site_codes, inject_failure=body.inject_failure
    )


@app.post("/api/sync/run", tags=["sync"])
def run_sync() -> dict[str, Any]:
    return sync.sync_once()


@app.get("/api/sync/status", tags=["sync"])
def sync_status() -> dict[str, Any]:
    return sync.get_sync_status()


# ---------------- 演示重置（试跑脚本用） ----------------

@app.post("/api/admin/reset", tags=["admin"])
def admin_reset() -> dict[str, Any]:
    if not settings.allow_reset:
        raise DutyError("重置接口未启用（设置 ALLOW_RESET=1 后可用）", status_code=403)
    return sync.reset_demo_and_sync()
