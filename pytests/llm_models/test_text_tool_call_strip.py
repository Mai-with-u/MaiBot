"""验证 XML 字符串参数值的首尾空白处理：能通过校验的取值逐字保留，仅因排版空白被拒时才裁剪。"""

import pytest

from src.llm_models.text_tool_call import TextToolCallError, parse_text_tool_calls


SCHEMAS = {
    "history": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "kind": {"type": "string", "enum": ["all", "browse", "comments", "replies"], "default": "all"},
            "days": {"type": "integer"},
            "bvid": {"type": "string", "pattern": "^BV[0-9A-Za-z]{10}$"},
            "extra": {"type": "object", "properties": {"item": {"type": "string"}}},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    },
    "note": {
        "type": "object",
        "properties": {"name": {"type": "string"}, "text": {"type": "string", "maxLength": 200000}},
    },
    "search": {
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "enum": [10, 20, 50]},
            "offset": {"type": "integer", "format": "int32"},
            "ratio": {"type": "number", "format": "double"},
            "fresh": {"type": "boolean", "const": True},
            "sizes": {"type": "array", "enum": [[10, 20]]},
            "sort": {"enum": ["asc", "desc"]},
            "cursor": {},
        },
    },
    "sort": {
        "type": "object",
        "$defs": {
            "order": {"type": "string", "enum": ["asc", "desc"]},
            "loop": {"anyOf": [{"type": "string"}, {"$ref": "#/$defs/loop"}]},
        },
        "properties": {
            "order": {"$ref": "#/$defs/order"},
            "optional_order": {"anyOf": [{"type": "string", "enum": ["asc", "desc"]}, {"type": "null"}]},
            "both": {"allOf": [{"type": "string"}, {"enum": ["asc", "desc"]}]},
            "exactly": {"oneOf": [{"enum": ["asc"]}, {"enum": ["desc"]}]},
            "free_or_enum": {"anyOf": [{"type": "string", "enum": ["asc", "desc"]}, {"type": "string"}]},
            "maybe_text": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "loop": {"$ref": "#/$defs/loop"},
        },
    },
    # Focus 多会话合并工具定义时的形态：参数取各变体的 anyOf，本地引用按变体隔离。
    "merged": {
        "type": "object",
        "required": ["session_id"],
        "$defs": {
            "session_variant_0": {"$defs": {"order": {"type": "string", "enum": ["asc", "desc"]}}},
            "session_variant_1": {"properties": {"order": {"type": "string", "enum": ["asc", "desc", "rand"]}}},
        },
        "properties": {
            "session_id": {"type": "string", "enum": ["s1", "s2"]},
            "order": {
                "anyOf": [
                    {"$ref": "#/$defs/session_variant_0/$defs/order"},
                    {"$ref": "#/$defs/session_variant_1/properties/order"},
                ]
            },
        },
    },
    # 约束本身要求首尾空白：原值有效就必须原样保留。
    "padded": {
        "type": "object",
        "$defs": {"order": {"type": "string", "enum": [" asc ", "desc"]}},
        "properties": {
            "order": {"$ref": "#/$defs/order"},
            "either": {"enum": [" asc ", "asc"]},
            "spaced": {"type": "string", "pattern": "^ asc $"},
            "brief": {"type": "string", "maxLength": 3},
        },
    },
    # 同一次调用里既有带排版空白的约束参数，又有首尾空白属于正文的参数。
    "memo": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["all", "browse"]},
            "text": {"type": "string", "maxLength": 200000},
        },
    },
    # 参数自带 $id（子资源）：本地 $ref 相对该子资源解析，而不是工具根。
    "scoped": {
        "type": "object",
        "properties": {
            "s": {"$id": "urn:test:free", "$defs": {"text": {"type": "string"}}, "$ref": "#/$defs/text"},
            "k": {
                "$id": "urn:test:kind",
                "$defs": {"kind": {"type": "string", "enum": ["asc", "desc"]}},
                "$ref": "#/$defs/kind",
            },
            "cfg": {
                "$id": "urn:test:cfg",
                "type": "object",
                "$defs": {"kind": {"type": "string", "enum": ["asc", "desc"]}},
                "properties": {"inner": {"$ref": "#/$defs/kind"}},
            },
        },
    },
}


