"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

shard_assets 含 /api/media_shard/fragments 等固定路径，必须排在通用
/api/{module}/{entry_id} 资源路由之前注册，避免被动态路径匹配。
"""
from __future__ import annotations

from app.routers import resource, shard_assets

ROUTERS = [shard_assets, resource]
