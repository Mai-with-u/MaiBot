"""数据库迁移内置版本与默认注册表。"""

from typing import List, Optional

from .legacy_v1_to_v2 import migrate_legacy_v1_to_v2
from .models import DatabaseSchemaSnapshot, MigrationStep
from .registry import MigrationRegistry
from .resolver import BaseSchemaVersionDetector, SchemaVersionResolver
from .schema import SQLiteSchemaInspector
from .v2_to_v3 import migrate_v2_to_v3
from .v3_to_v4 import migrate_v3_to_v4
from .v4_to_v5 import migrate_v4_to_v5
from .v5_to_v6 import migrate_v5_to_v6
from .v6_to_v7 import migrate_v6_to_v7
from .v7_to_v8 import migrate_v7_to_v8
from .v8_to_v9 import migrate_v8_to_v9
from .v9_to_v10 import migrate_v9_to_v10
from .v10_to_v11 import migrate_v10_to_v11
from .v11_to_v12 import migrate_v11_to_v12
from .v12_to_v13 import migrate_v12_to_v13
from .v13_to_v14 import migrate_v13_to_v14
from .v14_to_v15 import migrate_v14_to_v15
from .v15_to_v16 import migrate_v15_to_v16
from .v16_to_v17 import migrate_v16_to_v17
from .v17_to_v18 import migrate_v17_to_v18
from .v18_to_v19 import migrate_v18_to_v19
from .v19_to_v20 import migrate_v19_to_v20
from .v20_to_v21 import migrate_v20_to_v21
from .v21_to_v22 import LEGACY_V1_CLEANUP_TABLES, migrate_v21_to_v22
from .v22_to_v23 import migrate_v22_to_v23
from .v23_to_v24 import migrate_v23_to_v24
from .v24_to_v25 import migrate_v24_to_v25
from .v25_to_v26 import migrate_v25_to_v26
from .v26_to_v27 import migrate_v26_to_v27
from .v27_to_v28 import migrate_v27_to_v28
from .v28_to_v29 import migrate_v28_to_v29
from .v29_to_v30 import migrate_v29_to_v30
from .v30_to_v31 import migrate_v30_to_v31
from .v31_to_v32 import migrate_v31_to_v32
from .v32_to_v33 import migrate_v32_to_v33
from .v33_to_v34 import migrate_v33_to_v34
from .v34_to_v35 import migrate_v34_to_v35
from .v35_to_v36 import migrate_v35_to_v36
from .v36_to_v37 import migrate_v36_to_v37
from .v37_to_v38 import migrate_v37_to_v38
from .v38_to_v39 import migrate_v38_to_v39
from .v39_to_v40 import migrate_v39_to_v40
from .v40_to_v41 import migrate_v40_to_v41
from .v41_to_v42 import BEHAVIOR_TABLES, migrate_v41_to_v42
from .v42_to_v43 import migrate_v42_to_v43
from .v43_to_v44 import migrate_v43_to_v44
from .v44_to_v45 import migrate_v44_to_v45
from .v45_to_v46 import migrate_v45_to_v46
from .v46_to_v47 import migrate_v46_to_v47
from .v47_to_v48 import migrate_v47_to_v48
from .v48_to_v49 import migrate_v48_to_v49
from .v49_to_v50 import migrate_v49_to_v50
from .v50_to_v51 import migrate_v50_to_v51
from .v51_to_v52 import migrate_v51_to_v52
from .v52_to_v53 import migrate_v52_to_v53
from .v53_to_v54 import migrate_v53_to_v54
from .v54_to_v55 import migrate_v54_to_v55
from .v55_to_v56 import migrate_v55_to_v56
from .v56_to_v57 import migrate_v56_to_v57
from .v57_to_v63 import migrate_v57_to_v63
from .v63_to_v64 import migrate_v63_to_v64
from .v64_to_v65 import migrate_v64_to_v65
from .version_store import SQLiteUserVersionStore

EMPTY_SCHEMA_VERSION = 0
LEGACY_V1_SCHEMA_VERSION = 1
V2_SCHEMA_VERSION = 2
V3_SCHEMA_VERSION = 3
V4_SCHEMA_VERSION = 4
V5_SCHEMA_VERSION = 5
V6_SCHEMA_VERSION = 6
V7_SCHEMA_VERSION = 7
V8_SCHEMA_VERSION = 8
V9_SCHEMA_VERSION = 9
V10_SCHEMA_VERSION = 10
V11_SCHEMA_VERSION = 11
V12_SCHEMA_VERSION = 12
V13_SCHEMA_VERSION = 13
V14_SCHEMA_VERSION = 14
V15_SCHEMA_VERSION = 15
V16_SCHEMA_VERSION = 16
V17_SCHEMA_VERSION = 17
V18_SCHEMA_VERSION = 18
V19_SCHEMA_VERSION = 19
V20_SCHEMA_VERSION = 20
V21_SCHEMA_VERSION = 21
V22_SCHEMA_VERSION = 22
V23_SCHEMA_VERSION = 23
V24_SCHEMA_VERSION = 24
V25_SCHEMA_VERSION = 25
V26_SCHEMA_VERSION = 26
V27_SCHEMA_VERSION = 27
V28_SCHEMA_VERSION = 28
V29_SCHEMA_VERSION = 29
V30_SCHEMA_VERSION = 30
V31_SCHEMA_VERSION = 31
V32_SCHEMA_VERSION = 32
V33_SCHEMA_VERSION = 33
V34_SCHEMA_VERSION = 34
V35_SCHEMA_VERSION = 35
V36_SCHEMA_VERSION = 36
V37_SCHEMA_VERSION = 37
V38_SCHEMA_VERSION = 38
V39_SCHEMA_VERSION = 39
V40_SCHEMA_VERSION = 40
V41_SCHEMA_VERSION = 41
V42_SCHEMA_VERSION = 42
V43_SCHEMA_VERSION = 43
V44_SCHEMA_VERSION = 44
V45_SCHEMA_VERSION = 45
V46_SCHEMA_VERSION = 46
V47_SCHEMA_VERSION = 47
V48_SCHEMA_VERSION = 48
V49_SCHEMA_VERSION = 49
V50_SCHEMA_VERSION = 50
V51_SCHEMA_VERSION = 51
V52_SCHEMA_VERSION = 52
V53_SCHEMA_VERSION = 53
V54_SCHEMA_VERSION = 54
V55_SCHEMA_VERSION = 55
V56_SCHEMA_VERSION = 56
V57_SCHEMA_VERSION = 57
V63_SCHEMA_VERSION = 63
V64_SCHEMA_VERSION = 64
V65_SCHEMA_VERSION = 65
LATEST_SCHEMA_VERSION = V65_SCHEMA_VERSION

