from typing import Any, Dict, List, Optional, Tuple

from src.common.llm_json import parse_llm_json
from src.common.logger import get_logger
from src.prompt.prompt_manager import prompt_manager
from src.services.llm_service import LLMServiceClient

from .expression_style_utils import normalize_expression_style_for_learning

logger = get_logger("expression_utils")

judge_llm = LLMServiceClient(task_name="learner", request_type="expression.check")


def parse_evaluation_response(response: str) -> Dict[str, Any]:
    """解析表达方式评估结果 JSON。"""
    if not response or not response.strip():
        raise ValueError("LLM 响应为空")

    parsed = parse_llm_json(response, repair=True)
    if not isinstance(parsed, dict):
        raise ValueError(f"无法解析 LLM 响应为评估结果 JSON: {response}")

    if "reason" in parsed:
        parsed["reason"] = str(parsed["reason"]).strip()
    return parsed


async def check_expression_suitability(
    situation: str,
    style: str,
    *,
    session_id: str = "",
) -> Tuple[bool, str, Optional[str]]:
    """执行单次 LLM 评估。

    Args:
        situation: 情景
        style: 风格

    Returns:
        (suitable, reason, error) 元组，如果出错则 suitable 为 False，error 包含错误信息
    """
    base_criteria = [
        "表达方式或言语风格是否与使用条件或使用情景匹配",
        "允许部分语法错误或口语化或缺省出现",
        "表达方式不能太过特指，需要具有泛用性",
        "一般不涉及具体的人名或名称",
    ]

    criteria_list = "\n".join([f"{i + 1}. {criterion}" for i, criterion in enumerate(base_criteria)])

    prompt_template = await prompt_manager.get_prompt_async("expression_evaluation")
    prompt_template.add_context("situation", situation)
    prompt_template.add_context("style", style)
    prompt_template.add_context("criteria_list", criteria_list)

    prompt = await prompt_manager.render_prompt(prompt_template)

    logger.debug(f"优化表达 场景={situation!r} 表达={style!r}")

    generation_result = await judge_llm.generate_response(
        prompt=prompt,
        session_id=session_id,
    )
    response = generation_result.response

    logger.debug(f"评估结果: {response}")

    try:
        evaluation = parse_evaluation_response(response)
    except Exception as exc:
        return False, f"评估表达方式时发生错误: {exc}", str(exc)

    try:
        if "suitable" not in evaluation:
            raise ValueError("评估结果缺少 suitable 字段")
        suitable = evaluation["suitable"]
        if not isinstance(suitable, bool):
            raise ValueError("评估结果 suitable 字段必须为 JSON 布尔类型")
        reason = str(evaluation.get("reason", "未提供理由")).strip()
        logger.debug(f"评估结果: {'通过' if suitable else '不通过'}")
        return suitable, reason, None
    except Exception as exc:
        return False, f"评估结果格式错误: {exc}", str(exc)


def parse_expression_response(response: str) -> Tuple[List[Tuple[str, str, str]], List[Tuple[str, str]]]:
    """解析 LLM 返回的表达方式总结和黑话 JSON，提取两个列表。

    Returns:
        第一个列表是表达方式 (situation, style, id)
        第二个列表是黑话 (content, id)
    """
    if not response or not response.strip():
        return [], []

    parsed = parse_llm_json(response, repair=True)
    if isinstance(parsed, dict):
        parsed_list = [parsed]
    elif isinstance(parsed, list):
        parsed_list = parsed
    else:
        logger.error(f"表达风格解析结果类型异常: {type(parsed)}, 内容: {response[:500]}")
        return [], []

    expressions: List[Tuple[str, str, str]] = []
    jargon_entries: List[Tuple[str, str]] = []

    for item in parsed_list:
        if not isinstance(item, dict):
            continue

        situation = str(item.get("situation", "")).strip()
        style = normalize_expression_style_for_learning(str(item.get("style", "")))
        # 模型输入和输出使用短字段 id，内部元组及插件 Hook 仍沿用来源编号的既有约定。
        source_id = str(item.get("id", "")).strip()

        if situation and style and source_id:
            expressions.append((situation, style, source_id))
            continue

        content = str(item.get("content", "")).strip()
        if content and source_id:
            jargon_entries.append((content, source_id))

    return expressions, jargon_entries


def parse_jargon_response(response: str) -> List[Tuple[str, str]]:
    """解析独立黑话学习 LLM 响应，提取 (content, id) 列表。"""

    _, jargon_entries = parse_expression_response(response)
    return jargon_entries


def is_single_char_jargon(content: str) -> bool:
    """判断是否是单字黑话（单个汉字、英文或数字）。"""
    if not content or len(content) != 1:
        return False

    char = content[0]
    return (
        "\u4e00" <= char <= "\u9fff"
        or "a" <= char <= "z"
        or "A" <= char <= "Z"
        or "0" <= char <= "9"
    )
