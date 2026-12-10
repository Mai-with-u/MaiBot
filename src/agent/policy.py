"""ACP 工具权限审批策略引擎：对齐 T3 Code 四档模式、工作区路径 containment 校验与选项匹配。"""

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple, Union

import os
import re

PermissionPolicyMode = Literal["approval_required", "auto_accept_edits", "auto", "full_access"]
PermissionDisposition = Literal["allow", "ask", "deny"]
PermissionDecision = Literal["allow_once", "allow_always", "reject_once", "reject_always"]
ChangedPaths = Union[List[str], Literal["unknown"]]

# 仅保留语义完全等价的别名与 T3 Code 连字符写法；禁止将 allow_once/read_only/deny 静默升级到更宽松档位。
_PERMISSION_POLICY_ALIASES: Dict[str, PermissionPolicyMode] = {
    "approval_required": "approval_required",
    "approval-required": "approval_required",
    "ask": "approval_required",
    "auto_accept_edits": "auto_accept_edits",
    "auto-accept-edits": "auto_accept_edits",
    "auto": "auto",
    "full_access": "full_access",
    "full-access": "full_access",
    "always_allow": "full_access",
    "allow": "full_access",
}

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
_POLICY_PERMISSIVENESS_RANK: Dict[PermissionPolicyMode, int] = {
    "approval_required": 0,
    "auto_accept_edits": 1,
    "auto": 2,
    "full_access": 3,
}
_WRITE_OR_EXEC_RAW_INPUT_KEYS = _EXEC_RAW_INPUT_KEYS | _WRITE_RAW_INPUT_KEYS
_SUPERVISED_MODE_CANDIDATES = (
    "ask",
    "approval-required",
    "approval_required",
    "supervised",
    "default",
    "plan",
)
_PERMISSIVE_MODE_IDS = frozenset(
    {
        "auto",
        "full-access",
        "full_access",
        "always_allow",
        "bypasspermissions",
        "bypass_permissions",
        "yolo",
        "danger-full-access",
    }
)
MAX_CHANGED_PATHS = 256

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def normalize_permission_policy(value: Any) -> Any:
    """将 T3 Code 连字符写法与语义等价的历史别名（always_allow/allow/ask）归一化为标准四档策略。"""
    if not isinstance(value, str):
        return value
    cleaned = value.strip().lower()
    return _PERMISSION_POLICY_ALIASES.get(cleaned, value)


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


def _flatten_config_choices(raw_choices: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_choices, list):
        return []
    choices: List[Dict[str, Any]] = []
    for entry in raw_choices:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("options")
        if isinstance(nested, list):
            choices.extend(c for c in nested if isinstance(c, dict))
        else:
            choices.append(entry)
    return choices


def _iter_mode_config_options(session_payload: Dict[str, Any]) -> List[Tuple[str, str, List[str]]]:
    result: List[Tuple[str, str, List[str]]] = []
    config_options = session_payload.get("configOptions")
    if not isinstance(config_options, list):
        return result
    for opt in config_options:
        if not isinstance(opt, dict) or opt.get("type") == "boolean":
            continue
        opt_id = str(opt.get("id") or "").strip()
        category = str(opt.get("category") or "").strip().lower()
        if not opt_id or (category != "mode" and opt_id.lower() != "mode"):
            continue
        current_val = str(opt.get("currentValue") or "").strip()
        values = [
            str(choice.get("value") or "").strip()
            for choice in _flatten_config_choices(opt.get("options"))
            if str(choice.get("value") or "").strip()
        ]
        result.append((opt_id, current_val, values))
    return result


def find_auto_session_mode(
    session_payload: Dict[str, Any],
) -> Optional[Tuple[Literal["mode", "config"], str, str, str]]:
    """查找外部 ACP 会话公布的原生 'auto' 模式；返回 (kind, config_id, target_value, previous_value)。"""
    modes = session_payload.get("modes")
    if isinstance(modes, dict):
        current_mode = str(modes.get("currentModeId") or "").strip()
        available = modes.get("availableModes")
        if isinstance(available, list):
            for item in available:
                if not isinstance(item, dict):
                    continue
                mode_id = str(item.get("id") or "").strip()
                if mode_id.lower() == "auto":
                    if current_mode.lower() == "auto":
                        return None
                    return ("mode", "", mode_id, current_mode)

    for opt_id, current_val, values in _iter_mode_config_options(session_payload):
        for val in values:
            if val.lower() == "auto":
                if current_val.lower() == "auto":
                    return None
                return ("config", opt_id, val, current_val)
    return None