_LEGACY_V1_EXCLUSIVE_TABLES = (
    "chat_streams",
    "emoji",
    "emoji_description_cache",
    "expression",
    "group_info",
    "image_descriptions",
    "jargon",
    "messages",
    "thinking_back",
)
_COMMON_MARKER_TABLES = (
    "mai_messages",
    "chat_sessions",
    "expressions",
    "jargons",
    "tool_records",
)
def _detect_v13_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足 v13 共有结构条件。"""

    if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
        return False
    if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
        return False
    if snapshot.has_table("action_records"):
        return False
    if snapshot.has_table("thinking_questions"):
        return False
    if snapshot.has_column("images", "emotion"):
        return False
    if not snapshot.has_column("images", "image_hash"):
        return False
    if not snapshot.has_column("images", "full_path"):
        return False
    if not snapshot.has_column("images", "image_type"):
        return False
    if snapshot.has_table("chat_history") and not snapshot.has_column("chat_history", "session_id"):
        return False
    if not snapshot.has_column("person_info", "user_nickname"):
        return False
    if not snapshot.has_column("chat_sessions", "account_id"):
        return False
    if not snapshot.has_column("chat_sessions", "scope"):
        return False
    if not snapshot.has_column("chat_sessions", "user_nickname"):
        return False
    if not snapshot.has_column("chat_sessions", "user_cardname"):
        return False
    if not snapshot.has_column("chat_sessions", "group_name"):
        return False
    if snapshot.has_column("expressions", "rejected"):
        return False
    if snapshot.has_column("mai_messages", "display_message"):
        return False
    if not snapshot.has_table("statistics_message_hourly"):
        return False
    if not snapshot.has_table("statistics_tool_hourly"):
        return False
    if not snapshot.has_table("statistics_model_hourly"):
        return False
    if not snapshot.has_table("statistics_aggregation_cursors"):
        return False
    if not snapshot.has_column("jargons", "created_timestamp"):
        return False
    if not snapshot.has_column("jargons", "updated_timestamp"):
        return False
    if snapshot.has_column("jargons", "inference_with_context"):
        return False
    if snapshot.has_column("jargons", "inference_with_content_only"):
        return False
    if not snapshot.has_column("jargons", "created_by"):
        return False
    return True


def _detect_v18_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足 v18 共有结构条件。"""

    if not _detect_v18_common_schema(snapshot):
        return False
    if not snapshot.has_table("behavior_patterns"):
        return False
    if not snapshot.has_column("behavior_patterns", "trigger"):
        return False
    if not snapshot.has_column("behavior_patterns", "action"):
        return False
    if not snapshot.has_column("behavior_patterns", "outcome"):
        return False
    if not snapshot.has_column("behavior_patterns", "score"):
        return False
    if not snapshot.has_column("behavior_patterns", "enabled"):
        return False
    return True


def _detect_v18_common_schema(snapshot: DatabaseSchemaSnapshot, *, use_latest_high_frequency_terms: bool = False) -> bool:
    """判断数据库是否满足 v18 之后行为学习以外的共有结构条件。"""

    if not _detect_v13_base_schema(snapshot):
        return False
    if not snapshot.has_column("mai_messages", "reply_frequency"):
        return False
    if not snapshot.has_column("llm_usage", "task_name"):
        return False
    if not snapshot.has_column("llm_usage", "prompt_cache_hit_tokens"):
        return False
    if not snapshot.has_column("llm_usage", "prompt_cache_miss_tokens"):
        return False
    if not snapshot.has_column("llm_usage", "prompt_cache_enabled"):
        return False
    if use_latest_high_frequency_terms:
        if not _detect_latest_high_frequency_terms_schema(snapshot):
            return False
    elif not _detect_legacy_high_frequency_terms_schema(snapshot):
        return False
    return True


def _detect_legacy_high_frequency_terms_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断高频词表是否为 v18-v28 的全局词频结构。"""

    if not snapshot.has_table("high_frequency_terms"):
        return False
    if not snapshot.has_column("high_frequency_terms", "term"):
        return False
    if not snapshot.has_column("high_frequency_terms", "normalized_term"):
        return False
    if not snapshot.has_column("high_frequency_terms", "updated_at"):
        return False
    return True


def _detect_latest_high_frequency_terms_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断高频词表是否为按聊天流分类的当前结构。"""

    if not snapshot.has_table("high_frequency_terms"):
        return False
    if not snapshot.has_column("high_frequency_terms", "chat_id"):
        return False
    if not snapshot.has_column("high_frequency_terms", "term"):
        return False
    if snapshot.has_column("high_frequency_terms", "normalized_term"):
        return False
    if snapshot.has_column("high_frequency_terms", "term_type"):
        return False
    if not snapshot.has_column("high_frequency_terms", "updated_at"):
        return False
    return True


def _detect_v19_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足 v19 节点化行为经验路径结构。"""

    if not _detect_v18_common_schema(snapshot):
        return False
    if snapshot.has_table("command_records"):
        return False
    if snapshot.has_table("behavior_patterns"):
        return False
    if snapshot.has_table("behavior_pattern_scene_links"):
        return False
    if not snapshot.has_table("behavior_experience_paths"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "start_scene_node_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "action_node_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "outcome_node_id"):
        return False
    if not snapshot.has_table("behavior_experience_scene_links"):
        return False
    if not snapshot.has_column("behavior_experience_scene_links", "behavior_experience_path_id"):
        return False
    if not snapshot.has_table("behavior_scene_nodes"):
        return False
    if not snapshot.has_table("behavior_scene_edges"):
        return False
    if not snapshot.has_table("behavior_action_nodes"):
        return False
    if snapshot.has_column("behavior_action_nodes", "normalized_action"):
        return False
    if not snapshot.has_table("behavior_outcome_nodes"):
        return False
    if snapshot.has_column("behavior_outcome_nodes", "normalized_outcome"):
        return False
    if not snapshot.has_table("behavior_scene_action_edges"):
        return False
    if not snapshot.has_column("behavior_scene_action_edges", "behavior_experience_path_id"):
        return False
    if snapshot.has_column("behavior_scene_action_edges", "behavior_pattern_id"):
        return False
    if not snapshot.has_table("behavior_action_outcome_edges"):
        return False
    if not snapshot.has_column("behavior_action_outcome_edges", "behavior_experience_path_id"):
        return False
    if snapshot.has_column("behavior_action_outcome_edges", "behavior_pattern_id"):
        return False
    return True


def _detect_v20_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足独立场景簇行为经验路径结构。"""

    if not _detect_v18_common_schema(snapshot):
        return False
    if not snapshot.has_table("behavior_scene_clusters"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "tag_distribution"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "normalized_tags"):
        return False
    if not snapshot.has_table("behavior_experience_paths"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "scene_cluster_id"):
        return False
    if snapshot.has_column("behavior_experience_paths", "actor_type"):
        return False
    if snapshot.has_column("behavior_experience_paths", "learning_type"):
        return False
    if snapshot.has_column("behavior_experience_paths", "start_scene_node_id"):
        return False
    if not snapshot.has_table("behavior_experience_scene_links"):
        return False
    if not snapshot.has_table("behavior_scene_nodes"):
        return False
    if not snapshot.has_table("behavior_scene_edges"):
        return False
    if not snapshot.has_table("behavior_action_nodes"):
        return False
    if not snapshot.has_table("behavior_outcome_nodes"):
        return False
    if not snapshot.has_table("behavior_scene_action_edges"):
        return False
    if not snapshot.has_table("behavior_action_outcome_edges"):
        return False
    return True


def _detect_v21_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足区分观察学习与自身反馈的行为路径结构。"""

    if not _detect_v18_common_schema(snapshot):
        return False
    if not snapshot.has_table("behavior_scene_clusters"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "tag_distribution"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "normalized_tags"):
        return False
    if not snapshot.has_table("behavior_experience_paths"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "scene_cluster_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "actor_type"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "learning_type"):
        return False
    if snapshot.has_column("behavior_experience_paths", "start_scene_node_id"):
        return False
    if not snapshot.has_table("behavior_experience_scene_links"):
        return False
    if not snapshot.has_table("behavior_scene_nodes"):
        return False
    if not snapshot.has_table("behavior_scene_edges"):
        return False
    if not snapshot.has_table("behavior_action_nodes"):
        return False
    if not snapshot.has_table("behavior_outcome_nodes"):
        return False
    if not snapshot.has_table("behavior_scene_action_edges"):
        return False
    if not snapshot.has_table("behavior_action_outcome_edges"):
        return False
    return True


def _detect_v22_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足合并后的行为场景 tag 簇索引结构。"""

    if not _detect_v21_base_schema(snapshot):
        return False
    if not snapshot.has_table("behavior_scene_tag_clusters"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "cluster_key"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "normalized_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "display_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "cluster_name"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "tag_members"):
        return False
    if snapshot.has_column("behavior_scene_nodes", "normalized_name"):
        return False
    if not snapshot.has_table("behavior_scene_node_tags"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "scene_node_id"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "cluster_key"):
        return False
    return True


