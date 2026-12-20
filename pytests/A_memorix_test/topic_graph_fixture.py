"""离线快照与在线检索共用的合成话题样本。"""

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

import numpy as np

from src.A_memorix.core.embedding import EmbeddingAPIAdapter
from src.A_memorix.core.storage import GraphStore, MetadataStore, VectorStore


class ControlledSemanticEmbeddingAdapter(EmbeddingAPIAdapter):
    """可控语义子空间测试嵌入器：支持测试同义相近与跨跳零词面重叠场景。"""

    def __init__(self, dimension: int = 64):
        self.dimension = dimension
        self.model_name = "controlled-test-embedding-64d"
        self.encode_batch_calls = 0

        # 构造正交基：
        # axis 0..5: Rust / 异步编程子空间
        # axis 10..15: 火锅 / 餐饮子空间
        # axis 20..25: 游戏 / 深渊配队子空间
        # axis 30..45: 细粒度实体独有正交维（用于严格验证不靠向量直连、纯靠图连通召回）
        # axis 50..55: 日常闲聊噪声子空间
        self._keyword_axes: List[Tuple[str, List[Tuple[int, float]]]] = [
            # Rust 话题簇
            ("rust", [(0, 1.0), (1, 0.4)]),
            ("tokio运行时", [(0, 0.9), (2, 0.8)]),
            ("异步任务", [(0, 0.85), (2, 0.75)]),
            ("协程调度器", [(0, 0.82), (2, 0.78)]),  # 与“异步任务/tokio运行时”同义相近，但字面不同
            ("死锁排查", [(0, 0.6), (3, 0.9)]),
            ("console追踪器", [(31, 1.0)]),  # 故意仅放在独立正交维：纯段落向量与“tokio”正交，必须靠图边连通召回
            # 火锅话题簇
            ("火锅", [(10, 1.0), (11, 0.4)]),
            ("九宫格牛油锅", [(10, 0.92), (12, 0.8)]),
            ("红汤锅底", [(10, 0.88), (12, 0.76)]),
            ("鲜毛肚", [(35, 1.0)]),  # 独立正交维：与“九宫格牛油锅”零向量内积，必须靠图 1 跳连通
            ("七上八下十五秒", [(36, 1.0)]),  # 独立正交维：与“九宫格牛油锅”零向量内积，必须靠图 2 跳连通
            # 游戏话题簇
            ("深渊十二层", [(20, 1.0), (21, 0.7)]),
            ("元素精通", [(20, 0.85), (22, 0.75)]),
            ("草行久配队", [(20, 0.88), (23, 0.72)]),
            # 全局群聊活跃人物 Hub（跨所有话题发言）
            ("阿哲", [(40, 1.0)]),
            # 闲聊噪声
            ("哈哈哈", [(50, 1.0)]),
            ("好困", [(51, 1.0)]),
            ("刚下班", [(52, 1.0)]),
        ]

    async def encode(
        self,
        texts: Union[str, List[str]],
        batch_size: Optional[int] = None,
        show_progress: bool = False,
        normalize: bool = True,
        dimensions: Optional[int] = None,
        *,
        use_cache: bool = True,
    ) -> np.ndarray:
        batch = await self.encode_batch([texts] if isinstance(texts, str) else texts)
        return batch[0] if isinstance(texts, str) else batch

    async def encode_batch(
        self,
        texts: Sequence[str],
        batch_size: Optional[int] = None,
        num_workers: Optional[int] = None,
        show_progress: bool = False,
        dimensions: Optional[int] = None,
        *,
        use_cache: bool = True,
    ) -> np.ndarray:
        self.encode_batch_calls += 1
        out = np.zeros((len(texts), self.dimension), dtype=np.float32)
        for row_idx, raw_text in enumerate(texts):
            low = str(raw_text or "").lower()
            vec = np.zeros((self.dimension,), dtype=np.float32)
            matched_any = False
            for token, dims in self._keyword_axes:
                if token in low:
                    matched_any = True
                    for axis, weight in dims:
                        vec[axis] += weight
            if not matched_any:
                # 对未预设词给确定性微弱散列向量
                digest = sum(ord(ch) * (i + 1) for i, ch in enumerate(low))
                vec[56 + (digest % 8)] = 1.0
            norm = float(np.linalg.norm(vec))
            if norm > 1e-8:
                vec /= norm
            out[row_idx] = vec
        return out


