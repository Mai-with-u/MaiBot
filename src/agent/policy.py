"""ACP 工具权限审批策略引擎：三档纯客户端拦截策略、工作区路径 containment 校验与选项匹配。"""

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

# 仅保留语义等价别名与连字符写法；旧版 auto 兼容收敛为纯客户端 auto_accept_edits，禁止静默升级到 full_access。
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
_DEPRECATED_AUTO_VALUES = frozenset({"auto"})
_warned_deprecated_auto = False

READ_TOOL_KINDS = frozenset({"read", "search", "think"})
MUTATION_TOOL_KINDS = frozenset({"edit", "delete", "move"})
_SINGLE_FILE_PRIMARY_PATH_KEYS = ("path", "filePath", "file_path")
RAW_INPUT_PATH_KEYS = (
    "path",
    "filePath",
    "file_path",
    "old_path",
    "oldPath",
    "new_path",
    "newPath",
    "source_path",
    "sourcePath",
    "destination",
    "destination_path",
    "destinationPath",
    "dest",
    "target_path",
    "targetPath",
)
_MOVE_DELETE_EXTRA_PATH_KEYS = ("source", "src", "from", "to", "target")
_RAW_INPUT_PATH_LIST_KEYS = ("paths", "file_paths", "filePaths", "files")
_RAW_INPUT_NESTED_EDIT_KEYS = ("edits", "writes", "changes")
_RAW_INPUT_UNPARSED_PATCH_KEYS = frozenset({"patch", "diff"})
_READ_SAFE_LOCATION_KEYS = frozenset(
    {
        "startLine",
        "endLine",
        "start_line",
        "end_line",
        "startCol",
        "endCol",
        "start_col",
        "end_col",
        "line",
        "range",
    }
)
_READ_SAFE_METADATA_KEYS = _READ_SAFE_LOCATION_KEYS | frozenset(
    {
        "encoding",
        "explanation",
        "description",
        "reason",
        "offset",
        "limit",
    }
)
_PURE_TEXT_HUNK_MUTATION_KEYS = frozenset(
    {
        "oldText",
        "newText",
        "old_text",
        "new_text",
        "old_string",
        "new_string",
        "oldString",
        "newString",
        "old_str",
        "new_str",
        "oldStr",
        "newStr",
        "insertLine",
        "insert_line",
        "text",
        "content",
        "replace_all",
        "replaceAll",
    }
)
_PURE_TEXT_HUNK_KEYS = _READ_SAFE_LOCATION_KEYS | _PURE_TEXT_HUNK_MUTATION_KEYS
_EDIT_METADATA_RAW_INPUT_KEYS = _PURE_TEXT_HUNK_MUTATION_KEYS | frozenset(
    {
        "contents",
        "create",
        "overwrite",
        "append",
        "mode",
        "dry_run",
        "dryRun",
        "recursive",
        "force",
        "expected_replacements",
        "expectedReplacements",
        "allow_multiple",
        "allowMultiple",
        "is_new_file",
        "isNewFile",
        "create_directories",
        "createDirectories",
        "create_if_missing",
        "createIfMissing",
        "preserve_permissions",
        "preservePermissions",
        "newline",
        "line_ending",
        "lineEnding",
        "eof_newline",
        "eofNewline",
    }
)
_SAFE_NON_PATH_RAW_INPUT_KEYS = _READ_SAFE_METADATA_KEYS | _EDIT_METADATA_RAW_INPUT_KEYS
_NON_PRIMARY_MUTATION_PATH_KEYS = frozenset(RAW_INPUT_PATH_KEYS) - frozenset(_SINGLE_FILE_PRIMARY_PATH_KEYS)
_ALLOWED_RAW_CHANGE_OPERATIONS = frozenset(
    {"add", "delete", "modify", "copy", "move", "edit", "write", "create", "update", "replace"}
)
_RANGE_COORD_KEYS = frozenset({"line", "character", "column"})
_RANGE_DICT_KEYS = frozenset(
    {
        "start",
        "end",
        "startLine",
        "endLine",
        "start_line",
        "end_line",
        "startCol",
        "endCol",
        "start_col",
        "end_col",
        "line",
        "character",
        "column",
    }
)
_MAX_RAW_INPUT_SCAN_DEPTH = 6
_MAX_RAW_INPUT_SCAN_NODES = 4096
_EXEC_RAW_INPUT_KEYS = frozenset({"command", "cmd", "script", "shell"})
# 结构化派生：所有编辑/变更/重命名/替换元数据字段均自动纳入写入证据集合，防止解析白名单与只读判定漂移。
_WRITE_RAW_INPUT_KEYS = (
    frozenset(_RAW_INPUT_NESTED_EDIT_KEYS)
    | _RAW_INPUT_UNPARSED_PATCH_KEYS
    | _NON_PRIMARY_MUTATION_PATH_KEYS
    | _EDIT_METADATA_RAW_INPUT_KEYS
    | frozenset({"operation"})
)
_WRITE_OR_EXEC_RAW_INPUT_KEYS = _EXEC_RAW_INPUT_KEYS | _WRITE_RAW_INPUT_KEYS
MAX_CHANGED_PATHS = 256

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def normalize_permission_policy(value: Any) -> Any:
    """将兼容旧别名与连字符写法归一化为三档纯客户端权限模式；非法值原样返回交由 Pydantic 报校验错。"""
    global _warned_deprecated_auto
    if not isinstance(value, str):
        return value
    cleaned = value.strip().lower()
    if cleaned in _PERMISSION_POLICY_ALIASES:
        if cleaned in _DEPRECATED_AUTO_VALUES and not _warned_deprecated_auto:
            _warned_deprecated_auto = True
            logger.warning(
                "acp_permission_policy='auto' 已废弃并收敛为纯客户端 'auto_accept_edits'；"
                "如需切换外部 Agent 原生模式，请在 WebUI 会话控制栏手动操作。"
            )
        return _PERMISSION_POLICY_ALIASES[cleaned]
    return value