def extract_payload_mode_ids(session_payload: Dict[str, Any]) -> List[str]:
    """提取载荷中所有已报告的模式值（同时检查 modes.currentModeId 与顶层 currentModeId）。"""
    values: List[str] = []
    modes = session_payload.get("modes")
    if isinstance(modes, dict):
        nested = str(modes.get("currentModeId") or "").strip()
        if nested:
            values.append(nested)
    if isinstance(session_payload.get("currentModeId"), str):
        top = session_payload["currentModeId"].strip()
        if top and top not in values:
            values.append(top)
    return values


def has_conflicting_payload_mode_ids(session_payload: Dict[str, Any]) -> bool:
    """判断同一载荷中的 modes.currentModeId 与顶层 currentModeId 是否报告了互相冲突的模式值。"""
    mode_ids = extract_payload_mode_ids(session_payload)
    return len({mid.lower() for mid in mode_ids}) > 1


def is_permissive_session_mode(mode_value: Any) -> bool:
    """判断对端模式/配置选项值是否属于自动放行或宽松模式。"""
    return isinstance(mode_value, str) and mode_value.strip().lower() in _PERMISSIVE_MODE_IDS


def is_session_in_auto_mode(session_payload: Dict[str, Any]) -> bool:
    """判断外部 ACP 会话响应当前是否正处于原生 'auto' 模式。"""
    if any(mid.lower() == "auto" for mid in extract_payload_mode_ids(session_payload)):
        return True
    for _opt_id, current_val, _values in _iter_mode_config_options(session_payload):
        if current_val.lower() == "auto":
            return True
    return False


def is_session_in_permissive_mode(session_payload: Dict[str, Any]) -> bool:
    """判断外部 ACP 会话所有已报告模式字段（modes、顶层 currentModeId 与全部 mode configOptions）是否包含宽松模式。"""
    if any(is_permissive_session_mode(mid) for mid in extract_payload_mode_ids(session_payload)):
        return True
    for _opt_id, current_val, _values in _iter_mode_config_options(session_payload):
        if is_permissive_session_mode(current_val):
            return True
    return False