def test_enum_value_with_surrounding_newlines_passes_and_keeps_batch():
    """约束参数值首尾带排版换行时通过 enum 校验，且不拖垮同轮的其他工具调用。"""
    text = (
        '<invoke name="history">\n'
        '<parameter name="kind">\nbrowse\n</parameter>\n'
        "</invoke>\n"
        '<invoke name="history">\n'
        '<parameter name="kind">all</parameter>\n'
        "</invoke>"
    )
    result = parse_text_tool_calls(text, SCHEMAS)
    assert [call.arguments["kind"] for call in result.calls] == ["browse", "all"]


def test_pattern_constrained_value_is_normalized():
    """pattern 约束参数同样去首尾空白，否则排版换行会触发格式校验失败。"""
    text = '<invoke name="history"><parameter name="bvid">\nBV1av411o7i2\n</parameter></invoke>'
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments["bvid"] == "BV1av411o7i2"


def test_plain_string_preserved_verbatim():
    """无约束的普通字符串逐字保留：附件正文类参数的缩进与末尾换行不能丢失。"""
    text = (
        '<invoke name="note"><parameter name="text">\n第一行\n第二行\n</parameter></invoke>\n'
        '<invoke name="note"><parameter name="text">    first\n    second\n</parameter></invoke>'
    )
    calls = parse_text_tool_calls(text, SCHEMAS).calls
    assert calls[0].arguments["text"] == "\n第一行\n第二行\n"
    assert calls[1].arguments["text"] == "    first\n    second\n"


def test_integer_and_json_paths_unaffected():
    """integer 由 json.loads 解析，空白容忍行为不变。"""
    text = '<invoke name="history">\n<parameter name="days">7</parameter>\n</invoke>'
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments["days"] == 7
    assert type(call.arguments["days"]) is int


@pytest.mark.parametrize(
    ("parameter", "body", "expected"),
    [
        ("limit", "\n10\n", 10),
        ("offset", "\n7\n", 7),
        ("ratio", "\n3.5\n", 3.5),
        ("fresh", "\ntrue\n", True),
        ("sizes", "\n[10, 20]\n", [10, 20]),
    ],
)
def test_constrained_non_string_values_still_json_decoded(parameter, body, expected):
    """带约束的非字符串参数仍按 JSON 解码，不因约束检测被当成字符串。"""
    text = f'<invoke name="search"><parameter name="{parameter}">{body}</parameter></invoke>'
    value = parse_text_tool_calls(text, SCHEMAS).calls[0].arguments[parameter]
    assert value == expected
    assert type(value) is type(expected)


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [("sort", "asc"), ("cursor", "\nasc\n")],
)
def test_undeclared_type_falls_back_to_text(parameter, expected):
    """未声明 type 的参数解码失败回退为文本时，同样只在裁剪后才能通过校验时取裁剪值。"""
    text = f'<invoke name="search"><parameter name="{parameter}">\nasc\n</parameter></invoke>'
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments[parameter] == expected


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ("order", "asc"),
        ("optional_order", "asc"),
        ("both", "asc"),
        ("exactly", "asc"),
        ("free_or_enum", "\nasc\n"),
        ("maybe_text", "\nasc\n"),
        ("loop", "\nasc\n"),
    ],
)
def test_constraints_declared_in_compositions(parameter, expected):
    """约束写在 anyOf/oneOf/allOf 或本地 $ref 内时同样裁剪；原值能通过校验（含自由字符串分支、循环引用）则保留原文。"""
    text = f'<invoke name="sort"><parameter name="{parameter}">\nasc\n</parameter></invoke>'
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments[parameter] == expected