def _checkable_path(value: Any) -> Optional[str]:
    """校验路径是否可按宿主语义解析；空白、NUL、波浪号、URL Scheme 或 POSIX 反斜杠视为不可校验。"""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return None
    if os.path.isabs(value):
        return value
    if value.startswith("~") or _URL_SCHEME_RE.match(value):
        return None
    if os.sep == "/" and "\\" in value:
        return None
    return value


def extract_changed_paths(tool_call: Dict[str, Any]) -> ChangedPaths:
    """提取一次工具调用涉及的全部文件路径；若包含未知操作、未核验 rawInput 或不可解析路径则返回 'unknown'。"""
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
                continue
            if not isinstance(changes, list):
                complete = False
                continue
            if entry.get("path") is not None:
                require_path(entry.get("path"))
            for change in changes:
                if not isinstance(change, dict):
                    complete = False
                    continue
                operation = change.get("operation")
                if operation == "move":
                    require_path(change.get("oldPath"))
                    require_path(change.get("path"))
                elif isinstance(operation, str) and operation in {"add", "delete", "modify", "copy"}:
                    require_path(change.get("path"))
                else:
                    complete = False
    elif content is not None:
        complete = False

    def _is_plain_int(val: Any) -> bool:
        return isinstance(val, int) and not isinstance(val, bool)

    def _is_safe_range_value(val: Any) -> bool:
        if _is_plain_int(val):
            return True
        if not isinstance(val, dict) or not val:
            return False
        for rk, rv in val.items():
            if rv is None:
                continue
            if rk not in _RANGE_DICT_KEYS:
                return False
            if _is_plain_int(rv):
                continue
            if rk in {"start", "end"} and isinstance(rv, dict) and rv:
                if not all(ck in _RANGE_COORD_KEYS and (cv is None or _is_plain_int(cv)) for ck, cv in rv.items()):
                    return False
                continue
            return False
        return True

    def _is_safe_non_path_value(key: str, val: Any) -> bool:
        if val is None or isinstance(val, (str, int, float, bool)):
            return True
        if key == "range":
            return _is_safe_range_value(val)
        return False

    def _validate_dict_item(
        item: Dict[str, Any],
        *,
        require_item_path: bool,
        allow_text_only_hunks: bool,
        allow_move_delete_keys: bool,
        depth: int,
    ) -> None:
        nonlocal complete
        if not item:
            complete = False
            return
        op_val = item.get("operation")
        item_move_keys = allow_move_delete_keys
        if op_val is not None:
            if not isinstance(op_val, str) or op_val not in _ALLOWED_RAW_CHANGE_OPERATIONS:
                complete = False
            elif op_val == "move":
                item_move_keys = True
        allowed_path_keys = RAW_INPUT_PATH_KEYS + (_MOVE_DELETE_EXTRA_PATH_KEYS if item_move_keys else ())
        item_has_path = False
        item_has_primary_path = False
        for pk in allowed_path_keys:
            if item.get(pk) is not None:
                if require_path(item.get(pk)):
                    item_has_path = True
                    if pk in _SINGLE_FILE_PRIMARY_PATH_KEYS:
                        item_has_primary_path = True
        if not item_has_path:
            if require_item_path or not allow_text_only_hunks:
                complete = False
                return
            for ik, iv in item.items():
                if iv is None:
                    continue
                if ik not in _PURE_TEXT_HUNK_KEYS or not _is_safe_non_path_value(ik, iv):
                    complete = False
            return
        for ik, iv in item.items():
            if iv is None or ik in allowed_path_keys or ik == "operation":
                continue
            if ik in _RAW_INPUT_UNPARSED_PATCH_KEYS:
                complete = False
                continue
            if ik in _RAW_INPUT_NESTED_EDIT_KEYS and depth < 2:
                _validate_nested_edit_list(
                    iv,
                    allow_text_only_hunks=item_has_primary_path,
                    allow_move_delete_keys=item_move_keys,
                    depth=depth + 1,
                )
                continue
            if ik not in _SAFE_NON_PATH_RAW_INPUT_KEYS or not _is_safe_non_path_value(ik, iv):
                complete = False

    def _validate_nested_edit_list(
        nested_val: Any,
        *,
        allow_text_only_hunks: bool,
        allow_move_delete_keys: bool,
        depth: int,
    ) -> None:
        nonlocal complete
        if not isinstance(nested_val, list) or not nested_val:
            complete = False
            return
        for item in nested_val:
            if not isinstance(item, dict):
                complete = False
                continue
            _validate_dict_item(
                item,
                require_item_path=False,
                allow_text_only_hunks=allow_text_only_hunks,
                allow_move_delete_keys=allow_move_delete_keys,
                depth=depth,
            )

    raw_input = tool_call.get("rawInput")
    raw_kind = str(tool_call.get("kind") or "").strip().lower()
    strict_mutation_input = (not raw_kind) or (raw_kind in MUTATION_TOOL_KINDS)
    if raw_input is not None and not isinstance(raw_input, dict):
        # ACP 允许 rawInput 为任意 JSON 值；编辑类或未声明 kind 的非对象载荷无法确认完整变更目标，必须 fail-closed。
        if strict_mutation_input:
            complete = False
    elif isinstance(raw_input, dict):
        handled_keys: Set[str] = set()
        top_level_primary_path = False
        top_move_delete_keys = raw_kind in {"move", "delete"}
        top_op = raw_input.get("operation")
        if top_op is not None and strict_mutation_input:
            handled_keys.add("operation")
            if not isinstance(top_op, str) or top_op not in _ALLOWED_RAW_CHANGE_OPERATIONS:
                complete = False
            elif top_op == "move":
                top_move_delete_keys = True
        for key in RAW_INPUT_PATH_KEYS:
            if key in raw_input and raw_input[key] is not None:
                handled_keys.add(key)
                if require_path(raw_input[key]) and key in _SINGLE_FILE_PRIMARY_PATH_KEYS:
                    top_level_primary_path = True
        if top_move_delete_keys:
            for key in _MOVE_DELETE_EXTRA_PATH_KEYS:
                if key in raw_input and raw_input[key] is not None:
                    handled_keys.add(key)
                    require_path(raw_input[key])

        for patch_key in _RAW_INPUT_UNPARSED_PATCH_KEYS:
            if raw_input.get(patch_key) is not None:
                # 自由文本 patch/diff 可能修改 locations 之外的任意文件，无法证明工作区边界。
                complete = False

        for list_key in _RAW_INPUT_PATH_LIST_KEYS:
            if list_key not in raw_input or raw_input[list_key] is None:
                continue
            handled_keys.add(list_key)
            list_val = raw_input[list_key]
            if not isinstance(list_val, list) or not list_val:
                complete = False
                continue
            for item in list_val:
                if isinstance(item, str):
                    require_path(item)
                elif isinstance(item, dict):
                    _validate_dict_item(
                        item,
                        require_item_path=True,
                        allow_text_only_hunks=False,
                        allow_move_delete_keys=top_move_delete_keys,
                        depth=0,
                    )
                else:
                    complete = False

        for nested_key in _RAW_INPUT_NESTED_EDIT_KEYS:
            if nested_key not in raw_input or raw_input[nested_key] is None:
                continue
            handled_keys.add(nested_key)
            _validate_nested_edit_list(
                raw_input[nested_key],
                allow_text_only_hunks=top_level_primary_path,
                allow_move_delete_keys=top_move_delete_keys,
                depth=0,
            )

        if strict_mutation_input:
            # 变更类或未声明 kind 的工具采用严格白名单：任何未识别键或非标量隐匿结构均 fail-closed。
            for key, value in raw_input.items():
                if value is None or key in handled_keys:
                    continue
                if key not in _SAFE_NON_PATH_RAW_INPUT_KEYS or not _is_safe_non_path_value(key, value):
                    complete = False

    if not complete or len(paths) > MAX_CHANGED_PATHS:
        return "unknown"
    return paths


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
    """按原始字面路径拼接（保留 POSIX 首尾空格），绝不 strip 后错核另一个文件。"""
    if not raw_path.strip():
        return None
    if os.path.isabs(raw_path):
        return raw_path
    if not cwd or not cwd.strip():
        return None
    return os.path.join(cwd, raw_path)


