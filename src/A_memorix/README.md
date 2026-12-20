# A_Memorix

**长期记忆与认知增强子系统** (v2.0.0)

> 消えていかない感覚 , まだまだ足りてないみたい !

A_Memorix 是 MaiBot 内置的长期记忆子系统。  
它把文本、关系、Episode、人物画像和检索调优统一在一套运行时里，适合长期运行的 Agent 记忆场景。

## 快速导航

- [快速入门](QUICK_START.md)
- [配置参数详解](CONFIG_REFERENCE.md)
- [导入指南与最佳实践](IMPORT_GUIDE.md)
- [可分享记忆包格式](docs/memory_bundle_format.md)
- [修改约定](MODIFICATION_POLICY.md)
- [更新日志](CHANGELOG.md)

## 2.0.0 版本定位

`v2.0.0` 是一次架构收敛版本，当前分支以 **SDK Tool 接口** 为主：

- 旧 `components/commands/*`、`components/tools/*` 与 `server.py` 已移除。
- 统一入口为宿主侧 host service + [`core/runtime/sdk_memory_kernel.py`](core/runtime/sdk_memory_kernel.py)。
- 元数据 schema 为 `v34`，支持外部引用、知识包安装登记、图片记忆、空摘要触发进度与运维操作记录。

如果你还在使用旧版 slash 命令（如 `/query`、`/memory`、`/visualize`），需要按本文的 Tool 接口迁移。

## 核心能力

- 双路检索：向量 + 图谱关系联合召回，支持 `search/time/hybrid/episode/aggregate`。
- 写入与去重：`external_id` 幂等、段落/关系联合写入、Episode pending 队列处理。
- Episode 能力：按 source 重建、状态查询、批处理 pending。
- 人物画像：自动快照 + 手动 override。
- 管理能力：图谱、来源、Episode、画像、导入、可分享记忆包、调优、V5 运维、删除恢复全套管理工具。

## Tool 接口 (v2.0.0)

### 基础工具

| Tool | 说明 | 关键参数 |
| --- | --- | --- |
| `search_memory` | 检索长期记忆 | `query` `mode` `limit` `chat_id` `person_id` `time_start` `time_end` |
| `ingest_summary` | 写入聊天摘要 | `external_id` `chat_id` `text` |
| `ingest_text` | 写入普通文本记忆 | `external_id` `source_type` `text` |
| `get_person_profile` | 获取人物画像 | `person_id` `chat_id` `limit` |
| `maintain_memory` | 维护关系状态 | `action=reinforce/protect/restore/freeze/recycle_bin` |
| `memory_stats` | 获取统计信息 | 无 |

### 管理工具

| Tool | 常用 action |
| --- | --- |
| `memory_graph_admin` | `get_graph/create_node/delete_node/rename_node/create_edge/delete_edge/update_edge_weight` |
| `memory_source_admin` | `list/delete/batch_delete` |
| `memory_episode_admin` | `query/list/get/status/rebuild/process_sources` |
| `memory_profile_admin` | `query/list/set_override/delete_override` |
| `memory_runtime_admin` | `save/get_config/self_check/refresh_self_check/set_auto_save` |
| `memory_import_admin` | `settings/get_guide/create_upload/create_paste/create_raw_scan/create_lpmm_openie/create_lpmm_convert/create_temporal_backfill/create_maibot_migration/list/get/chunks/cancel/retry_failed` |
| `memory_tuning_admin` | `settings/get_profile/apply_profile/rollback_profile/export_profile/create_task/list_tasks/get_task/get_rounds/cancel/apply_best/get_report` |
| `memory_v5_admin` | `status/recycle_bin/restore/reinforce/weaken/remember_forever/forget` |
| `memory_delete_admin` | `preview/execute/restore/get_operation/list_operations/purge` |

### 检索模式语义（严格）

- `search_memory.mode` 仅支持：`search/time/hybrid/episode/aggregate`。
- `semantic` 模式已移除，传入将返回参数错误。
- `time/hybrid` 模式必须提供 `time_start` 或 `time_end`，否则返回错误，不再静默按“未命中”处理。

### 删除返回语义（source 模式）

