# A_Memorix 配置参考 (v2.0.0)

本文档对应当前仓库代码（`__version__ = 2.0.0`、`SCHEMA_VERSION = 34`）。

说明：

- 本文只覆盖 **当前运行时实际读取** 的配置键。
- 默认配置文件路径为 `config/a_memorix.toml`。
- 旧版 `/query`、`/memory`、`/visualize` 命令体系相关配置，不再作为主路径说明。
- 未配置的键会回退到代码默认值。
- 长期记忆控制台已可视化高频常用字段；未展示的长尾高级项仍然有效，请通过“源码模式 / 原始 TOML”编辑。

## 常用完整配置

```toml
[plugin]
enabled = true

[storage]
data_dir = "data/a-memorix"

[embedding]
model_name = "auto"
dimension = 1024
paragraph_index_cache_mib = 0
graph_index_cache_mib = 0
dimension_request_mode = "explicit"
batch_size = 32
max_concurrent = 5
enable_cache = false
quantization_type = "int8"

[embedding.fallback]
enabled = true
probe_interval_seconds = 180
allow_metadata_only_write = true

[embedding.paragraph_vector_backfill]
enabled = true
interval_seconds = 60
batch_size = 64
max_retry = 5

[retrieval]
top_k_paragraphs = 20
top_k_relations = 10
top_k_final = 10
alpha = 0.5
enable_ppr = true
ppr_alpha = 0.85
ppr_timeout_seconds = 1.5
ppr_concurrency_limit = 4
enable_parallel = true
topic_index_snapshot = false
topic_build_scratch_dir = ""

[retrieval.sparse]
enabled = true
backend = "fts5"
mode = "auto"
tokenizer_mode = "jieba"
candidate_k = 80
relation_candidate_k = 60

[threshold]
min_threshold = 0.29
max_threshold = 0.95
percentile = 75.0
min_results = 4

[filter]
enabled = true
mode = "blacklist"
chats = []

[episode]
enabled = true
generation_enabled = true
source_poll_interval_seconds = 1
source_batch_size = 20
source_max_retry = 3
source_lease_seconds = 1800
source_max_wait_seconds = 60
max_paragraphs_per_call = 20
max_chars_per_call = 6000
source_time_window_hours = 24
segmentation_model = "auto"

[person_profile]
enabled = true
refresh_interval_minutes = 30
active_window_hours = 72
max_refresh_per_cycle = 50
top_k_evidence = 12
evidence_classification_max_tokens = 1200

[memory]
enabled = true
half_life_hours = 24.0
prune_threshold = 0.1
revive_threshold = 0.15
freeze_duration_hours = 24.0
access_reinforcement_alpha = 0.05
access_reinforcement_cooldown_minutes = 60
explicit_reinforcement_alpha = 0.5
weaken_alpha = 0.5
lifecycle_batch_size = 1000

[advanced]
enable_auto_save = true
auto_save_interval_minutes = 5
debug = false

[web.import]
enabled = true
max_queue_size = 20
max_files_per_task = 200
max_file_size_mb = 20
max_paste_chars = 200000
default_file_concurrency = 2
default_chunk_concurrency = 4
default_narrative_window_size = 1600
default_narrative_overlap = 400
default_factual_target_size = 1200
max_chunk_chars = 3200

[web.import.timeout]
llm_call_seconds = 240
process_poll_seconds = 1
process_terminate_seconds = 5
process_kill_seconds = 3
convert_preflight_seconds = 20

[web.tuning]
enabled = true
max_queue_size = 8
poll_interval_ms = 1200
default_intensity = "standard"
default_objective = "precision_priority"
default_top_k_eval = 20
default_sample_size = 24
```

### 可视化与原始 TOML 的分工

- 长期记忆控制台：适合修改高频项，例如 embedding、检索、Episode、人物画像、导入与调优的常用开关。
- 原始 TOML：适合复制整份配置、批量调整参数，或修改未在可视化表单中展示的高级项。
- raw-only 高级项仍包括：`retrieval.search.relation_intent.*`、`retrieval.search.graph_recall.*`、`retrieval.search.posterior_graph.*`、`retrieval.aggregate.*`、`memory.orphan.*`、`advanced.extraction_model`、`web.import.llm_retry.*`、`web.import.timeout.*`、`web.import.convert.*`、`web.tuning.llm_retry.*`、`web.tuning.eval_query_timeout_seconds`。