def canonical_path_for_containment(raw_path: str, cwd: Optional[str]) -> Optional[Path]:
    """按真实文件系统语义逐级解析符号链接与 '..'，防止 symlink + '..' 逃逸工作区。"""
    joined = _resolve_permission_path(raw_path, cwd)
    if joined is None:
        return None
    try:
        # 绝不能在 realpath 前先 normpath 或 strip，否则可能错核工作区内另一个文件名或折叠符号链接穿越。
        resolved = os.path.realpath(joined)
    except OSError:
        return None
    if not resolved:
        return None
    return Path(resolved)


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
        if not isinstance(root, str) or not root.strip():
            continue
        canonical_root = canonical_path_for_containment(root, base_cwd)
        if canonical_root is not None:
            roots.append(canonical_root)
    if not roots:
        return False

    for changed in changed_paths:
        canonical = canonical_path_for_containment(changed, base_cwd)
        if canonical is None:
            return False
        if not any(canonical.is_relative_to(root) for root in roots):
            return False
    return True


def resolve_tool_kind(tool_call: Dict[str, Any], *, subject: Optional[Dict[str, Any]] = None) -> str:
    """统一提取 ACP 权限请求的工具类别。"""
    if isinstance(subject, dict) and subject.get("type") == "command":
        return "execute"
    raw_kind = tool_call.get("kind")
    if isinstance(raw_kind, str) and raw_kind.strip():
        return raw_kind.strip().lower()
    return "other"


