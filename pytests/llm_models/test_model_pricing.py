from datetime import datetime
from typing import Tuple

import pytest

from src.config.model_configs import ModelInfo, ModelPricePeriod
from src.llm_models.model_client.base_client import UsageRecord
from src.llm_models.utils import LLMUsageRecorder


def _local_dt(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    """构造带当前服务器本地时区的 datetime，确保跨时区测试一致。"""
    local_tz = datetime.now().astimezone().tzinfo
    assert local_tz is not None
    return datetime(year, month, day, hour, minute, tzinfo=local_tz)


def _deepseek_peak_model(
    *,
    excluded_dates: list[str] | None = None,
    periods: list[ModelPricePeriod] | None = None,
) -> ModelInfo:
    return ModelInfo(
        model_type="llm",
        model_identifier="deepseek-chat",
        name="deepseek-chat",
        api_provider="DeepSeek",
        price_in=1.0,
        price_out=4.0,
        cache_price_in=0.02,
        price_periods=(
            periods
            if periods is not None
            else [
                ModelPricePeriod(
                    start_time="09:00",
                    end_time="12:00",
                    price_in=2.0,
                    price_out=8.0,
                    cache_price_in=0.04,
                    weekdays_only=True,
                ),
                ModelPricePeriod(
                    start_time="14:00",
                    end_time="18:00",
                    price_in=2.0,
                    price_out=8.0,
                    cache_price_in=0.04,
                    weekdays_only=True,
                ),
            ]
        ),
        price_excluded_dates=excluded_dates or [],
    )


def test_price_period_defaults_and_excluded_dates_normalization() -> None:
    period = ModelPricePeriod(
        start_time="09:00",
        end_time="12:00",
        price_in=2.0,
        price_out=8.0,
        cache_price_in=0.04,
    )
    assert period.weekdays_only is False

    model = _deepseek_peak_model(excluded_dates=[" 2026-10-02 ", "2026-10-01", "2026-10-02"])
    assert model.price_excluded_dates == ["2026-10-01", "2026-10-02"]


@pytest.mark.parametrize(
    "bad_date",
    ["2026/10/01", "2026-1-1", "2026-02-30", "2026-13-01", "not-a-date", ""],
)
def test_model_info_rejects_invalid_excluded_dates(bad_date: str) -> None:
    with pytest.raises(ValueError, match="排除日期"):
        _deepseek_peak_model(excluded_dates=[bad_date])


@pytest.mark.parametrize(
    ("dt_args", "expected_prices"),
    [
        # 2026-12-07 周一：高峰与空闲
        ((2026, 12, 7, 10, 0), (2.0, 8.0, 0.04)),
        ((2026, 12, 7, 13, 0), (1.0, 4.0, 0.02)),
        # 2026-12-11 周五：下午高峰边界
        ((2026, 12, 11, 14, 0), (2.0, 8.0, 0.04)),
        ((2026, 12, 11, 18, 0), (1.0, 4.0, 0.02)),
        # 2026-12-12 周六 / 2026-12-13 周日：仅工作日时段不生效
        ((2026, 12, 12, 10, 0), (1.0, 4.0, 0.02)),
        ((2026, 12, 13, 15, 0), (1.0, 4.0, 0.02)),
        # 2026-10-01 周四（国庆节）：命中排除日期回落默认价
        ((2026, 10, 1, 10, 0), (1.0, 4.0, 0.02)),
        # 2026-10-02 周五（排除日期）：全天回落默认价
        ((2026, 10, 2, 15, 30), (1.0, 4.0, 0.02)),
    ],
)
def test_resolve_prices_respects_weekdays_only_and_excluded_dates(
    dt_args: Tuple[int, int, int, int, int],
    expected_prices: Tuple[float, float, float],
) -> None:
    model = _deepseek_peak_model(excluded_dates=["2026-10-01", "2026-10-02"])
    resolved = LLMUsageRecorder._resolve_prices(model, _local_dt(*dt_args))
    assert (resolved.price_in, resolved.price_out, resolved.cache_price_in) == expected_prices


def test_resolve_prices_everyday_and_cross_midnight_periods() -> None:
    everyday_and_weekday = _deepseek_peak_model(
        excluded_dates=["2026-12-12"],
        periods=[
            ModelPricePeriod(
                start_time="22:00",
                end_time="02:00",
                price_in=0.5,
                price_out=2.0,
                cache_price_in=0.01,
                weekdays_only=True,
            ),
            ModelPricePeriod(
                start_time="10:00",
                end_time="12:00",
                price_in=3.0,
                price_out=9.0,
                cache_price_in=0.05,
                weekdays_only=False,
            ),
        ],
    )

    # 非排除日期的周日：每天时段生效，工作日跨午夜时段跳过
    sun_day = LLMUsageRecorder._resolve_prices(everyday_and_weekday, _local_dt(2026, 12, 13, 10, 30))
    assert sun_day.price_in == 3.0
    sun_night = LLMUsageRecorder._resolve_prices(everyday_and_weekday, _local_dt(2026, 12, 13, 23, 0))
    assert sun_night is everyday_and_weekday

    # 排除日期（周六 2026-12-12）：即使 weekdays_only=False 的时段也被排除
    excluded_sat = LLMUsageRecorder._resolve_prices(everyday_and_weekday, _local_dt(2026, 12, 12, 10, 30))
    assert excluded_sat is everyday_and_weekday

    # 周一凌晨 01:00：命中共用跨午夜时段（按发起时本地日期周一判定）
    mon_after_midnight = LLMUsageRecorder._resolve_prices(everyday_and_weekday, _local_dt(2026, 12, 7, 1, 0))
    assert mon_after_midnight.price_in == 0.5


def test_calculate_input_and_output_cost_with_weekday_and_holiday_prices() -> None:
    model = _deepseek_peak_model(excluded_dates=["2026-10-01"])
    usage = UsageRecord(
        model_name="deepseek-chat",
        provider_name="DeepSeek",
        prompt_tokens=1_000_000,
        completion_tokens=500_000,
        total_tokens=1_500_000,
        prompt_cache_hit_tokens=400_000,
        prompt_cache_miss_tokens=600_000,
        prompt_cache_reported=True,
    )

    peak_prices = LLMUsageRecorder._resolve_prices(model, _local_dt(2026, 12, 11, 10, 0))
    peak_total = LLMUsageRecorder._calculate_input_cost(model, usage, peak_prices) + (
        usage.completion_tokens / 1_000_000
    ) * peak_prices.price_out
    assert peak_total == pytest.approx(0.4 * 0.04 + 0.6 * 2.0 + 0.5 * 8.0)

    holiday_prices = LLMUsageRecorder._resolve_prices(model, _local_dt(2026, 10, 1, 10, 0))
    holiday_total = LLMUsageRecorder._calculate_input_cost(model, usage, holiday_prices) + (
        usage.completion_tokens / 1_000_000
    ) * holiday_prices.price_out
    assert holiday_total == pytest.approx(0.4 * 0.02 + 0.6 * 1.0 + 0.5 * 4.0)
