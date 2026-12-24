from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple
import asyncio
import json

from src.common.logger import get_logger

from src.A_memorix.core.retrieval import RetrievalScope
from src.A_memorix.core.retrieval.policy import KNOWLEDGE_POLICY
from src.A_memorix.core.utils.hash import normalize_text
from src.A_memorix.core.utils.search_execution_service import SearchExecutionRequest, SearchExecutionService
from src.A_memorix.core.runtime.models import KernelSearchRequest
from .base import KernelServiceBase


logger = get_logger("A_Memorix.KnowledgeSearch")


class KnowledgeInstallationUnavailable(ValueError):
    """不区分安装不存在与当前聊天无权访问。"""


class KnowledgeSearchService(KernelServiceBase):
    """以安装映射确定可读资料，候选排名不代表答案充分性。"""

    def resolve(
        self,
        chat_id: str,
        shared_chat_ids: Sequence[str] = (),
        installation_ids: Sequence[str] = (),
        *,
        include_content: bool = True,
        include_associations: bool = True,
        evidence_hashes: Sequence[str] | None = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], RetrievalScope]:
        with self.metadata_store.transaction():
            return self._resolve_snapshot(
                chat_id,
                shared_chat_ids,
                installation_ids,
                include_content=include_content,
                include_associations=include_associations,
                evidence_hashes=evidence_hashes,
            )

    def _resolve_snapshot(
        self,
        chat_id: str,
        shared_chat_ids: Sequence[str],
        installation_ids: Sequence[str],
        *,
        include_content: bool = True,
        include_associations: bool = True,
        evidence_hashes: Sequence[str] | None = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], RetrievalScope]:
        packages = self._catalog_rows(chat_id, shared_chat_ids)
        selected = set(installation_ids)
        if selected - {p["installation_id"] for p in packages}:
            raise KnowledgeInstallationUnavailable("knowledge_installation_unavailable")
        if selected:
            packages = [p for p in packages if p["installation_id"] in selected]
        ids = json.dumps([p["installation_id"] for p in packages])
        columns = "m.paragraph_hash"
        if include_content:
            columns = "m.installation_id, m.doc_id, m.paragraph_hash, m.document_metadata_json, p.content"
        # 安装时以规范化正文的哈希去重，命中哈希可直接定位所有可见出处。
        criterion = ""
        params = [ids]
        if evidence_hashes is not None:
            criterion = "AND m.paragraph_hash IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(list(evidence_hashes)))
        mappings = self.metadata_store.query(
            f"""SELECT {columns}
               FROM knowledge_package_paragraphs m JOIN paragraphs p ON p.hash = m.paragraph_hash
               WHERE m.installation_id IN (SELECT value FROM json_each(?))
                 AND COALESCE(p.is_deleted, 0) = 0 {criterion}
               ORDER BY m.installation_id, m.doc_id""",
            tuple(params),
        )
        if evidence_hashes is not None and include_content:
            mappings.extend(self._neighbor_rows(mappings))
        paragraphs = frozenset(m["paragraph_hash"] for m in mappings)
        if not paragraphs or not include_associations:
            return packages, mappings, RetrievalScope(key="knowledge:" + ids, paragraph_ids=paragraphs)
        hashes = json.dumps(sorted(paragraphs))
        relations = self.metadata_store.query(
            """WITH allowed(value) AS MATERIALIZED (SELECT value FROM json_each(?))
               SELECT r.hash FROM allowed a
               CROSS JOIN relations r ON r.source_paragraph = a.value
               WHERE COALESCE(r.is_inactive, 0) = 0
               UNION
               SELECT r.hash FROM allowed a
               CROSS JOIN paragraph_relations pr ON pr.paragraph_hash = a.value
               CROSS JOIN relations r ON r.hash = pr.relation_hash
               WHERE COALESCE(r.is_inactive, 0) = 0""",
            (hashes,),
        )
        entities = self.metadata_store.query(
            """SELECT DISTINCT e.hash FROM entities e
               JOIN paragraph_entities pe ON e.hash = pe.entity_hash
               WHERE COALESCE(e.is_deleted, 0) = 0
                 AND pe.paragraph_hash IN (SELECT value FROM json_each(?))""",
            (hashes,),
        )
        scope = RetrievalScope(
            key="knowledge:" + ids,
            paragraph_ids=paragraphs,
            relation_ids=frozenset(r["hash"] for r in relations),
            entity_ids=frozenset(e["hash"] for e in entities),
        )
        return packages, mappings, scope

    def _neighbor_rows(self, hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """只回表读取命中章节的相邻块，保留重复序号供证据构建阶段排除歧义。"""
        wanted = []
        for row in hits:
            meta = json.loads(row["document_metadata_json"] or "{}")
            chunk = meta.get("chunk_index")
            if type(chunk) is int and meta.get("document_id") and "section_path" in meta:
                for offset in (-1, 1):
                    wanted.append([row["installation_id"], meta["document_id"], meta["section_path"], chunk + offset])
        if not wanted:
            return []
        neighbors = self.metadata_store.query(
            """
            WITH wanted AS MATERIALIZED (
                SELECT DISTINCT json_extract(value,'$[0]') AS installation,
                       json_extract(value,'$[1]') AS document, json_extract(value,'$[2]') AS section,
                       json_extract(value,'$[3]') AS chunk FROM json_each(?)
            )
            SELECT m.installation_id, m.doc_id, m.paragraph_hash, m.document_metadata_json, p.content
            FROM knowledge_package_paragraphs m
            JOIN wanted w ON w.installation=m.installation_id
                AND w.document=json_extract(m.document_metadata_json,'$.document_id')
                AND w.section=json_extract(m.document_metadata_json,'$.section_path')
                AND w.chunk=json_extract(m.document_metadata_json,'$.chunk_index')
            JOIN paragraphs p ON p.hash=m.paragraph_hash
            WHERE COALESCE(p.is_deleted,0)=0
            ORDER BY m.installation_id,m.doc_id
            """,
            (json.dumps(wanted, ensure_ascii=False),),
        )
        direct = {(row["installation_id"], row["doc_id"]) for row in hits}
        return [row for row in neighbors if (row["installation_id"], row["doc_id"]) not in direct]

    async def catalog(
        self,
        chat_id: str,
        shared_chat_ids: Sequence[str] = (),
        *,
        group_id: str = "",
        user_id: str = "",
    ) -> Dict[str, Any]:
        if self._is_chat_filtered(respect_filter=True, stream_id=chat_id, group_id=group_id, user_id=user_id):
            return {"success": True, "filtered": True, "items": [], "total": 0, "truncated": False}
        # 目录不扫描段落、向量或图片，和检索共用相同的安装可见性条件。
        packages = await asyncio.to_thread(self._catalog_rows, chat_id, shared_chat_ids)
        items = []
        for row in packages[:20]:
            manifest = json.loads(row["manifest_json"])
            items.append(
                {
                    "installation_id": row["installation_id"],
                    "package_id": row["package_id"],
                    "name": row["name"],
                    "version": row["version"],
                    "description": str(manifest.get("package", {}).get("description", ""))[:80],
                }
            )
        return {"success": True, "items": items, "total": len(packages), "truncated": len(packages) > 20}

    def _catalog_rows(self, chat_id: str, shared_chat_ids: Sequence[str]) -> List[Dict[str, Any]]:
        return self.metadata_store.query(
            """SELECT installation_id, package_id, version, name, manifest_json
               FROM knowledge_packages WHERE status = 'installed' AND content_level = 'knowledge'
               AND (scope_type = 'global' OR
                    (scope_type = 'chat' AND chat_id IN (SELECT value FROM json_each(?))))
               ORDER BY package_id, version, installation_id""",
            (json.dumps(sorted({c for c in (chat_id, *shared_chat_ids) if c})),),
        )

    @staticmethod
    def _provenance(mapping: Dict[str, Any], package: Dict[str, Any]) -> Dict[str, Any]:
        source = {key: package[key] for key in ("installation_id", "package_id", "name", "version")}
        source["doc_id"] = mapping["doc_id"]
        metadata = json.loads(mapping["document_metadata_json"] or "{}")
        for key in ("original_source", "document_id", "section_path", "chunk_index"):
            if key in metadata:
                source[key] = metadata[key]
        return source

    def build_evidence(
        self,
        results: Sequence[Any],
        packages: List[Dict[str, Any]],
        mappings: List[Dict[str, Any]],
        limit: int,
    ) -> List[Dict[str, Any]]:
        package_map = {p["installation_id"]: p for p in packages}
        by_hash: Dict[str, List[Dict[str, Any]]] = {}
        by_text: Dict[str, List[Dict[str, Any]]] = {}
        for mapping in mappings:
            by_hash.setdefault(mapping["paragraph_hash"], []).append(mapping)
            by_text.setdefault(normalize_text(mapping["content"]), []).append(mapping)
        hits: List[Dict[str, Any]] = []
        seen = set()
        for result in results:
            if result.hash_value not in by_hash:
                continue
            # 正文取自当前可见安装，不透传共享段落中其他安装写入的元数据。
            content = by_hash[result.hash_value][0]["content"]
            key = normalize_text(content)
            if key in seen:
                continue
            seen.add(key)
            sources = [self._provenance(m, package_map[m["installation_id"]]) for m in by_text[key]]
            hits.append(
                {
                    "hash": result.hash_value,
                    "type": "paragraph",
                    "content": content,
                    "score": float(result.score),
                    "source": "knowledge_package",
                    "metadata": {},
                    "provenance": sources,
                    "context": [],
                }
            )
            if len(hits) >= limit:
                break

        # 只接受真实文档、章节和整型顺序。旧包没有这些字段时不猜测相邻关系。
        ordered: Dict[Tuple[str, str, str], Dict[int, List[Dict[str, Any]]]] = {}
        for mapping in mappings:
            source = self._provenance(mapping, package_map[mapping["installation_id"]])
            chunk = source.get("chunk_index")
            if not source.get("document_id") or "section_path" not in source or type(chunk) is not int:
                continue
            key = (mapping["installation_id"], str(source["document_id"]), json.dumps(source["section_path"]))
            ordered.setdefault(key, {}).setdefault(chunk, []).append(mapping)
        used = {h["hash"] for h in hits}
        supplements = 0
        for hit in hits:
            used_directions = set()
            for source in hit["provenance"]:
                chunk = source.get("chunk_index")
                if type(chunk) is not int or not source.get("document_id") or "section_path" not in source:
                    continue
                key = (source["installation_id"], str(source["document_id"]), json.dumps(source["section_path"]))
                neighbors = ordered.get(key, {})
                for direction in (-1, 1):
                    if direction in used_directions:
                        continue
                    choices = neighbors.get(chunk + direction, [])
                    if len(choices) != 1 or supplements >= 8 or len(hit["context"]) >= 2:
                        continue
                    mapping = choices[0]
                    if mapping["paragraph_hash"] in used:
                        continue
                    used.add(mapping["paragraph_hash"])
                    used_directions.add(direction)
                    hit["context"].append(
                        {
                            "hash": mapping["paragraph_hash"],
                            "content": mapping["content"],
                            "provenance": [self._provenance(mapping, package_map[mapping["installation_id"]])],
                        }
                    )
                    supplements += 1
        total = sum(len(h["content"]) + sum(len(c["content"]) for c in h["context"]) for h in hits)
        for hit in reversed(hits):
            while total > 16000 and hit["context"]:
                total -= len(hit["context"].pop()["content"])
        while total > 16000 and hits:
            removed = hits.pop()
            total -= len(removed["content"])
        for index, hit in enumerate(hits, 1):
            hit["evidence_id"] = f"K{index}"
            for offset, context in enumerate(hit["context"], 1):
                context["evidence_id"] = f"K{index}.{offset}"
        return hits

    async def search(self, request: KernelSearchRequest) -> Dict[str, Any]:
        base = {
            "purpose": "knowledge",
            "summary": "",
            "hits": [],
            "success": True,
            "filtered": False,
            "retrieval_status": "empty",
            "evidence_assessment": "unverified",
        }
        if (
            request.mode != "search"
            or request.person_id
            or request.time_start is not None
            or request.time_end is not None
            or not request.query.strip()
            or not 1 <= request.limit <= 20
            or not request.respect_filter
        ):
            return {**base, "success": False, "retrieval_status": "error", "error": "invalid_knowledge_parameters"}
        if self._is_chat_filtered(
            respect_filter=True, stream_id=request.chat_id, group_id=request.group_id, user_id=request.user_id
        ):
            return {**base, "filtered": True, "retrieval_status": "filtered"}
        try:
            await self.initialize()
            if self.metadata_store is None or self.retriever is None:
                return {
                    **base,
                    "success": False,
                    "retrieval_status": "unavailable",
                    "error": "knowledge_runtime_unavailable",
                }
            from .memory_search_service import MemorySearchService

            base.update(MemorySearchService._search_status_fields(self))
            channels = set(base["available_channels"])
            knowledge_ready = "sparse" in channels or {"vector_read", "embedding"}.issubset(channels)
            if not base["retrieval_ready"] or not knowledge_ready:
                return {
                    **base,
                    "success": False,
                    "retrieval_status": "unavailable",
                    "error": "knowledge_runtime_unavailable",
                }
            _, _, scope = await asyncio.to_thread(
                self.resolve,
                request.chat_id,
                request.shared_chat_ids,
                request.installation_ids,
                include_content=False,
            )
            if scope.empty:
                return base
            config = self._build_runtime_config()
            budget = max(request.limit, self.retriever.config.top_k_paragraphs + self.retriever.config.top_k_relations)
            result = await SearchExecutionService.execute(
                retriever=self.retriever,
                threshold_filter=None,
                plugin_config=config,
                request=SearchExecutionRequest(
                    caller="knowledge_search",
                    stream_id=request.chat_id,
                    group_id=request.group_id,
                    user_id=request.user_id,
                    query=request.query,
                    top_k=request.limit,
                    candidate_top_k=budget,
                    scope=scope,
                    purpose="knowledge",
                    installation_ids=tuple(request.installation_ids),
                    policy_key=KNOWLEDGE_POLICY.key,
                    use_threshold=False,
                    enable_ppr=self.retriever.config.enable_ppr,
                ),
                enforce_chat_filter=True,
            )
            if not result.success:
                return {**base, "success": False, "retrieval_status": "error", "error": result.error}
            if result.chat_filtered:
                return {**base, "filtered": True, "retrieval_status": "filtered"}
            # 查询期间发生卸载时，重新确认来源仍然可见。
            packages, mappings, current_scope = await asyncio.to_thread(
                self.resolve,
                request.chat_id,
                request.shared_chat_ids,
                request.installation_ids,
                include_associations=False,
                evidence_hashes=[item.hash_value for item in result.results],
            )
            hits = await asyncio.to_thread(self.build_evidence, result.results, packages, mappings, request.limit)
            budget_filtered = not hits and not current_scope.paragraph_ids.isdisjoint(
                r.hash_value for r in result.results
            )
            return {
                **base,
                "hits": hits,
                "retrieval_status": "candidates" if hits else "filtered" if budget_filtered else "empty",
                "filtered": budget_filtered,
                **({"reason": "evidence_budget_exceeded"} if budget_filtered else {}),
                "elapsed_ms": result.elapsed_ms,
                "summary": "待核验资料" if hits else "",
            }
        except KnowledgeInstallationUnavailable as exc:
            return {**base, "success": False, "retrieval_status": "unavailable", "error": str(exc)}
        except Exception as exc:
            logger.exception("知识查询执行失败")
            return {**base, "success": False, "retrieval_status": "error", "error": str(exc)}