def describe_all_permissive_channels(session_payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """提取载荷中所有处于宽松模式或存在模式值冲突的通道记录（支持多通道并行保留）。"""
    records: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    mode_ids = extract_payload_mode_ids(session_payload)
    mode_conflict = has_conflicting_payload_mode_ids(session_payload)
    permissive_mode = next((mid for mid in mode_ids if is_permissive_session_mode(mid)), "")
    if permissive_mode or mode_conflict:
        rec: Dict[str, Any] = {
            "kind": "mode",
            "id": "",
            "value": permissive_mode or (mode_ids[0] if mode_ids else "auto"),
            "previous_value": "",
        }
        if mode_conflict:
            rec["uncertain"] = True
        records.append(rec)
        seen.add(("mode", ""))
    for opt_id, current_val, _values in _iter_mode_config_options(session_payload):
        if is_permissive_session_mode(current_val) and ("config", opt_id) not in seen:
            records.append({"kind": "config", "id": opt_id, "value": current_val, "previous_value": ""})
            seen.add(("config", opt_id))
    return records


def describe_permissive_session_mode(session_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """若外部会话任一通道当前处于 auto/宽松模式或存在模式冲突，返回首条通道记录。"""
    all_recs = describe_all_permissive_channels(session_payload)
    return all_recs[0] if all_recs else None


def describe_auto_session_mode(session_payload: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """兼容导出：若外部会话当前处于原生 'auto' 模式，生成用于后续降级核验的持久化记录。"""
    for current_mode in extract_payload_mode_ids(session_payload):
        if current_mode.lower() == "auto":
            return {"kind": "mode", "id": "", "value": current_mode, "previous_value": ""}
    for opt_id, current_val, _values in _iter_mode_config_options(session_payload):
        if current_val.lower() == "auto":
            return {"kind": "config", "id": opt_id, "value": current_val, "previous_value": ""}
    return None


def extract_tracked_permissive_records(previous_negotiated: Any) -> List[Dict[str, Any]]:
    """将持久化存储的 auto_mode_negotiated（兼容旧单条字典与新多通道列表）归一化为独立通道记录列表。"""
    if not isinstance(previous_negotiated, dict):
        return []
    raw_channels = previous_negotiated.get("channels")
    items: List[Any] = raw_channels if isinstance(raw_channels, list) and raw_channels else [previous_negotiated]
    normalized: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        if kind not in {"mode", "config"}:
            continue
        cid = "" if kind == "mode" else str(item.get("id") or "").strip()
        if kind == "config" and not cid:
            continue
        key = (kind, cid)
        if key in seen:
            continue
        seen.add(key)
        rec: Dict[str, Any] = {
            "kind": kind,
            "id": cid,
            "value": str(item.get("value") or "auto").strip() or "auto",
            "previous_value": str(item.get("previous_value") or "").strip(),
        }
        if item.get("uncertain"):
            rec["uncertain"] = True
        normalized.append(rec)
    return normalized


def merge_tracked_permissive_records(
    existing: Any,
    additions: Sequence[Dict[str, Any]] = (),
    *,
    remove_channels: Sequence[Tuple[str, str]] = (),
) -> Optional[Dict[str, Any]]:
    """按 (kind, id) 合并或精准移除待核验通道，互不覆盖；保留顶层兼容字段并在 channels 中保存全部通道。"""
    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str]] = []
    for rec in extract_tracked_permissive_records(existing):
        key = (str(rec["kind"]), str(rec["id"]))
        by_key[key] = dict(rec)
        order.append(key)
    for raw in additions:
        for rec in extract_tracked_permissive_records(raw):
            key = (str(rec["kind"]), str(rec["id"]))
            if key in by_key:
                merged = dict(by_key[key])
                merged["value"] = rec["value"]
                if not merged.get("previous_value") and rec.get("previous_value"):
                    merged["previous_value"] = rec["previous_value"]
                if rec.get("uncertain"):
                    merged["uncertain"] = True
                by_key[key] = merged
            else:
                by_key[key] = dict(rec)
                order.append(key)
    remove_set = {(str(k), "" if k == "mode" else str(cid).strip()) for k, cid in remove_channels}
    remaining = [by_key[key] for key in order if key not in remove_set and key in by_key]
    if not remaining:
        return None
    primary = dict(remaining[0])
    result: Dict[str, Any] = {
        "kind": primary["kind"],
        "id": primary["id"],
        "value": primary["value"],
        "previous_value": primary["previous_value"],
        "channels": remaining,
    }
    if any(bool(rec.get("uncertain")) for rec in remaining):
        result["uncertain"] = True
    return result


def is_channel_confirmed_supervised(
    session_payload: Dict[str, Any],
    channel_record: Dict[str, Any],
    *,
    respect_uncertain: bool = False,
    freshly_confirmed_channels: Optional[Set[Tuple[str, str]]] = None,
) -> bool:
    """按单个通道独立核验其是否已在 session_payload 中明确处于非宽松受控值（不受其他通道状态干扰）。"""
    ch_kind = str(channel_record.get("kind") or "").strip()
    ch_id = "" if ch_kind == "mode" else str(channel_record.get("id") or "").strip()
    if (
        respect_uncertain
        and channel_record.get("uncertain")
        and (freshly_confirmed_channels is None or (ch_kind, ch_id) not in freshly_confirmed_channels)
    ):
        return False
    if ch_kind == "mode":
        if has_conflicting_payload_mode_ids(session_payload):
            return False
        mode_ids = extract_payload_mode_ids(session_payload)
        return bool(mode_ids) and all(not is_permissive_session_mode(mid) for mid in mode_ids)
    if ch_kind == "config":
        if not ch_id:
            return False
        config_options = session_payload.get("configOptions")
        if not isinstance(config_options, list):
            return False
        for opt in config_options:
            if isinstance(opt, dict) and str(opt.get("id") or "").strip() == ch_id:
                current_val = str(opt.get("currentValue") or "").strip()
                return bool(current_val) and not is_permissive_session_mode(current_val)
        return False
    return False


def is_session_confirmed_supervised(
    session_payload: Dict[str, Any],
    previous_negotiated: Optional[Dict[str, Any]],
    *,
    confirmation_payload: Optional[Dict[str, Any]] = None,
    respect_uncertain: bool = False,
    freshly_confirmed_channels: Optional[Set[Tuple[str, str]]] = None,
) -> bool:
    """基于完整会话状态核验：全部可见通道均非宽松且无冲突，且全部历史待核验通道均在确认载荷中明确受控。"""
    if is_session_in_permissive_mode(session_payload) or has_conflicting_payload_mode_ids(session_payload):
        return False
    records = extract_tracked_permissive_records(previous_negotiated)
    if not records:
        if isinstance(previous_negotiated, dict) and previous_negotiated:
            return False
        return True
    confirm_src = confirmation_payload if confirmation_payload is not None else session_payload
    return all(
        is_channel_confirmed_supervised(
            confirm_src,
            rec,
            respect_uncertain=respect_uncertain,
            freshly_confirmed_channels=freshly_confirmed_channels,
        )
        for rec in records
    )


def higher_permission_policy(
    existing_policy: Any,
    new_policy: PermissionPolicyMode,
) -> PermissionPolicyMode:
    """合并记录曾向对端发过 allow_always 的最高权限档位。"""
    normalized_new = normalize_permission_policy(new_policy)
    normalized_existing = normalize_permission_policy(existing_policy)
    if normalized_existing in _POLICY_PERMISSIVENESS_RANK and (
        _POLICY_PERMISSIVENESS_RANK[normalized_existing] >= _POLICY_PERMISSIVENESS_RANK[normalized_new]
    ):
        return normalized_existing
    return normalized_new


def is_persistent_allow_downgraded(
    recorded_policy: Any,
    current_policy: PermissionPolicyMode,
) -> bool:
    """判断会话曾持久授予的 allow_always 是否比当前权限策略更宽松（未知/损坏标记在非 full_access 下 fail-closed）。"""
    if recorded_policy is None or (isinstance(recorded_policy, str) and not recorded_policy.strip()):
        return False
    normalized_current = normalize_permission_policy(current_policy)
    normalized_recorded = normalize_permission_policy(recorded_policy)
    if normalized_recorded not in _POLICY_PERMISSIVENESS_RANK:
        return normalized_current != "full_access"
    return _POLICY_PERMISSIVENESS_RANK[normalized_current] < _POLICY_PERMISSIVENESS_RANK[normalized_recorded]


def verify_mode_switch_response(
    kind: Literal["mode", "config"],
    target_id: str,
    requested_value: str,
    response: Any,
    *,
    require_non_permissive: bool,
    check_other_channels: bool = True,
) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
    """核验 session/set_mode 或 session/set_config_option 响应中的实际模式状态。

    返回 (confirmed, applied_mode_id, applied_config_update)：
    - require_non_permissive=True：确认目标通道已切换到非宽松值且无模式值冲突；
      当 check_other_channels=True 时同时要求整份响应中其他通道也全部非宽松，
      多通道顺序降级可传 check_other_channels=False 逐次确认目标通道并在全部切换后再核验整会话。
    - require_non_permissive=False（进入 auto）：若对端返回体明确报告未进入 auto 或存在冲突，则 confirmed=False。
    """
    req_clean = requested_value.strip()
    if kind == "mode":
        if response is None or response == {}:
            ok = (
                (not is_permissive_session_mode(req_clean)) if require_non_permissive else (req_clean.lower() == "auto")
            )
            return ok, req_clean, None
        if not isinstance(response, dict):
            return False, None, None
        mode_ids = extract_payload_mode_ids(response)
        mode_conflict = has_conflicting_payload_mode_ids(response)
        reported_mode = mode_ids[0] if len(mode_ids) == 1 else ""
        cfg_update: Optional[Dict[str, Any]] = response if isinstance(response.get("configOptions"), list) else None
        if mode_conflict:
            return False, None, cfg_update
        if require_non_permissive:
            if any(is_permissive_session_mode(mid) for mid in mode_ids):
                return False, reported_mode or None, cfg_update
            if check_other_channels and is_session_in_permissive_mode(response):
                return False, reported_mode or None, cfg_update
            if reported_mode:
                return True, reported_mode, cfg_update
            return (not is_permissive_session_mode(req_clean)), req_clean, cfg_update
        if mode_ids:
            return all(mid.lower() == "auto" for mid in mode_ids), reported_mode or None, cfg_update
        if cfg_update is not None:
            return is_session_in_auto_mode(cfg_update), None, cfg_update
        return req_clean.lower() == "auto", req_clean, None

    # kind == "config"
    if response is None or response == {}:
        ok = (not is_permissive_session_mode(req_clean)) if require_non_permissive else (req_clean.lower() == "auto")
        return ok, None, {"configId": target_id, "value": req_clean}
    if not isinstance(response, dict):
        return False, None, None
    mode_ids = extract_payload_mode_ids(response)
    mode_conflict = has_conflicting_payload_mode_ids(response)
    reported_mode = mode_ids[0] if len(mode_ids) == 1 else ""
    cfg_out: Optional[Dict[str, Any]] = None
    if isinstance(response.get("configOptions"), list):
        cfg_out = response
    elif "currentValue" in response or "value" in response:
        raw_shorthand = response.get("currentValue") if "currentValue" in response else response.get("value")
        actual_shorthand = str(raw_shorthand or "").strip()
        if actual_shorthand:
            cfg_out = {"configId": target_id, "value": actual_shorthand}
    if check_other_channels:
        if mode_conflict:
            return False, None, cfg_out
        if require_non_permissive and is_session_in_permissive_mode(response):
            return False, reported_mode or None, cfg_out
    if isinstance(response.get("configOptions"), list):
        matched_opt: Optional[Dict[str, Any]] = None
        for opt in response["configOptions"]:
            if isinstance(opt, dict) and str(opt.get("id") or "").strip() == target_id:
                matched_opt = opt
                break
        actual_val = str(matched_opt.get("currentValue") or "").strip() if matched_opt is not None else ""
        if require_non_permissive:
            if matched_opt is None or not actual_val or is_permissive_session_mode(actual_val):
                return False, reported_mode or None, response
            return True, reported_mode or None, response
        return (
            (matched_opt is not None and actual_val.lower() == "auto" and not mode_conflict),
            reported_mode or None,
            response,
        )
    if "currentValue" in response or "value" in response:
        raw_val = response.get("currentValue") if "currentValue" in response else response.get("value")
        actual_val = str(raw_val or "").strip()
        cfg_update = {"configId": target_id, "value": actual_val} if actual_val else None
        if require_non_permissive:
            ok = bool(actual_val) and not is_permissive_session_mode(actual_val)
            return ok, reported_mode or None, cfg_update
        return (actual_val.lower() == "auto" and not mode_conflict), reported_mode or None, cfg_update
    if mode_ids:
        if mode_conflict:
            return False, None, None
        if require_non_permissive:
            ok = all(not is_permissive_session_mode(mid) for mid in mode_ids) and not is_permissive_session_mode(
                req_clean
            )
            return ok, reported_mode or None, {"configId": target_id, "value": req_clean} if ok else None
        return all(mid.lower() == "auto" for mid in mode_ids), reported_mode or None, None
    ok = (not is_permissive_session_mode(req_clean)) if require_non_permissive else (req_clean.lower() == "auto")
    return ok, None, {"configId": target_id, "value": req_clean}


def _pick_supervised_from_values(values: Sequence[str]) -> Optional[str]:
    lowered_map = {val.lower(): val for val in values if val}
    for candidate in _SUPERVISED_MODE_CANDIDATES:
        if candidate in lowered_map:
            return lowered_map[candidate]
    return None


def find_supervised_session_mode(
    session_payload: Dict[str, Any],
    *,
    previous_negotiated: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[Literal["mode", "config"], str, str]]:
    """在离开宽松模式时，优先寻找一个可安全退出的非宽松受控目标。"""
    targets, unresolved = find_supervised_exit_targets(session_payload, previous_negotiated=previous_negotiated)
    if targets:
        return targets[0]
    _ = unresolved
    return None


def find_supervised_exit_targets(
    session_payload: Dict[str, Any],
    *,
    previous_negotiated: Optional[Dict[str, Any]] = None,
    confirmation_payload: Optional[Dict[str, Any]] = None,
    respect_uncertain: bool = False,
    freshly_confirmed_channels: Optional[Set[Tuple[str, str]]] = None,
) -> Tuple[List[Tuple[Literal["mode", "config"], str, str]], bool]:
    """收集将全部宽松/未确认通道拉回受控模式所需的切换目标列表，跳过已明确受控的通道，避免冗余设值。"""
    modes = session_payload.get("modes")
    available_mode_ids: List[str] = []
    if isinstance(modes, dict) and isinstance(modes.get("availableModes"), list):
        available_mode_ids = [
            str(item.get("id") or "").strip()
            for item in modes["availableModes"]
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ]
    mode_config_opts = _iter_mode_config_options(session_payload)
    raw_cfg_opts = session_payload.get("configOptions")
    boolean_config_ids: Set[str] = {
        str(opt.get("id") or "").strip()
        for opt in (raw_cfg_opts if isinstance(raw_cfg_opts, list) else [])
        if isinstance(opt, dict) and opt.get("type") == "boolean" and str(opt.get("id") or "").strip()
    }
    confirm_src = confirmation_payload if confirmation_payload is not None else session_payload
    targets: List[Tuple[Literal["mode", "config"], str, str]] = []
    covered_channels: Set[Tuple[str, str]] = set()
    unresolved = False

    def _add_mode_target(preferred: str = "") -> bool:
        if ("mode", "") in covered_channels:
            return True
        chosen: Optional[str] = None
        if preferred and not is_permissive_session_mode(preferred):
            if not available_mode_ids or preferred in available_mode_ids:
                chosen = preferred
        if chosen is None and available_mode_ids:
            chosen = _pick_supervised_from_values(available_mode_ids)
        if chosen is None:
            return False
        covered_channels.add(("mode", ""))
        targets.append(("mode", "", chosen))
        return True

    def _add_config_target(opt_id: str, preferred: str = "") -> bool:
        if ("config", opt_id) in covered_channels:
            return True
        if opt_id in boolean_config_ids:
            return False
        matching = [vals for oid, _cur, vals in mode_config_opts if oid == opt_id]
        chosen: Optional[str] = None
        if preferred and not is_permissive_session_mode(preferred):
            if not matching or preferred in matching[0]:
                chosen = preferred
        if chosen is None and matching:
            chosen = _pick_supervised_from_values(matching[0])
        if chosen is None:
            return False
        covered_channels.add(("config", opt_id))
        targets.append(("config", opt_id, chosen))
        return True

    # 1. 逐通道检查所有历史待核验记录：仅对尚未在确认载荷中明确受控的通道生成退出目标，跳过已受控通道。
    prev_records = extract_tracked_permissive_records(previous_negotiated)
    if isinstance(previous_negotiated, dict) and previous_negotiated and not prev_records:
        unresolved = True
    for rec in prev_records:
        if is_channel_confirmed_supervised(
            confirm_src,
            rec,
            respect_uncertain=respect_uncertain,
            freshly_confirmed_channels=freshly_confirmed_channels,
        ):
            continue
        prev_kind = rec["kind"]
        prev_id = str(rec.get("id") or "").strip()
        prev_val = str(rec.get("previous_value") or "").strip()
        if prev_kind == "mode":
            if not _add_mode_target(prev_val):
                unresolved = True
        elif prev_kind == "config" and prev_id:
            if not _add_config_target(prev_id, prev_val):
                unresolved = True
        else:
            unresolved = True

    # 2. 再检查完整会话状态中所有仍处于宽松模式或存在冲突的通道（modes、顶层 currentModeId 与全部 mode configOptions）。
    if any(is_permissive_session_mode(mid) for mid in extract_payload_mode_ids(session_payload)) or (
        has_conflicting_payload_mode_ids(session_payload)
    ):
        if not _add_mode_target():
            unresolved = True
    for opt_id, current_val, _values in mode_config_opts:
        if is_permissive_session_mode(current_val):
            if not _add_config_target(opt_id):
                unresolved = True

    return targets, unresolved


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
    """按 T3 Code 四档权限语义与工作区边界决定放行或询问。

    - full_access：所有权限请求自动放行（允许执行命令和编辑，无需确认）。
    - auto_accept_edits：纯只读以及本机工作区内、路径可核验且无执行/终端证据的文件编辑自动单次放行；其余操作询问。
    - auto：支持此模式的外部 Agent 会在对端自主批准常规操作；对端仍上报的请求（或不支持此模式的 Agent）除纯只读外均询问。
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

    # approval_required 与 auto：所有非纯只读且上报到客户端的权限请求均交由 WebUI 人工审批。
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


def auto_allow_decision(policy: PermissionPolicyMode) -> PermissionDecision:
    """自动放行时的 ACP 授权决策：仅 full_access 优先持久放行，其余策略严格使用单次放行。"""
    return "allow_always" if normalize_permission_policy(policy) == "full_access" else "allow_once"
