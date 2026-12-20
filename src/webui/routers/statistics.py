from fastapi import APIRouter, HTTPException, Query

from src.common.logger import get_logger
from src.services.model_task_usage_service import get_model_task_usage
from src.services.statistics_service import (
    get_dashboard_statistics,
    get_detailed_statistics_snapshot,
)
from src.webui.schemas.statistics import DashboardData, DetailedStatisticsData

logger = get_logger("webui.statistics")

router = APIRouter(prefix="/statistics", tags=["statistics"])


@router.get("/task-usage")
def get_task_usage(
    task_name: str = Query(..., min_length=1, max_length=100),
    hours: int = Query(24, ge=1, le=168),
):
    """同步端点在线程池查询，避免统计读取阻塞 WebUI 事件循环。"""
    return get_model_task_usage(task_name, hours)


@router.get("/detailed", response_model=DetailedStatisticsData)
def get_detailed_statistics() -> DetailedStatisticsData:
    """获取详细统计快照。"""

    snapshot = get_detailed_statistics_snapshot()
    if snapshot is None:
        raise HTTPException(status_code=503, detail="详细统计正在生成，请稍后重试")
    return snapshot


@router.get("/dashboard", response_model=DashboardData)
async def get_dashboard_data(hours: int = Query(24, ge=1, le=720)) -> DashboardData:
    """获取仪表盘统计数据。"""
    return await get_dashboard_statistics(hours=hours)