async def _build_multi_topic_fixture(
    tmp_path: Path,
) -> Tuple[
    ControlledSemanticEmbeddingAdapter,
    VectorStore,
    VectorStore,
    GraphStore,
    MetadataStore,
    Dict[str, str],
]:
    embedder = ControlledSemanticEmbeddingAdapter(dimension=64)
    para_dir = tmp_path / "para_vectors"
    graph_dir = tmp_path / "graph_vectors"
    meta_dir = tmp_path / "meta"
    para_dir.mkdir(parents=True, exist_ok=True)
    graph_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    para_vs = VectorStore(dimension=64, data_dir=para_dir)
    graph_vs = VectorStore(dimension=64, data_dir=graph_dir)
    gs = GraphStore()
    ms = MetadataStore(data_dir=meta_dir)
    ms.connect(meta_dir)

    memories = [
        # Rust 话题记忆
        (
            "rust_core",
            "阿哲整理了rust异步任务的tokio运行时死锁排查记录",
            ["阿哲", "rust", "异步任务", "tokio运行时", "死锁排查"],
            [
                ("阿哲", "整理", "tokio运行时"),
                ("tokio运行时", "用于", "异步任务"),
                ("tokio运行时", "涉及", "死锁排查"),
            ],
        ),
        (
            "rust_hop2",
            "定位死锁排查问题需要接入console追踪器查看任务栈",
            ["死锁排查", "console追踪器"],
            [("死锁排查", "依赖工具", "console追踪器")],
        ),
        # 火锅话题记忆
        (
            "hotpot_core",
            "阿哲周五约大家去吃重庆火锅必点九宫格牛油锅",
            ["阿哲", "火锅", "九宫格牛油锅"],
            [
                ("阿哲", "推荐", "九宫格牛油锅"),
                ("火锅", "招牌锅底", "九宫格牛油锅"),
            ],
        ),
        (
            "hotpot_hop1",
            "九宫格牛油锅的绝配招牌菜是屠场直供鲜毛肚",
            ["九宫格牛油锅", "鲜毛肚"],
            [("九宫格牛油锅", "必点配菜", "鲜毛肚")],
        ),
        (
            "hotpot_hop2",
            "涮鲜毛肚的秘诀是七上八下十五秒口感最脆嫩",
            ["鲜毛肚", "七上八下十五秒"],
            [("鲜毛肚", "涮煮口诀", "七上八下十五秒")],
        ),
        # 游戏话题记忆
        (
            "game_core",
            "阿哲通关深渊十二层全靠草行久配队堆高元素精通",
            ["阿哲", "深渊十二层", "草行久配队", "元素精通"],
            [
                ("阿哲", "使用", "草行久配队"),
                ("深渊十二层", "推荐阵容", "草行久配队"),
                ("草行久配队", "核心属性", "元素精通"),
            ],
        ),
        (
            "game_sub",
            "元素精通达到九百以上能让草行久配队伤害拉满",
            ["元素精通", "草行久配队"],
            [("元素精通", "强化", "草行久配队")],
        ),
    ]

    key_to_para_hash: Dict[str, str] = {}
    para_texts: List[str] = []
    para_ids: List[str] = []
    graph_text_by_id: Dict[str, str] = {}

    for key, text, entities, triples in memories:
        p_hash = ms.add_paragraph(content=text, source=f"group_test::{key}")
        key_to_para_hash[key] = p_hash
        para_ids.append(p_hash)
        para_texts.append(text)

        e_hashes = ms.add_entities_batch(entities, source_paragraph=p_hash)
        gs.add_nodes(entities)
        for e_name, e_hash in zip(entities, e_hashes, strict=True):
            graph_text_by_id.setdefault(f"entity:{e_hash}", e_name)

        for subj, pred, obj in triples:
            r_hash = ms.add_relation(
                subject=subj,
                predicate=pred,
                obj=obj,
                source_paragraph=p_hash,
            )
            ms.set_relation_vector_state(r_hash, "ready")
            gs.add_edges([(subj, obj)], relation_hashes=[r_hash])
            graph_text_by_id.setdefault(f"relation:{r_hash}", f"{subj} {pred} {obj}")

    para_vecs = await embedder.encode_batch(para_texts)
    para_vs.add(vectors=para_vecs, ids=para_ids)

    g_ids = list(graph_text_by_id.keys())
    g_vecs = await embedder.encode_batch([graph_text_by_id[item] for item in g_ids])
    graph_vs.add(vectors=g_vecs, ids=g_ids)
    embedder.encode_batch_calls = 0

    return embedder, para_vs, graph_vs, gs, ms, key_to_para_hash