def permission_grant_key(tool_call: Dict[str, Any], *, subject: Optional[Dict[str, Any]] = None) -> str:
    """构造按会话记忆 'allow_always' / 'reject_always' 的稳定授权键。"""
    kind = resolve_tool_kind(tool_call, subject=subject)
    raw_name = tool_call.get("name") or tool_call.get("title") or ""
    normalized_name = " ".join(str(raw_name).strip().lower().split())[:120]
    return f"{kind}:{normalized_name}" if normalized_name else kind


def _raw_input_contains_keys(raw_input: Any, forbidden_keys: frozenset[str]) -> bool:
    """在有界深度与节点预算内递归检测 rawInput 嵌套对象/数组中是否包含敏感键；超限按 fail-closed 返回 True。"""
    if not isinstance(raw_input, (dict, list)):
        return False
    stack: List[Tuple[Any, int]] = [(raw_input, 0)]
    visited = 0
    while stack:
        node, depth = stack.pop()
        visited += 1
        if visited > _MAX_RAW_INPUT_SCAN_NODES:
            return True
        if isinstance(node, dict):
            for key, value in node.items():
                if value is None:
                    continue
                if key in forbidden_keys:
                    return True
                if isinstance(value, (dict, list)):
                    if depth >= _MAX_RAW_INPUT_SCAN_DEPTH:
                        return True
                    stack.append((value, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    if depth >= _MAX_RAW_INPUT_SCAN_DEPTH:
                        return True
                    stack.append((item, depth + 1))
    return False


def has_exec_evidence(
    tool_call: Dict[str, Any],
    subject: Optional[Dict[str, Any]],
) -> bool:
    """检测工具调用是否暗含命令执行、终端或非文件变更/未知内容证据（用于守护 auto_accept_edits）。"""
    if isinstance(subject, dict) and subject.get("type") == "command":
        return True
    content = tool_call.get("content")
    if isinstance(content, list):
        for entry in content:
            if not isinstance(entry, dict):
                return True
            entry_type = entry.get("type")
            if not isinstance(entry_type, str) or entry_type not in {"content", "diff"}:
                return True
    elif content is not None:
        return True
    raw_input = tool_call.get("rawInput")
    if _raw_input_contains_keys(raw_input, _EXEC_RAW_INPUT_KEYS):
        return True
    return False


def has_write_or_exec_evidence(
    tool_call: Dict[str, Any],
    subject: Optional[Dict[str, Any]],
    effective_paths: ChangedPaths,
) -> bool:
    """检测看似 read/search 的请求是否暗含写文件、diff 或命令执行/终端证据。"""
    if isinstance(subject, dict) and subject.get("type") == "command":
        return True
    if effective_paths == "unknown":
        return True
    content = tool_call.get("content")
    if isinstance(content, list):
        for entry in content:
            if not isinstance(entry, dict):
                return True
            # ACP v1 中 content.type == 'terminal' 代表命令执行终端，必须视为执行证据，不能按纯只读放行。
            if entry.get("type") != "content":
                return True
    elif content is not None:
        return True
    raw_input = tool_call.get("rawInput")
    if _raw_input_contains_keys(raw_input, _WRITE_OR_EXEC_RAW_INPUT_KEYS):
        return True
    return False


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
    """按三档纯客户端权限策略与工作区边界决定放行或询问（不自动猜测或改写对端原生 mode）。

    - full_access：所有权限请求自动单次放行（allow_once，不创建外部持久授权）。
    - auto_accept_edits：纯只读以及本机工作区内、路径可核验且无执行/终端证据的文件编辑自动单次放行；其余操作询问。
    - approval_required：仅纯只读自动单次放行，修改文件、执行命令与其他操作前均询问。

    返回 (disposition, within_workspace)，其中 within_workspace 仅在涉及文件路径时为布尔值，否则为 None。
    """
    normalized_policy = normalize_permission_policy(policy)
    kind = resolve_tool_kind(tool_call, subject=subject)
    effective_paths = changed_paths if changed_paths is not None else extract_changed_paths(tool_call)
    within_ws: Optional[bool] = None
    if effective_paths == "unknown" or (isinstance(effective_paths, list) and len(effective_paths) > 0):
        # 远程工作区无法通过本机文件系统验证符号链接与边界，一律按未知/未校验 fail-closed 处理。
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

    # approval_required：所有非纯只读请求均交由 WebUI 人工审批。
    return "ask", within_ws


def select_permission_option(
    options: Sequence[Dict[str, Any]],
    decision: PermissionDecision,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """根据决策意图在 ACP options 中挑选最佳 optionId 并返回 (response, matched_kind)。

    单次决策（allow_once / reject_once）严格不提权为持久授权（allow_always / reject_always）；
    持久决策在缺少对应选项时允许安全降级为单次选项。
    """
    preference_order: Dict[PermissionDecision, Tuple[str, ...]] = {
        "allow_once": ("allow_once",),
        "allow_always": ("allow_always", "allow_once"),
        "reject_once": ("reject_once",),
        "reject_always": ("reject_always", "reject_once"),
    }
    preferred_kinds = preference_order[decision]
    for target_kind in preferred_kinds:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            if opt.get("kind") == target_kind and isinstance(opt.get("optionId"), str) and opt["optionId"]:
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}, target_kind
    return {"outcome": {"outcome": "cancelled"}}, None


def pick_permission_option(
    options: Sequence[Dict[str, Any]],
    decision: PermissionDecision,
) -> Dict[str, Any]:
    """根据决策意图在 ACP options 中挑选最佳 optionId；无匹配选项时按协议返回 cancelled。"""
    response, _matched = select_permission_option(options, decision)
    return response


def auto_allow_decision(_policy: PermissionPolicyMode) -> PermissionDecision:
    """自动放行时的 ACP 授权决策：始终返回 allow_once，不替用户写入外部 CLI 持久授权表。"""
    return "allow_once"