- `requested_source_count`：请求删除的 source 数。
- `matched_source_count`：实际命中的 source 数（存在活跃段落）。
- `deleted_paragraph_count`：实际删除段落数。
- `deleted_count`：与实际删除对象一致；在 `source` 模式下等于 `deleted_paragraph_count`。
- `success`：基于实际命中与实际删除判定，未命中 source 时返回 `false`。

## 调用示例

```json
{
  "tool": "search_memory",
  "arguments": {
    "query": "项目复盘",
    "mode": "aggregate",
    "limit": 5,
    "chat_id": "group:dev"
  }
}
```

```json
{
  "tool": "ingest_text",
  "arguments": {
    "external_id": "note:2026-03-18:001",
    "source_type": "note",
    "text": "今天完成了检索调优评审",
    "chat_id": "group:dev",
    "tags": ["worklog"]
  }
}
```

```json
{
  "tool": "maintain_memory",
  "arguments": {
    "action": "protect",
    "target": "完成了 检索调优评审",
    "hours": 72
  }
}
```

## 快速开始

本分支对应 MaiBot 的 `src/A_memorix`。除特别说明外，以下命令在 MaiBot 仓库根目录执行。事实去重使用宿主的提示词加载器，中文、英文和日文模板分别位于 `prompts/<语言>/main/memory/a_memorix_fact_deduplication.prompt`。

### 1. 安装依赖

在 MaiBot 主程序使用的同一个 Python 环境中执行：

```bash
pip install -r src/A_memorix/requirements.txt --upgrade
```

如果当前目录已经是 `src/A_memorix`，也可以执行：

```bash
pip install -r requirements.txt --upgrade
```

### 2. 配置子系统

在 `config/a_memorix.toml` 中启用 A_Memorix：

```toml
[plugin]
enabled = true
```

### 配置方式

- 默认配置文件：`config/a_memorix.toml`
- 运行目录主路径：`storage.data_dir`（当前模板默认 `data/a-memorix`）
- 长期记忆控制台：适合修改常用高频项，如 embedding、检索、Episode、人物画像、导入与调优开关。
- 原始 TOML：适合复制整份配置、批量粘贴参数，或编辑未在可视化表单中展示的高级项。
- 配置参考：请结合 [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md) 查看各键的运行时语义与默认值。

### 3. 先做运行时自检

```bash
python src/A_memorix/scripts/runtime_self_check.py --json
```

### 4. 导入文本并验证统计

```bash
python src/A_memorix/scripts/process_knowledge.py
```

然后调用 `memory_stats` 或 `search_memory` 检查是否有数据。

## Web 页面说明

主程序 WebUI 目前已经把 A_Memorix 作为源码内长期记忆模块接入。

- 常用字段：通过长期记忆控制台可视化调整。
- 长尾高级项：继续通过“源码模式 / 原始 TOML”编辑。

仓库内保留了 Web 静态页面：

- `web/index.html`（图谱与记忆管理）
- `web/import.html`（导入中心）
- `web/tuning.html`（检索调优）

当前分支不再内置独立 `server.py`，页面路由与 API 暴露由宿主侧 React 页面和 `/api/webui/memory/*` 接口承接（并保留 `/api/*` 兼容路由）。

### WebUI 验证脚本

仓库内提供了一套可重复执行的 Electron 验证脚本，用来回归这条真实链路：

- 登录页可访问
- 长期记忆控制台可打开
- 通过 WebUI 以 `json` 模式创建导入任务
- 长期记忆图谱可刷新并产出截图
- 插件配置页中不再把 A_Memorix 当作插件展示

执行方式：

```bash
bash scripts/verify_a_memorix_webui.sh
```

默认会把截图、任务明细和摘要结果写到 `tmp/ui-snapshots/a_memorix-electron/`。
如果你已经手动启动了后端和 dashboard，可以加：

```bash
MAIBOT_UI_REUSE_SERVICES=1 bash scripts/verify_a_memorix_webui.sh
```

## 常用脚本

