"""年度报告 API 路由：常规统计使用同步 def 走受限线程池，实时 LLM 寄语切到主循环执行。"""

from fastapi import APIRouter, Body, HTTPException, Path, Query

from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.services.annual_report_service import (
    generate_annual_owner_message,
    get_annual_report,
    get_annual_report_meta,
)
from src.webui.schemas.annual_report import (
    AnnualOwnerMessageRequest,
    AnnualOwnerMessageResponse,
    AnnualReportMetaResponse,
    AnnualReportResponse,
)

router = APIRouter(prefix="/annual-report", tags=["Annual Report"])
logger = get_logger("webui.annual_report")


@router.get("/meta", response_model=AnnualReportMetaResponse)
def get_annual_report_meta_endpoint() -> AnnualReportMetaResponse:
    """获取年度报告可用年份、消息分级摘要与 Bot 基础档案。"""
    return get_annual_report_meta()


@router.get("/{year}", response_model=AnnualReportResponse)
def get_annual_report_endpoint(
    year: int = Path(..., ge=2000, le=2100, description="统计年份"),
    include_local: bool = Query(False, description="是否包含本地调试聊天流"),
    refresh: bool = Query(False, description="是否绕过本地缓存强制重算"),
) -> AnnualReportResponse:
    """获取指定年份的年度报告数据。"""
    return get_annual_report(year=year, include_local=include_local, refresh=refresh)


@router.post("/{year}/owner-message", response_model=AnnualOwnerMessageResponse)
async def generate_annual_owner_message_endpoint(
    year: int = Path(..., ge=2000, le=2100, description="统计年份"),
    body: AnnualOwnerMessageRequest = Body(default_factory=AnnualOwnerMessageRequest),
) -> AnnualOwnerMessageResponse:
    """结合机器人人格设定实时生成写给主人的年度寄语。"""
    try:
        return await run_on_main_loop(generate_annual_owner_message(year=year, locale=body.locale, vow=body.vow))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception(f"生成年度主人寄语失败: year={year}")
        raise HTTPException(status_code=502, detail=f"生成失败：{exc}") from exc