## 1. 存储与嵌入

### `storage`

- `storage.data_dir` (当前配置模板默认 `data/a-memorix`)
- `storage.graph_snapshot_retention` 默认 2，最小 1。保存成功后保留指定数量的正式图快照，包含当前快照。
- `storage.graph_snapshot_tmp_max_age_hours` 默认 24，最小 1。启动和保存时回收超过期限的旧版 `.graph-<32位小写十六进制>.tmp` 目录。目录及内部文件都必须已过期，链接和其他目录不会被回收。两项设置重启后生效。
: 数据目录。相对路径按 MaiBot 仓库根目录解析。

补充说明：

- 离线脚本若未显式覆盖路径，会回退到 `A_memorix.paths.default_data_dir()`，当前为 `data/a-memorix`。
- 显式传入 `--data-dir` 时，应与运行时的 `storage.data_dir` 保持一致。

### `embedding`

- `embedding.model_name` (默认 `auto`)
: embedding 模型选择。
- `embedding.dimension` (默认 `1024`)
: 期望的向量维度，用于初始化新向量库、运行时自检和显式维度请求。
- `embedding.graph_index_cache_mib` 和 `embedding.paragraph_index_cache_mib` 分别控制双池模式的图向量索引和段落向量索引，单位为 MiB。两项均默认 0，各自全量常驻。设置正整数并重启后，对应池按原始行序分块读取已训练的 SQ8 编码。改回 0 并重启即可恢复常驻，索引文件格式不变。单池、旧版非 SQ8 索引和未训练的临时索引不受预算限制。ID 映射、读盘块、计算缓冲区和话题图都需要额外内存。
  每个池优先缓存最近一次能放入预算的检索范围，计算容量时计入构建缓存的临时编码副本。没有这类缓存时，全库检索从首行开始，保留预算内的连续编码。编码总量超过预算时，从中预留最多八分之一且不超过 256 KiB，分别保存最近一次全局单条和批量查询。只有归一化向量逐字节相同、检索数量相同且索引未变时才复用分数和 ID。新增、删除或恢复向量会使这些结果失效。
  慢盘建议先保持图池常驻。话题检索会用全图匹配消息，即使段落限于单个会话。启用图池分块后，同批有效消息共享一次扫描，按消息显著性合成的向量还需单独查询。以 64 MiB 图编码、8 MiB 缓存为例，缓存已热且无需扩展候选时，新增一条消息且合成向量变化会触发两次扫描，合计请求读取 112.5 MiB。实际磁盘读取量取决于系统页缓存。冷查询、范围切换、同分重排和删除后查询仍可能读取完整索引。
