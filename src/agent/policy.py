"""ACP 工具权限审批策略引擎：三档纯客户端策略、工作区路径 containment 校验与选项匹配。"""

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple, Union

import os
import re

from src.common.logger import get_logger

logger = get_logger("agent.policy")

PermissionPolicyMode = Literal["approval_required", "auto_accept_edits", "full_access"]
PermissionDisposition = Literal["allow", "ask", "deny"]
PermissionDecision = Literal["allow_once", "allow_always", "reject_once", "reject_always"]
ChangedPaths = Union[List[str], Literal["unknown"]]

# 旧版 auto 兼容收敛为纯客户端 auto_accept_edits，禁止静默升级到 full_access。
_PERMISSION_POLICY_ALIASES: Dict[str, PermissionPolicyMode] = {
    "approval_required": "approval_required",
    "approval-required": "approval_required",
    "ask": "approval_required",
    "auto_accept_edits": "auto_accept_edits",
    "auto-accept-edits": "auto_accept_edits",
    "auto": "auto_accept_edits",
    "full_access": "full_access",
    "full-access": "full_access",
    "always_allow": "full_access",
    "allow": "full_access",
}
_warned_deprecated_auto = False

READ_TOOL_KINDS = frozenset({"read", "search", "think"})
MUTATION_TOOL_KINDS = frozenset({"edit", "delete", "move"})
_PRIMARY_PATH_KEYS = ("path", "filePath", "file_path")
_STANDARD_PATH_KEYS = (
    "path", "filePath", "file_path",
    "old_path", "oldPath", "new_path", "newPath",
    "source_path", "sourcePath", "destination", "destination_path", "destinationPath",
    "dest", "target_path", "targetPath",
)
_EXTRA_MUTATION_PATH_KEYS = ("source", "src", "from", "to", "target")
_PATH_LIST_KEYS = ("paths", "file_paths", "filePaths", "files")
_NESTED_EDIT_KEYS = ("edits", "writes", "changes")
_UNPARSED_PATCH_KEYS = frozenset({"patch", "diff"})
_EXEC_RAW_INPUT_KEYS = frozenset({"command", "cmd", "script", "shell", "exec"})
_WRITE_OR_EXEC_RAW_INPUT_KEYS = (
    _EXEC_RAW_INPUT_KEYS
    | _UNPARSED_PATCH_KEYS
    | frozenset(_NESTED_EDIT_KEYS)
    | (frozenset(_STANDARD_PATH_KEYS) - frozenset(_PRIMARY_PATH_KEYS))
    | frozenset(
        {
            "oldText", "newText", "old_text", "new_text",
            "old_string", "new_string", "oldString", "newString",
            "old_str", "new_str", "oldStr", "newStr",
            "content", "contents", "text", "overwrite", "append", "create", "operation",
        }
    )
)
MAX_CHANGED_PATHS = 256
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def normalize_permission_policy(value: Any) -> Any:
    """将兼容旧别名与连字符写法归一化为三档纯客户端权限模式；非法值原样返回交由 Pydantic 报校验错。"""
    global _warned_deprecated_auto
    if not isinstance(value, str):
        return value
    cleaned = value.strip().lower()
    if cleaned not in _PERMISSION_POLICY_ALIASES:
        return value
    if cleaned == "auto" and not _warned_deprecated_auto:
        _warned_deprecated_auto = True
        logger.warning(
            "acp_permission_policy='auto' 已废弃并收敛为纯客户端 'auto_accept_edits'；"
            "如需切换外部 Agent 原生模式，请在 WebUI 会话控制栏手动操作。"
        )
    return _PERMISSION_POLICY_ALIASES[cleaned]


def _checkable_path(value: Any) -> Optional[str]:
    """校验路径是否可按宿主语义解析；空白、NUL、波浪号、URL Scheme 或 POSIX 反斜杠视为不可校验。"""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return None
    if os.path.isabs(value):
        return value
    if value.startswith("~") or _URL_SCHEME_RE.match(value) or (os.sep == "/" and "\\" in value):
        return None
    return value


