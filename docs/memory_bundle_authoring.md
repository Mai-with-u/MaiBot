# 记忆包制作与导入

当前 A_Memorix 的长期记忆以段落为检索和去重的基本单位，同时保存实体、关系、知识类型、事件时间和作用域。`.amembundle` 是已经整理好的结构化记忆的迁移格式。导入时不会再次调用大模型切分段落或抽取实体、关系。因此记忆包的质量主要取决于制作时的内容，而非导入参数。

## 选择包的用途

| 用途 | 内容级别 | 制作方式 |
| --- | --- | --- |
| 分享主题知识 | `knowledge` | 使用本文的 JSON 构建脚本，或在 WebUI 中选择范围导出 |
| 迁移已有实例的画像、事件、事实状态 | `full` | 只能从已有记忆库导出，再导入空库 |
| 分享图片记忆 | 含图片的 v2 包 | 从已经入库的图片和认知导出，保留原图资源 |

人工整理的知识使用 `knowledge` 级别。脚本生成文本版 v1 包，不包含向量；目标实例会按自身 embedding 配置生成向量。不要手工拼接 `full` 状态或图片资源。

## 内容如何整理

- 每条 `passage` 表达一个相对完整、能独立理解的事实或主题。保留主语、关系、时间、适用条件和出处。把互不相关的话题拆成不同段落，避免整篇文档成为一条记忆。
- `entities` 写段落中确实出现且以后可能检索的规范名称。同一对象尽量统一名称。`triples` 只写能从段落直接支持的主语、谓语、宾语，不写猜测出的关系。
- 时间可能变化的事实应写明生效时间或截止时间，并在 `time_meta` 中标注。无法确认的说法应在段落中明确其不确定性；不要把推测包装成事实。
- 记录公开来源可放在 `source` 和 `metadata` 中，便于人工追溯。包 ID 在修订时保持不变，内容变化时提升 `version`。同一 ID、版本、安装范围若内容摘要变化，安装器会拒绝覆盖。
- 公共分享前检查个人信息、聊天内容和授权。聊天范围在导入界面选择真实聊天流，不要把聊天 ID 写进源 JSON。

`knowledge_type` 可用 `factual`、`structured`、`narrative`、`quote`、`mixed`。一般事实使用 `factual`；原文引述使用 `quote` 并在段落中注明引述来源。

## 输入格式

保存 UTF-8 JSON，例如 `my_knowledge.json`：

```json
{
  "package": {
    "id": "example.city-guide",
    "version": "1.0.0",
    "name": "城市交通知识",
    "description": "经人工核对的交通资料",
    "author": "维护者"
  },
  "docs": [
    {
      "id": "metro-line-a",
      "passage": "截至2026年9月，示例市地铁A线连接中央站和北站。",
      "knowledge_type": "factual",
      "entities": ["示例市地铁A线", "中央站", "北站"],
      "triples": [["示例市地铁A线", "连接", "中央站"], ["示例市地铁A线", "连接", "北站"]],
      "source": "资料来源及核对日期",
      "time_meta": {"event_time": "2026-09-01", "time_granularity": "month"},
      "metadata": {"topic": "交通"}
    }
  ]
}
```

除 `package`、`docs`、每条记录的 `id` 和 `passage` 外，其余字段可以省略。省略 `knowledge_type` 时使用 `factual`。构建器会检查空内容、重复 ID、重复段落、非法知识类型和关系结构，并生成 `manifest.json`、`knowledge.json`、`checksums.json`。这些文件会打入 ZIP，并保存为 `.amembundle`。

`time_meta` 中的日期会按 A_Memorix 的入库规则转换为时间戳。日期字符串使用 `YYYY-MM-DD` 或 `YYYY/MM/DD`，时间区间使用 `event_time_start`、`event_time_end`。无法确定日期时省略该字段，不填猜测时间。

## 制作与导入

在项目根目录执行：

```powershell
uv run python scripts/build_memory_bundle.py my_knowledge.json my_knowledge.amembundle
```

打开 WebUI 的知识库 → 导入 → 记忆包，上传 `.amembundle`。先点击检查，确认名称、版本、段落数和目标范围，再选择全局或已存在的聊天流安装。重复安装相同包版本和范围是幂等的。更新知识时修改源 JSON、提升版本号并重新制作；旧版本若已安装，可在记忆包列表中卸载。

已有记忆库也可在该页面按来源、聊天流、导入任务或已安装包选择导出范围。分享普通知识时选择 `knowledge`，需要迁移画像和事实状态时才选择 `full`。图片包必须使用现有导出功能，避免丢失原始图片、认知及关联。

## 格式依据与边界

导入器要求 `manifest.json` 声明 `a-memorix-memory-bundle`、格式版本和内容摘要，`knowledge.json` 包含 `lpmm_openie` 的 `docs`，`checksums.json` 对每个 ZIP 成员做 SHA-256 校验。安装时段落按规范化文本哈希去重，实体和关系也按稳定哈希去重；知识级安装会重新建立检索索引。`a_memorix.source` 作为包内溯源信息保留在 JSON 中，但安装后段落的数据库来源统一是 `knowledge_pack:<package.id>`。来源选择器不会按这条包内字段筛选已安装段落。

更详细的安装语义见 [A_Memorix 记忆包格式](../src/A_memorix/docs/memory_bundle_format.md)。
