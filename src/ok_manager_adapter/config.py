"""OK 脚本管家桥接插件的配置模型（只读整队列模式）。"""

from typing import Annotated

from pydantic import Field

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


class OkManagerUserEntry(UserEntry):
    """一个 MAS 账号对应 OK-Manager 原生队列的一次完整运行。"""

    # 通知投递层按 UserEntry.custom_webhooks 读取账号自定义 Webhook；旧 0.1.2 误存到
    # 大写 Notify_CustomWebhooks，这里用 legacy 映射继续接管旧数据，保存统一落到新字段。
    custom_webhooks: Annotated[
        ConfigCollection[Webhook], legacy(group="", name="Notify_CustomWebhooks")
    ] = collection(Webhook)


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