def extract_changed_paths(tool_call: Dict[str, Any]) -> ChangedPaths:
    """提取工具调用涉及的标准文件路径；遇到未解析 patch/diff 或不可校验路径时返回 'unknown'。"""
    paths: List[str] = []
    seen: Set[str] = set()
    complete = True

    def require_path(candidate: Any) -> bool:
        nonlocal complete
        checked = _checkable_path(candidate)
        if checked is None:
            complete = False
            return False
        if checked not in seen:
            seen.add(checked)
            paths.append(checked)
        return True

    def extract_mapping(
        obj: Dict[str, Any],
        *,
        include_extra: bool,
        allow_str_extra: bool,
        depth: int = 0,
    ) -> Tuple[bool, bool]:
        nonlocal complete
        if any(obj.get(k) is not None for k in _UNPARSED_PATCH_KEYS):
            complete = False
        has_any = False
        has_primary = False
        for key in _STANDARD_PATH_KEYS:
            val = obj.get(key)
            if val is not None and require_path(val):
                has_any = True
                if key in _PRIMARY_PATH_KEYS:
                    has_primary = True
        for key in _EXTRA_MUTATION_PATH_KEYS:
            val = obj.get(key)
            if val is not None and (include_extra or (allow_str_extra and isinstance(val, str))):
                if require_path(val):
                    has_any = True
        if depth < 2:
            for list_key in _PATH_LIST_KEYS:
                if obj.get(list_key) is not None:
                    extract_list(obj[list_key], require_item_path=True, allow_text_only=False, include_extra=include_extra, depth=depth + 1)
            for nested_key in _NESTED_EDIT_KEYS:
                if obj.get(nested_key) is not None:
                    extract_list(obj[nested_key], require_item_path=False, allow_text_only=has_primary, include_extra=include_extra, depth=depth + 1)
        return has_any, has_primary

    def extract_list(
        items: Any,
        *,
        require_item_path: bool,
        allow_text_only: bool,
        include_extra: bool,
        depth: int,
    ) -> None:
        nonlocal complete
        if not isinstance(items, list) or not items:
            complete = False
            return
        for item in items:
            if require_item_path and isinstance(item, str):
                require_path(item)
            elif isinstance(item, dict) and item:
                item_move = include_extra or item.get("operation") == "move"
                has_any, _ = extract_mapping(item, include_extra=item_move, allow_str_extra=True, depth=depth)
                if not has_any and (require_item_path or not allow_text_only):
                    complete = False
            else:
                complete = False

    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                require_path(loc.get("path"))
            else:
                complete = False
    elif locations is not None:
        complete = False

    content = tool_call.get("content")
    if isinstance(content, list):
        for entry in content:
            if not isinstance(entry, dict):
                complete = False
                continue
            entry_type = entry.get("type")
            if isinstance(entry_type, str) and entry_type in {"content", "terminal"}:
                continue
            if entry_type != "diff":
                complete = False
                continue
            changes = entry.get("changes")
            if changes is None:
                require_path(entry.get("path"))
            elif isinstance(changes, list):
                if entry.get("path") is not None:
                    require_path(entry.get("path"))
                for change in changes:
                    if not isinstance(change, dict):
                        complete = False
                        continue
                    op = change.get("operation")
                    if op == "move":
                        require_path(change.get("oldPath"))
                        require_path(change.get("path"))
                    elif isinstance(op, str) and op in {"add", "delete", "modify", "copy"}:
                        require_path(change.get("path"))
                    else:
                        complete = False
            else:
                complete = False
    elif content is not None:
        complete = False

    raw_input = tool_call.get("rawInput")
    raw_kind = str(tool_call.get("kind") or "").strip().lower()
    is_mutation_or_unknown = (not raw_kind) or (raw_kind in MUTATION_TOOL_KINDS)
    if raw_input is not None and not isinstance(raw_input, dict):
        if is_mutation_or_unknown:
            complete = False
    elif isinstance(raw_input, dict):
        include_extra = raw_kind in {"move", "delete"} or raw_input.get("operation") == "move"
        extract_mapping(raw_input, include_extra=include_extra, allow_str_extra=is_mutation_or_unknown, depth=0)

    return "unknown" if (not complete or len(paths) > MAX_CHANGED_PATHS) else paths


def merge_changed_paths(left: Optional[ChangedPaths], right: Optional[ChangedPaths]) -> ChangedPaths:
    """合并多次工具更新收集到的路径集合；任一侧为 'unknown' 则保持 'unknown'。"""
    if left == "unknown" or right == "unknown":
        return "unknown"
    merged: List[str] = []
    seen: Set[str] = set()
    for group in (left or [], right or []):
        for item in group:
            if item not in seen:
                seen.add(item)
                merged.append(item)
                if len(merged) > MAX_CHANGED_PATHS:
                    return "unknown"
    return merged


def _resolve_permission_path(raw_path: str, cwd: Optional[str]) -> Optional[str]:
    """按原始字面路径拼接（保留 POSIX 首尾空格），避免 strip 后错核另一个文件。"""
    if not raw_path.strip():
        return None
    if os.path.isabs(raw_path):
        return raw_path
    return os.path.join(cwd, raw_path) if (cwd and cwd.strip()) else None


def canonical_path_for_containment(raw_path: str, cwd: Optional[str]) -> Optional[Path]:
    """按真实文件系统语义逐级解析符号链接与 '..'，防止 symlink + '..' 逃逸工作区。"""
    joined = _resolve_permission_path(raw_path, cwd)
    if joined is None:
        return None
    try:
        resolved = os.path.realpath(joined)
    except OSError:
        return None
    return Path(resolved) if resolved else None


