"""拾影工坊 · 音视频采集与转写结构化平台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8005
健康检查：GET /api/health
"""
from __future__ import annotations

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import ROUTERS
from app.services.shard_vault import vault
from app.store import store

app = FastAPI(title="拾影工坊 · 音视频采集与转写结构化平台", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def persist_state_after_mutation(request: Request, call_next):
    """任何 /api 写操作完成后原子快照内存表，保证登记状态可随重启恢复。

    实际片段字节与回执由 ShardVault 自行即时落盘；这里只兜底通用资源表。
    """
    response = await call_next(request)
    if request.url.path.startswith("/api") and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        try:
            store.save_snapshot()
        except Exception:
            pass
    return response


@app.on_event("startup")
def _reconcile_vault_on_startup() -> None:
    # 导入时已扫描一次；启动钩子再显式对账，日志/探针可感知恢复结果。
    summary = vault.reconcile()
    print(f"[shard-vault] startup reconcile: {summary}")

@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
for module in ROUTERS:
    app.include_router(module.router)