| 脚本 | 用途 |
| --- | --- |
| `process_knowledge.py` | 批量导入原始文本（策略感知） |
| `import_lpmm_json.py` | 导入 OpenIE JSON |
| `convert_lpmm.py` | 转换 LPMM 数据 |
| `migrate_chat_history.py` | 迁移 chat_history |
| `migrate_maibot_memory.py` | 迁移 MaiBot 历史记忆 |
| `backfill_temporal_metadata.py` | 回填时间元数据 |
| `audit_vector_consistency.py` | 审计向量一致性 |
| `backfill_relation_vectors.py` | 回填关系向量 |
| `rebuild_episodes.py` | 按 source 重建 Episode |
| `release_vnext_migrate.py` | 升级预检/迁移/校验 |
| `runtime_self_check.py` | 真实 embedding 运行时自检 |

### 离线构建群聊话题索引

在 MaiBot 仓库根目录执行。100 万段、2048 维的段落 FP32 矩阵约占 7.63 GiB。默认在内存中分配，也可在离线构建时将段落、实体和关系向量矩阵放到高速本地盘。两种方式都要给图平滑、稀疏矩阵和求解过程留出内存。

1. 正常停机，复制完整的 A_Memorix 数据目录，包括同一时刻的 `metadata`、`graph`、`vectors`。工具使用只读的 SQLite 连接，拒绝带有未处理写入日志的副本。仅支持已完成迁移的 V2 向量数据。存在 `vectors/active.json` 时，工具会选择对应的模型空间并核验指纹。两端都用实际生效的向量池模式，单池时在下面的命令中加上 `--pools single`。
2. 对停机副本执行构建。命令只在快照回读成功后替换副本中的 `metadata/metadata.db.topic-index.npz`。可用 `--max-matrix-mib` 提前拒绝过大的段落矩阵，包括放在临时文件中的矩阵。此参数不限制进程总内存。

   ```shell
   uv run python -m scripts.a_memorix_topic_snapshot build --data-dir ./backup/a-memorix
   ```

   构建机内存紧张时，可以在上述命令末尾加上 `--scratch-dir ./scratch`。请先创建目录。构建保留原有 FP32 精度和运算顺序。矩阵及其视图释放后，系统会回收临时文件。

   按默认配置，可以用下式保守估算临时盘空间。用 P、E、R 分别表示段落数、实体数和关系数，D 表示维度。新快照所需空间另计。

   ```text
   临时盘字节数 = 4 × D × (P + 3 × E + R) + 4 × 48 × max(P, E, R)
   ```

   这里计入了原始向量、最多两份实体平滑矩阵和一张打分表。缺失实体向量时，同义检索的有效行副本在平滑开始前释放。探针打分表和聚类相似度表也分时使用。这些中间矩阵超过 16 MiB 时才映射到临时文件。以 100 万段、2048 维、10 万实体、10 万关系为例，临时盘约需 10.86 GiB。

   文件映射仍占用驻留内存，实际用量取决于操作系统的页面回收策略。需要硬上限时，请在构建进程之外限制内存，并给系统文件缓存留出余量。大矩阵需要对齐段落和实体的语义中心时，会额外回读一次原始段落向量，避免按特征列反复扫描映射。聚类仍会多次扫描矩阵。低速云盘建议在其他机器上完成构建，仅复制快照到部署端。

   估算部署内存时还要计入模型输入指纹、稀疏检索分词器、当前会话可见的段落集合和其他宿主服务。快照首次恢复需要校验段落内容、图关联以及成对向量文件。100 万条 2048 维段落仅 FP16 原始向量就需要顺序读取约 3.81 GiB，应单独测量首次载入和热查询。进程工作集上限无法约束操作系统为临时文件保留的全部脏页。

   在线全量重建可单独设置 `retrieval.topic_build_scratch_dir`，默认留空。相对路径基于 A_Memorix 数据目录。在线和离线构建对临时盘的要求相同。热查询、增量投影和命中有效快照时都不使用临时盘。临时盘故障会使需要全量构建的请求报错。

3. 将生成的快照复制到部署端对应的元数据库旁，保持其他数据与副本一致。在部署端仍停机时执行校验。校验会读取原始向量与元数据，失败时以非零状态退出，不会触发全量求解。

   ```shell
   uv run python -m scripts.a_memorix_topic_snapshot verify --data-dir ./data/a-memorix
   ```