def is_within_workspace(
    changed_paths: ChangedPaths,
    cwd: Optional[str],
    extra_roots: Sequence[str] = (),
) -> bool:
    """判断全部变更路径是否严格位于工作目录或允许根目录之内；未知路径一律 fail-closed 返回 False。"""
    if changed_paths == "unknown" or not changed_paths:
        return False
    roots: List[Path] = []
    base_cwd = _resolve_permission_path(cwd, os.getcwd()) if cwd and cwd.strip() else None
    if base_cwd is not None:
        canonical_cwd = canonical_path_for_containment(base_cwd, None)
        if canonical_cwd is not None:
            roots.append(canonical_cwd)
    for root in extra_roots:
        if isinstance(root, str) and root.strip():
            canonical_root = canonical_path_for_containment(root, base_cwd)
            if canonical_root is not None:
                roots.append(canonical_root)
    if not roots:
        return False
    for changed in changed_paths:
        canonical = canonical_path_for_containment(changed, base_cwd)
        if canonical is None or not any(canonical.is_relative_to(root) for root in roots):
            return False
    return True


def resolve_tool_kind(tool_call: Dict[str, Any], *, subject: Optional[Dict[str, Any]] = None) -> str:
    """统一提取 ACP 权限请求的工具类别。"""
    if isinstance(subject, dict) and subject.get("type") == "command":
        return "execute"
    raw_kind = tool_call.get("kind")
    return raw_kind.strip().lower() if isinstance(raw_kind, str) and raw_kind.strip() else "other"


def has_exec_evidence(tool_call: Dict[str, Any], subject: Optional[Dict[str, Any]]) -> bool:
    """检测工具调用是否包含命令执行或终端证据（用于守护 auto_accept_edits）。"""
    if isinstance(subject, dict) and subject.get("type") == "command":
        return True
    content = tool_call.get("content")
    if isinstance(content, list):
        for entry in content:
            if not isinstance(entry, dict) or not isinstance(entry.get("type"), str) or entry["type"] not in {"content", "diff"}:
                return True
    elif content is not None:
        return True
    raw_input = tool_call.get("rawInput")
    return isinstance(raw_input, dict) and any(raw_input.get(k) is not None for k in _EXEC_RAW_INPUT_KEYS)


def has_write_or_exec_evidence(
    tool_call: Dict[str, Any],
    subject: Optional[Dict[str, Any]],
    effective_paths: ChangedPaths,
) -> bool:
    """检测声明为 read/search 的请求是否包含写文件、diff、终端或命令执行证据。"""
    if (isinstance(subject, dict) and subject.get("type") == "command") or effective_paths == "unknown":
        return True
    content = tool_call.get("content")
    if isinstance(content, list):
        if any(not isinstance(entry, dict) or entry.get("type") != "content" for entry in content):
            return True
    elif content is not None:
        return True
    raw_input = tool_call.get("rawInput")
    return isinstance(raw_input, dict) and any(raw_input.get(k) is not None for k in _WRITE_OR_EXEC_RAW_INPUT_KEYS)


def evaluate_permission_policy(
    policy: PermissionPolicyMode,
    tool_call: Dict[str, Any],
    *,
    subject: Optional[Dict[str, Any]] = None,
    changed_paths: Optional[ChangedPaths] = None,
    cwd: Optional[str] = None,
    extra_roots: Sequence[str] = (),
    remote_workspace: bool = False,
    has_prior_write_exec: bool = False,
    has_prior_exec: bool = False,
) -> Tuple[PermissionDisposition, Optional[bool]]:
    """按三档纯客户端权限策略与工作区边界决定放行或询问。"""
    normalized_policy = normalize_permission_policy(policy)
    kind = resolve_tool_kind(tool_call, subject=subject)
    effective_paths = changed_paths if changed_paths is not None else extract_changed_paths(tool_call)
    within_ws: Optional[bool] = None
    if effective_paths == "unknown" or (isinstance(effective_paths, list) and len(effective_paths) > 0):
        within_ws = False if remote_workspace else is_within_workspace(effective_paths, cwd, extra_roots)

    if normalized_policy == "full_access":
        return "allow", within_ws
    if (
        kind in READ_TOOL_KINDS
        and not has_prior_write_exec
        and not has_write_or_exec_evidence(tool_call, subject, effective_paths)
    ):
        return "allow", within_ws
    if normalized_policy == "auto_accept_edits":
        if (
            kind in MUTATION_TOOL_KINDS
            and within_ws is True
            and not has_prior_exec
            and not has_exec_evidence(tool_call, subject)
        ):
            return "allow", True
        return "ask", within_ws
    return "ask", within_ws


def select_permission_option(
    options: Sequence[Dict[str, Any]],
    decision: PermissionDecision,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """根据决策意图在 ACP options 中挑选最佳 optionId；单次决策严格不提权为持久授权。"""
    preference_order: Dict[PermissionDecision, Tuple[str, ...]] = {
        "allow_once": ("allow_once",),
        "allow_always": ("allow_always", "allow_once"),
        "reject_once": ("reject_once",),
        "reject_always": ("reject_always", "reject_once"),
    }
    for target_kind in preference_order[decision]:
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == target_kind and isinstance(opt.get("optionId"), str) and opt["optionId"]:
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}, target_kind
    return {"outcome": {"outcome": "cancelled"}}, None


def pick_permission_option(
    options: Sequence[Dict[str, Any]],
    decision: PermissionDecision,
) -> Dict[str, Any]:
    """根据决策意图在 ACP options 中挑选最佳 optionId；无匹配选项时按协议返回 cancelled。"""
    response, _matched = select_permission_option(options, decision)
    return response
