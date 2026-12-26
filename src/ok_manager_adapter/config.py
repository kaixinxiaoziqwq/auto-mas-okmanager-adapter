"""OK 脚本管家桥接插件的配置模型（只读整队列模式）。"""

from typing import Annotated

from pydantic import Field, model_validator

from auto_mas_core import (
    ConfigCollection,
    ConfigGroup,
    FolderPath,
    ScriptEntry,
    UserEntry,
    collection,
)
from auto_mas_core.host.config import legacy
from auto_mas_core.host.models_config_queue import Webhook


def _is_empty_webhook_collection(value: object) -> bool:
    """识别空集合的常见序列化形状；空集合外层仍可能带 order/data 键，不能只看真值。"""

    if value in (None, [], {}):
        return True
    return (
        isinstance(value, dict)
        and not value.get("order")
        and not value.get("data")
    )


class OkManagerUserEntry(UserEntry):
    """一个 MAS 账号对应 OK-Manager 原生队列的一次完整运行。"""

    # 通知投递层按 UserEntry.custom_webhooks 读取账号自定义 Webhook；旧 0.1.2 继承了基类默认空
    # custom_webhooks 又把真实项误存到大写 Notify_CustomWebhooks，落盘时会同时存在两份。
    custom_webhooks: Annotated[
        ConfigCollection[Webhook], legacy(group="", name="Notify_CustomWebhooks")
    ] = collection(Webhook)

    @model_validator(mode="before")
    @classmethod
    def _recover_legacy_webhooks(cls, value: object) -> object:
        """旧集合有真实项而新集合只是默认空壳时让宿主 legacy 迁移接管旧项。

        宿主 migrate_legacy_collections 只在 ``custom_webhooks`` 完全缺失时才搬旧字段；
        0.1.2 落盘同时包含默认空的 custom_webhooks 与非空 Notify_CustomWebhooks，如果不先移除
        空壳，宿主会保留空的新集合并把旧字段直接 pop 掉。新集合已有内容时始终优先，不翻转来源。
        """

        if not isinstance(value, dict):
            return value
        if (
            "Notify_CustomWebhooks" in value
            and "custom_webhooks" in value
            and not _is_empty_webhook_collection(value["Notify_CustomWebhooks"])
            and _is_empty_webhook_collection(value["custom_webhooks"])
        ):
            cleaned = dict(value)
            cleaned.pop("custom_webhooks", None)
            return cleaned
        return value


class OkManagerScriptEntry(ScriptEntry):
    """OK-Manager 安装目录与整队列运行设置。"""

    class RunFields(ConfigGroup):
        ok_manager_dir: FolderPath = Field(
            default_factory=lambda: None,
            description="OK 管家主程序所在目录（含 scripts、state.json、logs），点击右侧按钮选择文件夹",
        )
        exe_name: str = Field(
            default="ScriptManager.App.exe",
            description="OK 管家主程序文件名或相对路径",
        )
        run_timeout_minutes: int = Field(
            default=240,
            ge=1,
            le=1440,
            description="整条 OK 管家队列的超时上限（分钟）",
        )
        poll_interval_seconds: float = Field(
            default=2.0,
            ge=0.5,
            le=30.0,
            description="轮询 history.json 与进程状态的间隔（秒）",
        )

    Run: RunFields = Field(default_factory=RunFields, description="运行设置")
    users: ConfigCollection[OkManagerUserEntry] = collection(OkManagerUserEntry)
