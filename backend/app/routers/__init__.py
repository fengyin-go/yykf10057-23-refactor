"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import quality, resource, pipeline

# 固定路径（质量对账、管道）必须排在 /api/{module} 资源路由之前，
# 否则 /api/pipeline/quality-stats、/api/quality/reports/... 会被动态路径抢先匹配。
ROUTERS = [quality, pipeline, resource]