4. 确认输出包含 `"verified": true`，部署端开启 `retrieval.topic_index_snapshot`。校验与实际启动使用相同环境，特别是 FAISS 的线程数。旧快照按当时的消息窗口校验，可用 `--window-size` 指定。新快照允许两端的消息窗口不同。

部署端首次使用仍要读取数据校验内容，每次校验 100 万条 2048 维 FP16 段落向量约需顺序读取 3.81 GiB，再加上图向量和元数据。校验和启动之间如果数据变更，或之后发生需要全量重建的变更，运行时仍可能在本机求解。低速磁盘上应把预检安排在维护时间内。

## 配置重点

完整配置见 [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md)。

推荐使用方式：

- 常用配置：优先通过 WebUI 长期记忆控制台维护。
- 高级配置：通过 `config/a_memorix.toml` 或 WebUI 的原始 TOML 模式维护。

高频配置项：

- `storage.data_dir`
- `embedding.dimension`（唯一公开维度控制项，provider 差异由插件内部映射）
- `embedding.quantization_type`（当前仅支持 `int8`）
- `retrieval.*`
- `retrieval.sparse.*`
- `filter.retrieval.*`（仅检索结果后置过滤，不影响写入、摘要/Episode 生成或人物画像）
- `episode.*`
- `person_profile.*`
- `memory.*`
- `web.import.*`
- `web.tuning.*`

## Troubleshooting

### SQLite 无 FTS5

如果环境中的 SQLite 未启用 `FTS5`，可关闭稀疏检索：

```toml
[retrieval.sparse]
enabled = false
```

### 向量维度不一致

若日志提示当前 embedding 输出维度与既有向量库不一致，请先执行：

```bash
python src/A_memorix/scripts/runtime_self_check.py --json
```

必要时重建向量或调整 embedding 配置后再启动 A_Memorix。

## 许可证

默认许可证为 [AGPL-3.0](https://www.gnu.org/licenses/agpl-3.0)（见 `LICENSE`）。

针对 `Mai-with-u/MaiBot` 项目的 GPL 额外授权见 `LICENSE-MAIBOT-GPL.md`。

除上述额外授权外，其他使用场景仍适用 AGPL-3.0。

## 贡献说明

当前不接受 PR，只接受 issue。

**作者**: `A_Dawn`

## 知识包检索用途

`KernelSearchRequest(purpose="knowledge", mode="search")` 查询已安装的 knowledge 级记忆包。
`installation_ids` 为空时检索全部当前可见安装，显式指定时只能选择全局、当前聊天或配置允许共享的聊天安装。
此用途保持真实聊天 ID，不沿用全局回忆共享时清空聊天 ID 的行为，也不隐式使用当前私聊人物过滤。

知识检索复用现有段落、图证据、PPR 和 weighted RRF。语义与关键词并行召回，策略按请求传入，
不改写检索器配置，不使用回忆检索的分布阈值、最低条数保证或包含去重。
返回 `candidates` 只代表待核验资料；`empty`、`filtered`、`unavailable` 和 `error` 分别表示未召回、策略过滤、运行时或安装不可用、执行失败。
候选分数只表示排名，不能据此判断回答充分性。

`memory_bundle_admin(action="catalog", chat_id=...)` 返回最多20项轻量目录及总数和截断状态。
目录和检索使用同一安装可见性规则，包管理页的图片统计不参与目录查询。
段落归属及出处保存在 `knowledge_package_paragraphs` 中；相同正文跨安装复用时，不使用段落上的单值聊天元数据判断权限。

映射的可空 `document_metadata_json` 保存 `original_source`、`document_id`、`section_path`、`chunk_index`。
导入接受文档顶层或 `a_memorix` 扩展中的相应字段；v1、v2 包都可继续使用。
旧安装没有记录的出处不会从本地文件路径推测。可靠顺序存在时补充同文档同章节前后各一段，
最多8个补充段落，全部证据正文最多16000字符；超限先移除补充段，再移除低排名命中，保留完整正文。
数据库字段在运行时幂等升级，不依赖配置升级钩子。