def _detect_v23_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足移除场景簇冗余字段后的行为场景结构。"""

    if not _detect_v18_common_schema(snapshot):
        return False
    if not snapshot.has_table("behavior_scene_clusters"):
        return False
    if snapshot.has_column("behavior_scene_clusters", "name"):
        return False
    if snapshot.has_column("behavior_scene_clusters", "normalized_tags"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "tag_distribution"):
        return False
    if not snapshot.has_table("behavior_experience_paths"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "scene_cluster_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "actor_type"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "learning_type"):
        return False
    if snapshot.has_column("behavior_experience_paths", "start_scene_node_id"):
        return False
    if not snapshot.has_table("behavior_experience_scene_links"):
        return False
    if not snapshot.has_table("behavior_scene_nodes"):
        return False
    if snapshot.has_column("behavior_scene_nodes", "normalized_name"):
        return False
    if not snapshot.has_table("behavior_scene_edges"):
        return False
    if not snapshot.has_table("behavior_action_nodes"):
        return False
    if not snapshot.has_table("behavior_outcome_nodes"):
        return False
    if not snapshot.has_table("behavior_scene_action_edges"):
        return False
    if not snapshot.has_table("behavior_action_outcome_edges"):
        return False
    if not snapshot.has_table("behavior_scene_tag_clusters"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "cluster_key"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "normalized_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "display_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "cluster_name"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "tag_members"):
        return False
    if not snapshot.has_table("behavior_scene_node_tags"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "scene_node_id"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "cluster_key"):
        return False
    return True


def _detect_v24_base_schema(snapshot: DatabaseSchemaSnapshot) -> bool:
    """判断数据库是否满足收敛后的行为动作/结果实体结构。"""

    if not _detect_v18_common_schema(snapshot):
        return False
    if not snapshot.has_table("behavior_scene_clusters"):
        return False
    if snapshot.has_column("behavior_scene_clusters", "name"):
        return False
    if snapshot.has_column("behavior_scene_clusters", "normalized_tags"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "tag_distribution"):
        return False
    if not snapshot.has_table("behavior_experience_paths"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "scene_cluster_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "action_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "outcome_id"):
        return False
    if snapshot.has_column("behavior_experience_paths", "action_node_id"):
        return False
    if snapshot.has_column("behavior_experience_paths", "outcome_node_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "actor_type"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "learning_type"):
        return False
    if snapshot.has_column("behavior_experience_paths", "start_scene_node_id"):
        return False
    if not snapshot.has_table("behavior_experience_scene_links"):
        return False
    if not snapshot.has_table("behavior_scene_nodes"):
        return False
    if snapshot.has_column("behavior_scene_nodes", "normalized_name"):
        return False
    if not snapshot.has_table("behavior_scene_edges"):
        return False
    if not snapshot.has_table("behavior_actions"):
        return False
    if not snapshot.has_column("behavior_actions", "action_hash"):
        return False
    if snapshot.has_column("behavior_actions", "normalized_action"):
        return False
    if snapshot.has_table("behavior_action_nodes"):
        return False
    if not snapshot.has_table("behavior_outcomes"):
        return False
    if not snapshot.has_column("behavior_outcomes", "outcome_hash"):
        return False
    if snapshot.has_column("behavior_outcomes", "normalized_outcome"):
        return False
    if snapshot.has_table("behavior_outcome_nodes"):
        return False
    if snapshot.has_table("behavior_scene_action_edges"):
        return False
    if snapshot.has_table("behavior_action_outcome_edges"):
        return False
    if not snapshot.has_table("behavior_scene_tag_clusters"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "cluster_key"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "normalized_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "display_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "cluster_name"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "tag_members"):
        return False
    if not snapshot.has_table("behavior_scene_node_tags"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "scene_node_id"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_node_tags", "cluster_key"):
        return False
    return True


def _detect_v26_base_schema(snapshot: DatabaseSchemaSnapshot, *, use_latest_high_frequency_terms: bool = False) -> bool:
    """判断数据库是否满足移除 scene node 图层后的行为学习结构。"""

    if not _detect_v18_common_schema(
        snapshot,
        use_latest_high_frequency_terms=use_latest_high_frequency_terms,
    ):
        return False
    if not snapshot.has_table("behavior_scene_clusters"):
        return False
    if snapshot.has_column("behavior_scene_clusters", "name"):
        return False
    if snapshot.has_column("behavior_scene_clusters", "normalized_tags"):
        return False
    if not snapshot.has_column("behavior_scene_clusters", "tag_distribution"):
        return False
    if not snapshot.has_table("behavior_experience_paths"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "scene_cluster_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "action_id"):
        return False
    if not snapshot.has_column("behavior_experience_paths", "outcome_id"):
        return False
    if snapshot.has_column("behavior_experience_paths", "action_node_id"):
        return False
    if snapshot.has_column("behavior_experience_paths", "outcome_node_id"):
        return False
    if snapshot.has_column("behavior_experience_paths", "start_scene_node_id"):
        return False
    if snapshot.has_table("behavior_experience_scene_links"):
        return False
    if snapshot.has_table("behavior_scene_node_tags"):
        return False
    if snapshot.has_table("behavior_scene_edges"):
        return False
    if snapshot.has_table("behavior_scene_nodes"):
        return False
    if not snapshot.has_table("behavior_actions"):
        return False
    if not snapshot.has_column("behavior_actions", "action_hash"):
        return False
    if snapshot.has_column("behavior_actions", "normalized_action"):
        return False
    if snapshot.has_table("behavior_action_nodes"):
        return False
    if not snapshot.has_table("behavior_outcomes"):
        return False
    if not snapshot.has_column("behavior_outcomes", "outcome_hash"):
        return False
    if snapshot.has_column("behavior_outcomes", "normalized_outcome"):
        return False
    if snapshot.has_table("behavior_outcome_nodes"):
        return False
    if snapshot.has_table("behavior_scene_action_edges"):
        return False
    if snapshot.has_table("behavior_action_outcome_edges"):
        return False
    if not snapshot.has_table("behavior_scene_tag_clusters"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag_kind"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "tag"):
        return False
    if not snapshot.has_column("behavior_scene_tag_clusters", "cluster_key"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "normalized_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "display_tag"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "cluster_name"):
        return False
    if snapshot.has_column("behavior_scene_tag_clusters", "tag_members"):
        return False
    return True


def _detect_v37_base_schema(snapshot: DatabaseSchemaSnapshot, *, behavior_removed: bool = False) -> bool:
    """判断数据库是否具备 v37 的主体结构。"""

    if not snapshot.has_table("maisaka_reply_effects"):
        return False
    if behavior_removed:
        has_base_schema = _detect_v18_common_schema(snapshot, use_latest_high_frequency_terms=True)
    else:
        has_base_schema = _detect_v26_base_schema(snapshot, use_latest_high_frequency_terms=True)
    if not has_base_schema:
        return False
    if snapshot.has_column("behavior_scene_clusters", "score"):
        return False
    if not snapshot.has_table("one_time_maintenance_tasks"):
        return False
    if snapshot.has_column("tool_records", "tool_builtin_prompt"):
        return False
    if snapshot.has_column("tool_records", "tool_display_prompt"):
        return False
    if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
        return False
    if not snapshot.has_column("llm_usage", "session_id"):
        return False
    if snapshot.has_column("llm_usage", "endpoint"):
        return False
    if snapshot.has_column("llm_usage", "user_type"):
        return False
    if not snapshot.has_column("jargons", "evidence_messages"):
        return False
    if snapshot.has_column("jargons", "raw_content"):
        return False
    if not snapshot.has_table("maisaka_monitor_events"):
        return False
    if not snapshot.has_column("maisaka_monitor_events", "event_id"):
        return False
    if not snapshot.has_column("maisaka_monitor_events", "payload_json"):
        return False
    return True


class LatestSchemaVersionDetector(BaseSchemaVersionDetector):
    """当前最新 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "latest_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否已经是当前最新结构。"""

        if (
            all(
                snapshot.has_column("jargons", key)
                for key in (
                    "scope_kind",
                    "scope_id",
                    "baseline_id",
                    "archived",
                    "revision",
                    "contributing_chats",
                    "allow_update",
                )
            )
            and snapshot.has_table("jargon_learning_records")
            and snapshot.has_table("jargon_evidence_links")
            and snapshot.has_table("jargon_snapshot_members")
        ):
            return V64_SCHEMA_VERSION if snapshot.has_column("images", "file_missing_since") else V63_SCHEMA_VERSION
        behavior_removed = not any(snapshot.has_table(table_name) for table_name in BEHAVIOR_TABLES)
        if not _detect_v37_base_schema(snapshot, behavior_removed=behavior_removed):
            return None
        if not snapshot.has_column("maisaka_reply_effects", "request_fingerprint"):
            return None
        if not snapshot.has_column("maisaka_reply_effects", "record_blob"):
            return None
        if not snapshot.has_table("bot_platform_accounts"):
            return V39_SCHEMA_VERSION
        if not all(snapshot.has_column("mai_messages", name) for name in ("account_id", "scope")):
            return V40_SCHEMA_VERSION
        # v43 只压缩文件，结构与 v42 相同；未标记版本的库仍需执行瘦身迁移。
        return V42_SCHEMA_VERSION if behavior_removed else V41_SCHEMA_VERSION