def test_focus_merged_variants_resolve_local_refs():
    """Focus 合并工具的 anyOf + 按变体隔离的本地 $ref：各分支都带 enum 时照常裁剪。"""
    text = (
        '<invoke name="merged">\n'
        '<parameter name="session_id">\ns2\n</parameter>\n'
        '<parameter name="order">\nasc\n</parameter>\n'
        "</invoke>"
    )
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments == {"session_id": "s2", "order": "asc"}


@pytest.mark.parametrize(
    ("parameter", "body", "expected"),
    [
        ("order", " asc ", " asc "),
        ("order", "desc", "desc"),
        ("either", " asc ", " asc "),
        ("spaced", " asc ", " asc "),
        ("brief", "  ab  ", "ab"),
    ],
)
def test_valid_raw_value_is_never_modified(parameter, body, expected):
    """原值能通过校验就逐字保留（约束本身要求的首尾空白）；仅因首尾空白被拒时才裁剪。"""
    text = f'<invoke name="padded"><parameter name="{parameter}">{body}</parameter></invoke>'
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments[parameter] == expected


def test_value_invalid_before_and_after_stripping_keeps_original_error():
    """裁剪前后都不合法时保留原值，报错信息与修复前一致。"""
    text = '<invoke name="padded"><parameter name="order">\n asc \n</parameter></invoke>'
    with pytest.raises(TextToolCallError, match=r"'\\n asc \\n' is not one of"):
        parse_text_tool_calls(text, SCHEMAS)


def test_unrelated_text_keeps_its_boundary_whitespace():
    """同一次调用里只有约束参数需要裁剪；正文类参数的首尾空白逐字保留。"""
    text = (
        '<invoke name="memo">\n'
        '<parameter name="kind">\nbrowse\n</parameter>\n'
        '<parameter name="text">  keep me  </parameter>\n'
        "</invoke>"
    )
    arguments = parse_text_tool_calls(text, SCHEMAS).calls[0].arguments
    assert arguments == {"kind": "browse", "text": "  keep me  "}
    assert all(type(value) is str for value in arguments.values())


def test_parameter_sub_resources_resolve_their_own_refs():
    """参数自带 $id 时本地 $ref 相对该子资源解析：原值有效则保留，仅排版空白导致的失败被修复。"""
    text = "<scoped>\n<s> hello </s>\n<k>\nasc\n</k>\n<cfg>\n  <inner>\nasc\n</inner>\n</cfg>\n</scoped>"
    assert parse_text_tool_calls(text, SCHEMAS).calls[0].arguments == {
        "s": " hello ",
        "k": "asc",
        "cfg": {"inner": "asc"},
    }


def test_json_literal_whitespace_is_not_formatting():
    """JSON 字面量字符串内部的首尾空白不是排版空白，校验失败时照旧报错。"""
    text = '<invoke name="search"><parameter name="sort">" asc "</parameter></invoke>'
    with pytest.raises(TextToolCallError, match="' asc ' is not one of"):
        parse_text_tool_calls(text, SCHEMAS)


def test_container_whitespace_between_child_tags_is_accepted():
    """子标签之间的纯排版空白不算正文，对象与数组照常解析。"""
    text = (
        '<invoke name="history">\n'
        '<parameter name="tags">\n  <item>a</item>\n  <item>b</item>\n</parameter>\n'
        '<parameter name="extra">\n  <item>x</item>\n</parameter>\n'
        "</invoke>"
    )
    call = parse_text_tool_calls(text, SCHEMAS).calls[0]
    assert call.arguments == {"tags": ["a", "b"], "extra": {"item": "x"}}


@pytest.mark.parametrize("parameter", ["extra", "tags"])
def test_container_with_body_text_still_rejected(parameter):
    """对象/数组子标签容器混入非空白正文时仍抛错，不受空白处理影响。"""
    text = f'<invoke name="history">\n<parameter name="{parameter}">\n闲笔\n<item>x</item>\n</parameter>\n</invoke>'
    with pytest.raises(TextToolCallError, match="不能混入正文"):
        parse_text_tool_calls(text, SCHEMAS)
