"""宿主按 Bot 路由数据传输；Bot 停止时接口和任务仍然可用。"""

from functools import partial
from threading import Lock
from typing import Annotated, Any, Callable, Dict, List

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from src.common.paths import SOURCE_ROOT
from src.common.version import read_project_version

from .layout import Workspace
from .maintenance import HostMaintenance
from .transfer_service import DataExportRequest, DataTransferJobResponse, TransferService
from .transfer_storage import import_archive, portable_config


def _is_archive_pending(workspace: Any, bot_id: str) -> bool:
    if isinstance(workspace, Workspace):
        return workspace.archive_pending(bot_id)
    return (workspace.host_directory / "archives" / bot_id / "record.json").is_file()


def register_data_transfer(app: FastAPI, maintenance: HostMaintenance, require_session: Callable) -> None:
    services: Dict[str, TransferService] = {}
    services_lock = Lock()
    workspace = maintenance.supervisor.workspace
    version = read_project_version(SOURCE_ROOT)

    def get_service(bot_id: str) -> TransferService:
        try:
            bot = workspace.registry.get_bot(bot_id)
        except (ValueError, KeyError) as exc:
            with services_lock:
                services.pop(bot_id, None)
            raise HTTPException(status_code=404, detail="未找到 Bot") from exc

        if _is_archive_pending(workspace, bot_id):
            with services_lock:
                services.pop(bot_id, None)
            raise HTTPException(status_code=409, detail="Bot 存在未完成的归档，请先重试归档")

        created = False
        with services_lock:
            service = services.get(bot_id)
            if service is None:
                service = TransferService(
                    bot.directory,
                    workspace.host_directory / "transfers" / bot_id,
                    version,
                    run_operation=partial(maintenance.transfer_data, bot_id),
                    prepare_export=partial(portable_config, bot, workspace.host_directory),
                )
                service.apply_import = partial(import_archive, bot, workspace.host_directory, service)
                services[bot_id] = service
                created = True
        if created:
            active_ids = {
                item.bot_id for item in workspace.registry.list_bots() if not _is_archive_pending(workspace, item.bot_id)
            }
            with services_lock:
                for stale_id in [cached_id for cached_id in services if cached_id not in active_ids]:
                    services.pop(stale_id, None)
            service.cleanup_transfer_temp_files()
        return service

    router = APIRouter(
        prefix="/api/host/bots/{bot_id}/proxy/api/webui/data-transfer",
        dependencies=[Depends(require_session)],
        tags=["data-transfer"],
    )

    @router.post("/export", response_model=DataTransferJobResponse)
    def create_data_export(
        request: DataExportRequest,
        background_tasks: BackgroundTasks,
        service: Annotated[TransferService, Depends(get_service)],
    ) -> DataTransferJobResponse:
        return service.create_data_export(request, background_tasks)

    @router.get("/jobs/{job_id}", response_model=DataTransferJobResponse)
    def get_data_transfer_job(job_id: str, service: Annotated[TransferService, Depends(get_service)]) -> DataTransferJobResponse:
        return service.get_data_transfer_job(job_id)

    @router.get("/exports", response_model=List[DataTransferJobResponse])
    def list_data_exports(service: Annotated[TransferService, Depends(get_service)]) -> List[DataTransferJobResponse]:
        return service.list_data_exports()

    @router.get("/export/{job_id}/download", response_model=None)
    def download_data_export(job_id: str, service: Annotated[TransferService, Depends(get_service)]) -> FileResponse:
        return service.download_data_export(job_id)

    @router.post("/export/{job_id}/cancel", response_model=DataTransferJobResponse)
    def cancel_data_export(job_id: str, service: Annotated[TransferService, Depends(get_service)]) -> DataTransferJobResponse:
        return service.cancel_data_export(job_id)

    @router.post("/import", response_model=DataTransferJobResponse)
    async def create_data_import(
        background_tasks: BackgroundTasks,
        service: Annotated[TransferService, Depends(get_service)],
        file: Annotated[UploadFile, File(...)],
        import_config: Annotated[bool, Form()] = True,
        import_data: Annotated[bool, Form()] = True,
        import_plugins: Annotated[bool, Form()] = False,
        import_logs: Annotated[bool, Form()] = False,
    ) -> DataTransferJobResponse:
        return await service.create_data_import(
            background_tasks,
            file=file,
            import_config=import_config,
            import_data=import_data,
            import_plugins=import_plugins,
            import_logs=import_logs,
        )

    @router.delete("/jobs/{job_id}", response_model=dict[str, bool])
    def delete_data_transfer_job(job_id: str, service: Annotated[TransferService, Depends(get_service)]) -> dict[str, bool]:
        return service.delete_data_transfer_job(job_id)

    app.include_router(router)