class V38SchemaVersionDetector(BaseSchemaVersionDetector):
    """v38 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v38_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        if not _detect_v37_base_schema(snapshot):
            return None
        if not snapshot.has_column("maisaka_reply_effects", "request_fingerprint"):
            return None
        if snapshot.has_column("maisaka_reply_effects", "record_blob"):
            return None
        return V38_SCHEMA_VERSION


class V37SchemaVersionDetector(BaseSchemaVersionDetector):
    """v37 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v37_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        if not _detect_v37_base_schema(snapshot):
            return None
        if snapshot.has_column("maisaka_reply_effects", "request_fingerprint"):
            return None
        return V37_SCHEMA_VERSION


class V34SchemaVersionDetector(BaseSchemaVersionDetector):
    """v34 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v34_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v34 结构。"""

        if not _detect_v26_base_schema(snapshot, use_latest_high_frequency_terms=True):
            return None
        if snapshot.has_column("behavior_scene_clusters", "score"):
            return None
        if not snapshot.has_table("one_time_maintenance_tasks"):
            return None
        if snapshot.has_column("tool_records", "tool_builtin_prompt"):
            return None
        if snapshot.has_column("tool_records", "tool_display_prompt"):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        if not snapshot.has_column("llm_usage", "session_id"):
            return None
        if snapshot.has_column("llm_usage", "endpoint"):
            return None
        if snapshot.has_column("llm_usage", "user_type"):
            return None
        if not snapshot.has_column("jargons", "evidence_messages"):
            return None
        if snapshot.has_column("jargons", "raw_content"):
            return None
        if snapshot.has_table("maisaka_monitor_events"):
            return None
        return V34_SCHEMA_VERSION


class V30SchemaVersionDetector(BaseSchemaVersionDetector):
    """v30 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v30_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v30 结构。"""

        if not _detect_v26_base_schema(snapshot, use_latest_high_frequency_terms=True):
            return None
        if snapshot.has_column("behavior_scene_clusters", "score"):
            return None
        if not snapshot.has_table("one_time_maintenance_tasks"):
            return None
        if snapshot.has_column("tool_records", "tool_builtin_prompt"):
            return None
        if snapshot.has_column("tool_records", "tool_display_prompt"):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        if not snapshot.has_column("llm_usage", "session_id"):
            return None
        if snapshot.has_column("llm_usage", "endpoint"):
            return None
        if snapshot.has_column("llm_usage", "user_type"):
            return None
        return V30_SCHEMA_VERSION


class V29SchemaVersionDetector(BaseSchemaVersionDetector):
    """v29 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v29_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v29 结构。"""

        if not _detect_v26_base_schema(snapshot, use_latest_high_frequency_terms=True):
            return None
        if snapshot.has_column("behavior_scene_clusters", "score"):
            return None
        if not snapshot.has_table("one_time_maintenance_tasks"):
            return None
        if snapshot.has_column("tool_records", "tool_builtin_prompt"):
            return None
        if snapshot.has_column("tool_records", "tool_display_prompt"):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        if snapshot.has_column("llm_usage", "session_id"):
            return None
        return V29_SCHEMA_VERSION


class V28SchemaVersionDetector(BaseSchemaVersionDetector):
    """v28 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v28_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v28 结构。"""

        if not _detect_v26_base_schema(snapshot):
            return None
        if snapshot.has_column("behavior_scene_clusters", "score"):
            return None
        if not snapshot.has_table("one_time_maintenance_tasks"):
            return None
        if snapshot.has_column("tool_records", "tool_builtin_prompt"):
            return None
        if snapshot.has_column("tool_records", "tool_display_prompt"):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V28_SCHEMA_VERSION


class V27SchemaVersionDetector(BaseSchemaVersionDetector):
    """v27 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v27_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v27 结构。"""

        if not _detect_v26_base_schema(snapshot):
            return None
        if snapshot.has_column("behavior_scene_clusters", "score"):
            return None
        if snapshot.has_table("one_time_maintenance_tasks"):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V27_SCHEMA_VERSION


class V24SchemaVersionDetector(BaseSchemaVersionDetector):
    """v24 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v24_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v24 结构。"""

        if not _detect_v24_base_schema(snapshot):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V24_SCHEMA_VERSION


class V26SchemaVersionDetector(BaseSchemaVersionDetector):
    """v26 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v26_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v26 结构。"""

        if not _detect_v26_base_schema(snapshot):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V26_SCHEMA_VERSION


class V25SchemaVersionDetector(BaseSchemaVersionDetector):
    """v25 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v25_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v25 结构。"""

        if not _detect_v24_base_schema(snapshot):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V25_SCHEMA_VERSION


class V23SchemaVersionDetector(BaseSchemaVersionDetector):
    """v23 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v23_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v23 结构。"""

        if not _detect_v23_base_schema(snapshot):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V23_SCHEMA_VERSION


class V22SchemaVersionDetector(BaseSchemaVersionDetector):
    """v22 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v22_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v22 结构。"""

        if not _detect_v22_base_schema(snapshot):
            return None
        if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
            return None
        return V22_SCHEMA_VERSION


class V21SchemaVersionDetector(BaseSchemaVersionDetector):
    """v21 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v21_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v21 结构。"""

        if _detect_v22_base_schema(snapshot):
            if any(snapshot.has_table(table_name) for table_name in LEGACY_V1_CLEANUP_TABLES):
                return V21_SCHEMA_VERSION
            return None
        if not _detect_v21_base_schema(snapshot):
            return None
        if snapshot.has_table("behavior_scene_tag_clusters"):
            return None
        return V21_SCHEMA_VERSION


