from __future__ import annotations

from ...utils.async_work import cancellation_safe_to_thread
from .base import KernelServiceBase


class MemoryRuntimeDependencyService(KernelServiceBase):
    def _refresh_relation_write_service(self) -> None:
        from .. import sdk_memory_kernel as kernel_module

        if self.metadata_store is None:
            self.relation_write_service = None
            return
        self.relation_write_service = kernel_module.RelationWriteService(
            metadata_store=self.metadata_store,
            graph_store=self.graph_store,
            vector_store=self.vector_store,
            graph_vector_store=self._graph_vector_store(),
            embedding_manager=self.embedding_manager,
            use_typed_relation_ids=self._dual_vector_pools_enabled(),
            record_embedding_input=self._vector_space_service.record_input,
        )

    def _refresh_runtime_dependents(self, *, preserve_managers: bool = True) -> None:
        from .. import sdk_memory_kernel as kernel_module

        if self.metadata_store is None:
            return

        runtime_config = self._build_runtime_config()
        self.episode_retriever = (
            kernel_module.EpisodeRetrievalService(
                metadata_store=self.metadata_store,
                retriever=self.retriever,
            )
            if self.retriever is not None
            else None
        )
        self.aggregate_query_service = kernel_module.AggregateQueryService(plugin_config=runtime_config)
        self.person_profile_service = kernel_module.PersonProfileService(
            metadata_store=self.metadata_store,
            graph_store=self.graph_store,
            vector_store=self.vector_store,
            paragraph_vector_store=self.paragraph_vector_store or self.vector_store,
            graph_vector_store=self.graph_vector_store or self.vector_store,
            embedding_manager=self.embedding_manager,
            sparse_index=self.sparse_index,
            plugin_config=runtime_config,
            retriever=self.retriever,
        )
        self.episode_segmentation_service = kernel_module.EpisodeSegmentationService(plugin_config=runtime_config)
        self.episode_service = kernel_module.EpisodeService(
            metadata_store=self.metadata_store,
            plugin_config=runtime_config,
            segmentation_service=self.episode_segmentation_service,
        )
        self.summary_importer = kernel_module.SummaryImporter(
            vector_store=self._paragraph_store(),
            graph_store=self.graph_store,
            metadata_store=self.metadata_store,
            embedding_manager=self.embedding_manager,
            plugin_config=runtime_config,
        )
        if not preserve_managers:
            self.import_task_manager = kernel_module.ImportTaskManager(self._runtime_facade)
            self.retrieval_tuning_manager = kernel_module.RetrievalTuningManager(
                self._runtime_facade,
                import_write_blocked_provider=self.import_task_manager.is_write_blocked,
            )

    async def persist_in_background(self) -> None:
        async with self._vector_space_write_lock, self._storage_cleanup_lock:
            await cancellation_safe_to_thread(self._persist)

    def _persist(self, *, force_vectors: bool = False) -> None:
        from .. import sdk_memory_kernel as kernel_module

        vector_available = any(
            store is not None
            for store in (
                self.vector_store,
                self.paragraph_vector_store,
                self.graph_vector_store,
            )
        )
        rebuild_required = False
        if vector_available and not force_vectors:
            rebuild_required = bool(self._vector_rebuild_status().get("vector_rebuild_required", False))
        if self.vector_store is not None and not self._dual_vector_pools_enabled():
            if rebuild_required:
                kernel_module.logger.debug("检测到向量库需要重建，跳过向量库持久化以保留重建提示")
            else:
                self._save_vector_store(self.vector_store)
        if self._dual_vector_pools_enabled() and not rebuild_required:
            if self.paragraph_vector_store is not None:
                self._save_vector_store(self.paragraph_vector_store)
            if self.graph_vector_store is not None:
                self._save_vector_store(self.graph_vector_store)
        if not rebuild_required:
            self._vector_space_service._save_inputs()
        if self.graph_store is not None:
            with self._relation_graph_projection_lock:
                self.graph_store.save()
        if self.sparse_index is not None and getattr(self.sparse_index.config, "enabled", False):
            self.sparse_index.ensure_loaded()
        if self.image_memory_runtime is not None and self.image_memory_runtime.vector_store is not None:
            self.image_memory_runtime.persist_vector_store(
                self.image_memory_runtime.vector_store,
                self.image_memory_runtime.fingerprint,
            )
