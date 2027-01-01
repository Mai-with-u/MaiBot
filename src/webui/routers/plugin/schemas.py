from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator


class GitStatusResponse(BaseModel):
    installed: bool = Field(..., description="是否已安装 Git")
    version: Optional[str] = Field(None, description="Git 版本号")
    path: Optional[str] = Field(None, description="Git 可执行文件路径")
    error: Optional[str] = Field(None, description="错误信息")


class InstallPluginRequest(BaseModel):
    plugin_id: str = Field(..., description="插件 ID")
    repository_url: str = Field("", description="分支安装的仓库 URL；发布版本由索引解析")
    branch: Optional[str] = Field("main", description="分支名称")
    version: Optional[str] = Field(None, description="发布版本；latest 表示最新兼容稳定版本")


class InstallGitPluginRequest(BaseModel):
    repository_url: str = Field(..., min_length=1, description="Git 仓库地址（仅支持 http/https）")
    branch: Optional[str] = Field(None, description="可选分支名称；留空使用仓库默认分支")
    overwrite: bool = Field(False, description="若插件已安装是否覆盖更新，保留配置与数据")


class VersionResponse(BaseModel):
    version: str = Field(..., description="麦麦版本号")
    version_major: int = Field(..., description="主版本号")
    version_minor: int = Field(..., description="次版本号")
    version_patch: int = Field(..., description="补丁版本号")


class UninstallPluginRequest(BaseModel):
    plugin_id: str = Field(..., description="插件 ID")


class UpdatePluginRequest(BaseModel):
    force: bool = Field(False, description="备份代码和配置后强制更新，保留运行数据")
    expected_commit: Optional[str] = Field(None, pattern="^[0-9a-f]{40}$", description="用户确认强制更新的目标提交")
    plugin_id: str = Field(..., description="插件 ID")
    repository_url: str = Field("", description="分支安装的仓库 URL；发布版本由索引解析")
    branch: Optional[str] = Field("main", description="分支名称")
    version: Optional[str] = Field(None, description="发布版本；latest 表示最新兼容稳定版本")
    direct: bool = Field(False, description="是否直接从指定仓库地址拉取，跳过镜像源改写")


class UpdatePluginConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    config: Optional[Dict[str, Any]] = None

    @model_validator(mode="after")
    def ensure_payload_present(self) -> "UpdatePluginConfigRequest":
        if self.enabled is None and self.config is None:
            raise ValueError("enabled 和 config 不能同时为空")
        return self


class UpdatePluginRawConfigRequest(BaseModel):
    config: str = Field(..., description="原始 TOML 配置内容")


class HookSpecResponse(BaseModel):
    name: str = Field(..., description="Hook 名称")
    description: str = Field("", description="Hook 描述")
    parameters_schema: Dict[str, Any] = Field(default_factory=dict, description="Hook 参数模型")
    default_timeout_ms: int = Field(..., description="默认超时毫秒数")
    allow_blocking: bool = Field(..., description="是否允许 blocking 处理器")
    allow_observe: bool = Field(..., description="是否允许 observe 处理器")
    allow_abort: bool = Field(..., description="是否允许 abort")
    allow_kwargs_mutation: bool = Field(..., description="是否允许修改 kwargs")


class HookSpecListResponse(BaseModel):
    success: bool = Field(..., description="是否成功")
    hooks: List[HookSpecResponse] = Field(default_factory=list, description="Hook 规格列表")