class V20SchemaVersionDetector(BaseSchemaVersionDetector):
    """v20 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v20_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v20 结构。"""

        if not _detect_v20_base_schema(snapshot):
            return None
        return V20_SCHEMA_VERSION


class V19SchemaVersionDetector(BaseSchemaVersionDetector):
    """v19 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v19_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v19 结构。"""

        if not _detect_v19_base_schema(snapshot):
            return None
        return V19_SCHEMA_VERSION


class V18SchemaVersionDetector(BaseSchemaVersionDetector):
    """v18 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v18_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v18 结构。"""

        if not _detect_v18_base_schema(snapshot):
            return None
        if not snapshot.has_table("command_records"):
            return None
        return V18_SCHEMA_VERSION


class V17SchemaVersionDetector(BaseSchemaVersionDetector):
    """v17 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v17_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v17 结构。"""

        if not _detect_v13_base_schema(snapshot):
            return None
        if not snapshot.has_column("mai_messages", "reply_frequency"):
            return None
        if not snapshot.has_column("llm_usage", "task_name"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_hit_tokens"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_miss_tokens"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_enabled"):
            return None
        if not snapshot.has_table("behavior_patterns"):
            return None
        if not snapshot.has_column("behavior_patterns", "trigger"):
            return None
        if not snapshot.has_column("behavior_patterns", "action"):
            return None
        if not snapshot.has_column("behavior_patterns", "outcome"):
            return None
        if not snapshot.has_column("behavior_patterns", "score"):
            return None
        if not snapshot.has_column("behavior_patterns", "enabled"):
            return None
        if snapshot.has_table("high_frequency_terms"):
            return None
        return V17_SCHEMA_VERSION


class V16SchemaVersionDetector(BaseSchemaVersionDetector):
    """v16 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v16_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v16 结构。"""

        if not _detect_v13_base_schema(snapshot):
            return None
        if not snapshot.has_column("mai_messages", "reply_frequency"):
            return None
        if not snapshot.has_column("llm_usage", "task_name"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_hit_tokens"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_miss_tokens"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_enabled"):
            return None
        if snapshot.has_table("behavior_patterns"):
            return None
        return V16_SCHEMA_VERSION


class V15SchemaVersionDetector(BaseSchemaVersionDetector):
    """v15 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v15_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v15 结构。"""

        if not _detect_v13_base_schema(snapshot):
            return None
        if not snapshot.has_column("mai_messages", "reply_frequency"):
            return None
        if not snapshot.has_column("llm_usage", "task_name"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_hit_tokens"):
            return None
        if not snapshot.has_column("llm_usage", "prompt_cache_miss_tokens"):
            return None
        if snapshot.has_column("llm_usage", "prompt_cache_enabled"):
            return None
        return V15_SCHEMA_VERSION


class V14SchemaVersionDetector(BaseSchemaVersionDetector):
    """v14 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v14_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v14 结构。"""

        if not _detect_v13_base_schema(snapshot):
            return None
        if not snapshot.has_column("mai_messages", "reply_frequency"):
            return None
        if not snapshot.has_column("llm_usage", "task_name"):
            return None
        if snapshot.has_column("llm_usage", "prompt_cache_hit_tokens"):
            return None
        if snapshot.has_column("llm_usage", "prompt_cache_miss_tokens"):
            return None
        return V14_SCHEMA_VERSION


class V13SchemaVersionDetector(BaseSchemaVersionDetector):
    """v13 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v13_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v13 结构。"""

        if not _detect_v13_base_schema(snapshot):
            return None
        if snapshot.has_column("mai_messages", "reply_frequency"):
            return None
        if snapshot.has_column("llm_usage", "task_name"):
            return None
        return V13_SCHEMA_VERSION


class V12SchemaVersionDetector(BaseSchemaVersionDetector):
    """v12 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v12_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v12 结构。"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "account_id"):
            return None
        if not snapshot.has_column("chat_sessions", "scope"):
            return None
        if not snapshot.has_column("chat_sessions", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "user_cardname"):
            return None
        if not snapshot.has_column("chat_sessions", "group_name"):
            return None
        if snapshot.has_column("expressions", "rejected"):
            return None
        if snapshot.has_column("mai_messages", "display_message"):
            return None
        if not snapshot.has_table("statistics_message_hourly"):
            return None
        if not snapshot.has_table("statistics_tool_hourly"):
            return None
        if not snapshot.has_table("statistics_model_hourly"):
            return None
        if not snapshot.has_table("statistics_aggregation_cursors"):
            return None
        if not snapshot.has_column("jargons", "created_timestamp"):
            return None
        if not snapshot.has_column("jargons", "updated_timestamp"):
            return None
        if snapshot.has_column("jargons", "inference_with_context"):
            return None
        if snapshot.has_column("jargons", "inference_with_content_only"):
            return None
        if snapshot.has_column("jargons", "created_by"):
            return None
        return V12_SCHEMA_VERSION


class V11SchemaVersionDetector(BaseSchemaVersionDetector):
    """v11 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v11_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v11 结构。"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "account_id"):
            return None
        if not snapshot.has_column("chat_sessions", "scope"):
            return None
        if not snapshot.has_column("chat_sessions", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "user_cardname"):
            return None
        if not snapshot.has_column("chat_sessions", "group_name"):
            return None
        if snapshot.has_column("expressions", "rejected"):
            return None
        if snapshot.has_column("mai_messages", "display_message"):
            return None
        if not snapshot.has_table("statistics_message_hourly"):
            return None
        if not snapshot.has_table("statistics_tool_hourly"):
            return None
        if not snapshot.has_table("statistics_model_hourly"):
            return None
        if not snapshot.has_table("statistics_aggregation_cursors"):
            return None
        if not snapshot.has_column("jargons", "created_timestamp"):
            return None
        if not snapshot.has_column("jargons", "updated_timestamp"):
            return None
        has_jargon_inference_cache = snapshot.has_column(
            "jargons", "inference_with_context"
        ) or snapshot.has_column("jargons", "inference_with_content_only")
        if not has_jargon_inference_cache:
            return None
        return V11_SCHEMA_VERSION


class V10SchemaVersionDetector(BaseSchemaVersionDetector):
    """v10 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v10_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v10 结构。"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "account_id"):
            return None
        if not snapshot.has_column("chat_sessions", "scope"):
            return None
        if not snapshot.has_column("chat_sessions", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "user_cardname"):
            return None
        if not snapshot.has_column("chat_sessions", "group_name"):
            return None
        if snapshot.has_column("expressions", "rejected"):
            return None
        if snapshot.has_column("mai_messages", "display_message"):
            return None
        if not snapshot.has_table("statistics_message_hourly"):
            return None
        if not snapshot.has_table("statistics_tool_hourly"):
            return None
        if not snapshot.has_table("statistics_model_hourly"):
            return None
        if not snapshot.has_table("statistics_aggregation_cursors"):
            return None
        has_jargon_created_timestamp = snapshot.has_column("jargons", "created_timestamp")
        has_jargon_updated_timestamp = snapshot.has_column("jargons", "updated_timestamp")
        if has_jargon_created_timestamp and has_jargon_updated_timestamp:
            return None
        return V10_SCHEMA_VERSION


class V9SchemaVersionDetector(BaseSchemaVersionDetector):
    """v9 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v9_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v9 结构。"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "account_id"):
            return None
        if not snapshot.has_column("chat_sessions", "scope"):
            return None
        if snapshot.has_column("chat_sessions", "user_nickname"):
            return None
        if snapshot.has_column("chat_sessions", "user_cardname"):
            return None
        if snapshot.has_column("chat_sessions", "group_name"):
            return None
        if snapshot.has_column("expressions", "rejected"):
            return None
        if snapshot.has_column("mai_messages", "display_message"):
            return None
        if not snapshot.has_table("statistics_message_hourly"):
            return None
        if not snapshot.has_table("statistics_tool_hourly"):
            return None
        if not snapshot.has_table("statistics_model_hourly"):
            return None
        if not snapshot.has_table("statistics_aggregation_cursors"):
            return None
        return V9_SCHEMA_VERSION


class V6SchemaVersionDetector(BaseSchemaVersionDetector):
    """v6 schema 缁撴瀯鎺㈡祴鍣ㄣ€?"""

    @property
    def name(self) -> str:
        return "v6_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """妫€娴嬫暟鎹簱鏄惁涓?v6 缁撴瀯銆?"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if not snapshot.has_column("chat_sessions", "account_id"):
            return None
        if not snapshot.has_column("chat_sessions", "scope"):
            return None
        if not snapshot.has_column("expressions", "rejected"):
            return None
        if snapshot.has_column("mai_messages", "display_message"):
            return None
        return V6_SCHEMA_VERSION


class V5SchemaVersionDetector(BaseSchemaVersionDetector):
    """v5 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v5_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v5 结构。"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if snapshot.has_column("mai_messages", "display_message"):
            return None
        if snapshot.has_column("chat_sessions", "account_id") or snapshot.has_column("chat_sessions", "scope"):
            return None
        return V5_SCHEMA_VERSION


class V3SchemaVersionDetector(BaseSchemaVersionDetector):
    """v3 schema 结构探测器。"""

    @property
    def name(self) -> str:
        return "v3_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v3 结构。"""

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if snapshot.has_table("action_records"):
            return None
        if snapshot.has_table("thinking_questions"):
            return None
        if snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("images", "image_hash"):
            return None
        if not snapshot.has_column("images", "full_path"):
            return None
        if not snapshot.has_column("images", "image_type"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        if not snapshot.has_column("mai_messages", "display_message"):
            return None
        return V3_SCHEMA_VERSION


class V2SchemaVersionDetector(BaseSchemaVersionDetector):
    """v2 schema 结构探测器。"""

    @property
    def name(self) -> str:
        """返回探测器名称。

        Returns:
            str: 当前探测器名称。
        """

        return "v2_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为 v2 结构。

        Args:
            snapshot: 当前数据库结构快照。

        Returns:
            Optional[int]: 若识别为 v2 结构则返回 ``2``，否则返回 ``None``。
        """

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return None
        if not all(snapshot.has_table(table_name) for table_name in _COMMON_MARKER_TABLES):
            return None
        if not snapshot.has_table("action_records"):
            return None
        if not snapshot.has_table("thinking_questions"):
            return None
        if not snapshot.has_column("images", "emotion"):
            return None
        if not snapshot.has_column("action_records", "session_id"):
            return None
        if not snapshot.has_column("chat_history", "session_id"):
            return None
        if not snapshot.has_column("person_info", "user_nickname"):
            return None
        return V2_SCHEMA_VERSION


class LegacyV1SchemaDetector(BaseSchemaVersionDetector):
    """旧版 ``0.x`` schema 结构探测器。"""

    @property
    def name(self) -> str:
        """返回探测器名称。

        Returns:
            str: 当前探测器名称。
        """

        return "legacy_v1_schema_detector"

    def detect_version(self, snapshot: DatabaseSchemaSnapshot) -> Optional[int]:
        """检测数据库是否为旧版 ``0.x`` 结构。

        Args:
            snapshot: 当前数据库结构快照。

        Returns:
            Optional[int]: 若识别为旧版结构则返回 ``1``，否则返回 ``None``。
        """

        if any(snapshot.has_table(table_name) for table_name in _LEGACY_V1_EXCLUSIVE_TABLES):
            return LEGACY_V1_SCHEMA_VERSION

        legacy_shared_markers = (
            ("action_records", ("chat_id", "time")),
            ("chat_history", ("chat_id", "original_text")),
            ("images", ("emoji_hash", "path", "type")),
            ("llm_usage", ("model_api_provider", "status")),
            ("online_time", ("duration",)),
            ("person_info", ("nickname", "group_nick_name")),
        )
        for table_name, required_columns in legacy_shared_markers:
            if snapshot.has_table(table_name) and all(
                snapshot.has_column(table_name, column_name) for column_name in required_columns
            ):
                return LEGACY_V1_SCHEMA_VERSION
        return None


def build_default_schema_version_detectors() -> List[BaseSchemaVersionDetector]:
    """构建默认 schema 版本探测器链。

    Returns:
        List[BaseSchemaVersionDetector]: 按优先级排序的探测器列表。
    """

    return [
        LatestSchemaVersionDetector(),
        V38SchemaVersionDetector(),
        V37SchemaVersionDetector(),
        V34SchemaVersionDetector(),
        V30SchemaVersionDetector(),
        V29SchemaVersionDetector(),
        V28SchemaVersionDetector(),
        V27SchemaVersionDetector(),
        V26SchemaVersionDetector(),
        V25SchemaVersionDetector(),
        V24SchemaVersionDetector(),
        V23SchemaVersionDetector(),
        V22SchemaVersionDetector(),
        V21SchemaVersionDetector(),
        V20SchemaVersionDetector(),
        V19SchemaVersionDetector(),
        V18SchemaVersionDetector(),
        V17SchemaVersionDetector(),
        V16SchemaVersionDetector(),
        V15SchemaVersionDetector(),
        V14SchemaVersionDetector(),
        V13SchemaVersionDetector(),
        V12SchemaVersionDetector(),
        V11SchemaVersionDetector(),
        V10SchemaVersionDetector(),
        V9SchemaVersionDetector(),
        V6SchemaVersionDetector(),
        V5SchemaVersionDetector(),
        V3SchemaVersionDetector(),
        V2SchemaVersionDetector(),
        LegacyV1SchemaDetector(),
    ]


def build_default_schema_version_resolver() -> SchemaVersionResolver:
    """构建默认 schema 版本解析器。

    Returns:
        SchemaVersionResolver: 配置完成的 schema 版本解析器。
    """

    return SchemaVersionResolver(
        version_store=SQLiteUserVersionStore(),
        schema_inspector=SQLiteSchemaInspector(),
        detectors=build_default_schema_version_detectors(),
    )


def build_default_migration_registry() -> MigrationRegistry:
    """构建默认迁移步骤注册表。

    Returns:
        MigrationRegistry: 含默认迁移步骤的注册表实例。
    """

    return MigrationRegistry(
        steps=[
            MigrationStep(
                version_from=LEGACY_V1_SCHEMA_VERSION,
                version_to=V2_SCHEMA_VERSION,
                name="legacy_v1_to_v2",
                description="将旧版 0.x 数据库迁移到 v2 schema。",
                handler=migrate_legacy_v1_to_v2,
            ),
            MigrationStep(
                version_from=V2_SCHEMA_VERSION,
                version_to=V3_SCHEMA_VERSION,
                name="v2_to_v3",
                description="移除废弃表，并将 emoji 标签统一收敛到 description 字段。",
                handler=migrate_v2_to_v3,
            ),
            MigrationStep(
                version_from=V3_SCHEMA_VERSION,
                version_to=V4_SCHEMA_VERSION,
                name="v3_to_v4",
                description="移除 mai_messages.display_message 弃用列。",
                handler=migrate_v3_to_v4,
            ),
            MigrationStep(
                version_from=V4_SCHEMA_VERSION,
                version_to=V5_SCHEMA_VERSION,
                name="v4_to_v5",
                description="清空群聊 chat_sessions.user_id，避免把首个发言人误认为聊天流归属。",
                handler=migrate_v4_to_v5,
            ),
            MigrationStep(
                version_from=V5_SCHEMA_VERSION,
                version_to=V6_SCHEMA_VERSION,
                name="v5_to_v6",
                description="为 chat_sessions 增加 account_id/scope 路由归属字段。",
                handler=migrate_v5_to_v6,
            ),
            MigrationStep(
                version_from=V6_SCHEMA_VERSION,
                version_to=V7_SCHEMA_VERSION,
                name="v6_to_v7",
                description="移除 expressions.rejected 列，并删除已审核拒绝的表达方式。",
                handler=migrate_v6_to_v7,
            ),
            MigrationStep(
                version_from=V7_SCHEMA_VERSION,
                version_to=V8_SCHEMA_VERSION,
                name="v7_to_v8",
                description="将 AI 标记的已审核表达方式改回待人工审核。",
                handler=migrate_v7_to_v8,
            ),
            MigrationStep(
                version_from=V8_SCHEMA_VERSION,
                version_to=V9_SCHEMA_VERSION,
                name="v8_to_v9",
                description="新增统计汇总表、索引与历史统计回填。",
                handler=migrate_v8_to_v9,
            ),
            MigrationStep(
                version_from=V9_SCHEMA_VERSION,
                version_to=V10_SCHEMA_VERSION,
                name="v9_to_v10",
                description="为 chat_sessions 增加群名与私聊用户展示名字段。",
                handler=migrate_v9_to_v10,
            ),
            MigrationStep(
                version_from=V10_SCHEMA_VERSION,
                version_to=V11_SCHEMA_VERSION,
                name="v10_to_v11",
                description="为 jargons 增加创建时间和更新时间字段。",
                handler=migrate_v10_to_v11,
            ),
            MigrationStep(
                version_from=V11_SCHEMA_VERSION,
                version_to=V12_SCHEMA_VERSION,
                name="v11_to_v12",
                description="移除 jargons 中不再持久化的推理过程缓存字段。",
                handler=migrate_v11_to_v12,
            ),
            MigrationStep(
                version_from=V12_SCHEMA_VERSION,
                version_to=V13_SCHEMA_VERSION,
                name="v12_to_v13",
                description="为 jargons 增加创建来源字段。",
                handler=migrate_v12_to_v13,
            ),
            MigrationStep(
                version_from=V13_SCHEMA_VERSION,
                version_to=V14_SCHEMA_VERSION,
                name="v13_to_v14",
                description="为遥测聚合增加消息回复频率与模型任务名称字段。",
                handler=migrate_v13_to_v14,
            ),
            MigrationStep(
                version_from=V14_SCHEMA_VERSION,
                version_to=V15_SCHEMA_VERSION,
                name="v14_to_v15",
                description="为 LLM 使用记录增加 prompt cache token 统计字段。",
                handler=migrate_v14_to_v15,
            ),
            MigrationStep(
                version_from=V15_SCHEMA_VERSION,
                version_to=V16_SCHEMA_VERSION,
                name="v15_to_v16",
                description="为 LLM 使用记录增加当次请求是否启用 prompt cache 计费字段。",
                handler=migrate_v15_to_v16,
            ),
            MigrationStep(
                version_from=V16_SCHEMA_VERSION,
                version_to=V17_SCHEMA_VERSION,
                name="v16_to_v17",
                description="新增行为表现模式表。",
                handler=migrate_v16_to_v17,
            ),
            MigrationStep(
                version_from=V17_SCHEMA_VERSION,
                version_to=V18_SCHEMA_VERSION,
                name="v17_to_v18",
                description="新增高频词/词组词库表。",
                handler=migrate_v17_to_v18,
            ),
            MigrationStep(
                version_from=V18_SCHEMA_VERSION,
                version_to=V19_SCHEMA_VERSION,
                name="v18_to_v19",
                description="移除旧行为表现主表，创建节点化行为经验路径图谱。",
                handler=migrate_v18_to_v19,
            ),
            MigrationStep(
                version_from=V19_SCHEMA_VERSION,
                version_to=V20_SCHEMA_VERSION,
                name="v19_to_v20",
                description="删除测试期行为数据，创建独立场景簇概率分布结构。",
                handler=migrate_v19_to_v20,
            ),
            MigrationStep(
                version_from=V20_SCHEMA_VERSION,
                version_to=V21_SCHEMA_VERSION,
                name="v20_to_v21",
                description="为行为经验路径增加行为主体与学习类型字段。",
                handler=migrate_v20_to_v21,
            ),
            MigrationStep(
                version_from=V21_SCHEMA_VERSION,
                version_to=V22_SCHEMA_VERSION,
                name="v21_to_v22",
                description="合并行为场景索引重建、旧行为学习数据清理和 legacy v1 遗留表清理。",
                handler=migrate_v21_to_v22,
                transactional=False,
            ),
            MigrationStep(
                version_from=V22_SCHEMA_VERSION,
                version_to=V23_SCHEMA_VERSION,
                name="v22_to_v23",
                description="移除行为场景簇冗余身份字段。",
                handler=migrate_v22_to_v23,
            ),
            MigrationStep(
                version_from=V23_SCHEMA_VERSION,
                version_to=V24_SCHEMA_VERSION,
                name="v23_to_v24",
                description="将行为动作/结果收敛为文本实体，并移除冗余 action/outcome 图边。",
                handler=migrate_v23_to_v24,
            ),
            MigrationStep(
                version_from=V24_SCHEMA_VERSION,
                version_to=V25_SCHEMA_VERSION,
                name="v24_to_v25",
                description="将行为场景簇规整为仅由 domain tag 定义。",
                handler=migrate_v24_to_v25,
            ),
            MigrationStep(
                version_from=V25_SCHEMA_VERSION,
                version_to=V26_SCHEMA_VERSION,
                name="v25_to_v26",
                description="移除行为学习中不再显式存储的 scene node 图层。",
                handler=migrate_v25_to_v26,
            ),
            MigrationStep(
                version_from=V26_SCHEMA_VERSION,
                version_to=V27_SCHEMA_VERSION,
                name="v26_to_v27",
                description="移除行为场景簇不再使用的 score 字段。",
                handler=migrate_v26_to_v27,
            ),
            MigrationStep(
                version_from=V27_SCHEMA_VERSION,
                version_to=V28_SCHEMA_VERSION,
                name="v27_to_v28",
                description="新增一次性维护任务状态表，并移除工具 prompt 冗余列。",
                handler=migrate_v27_to_v28,
            ),
            MigrationStep(
                version_from=V28_SCHEMA_VERSION,
                version_to=V29_SCHEMA_VERSION,
                name="v28_to_v29",
                description="将高频词词库改为按 chat_id 分类，并移除归一化词与类型列。",
                handler=migrate_v28_to_v29,
            ),
            MigrationStep(
                version_from=V29_SCHEMA_VERSION,
                version_to=V30_SCHEMA_VERSION,
                name="v29_to_v30",
                description="调整 LLM 使用记录字段：移除 endpoint/user_type，新增 session_id。",
                handler=migrate_v29_to_v30,
            ),
            MigrationStep(
                version_from=V30_SCHEMA_VERSION,
                version_to=V31_SCHEMA_VERSION,
                name="v30_to_v31",
                description="清理泛 tag 和低信息行为场景簇。",
                handler=migrate_v30_to_v31,
            ),
            MigrationStep(
                version_from=V31_SCHEMA_VERSION,
                version_to=V32_SCHEMA_VERSION,
                name="v31_to_v32",
                description="清理表达方式中由 prompt 示例带出的前缀和示例内容。",
                handler=migrate_v31_to_v32,
            ),
            MigrationStep(
                version_from=V32_SCHEMA_VERSION,
                version_to=V33_SCHEMA_VERSION,
                name="v32_to_v33",
                description="修复黑话记录中无法被 DateTime 解析的空时间字段。",
                handler=migrate_v32_to_v33,
            ),
            MigrationStep(
                version_from=V33_SCHEMA_VERSION,
                version_to=V34_SCHEMA_VERSION,
                name="v33_to_v34",
                description="为黑话记录增加证据消息引用列。",
                handler=migrate_v33_to_v34,
            ),
            MigrationStep(
                version_from=V34_SCHEMA_VERSION,
                version_to=V35_SCHEMA_VERSION,
                name="v34_to_v35",
                description="新增麦麦观察事件账本表。",
                handler=migrate_v34_to_v35,
            ),
            MigrationStep(
                version_from=V35_SCHEMA_VERSION,
                version_to=V36_SCHEMA_VERSION,
                name="v35_to_v36",
                description="为消息表新增平台与消息 ID 复合索引。",
                handler=migrate_v35_to_v36,
            ),
            MigrationStep(
                version_from=V36_SCHEMA_VERSION,
                version_to=V37_SCHEMA_VERSION,
                name="v36_to_v37",
                description="新增 MaiSaka 回复效果汇总表。",
                handler=migrate_v36_to_v37,
            ),
            MigrationStep(
                version_from=V37_SCHEMA_VERSION,
                version_to=V38_SCHEMA_VERSION,
                name="v37_to_v38",
                description="拆分回复请求指纹与稳定 Prompt 版本指纹。",
                handler=migrate_v37_to_v38,
            ),
            MigrationStep(
                version_from=V38_SCHEMA_VERSION,
                version_to=V39_SCHEMA_VERSION,
                name="v38_to_v39",
                description="无损压缩回复效果完整记录与诊断镜像。",
                handler=migrate_v38_to_v39,
                transactional=False,
            ),
            MigrationStep(
                version_from=V39_SCHEMA_VERSION,
                version_to=V40_SCHEMA_VERSION,
                name="v39_to_v40",
                description="新增适配器上报的 Bot 平台账号表。",
                handler=migrate_v39_to_v40,
            ),
            MigrationStep(
                version_from=V40_SCHEMA_VERSION,
                version_to=V41_SCHEMA_VERSION,
                name="v40_to_v41",
                description="为消息增加正式 account_id/scope 归属字段。",
                handler=migrate_v40_to_v41,
            ),
            MigrationStep(
                version_from=V41_SCHEMA_VERSION,
                version_to=V42_SCHEMA_VERSION,
                name="v41_to_v42",
                description="彻底移除行为学习数据表。",
                handler=migrate_v41_to_v42,
            ),
            MigrationStep(
                version_from=V42_SCHEMA_VERSION,
                version_to=V43_SCHEMA_VERSION,
                name="v42_to_v43",
                description="压缩移除行为学习表后的数据库，回收磁盘空间。",
                handler=migrate_v42_to_v43,
                transactional=False,
            ),
            MigrationStep(
                version_from=V43_SCHEMA_VERSION,
                version_to=V44_SCHEMA_VERSION,
                name="v43_to_v44",
                description="新增模型任务调用与失败率的分钟级统计。",
                handler=migrate_v43_to_v44,
            ),
            MigrationStep(
                version_from=V44_SCHEMA_VERSION,
                version_to=V45_SCHEMA_VERSION,
                name="v44_to_v45",
                description="为消息保留独立的高精度实际接收时间，历史记录保持为空。",
                handler=migrate_v44_to_v45,
            ),
            MigrationStep(
                version_from=V45_SCHEMA_VERSION,
                version_to=V46_SCHEMA_VERSION,
                name="v45_to_v46",
                description="新增独立文件服务、附件归属和解析状态表。",
                handler=migrate_v45_to_v46,
            ),
            MigrationStep(
                version_from=V46_SCHEMA_VERSION,
                version_to=V47_SCHEMA_VERSION,
                name="v46_to_v47",
                description="新增 WebUI 答疑会话和问答记录。",
                handler=migrate_v46_to_v47,
            ),
            MigrationStep(
                version_from=V47_SCHEMA_VERSION,
                version_to=V48_SCHEMA_VERSION,
                name="v47_to_v48",
                description="新增按全部统计维度汇总的小时表，历史数据由统计任务分批回填。",
                handler=migrate_v47_to_v48,
            ),
            MigrationStep(
                version_from=V48_SCHEMA_VERSION,
                version_to=V49_SCHEMA_VERSION,
                name="v48_to_v49",
                description="新增独立相通组、统一成员、共享能力与配置导入记录。",
                handler=migrate_v48_to_v49,
            ),
            MigrationStep(
                version_from=V49_SCHEMA_VERSION,
                version_to=V50_SCHEMA_VERSION,
                name="v49_to_v50",
                description="新增在线聊天流迁移任务与复制来源账本。",
                handler=migrate_v49_to_v50,
            ),
            MigrationStep(
                version_from=V50_SCHEMA_VERSION,
                version_to=V51_SCHEMA_VERSION,
                name="v50_to_v51",
                description="补齐已有聊天迁移账本的记录签名与目标记录索引。",
                handler=migrate_v50_to_v51,
            ),
            MigrationStep(
                version_from=V51_SCHEMA_VERSION,
                version_to=V52_SCHEMA_VERSION,
                name="v51_to_v52",
                description="移除聊天迁移记录指纹，使用稳定来源记录键去重。",
                handler=migrate_v51_to_v52,
            ),
            MigrationStep(
                version_from=V52_SCHEMA_VERSION,
                version_to=V53_SCHEMA_VERSION,
                name="v52_to_v53",
                description="新增 Individual，为每个平台用户建立独立个体。",
                handler=migrate_v52_to_v53,
            ),
            MigrationStep(
                version_from=V53_SCHEMA_VERSION, version_to=V54_SCHEMA_VERSION,
                name="v53_to_v54", description="统一 Individual 人物资料，保留账号来源与合并资料审计。",
                handler=migrate_v53_to_v54,
            ),
            MigrationStep(
                version_from=V54_SCHEMA_VERSION, version_to=V55_SCHEMA_VERSION,
                name="v54_to_v55", description="移除旧记忆点与名称设定原因字段。",
                handler=migrate_v54_to_v55,
            ),
            MigrationStep(
                version_from=V55_SCHEMA_VERSION, version_to=V56_SCHEMA_VERSION,
                name="v55_to_v56", description="为表情包添加自动替换锁定标记。",
                handler=migrate_v55_to_v56,
            ),
            MigrationStep(
                version_from=V56_SCHEMA_VERSION, version_to=V57_SCHEMA_VERSION,
                name="v56_to_v57", description="区分待推断词条与已判定的非黑话。",
                handler=migrate_v56_to_v57,
            ),
            MigrationStep(
                version_from=V57_SCHEMA_VERSION, version_to=V63_SCHEMA_VERSION,
                name="v57_to_v63", description="迁移黑话作用域、原始线索、快照、推断进度和更新设置。",
                handler=migrate_v57_to_v63,
            ),
            MigrationStep(
                version_from=V63_SCHEMA_VERSION, version_to=V64_SCHEMA_VERSION,
                name="v63_to_v64", description="记录表情包原件缺失时间，独立计算描述缓存保留期。",
                handler=migrate_v63_to_v64,
            ),
            MigrationStep(
                version_from=V64_SCHEMA_VERSION, version_to=V65_SCHEMA_VERSION,
                name="v64_to_v65", description="补齐覆盖复合索引并移除冗余 B-tree 单列索引。",
                handler=migrate_v64_to_v65,
            ),
        ]
    )