- 仅在 `embedding.paragraph_index_cache_mib` 为正时启用以下段落话题内存优化。
  元数据连接的 SQLite 页缓存从每线程 64000 KiB 调整为 8192 KiB，减少多个工作线程分别扫描大表后常驻的重复页面。该值是每个连接的缓存目标，不限制排序、临时表和其他内存。缩小缓存后，反复读取超出缓存的页面可能增加磁盘访问。
  开启此项后，如果全量话题构建的段落 FP32 矩阵同时超过缓存预算和 16 MiB，聚类会复用这块内存。图平滑或去均值覆盖了原向量时，聚类结束后再从同一批 FP16 数据回读一次。100 万条、2048 维且全部有效时，少分配约 7.63 GiB，额外读取约 3.81 GiB。未指定临时目录时，在线全量重建仍需容纳一份 7.63 GiB 的矩阵及其他构建数据。在线构建可设置 `retrieval.topic_build_scratch_dir`，[离线构建工具](README.md#离线构建群聊话题索引)可使用 `--scratch-dir`。命中话题快照、增量投影和日常检索均不会触发这次回读。
  开启此项且段落数达到 4096 时，话题索引以紧凑行号表共享段落哈希。增量投影沿用旧表，查询按完整哈希核对命中，处理小范围检索时只校准范围内的分数。代价是逐行核对哈希可能变慢。外部代码显式读取 `TopicImportanceIndex.paragraph_hashes` 或 `paragraph_hash_to_idx` 时会生成可修改的列表或字典，占用相应内存。
  窗口索引加载或重建标识反查表时，若池内至少有 4096 条标识，且至少一半是 64 位小写十六进制字符串，会将这类标识按原值存为每条 32 字节。100 万条标准 SHA-256 的正文约占 30.52 MiB，哈希槽另占 8 MiB。段落顺序一致时，话题索引直接共享这两块数据。有缺失向量或额外向量时，按元数据库的顺序建立行号映射。其他格式的标识原样保留，新增项先独立存放。磁盘上的元数据仍是原有 JSON 格式。首次加载需要排序，批量遍历时需要还原字符串，单独压缩标识不增加磁盘读取。
  启动时分块读取 V2 中仅含标准 SHA-256 的大型标识数组。当前模型空间的 `embedding_inputs.json` 仍按原格式保存。加载有序的输入指纹表时，标准标识和输入指纹完全相同的记录占 33 字节，二者不同的记录占 65 字节。归一化前后文本可能不同，复用向量仍需核对真实输入的完整指纹。非标准键和运行期间新增或修改的记录单独存放。代价是加载、保存需要转换字节，模型切换时查询指纹需要二分查找。旧版无序文件按普通字典加载。
  紧凑索引还会为段落话题分数预留最多 32 MiB 的追加空间，单独计入内存预算。100 万段、32 个话题时，默认预留约 26.86 MiB。旧索引无人持有、分数未通过 `paragraph_topic_importance` 暴露且空间足够时，增量投影原地更新，可省去约 122.07 MiB 的矩阵副本。并发读者持有旧索引、外部取过分数或容量不足时会分配独立矩阵。快照只写有效行。
- `embedding.dimension_request_mode` (默认 `explicit`)
: 是否在 embedding 请求中携带维度参数。`explicit` 仅在调用方显式指定 `dimensions` 时携带；`always` 保持旧行为，默认 encode 也会向 OpenAI 传 `dimensions`、向 Gemini 传 `output_dimensionality`；`never` 始终不传，让模型返回自然维度。
- `embedding.batch_size` (默认 `32`)
- `embedding.max_concurrent` (默认 `5`)
- `embedding.enable_cache` (默认 `false`)
- `embedding.retry` (默认 `{}`)
: embedding 调用重试策略。
- `embedding.quantization_type`
: 当前主路径仅建议 `int8`。
- `embedding.fallback.enabled` (默认 `true`)
- `embedding.fallback.probe_interval_seconds` (默认 `180`)
- `embedding.fallback.allow_metadata_only_write` (默认 `true`)
- `embedding.paragraph_vector_backfill.enabled` (默认 `true`)
- `embedding.paragraph_vector_backfill.adaptive_scheduling` 默认关闭。启用后，本地事件循环延迟或向量检索等待锁时，定时回填每轮最多额外等待 5 秒再领取任务。手动回填和模型恢复后的回填立即按原流程执行。
- `embedding.paragraph_vector_backfill.interval_seconds` (默认 `60`)
- `embedding.paragraph_vector_backfill.batch_size` (默认 `64`)
- `embedding.paragraph_vector_backfill.max_retry` (默认 `5`)

## 2. 检索

### `retrieval` 主键

- `retrieval.top_k_paragraphs` (默认 `20`)
- `retrieval.top_k_relations` (默认 `10`)
- `retrieval.top_k_final` (默认 `10`)
- `retrieval.alpha` (默认 `0.5`)
- `retrieval.enable_ppr` (默认 `true`)
- `retrieval.ppr_alpha` (默认 `0.85`)
- `retrieval.ppr_timeout_seconds` (默认 `1.5`)
- `retrieval.ppr_concurrency_limit` (默认 `4`)
- `retrieval.enable_parallel` (默认 `true`)

群聊召回会复用最近 8 组会话的可见段落，每组最多 128 个会话、4096 条段落。超出范围时仍按完整权限规则查询。元数据库用同一事务中的计数器分别跟踪可见性和段落统计，归属变更、软删除、恢复和新增在提交后生效。关系、实体和事件的关联不缓存。写入事务内的读取不复用这些缓存。

首次打开旧库时，SQLite 会为常规单会话段落创建归属索引。建索引需扫描段落表，排序可能使用临时磁盘空间。后续改动由 SQLite 维护。共享、全局和无法唯一归属的记录仍按完整规则检查。此索引只缩小候选范围，不代替权限判断。

预分词检索最多保留当前可见范围内 32 个短查询的原始命中行。切换范围、卸载索引或检测到数据库写入会清除这组结果。高频词首次匹配可能需要顺序扫描预分词表。若总量在 32768 到 1048576 条之间，且符合小范围检索条件，会按需构建最多 8 MiB 的行号表，不同会话可在同一数据库版本内复用。行号只是候选，仍会检查完整段落哈希、删除状态，并按全库词频计算 BM25。数据库写入和卸载会使行号表失效。 数据库变更后，若下一次高频词查询仍在同一会话范围内，只重新读取该范围的行号。切换范围后可按需重建跨会话行号表。

恢复话题快照时，完整的紧凑段落基表可以在校验输入内容的过程中同时还原时间轴，省去一次按哈希排序的回表读取。标识不齐时仍从元数据库读取完整时间轴。原有快照格式和签名不变。

- `retrieval.topic_index_snapshot` 默认关闭。开启后，群聊话题索引全量构建完成时会在元数据库旁保存 `<数据库文件名>.topic-index.npz`。文件包含数值结果和行号，不保存段落原文，仍应按记忆数据保护。重启后首次使用会顺序读取向量、行号、元数据和图结构进行内容校验。只有输入和配置一致才复用，热查询和增量更新不扫描快照。强制重建跳过读取，增量投影不覆盖完整快照。初次构建和快照失效时仍需为全量构建留足内存，慢盘应先评估顺序读取耗时。关闭后不再读写，停机时可删除快照。
  小内存实例可使用[离线构建工具](README.md#离线构建群聊话题索引)。部署端需要开启此项。两端应使用一致的求解配置、处理器架构、字节序、NumPy、SciPy、FAISS 版本和 FAISS 线程数。新快照允许调整群聊消息窗口，旧快照仍按原窗口校验。只使用可信来源的快照。校验失败、删除旧段落或累计新增超出增量投影范围时，可能触发本地全量构建，不能把快照当成内存上限。
- `retrieval.topic_build_scratch_dir` 默认留空，使用内存全量构建。填入已有的可写目录后，在线全量构建与强制重建会把段落、实体和关系向量矩阵映射到临时文件。相对路径基于 A_Memorix 的数据目录，如 `scratch` 对应 `data/a-memorix/scratch`。更改此项不会使快照失效。命中缓存、恢复快照和增量投影不访问临时目录。目录不可用或空间不足时，全量构建会报错，旧索引和原快照保留。
  选择有足够空间的高速本地盘，避免使用占用内存的文件系统。超过 16 MiB 的探针打分表、聚类相似度表、实体平滑矩阵和同义检索的有效实体向量副本也会使用临时文件。可按[临时盘空间估算公式](README.md#离线构建群聊话题索引)预留容量。文件映射仍可能驻留在内存中，需要硬限制时应在部署环境中配置。慢盘上建议优先使用离线快照，避免在线聚类的反复读盘。
- `retrieval.relation_vectorization.enabled` (默认 `false`)
- `retrieval.relation_vectorization.backfill_enabled` (默认 `false`)
- `retrieval.relation_vectorization.write_on_import` (默认 `true`)
- `retrieval.vector_pools.mode` (默认 `"dual"`)
- `retrieval.vector_pools.graph_top_k` (默认 `40`)
- `retrieval.vector_pools.graph_weight` (默认 `0.15`)

### `retrieval.relation_vectorization` (`RelationVectorizationConfig`)

关系向量化默认关闭。开启 `enabled` 后，运行时会允许关系写入向量库；开启 `backfill_enabled` 后，后台维护流程会为已有关系补写向量；`write_on_import` 控制摘要导入、网页导入和迁移脚本写入关系时是否同步写入关系向量。

### `retrieval.vector_pools` (`VectorPoolsConfig`)

双向量池检索默认使用 `dual`：段落向量池只召回段落，图谱向量池召回 `entity:<hash>` 和 `relation:<hash>`，再映射回支撑段落并作为 evidence 参与排序。切换为 `single` 可保持单向量池行为。

常用键（默认值）：

- `mode = "dual"` (`single`/`dual`)
- `paragraph_top_k = 20`
- `graph_top_k = 40`
- `graph_expand_paragraph_k = 80`
- `relation_expand_per_hit = 5`
- `entity_expand_per_hit = 8`
- `relation_evidence_weight = 1.0`
- `entity_evidence_weight = 0.55`
- `semantic_weight = 0.65`
- `sparse_weight = 0.20`
- `graph_weight = 0.15`
- `relation_intent.graph_top_k = 80`
- `relation_intent.semantic_weight = 0.45`
- `relation_intent.sparse_weight = 0.15`
- `relation_intent.graph_weight = 0.40`
- `relation_intent.return_relation_items = false`

`relation_vectorization.enabled` 控制关系向量是否写入图谱池，`vector_pools.mode` 控制检索时是否使用双池。两者语义不同。

### `retrieval.sparse` (`SparseBM25Config`)

常用键（默认值）：

- `enabled = true`
- `backend = "fts5"`
- `lazy_load = true`
- `mode = "auto"` (`auto`/`fallback_only`/`hybrid`)
- 运行时若 embedding 进入 degraded，会强制按 `fallback_only` 执行读路径（不改用户配置文件）
- `tokenizer_mode = "jieba"` (`jieba`/`mixed`/`char_2gram`)
- `char_ngram_n = 2`
- `candidate_k = 80`
- `relation_candidate_k = 60`
- `enable_ngram_fallback_index = true`
- `enable_relation_sparse_fallback = true`

### `retrieval.fusion` (`FusionConfig`)

- `method` (默认 `weighted_rrf`)
- `rrf_k` (默认 `60`)
- `vector_weight` (默认 `0.7`)
- `bm25_weight` (默认 `0.3`)
- `normalize_score` (默认 `true`)
- `normalize_method` (默认 `minmax`)

### `retrieval.search.relation_intent` (`RelationIntentConfig`)

- `enabled` (默认 `true`)
- `alpha_override` (默认 `0.35`)
- `relation_candidate_multiplier` (默认 `4`)
- `preserve_top_relations` (默认 `3`)
- `force_relation_sparse` (默认 `true`)
- `pair_predicate_rerank_enabled` (默认 `true`)
- `pair_predicate_limit` (默认 `3`)

### `retrieval.search.graph_recall` (`GraphRelationRecallConfig`)

- `enabled` (默认 `true`)
- `candidate_k` (默认 `24`)
- `max_hop` (默认 `1`)
- `allow_two_hop_pair` (默认 `true`)
- `max_paths` (默认 `4`)

### `retrieval.search.posterior_graph` (`PosteriorGraphConfig`)

- `enabled` (默认 `false`，需要后验图补位时显式开启)
- `drop_ratio` (默认 `0.15`)
- `min_core_results` (默认 `2`)
- `max_graph_slots` (默认 `2`)
- `gate_scan_top_k` (默认 `5`)
- `grounded_confidence_threshold` (默认 `0.48`)
- `incidental_confidence_threshold` (默认 `0.22`)
- `min_query_token_coverage` (默认 `0.78`)
- `incidental_query_relevance_threshold` (默认 `0.68`)
- `incidental_core_overlap_threshold` (默认 `0.34`)
- `incidental_specificity_threshold` (默认 `0.42`)

说明：

- 这组配置控制“后验图补位”，即先跑正常双路检索，再判断是否需要从图结构补一小批 relation 候选进入尾部竞争。
- 设计目标以 `recall` 为主，而不是强行把 relation 顶到第一名。
- 如果你的最终回答仍会经过 LLM 汇总，这组能力更适合用于“保证证据进入前排候选”，而不是做激进排序改写。

### `retrieval.aggregate`

- `retrieval.aggregate.rrf_k`
- `retrieval.aggregate.weights`

用于聚合检索阶段混合策略；未配置时走代码默认行为。

## 3. 阈值过滤

### `threshold` (`ThresholdConfig`)

- `threshold.min_threshold` (默认 `0.29`)
- `threshold.max_threshold` (默认 `0.95`)
- `threshold.percentile` (默认 `75.0`)
- `threshold.std_multiplier` (默认 `1.5`)
- `threshold.min_results` (默认 `4`)

阈值只由当前请求的候选分数分布计算。运行时只累计次数、总和、最小值、最大值用于统计展示，不保存阈值序列，也不把累计值反馈给后续请求。

## 4. 聊天过滤

### `filter`

用于 `respect_filter=true` 场景（检索和写入都支持）。

```toml
[filter]
enabled = true
mode = "blacklist" # blacklist / whitelist
chats = ["group:123", "user:456", "stream:abc"]

[filter.retrieval.chat_stream]
enabled = false
mode = "blacklist"
chats = []

[filter.retrieval.chat_summary]
enabled = false
mode = "blacklist"
chats = []

[filter.retrieval.episode]
enabled = false
mode = "blacklist"
chats = []
```

规则：

- `blacklist`：命中列表即拒绝
- `whitelist`：仅列表内允许
- 列表为空时：
  - `blacklist` => 全允许
  - `whitelist` => 全拒绝
- `chats` 支持 `group:<group_id>`、`user:<user_id>`、`private:<user_id>`、
  `stream:<session_id>`；裸字符串会匹配 stream/group/user 任一 token。
- `filter.retrieval.*` 只在检索结果后置过滤阶段生效，不影响写入、聊天摘要生成、
  Episode 生成、人物画像刷新或画像快照。
- `chat_stream` 裁剪普通 paragraph/relation 命中；`chat_summary` 裁剪
  `source_type=chat_summary` 或 `source=chat_summary:<session_id>` 命中；
  `episode` 裁剪 Episode 命中。
- 人物画像当前保持全局聚合与缓存，不按群组隔离。

### `global_memory_sharing_enabled`

- 默认 `false`
- 关闭时，普通记忆查询只检索当前聊天流以及 `shared_memory_groups`
  配置出的同组聊天流。
- 开启时，普通记忆查询会在所有聊天流范围内检索；
  `shared_memory_groups` 会保留配置，但不再限制普通查询范围。

### `shared_memory_groups`

用于配置多个聊天流共享同一长期记忆检索范围。写入仍保留原始
`chat_id`，只在检索时把当前聊天流扩展为同组允许范围。

```toml
[[shared_memory_groups]]

[[shared_memory_groups.targets]]
platform = "qq"
item_id = "123"
rule_type = "group"

[[shared_memory_groups.targets]]
platform = "qq"
item_id = "456"
rule_type = "group"
```

注意：

- `filter.whitelist` 只控制哪些聊天流允许读写记忆。
- `filter.retrieval.*` 只裁剪已经召回的检索结果，不会扩大检索范围。
- `shared_memory_groups` 才控制哪些聊天流互相共享检索范围。
- 成员会解析为系统已知的真实聊天流 ID；解析不到的目标不会生效。

## 5. Episode

### `episode`

- `episode.enabled` (默认 `true`)
- `episode.generation_enabled` (默认 `true`)
- `episode.source_poll_interval_seconds` (默认 `1.0`)
- `episode.source_batch_size` (默认 `20`)
- `episode.source_max_retry` (默认 `3`)
: 每个来源版本最多尝试3次，包含首次尝试。
- `episode.source_lease_seconds` (默认 `1800.0`)
- `episode.source_max_wait_seconds` (默认 `60.0`)
- `episode.max_paragraphs_per_call` (默认 `20`)
- `episode.max_chars_per_call` (默认 `6000`)
- `episode.source_time_window_hours` (默认 `24`)
- `episode.segmentation_model` (默认 `auto`)
: 支持 `auto`，也支持填写 `utils/replyer/planner/tool_use` 或具体模型名。

## 6. 人物画像

### `person_profile`

- `person_profile.enabled` (默认 `true`)
- `person_profile.refresh_interval_minutes` (默认 `30`)
- `person_profile.active_window_hours` (默认 `72`)
- `person_profile.max_refresh_per_cycle` (默认 `50`)
- `person_profile.top_k_evidence` (默认 `12`)
- `person_profile.evidence_classification_max_tokens` (默认 `1200`)

## 7. 记忆演化与回收

### `memory`

- `memory.enabled` (默认 `true`)
- `memory.half_life_hours` (默认 `24.0`)
- `memory.base_decay_interval_hours` (默认 `1.0`)
- `memory.prune_threshold` (默认 `0.1`)
- `memory.revive_threshold` (默认 `0.15`，应高于冻结阈值)
- `memory.freeze_duration_hours` (默认 `24.0`)
- `memory.access_reinforcement_alpha` (默认 `0.05`，仅对最终返回且实际采用的 relation 命中生效)
- `memory.access_reinforcement_cooldown_minutes` (默认 `60`，设为 `0` 时不限制访问加强频率)
- `memory.explicit_reinforcement_alpha` (默认 `0.5`)
- `memory.weaken_alpha` (默认 `0.5`)
- `memory.lifecycle_batch_size` (默认 `1000`)

### `memory.orphan`

- `enable_soft_delete` (默认 `true`)
- `entity_retention_days` (默认 `7.0`)
- `sweep_grace_hours` (默认 `24.0`)

Paragraph 不再因为年龄较大或缺少实体、关系派生物而自动回收。只有显式设置
`expires_at` 的临时段落会进入自动删除流程；永久段落和存在 external ref 的段落
始终跳过自动回收。

## 8. 高级运行时

### `advanced`

- `advanced.enable_auto_save` (默认 `true`)
- `advanced.auto_save_interval_minutes` (默认 `5`)
- `advanced.debug` (默认 `false`)
- `advanced.extraction_model` (默认 `auto`)

## 9. 导入中心 (`web.import`)

### 开关与限流

- `web.import.enabled` (默认 `true`)
- `web.import.max_queue_size` (默认 `20`)
- `web.import.max_files_per_task` (默认 `200`)
- `web.import.max_file_size_mb` (默认 `20`)
- `web.import.max_paste_chars` (默认 `200000`)
- `web.import.default_file_concurrency` (默认 `2`)
- `web.import.default_chunk_concurrency` (默认 `4`)
- `web.import.default_narrative_window_size` (默认 `1600`)
- `web.import.default_narrative_overlap` (默认 `400`)
- `web.import.default_factual_target_size` (默认 `1200`)
- `web.import.max_chunk_chars` (默认 `3200`)
- `web.import.max_file_concurrency` (默认 `6`)
- `web.import.max_chunk_concurrency` (默认 `12`)
- `web.import.poll_interval_ms` (默认 `1000`)

### 超时

- `web.import.timeout.llm_call_seconds` (默认 `240`，`0` 表示不额外限制)
- `web.import.timeout.process_poll_seconds` (默认 `1`)
- `web.import.timeout.process_terminate_seconds` (默认 `5`)
- `web.import.timeout.process_kill_seconds` (默认 `3`)
- `web.import.timeout.convert_preflight_seconds` (默认 `20`)

### 重试与路径

- `web.import.llm_retry.max_attempts` (默认 `4`)
- `web.import.llm_retry.min_wait_seconds` (默认 `3`)
- `web.import.llm_retry.max_wait_seconds` (默认 `40`)
- `web.import.llm_retry.backoff_multiplier` (默认 `3`)
- 导入目录固定从 `storage.data_dir/imports` 派生，内置 `raw/lpmm/maibot/converted` 逻辑别名，不接受外部路径配置

### 转换阶段

- `web.import.convert.enable_staging_switch` (默认 `true`)
- `web.import.convert.keep_backup_count` (默认 `3`)

## 10. 调优中心 (`web.tuning`)

- `web.tuning.enabled` (默认 `true`)
- `web.tuning.max_queue_size` (默认 `8`)
- `web.tuning.poll_interval_ms` (默认 `1200`)
- `web.tuning.eval_query_timeout_seconds` (默认 `10.0`)
- `web.tuning.default_intensity` (默认 `standard`，可选 `quick/standard/deep`)
- `web.tuning.default_objective` (默认 `precision_priority`，可选 `precision_priority/balanced/recall_priority`)
- `web.tuning.default_top_k_eval` (默认 `20`)
- `web.tuning.default_sample_size` (默认 `24`)
- `web.tuning.llm_retry.max_attempts` (默认 `3`)
- `web.tuning.llm_retry.min_wait_seconds` (默认 `2`)
- `web.tuning.llm_retry.max_wait_seconds` (默认 `20`)
- `web.tuning.llm_retry.backoff_multiplier` (默认 `2`)

## 11. 兼容性提示

- 若你从 `1.x` 升级，请优先运行：

```bash
python src/A_memorix/scripts/release_vnext_migrate.py preflight --strict
python src/A_memorix/scripts/release_vnext_migrate.py migrate --verify-after
python src/A_memorix/scripts/release_vnext_migrate.py verify --strict
```

- 启动前再执行：

```bash
python src/A_memorix/scripts/runtime_self_check.py --json
```

以避免 embedding 维度与向量库不匹配导致运行时异常。
