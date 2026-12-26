<!-- auto-mas:i18n
{
  "display_name_i18n": {
    "zh_CN": "OK 脚本管家桥接",
    "en": "OK-Manager bridge",
    "ja": "OK-Manager ブリッジ"
  },
  "description_i18n": {
    "zh_CN": "在 AUTO-MAS 里统一调度 OK 脚本管家的整条队列，管理项目开关、任务/实例与模拟器目标，并记录运行结果。",
    "en": "Run OK-Manager's whole queue from AUTO-MAS, manage script switches, tasks/instances and emulator targets, and keep run results.",
    "ja": "AUTO-MAS から OK-Manager のキュー全体を統合的に実行し、プロジェクトのスイッチ、タスク／インスタンス、エミュレーターのターゲットを管理して実行結果を記録します。"
  },
  "tags_i18n": {
    "zh_CN": ["OK 管家", "脚本适配"],
    "en": ["OK-Manager", "Script adapter"],
    "ja": ["OK-Manager", "スクリプトアダプター"]
  }
}
-->

# AUTO-MAS · OK 脚本管家桥接（ok_manager）

把 [OK 脚本管家（OK-Manager）](https://github.com/ok-oldking/ok-manager) 的**整条原生队列**交给 AUTO-MAS 调度：MAS 负责总排期、触发与结果展示，OK-Manager 继续管理项目安装/更新、队列内容和自己的子会话。

## v1 能力范围

- 一个 MAS 账号 = 一次 OK-Manager `--run-queue` 整条队列运行。
- **独占冷启动**：运行前若检测到同一可执行文件已有进程（包括托盘常驻），直接报错并跳过本轮，不会向已有实例发送不可控的队列请求；取消/超时会终止本轮由 MAS 启动的进程树。
- **结果判定与写回**：以 `logs/reports/history.json` 中新增、`IsQueueRun` 为真、`StartedAt` 有效且不早于本次启动（含时钟容差）的条目为唯一主判据，映射 `Succeeded` / `PartialFailed` / `Failed` / `Cancelled` / `Skipped`；半写入的坏 JSON 或写到一半的 UTF-8 中文按暂时不可读重试，缺时间/无效时间的记录不能判本轮成功，子进程退出码 `0` 不等于完成。收尾统一把结果写到账号 `info.last_result` / `info.proxy_status`、同一轮日志节点状态与 MAS 历史；全局结果报告带标题与实例名，整托管被 `ScriptSkip` 跳过时不发空报告；账号通知先遵守用户通知总开关 `notify.enabled`，再按渠道配置推送（通知失败不影响任务结果）。
- **原生日志转发**：自动代理运行时增量读取 `logs/*.log`（跳过刷帧的 `child-session-*.log`），在本账号下创建本轮唯一的 `LogRecord` 并逐行追加，状态更新/取消/异常都保留同一条记录；任务结束时先读取最后一次轮询后的新增字节，再冲刷未换行的尾行，既不丢队尾也不拆行。原生文件仍在 `<OK管家目录>/logs` 下。
- **受管脚本开关（在 MAS 里按 ZZZ-OD 胶囊风格点开关）**：托管页/账号页的「受管脚本开关」为每个已安装标准脚本渲染与 ZZZ-OD 任务胶囊同款的小块（名称 + 设置齿轮 + 开关）；亮 = 在 OK 管家队列中，灰 = 未入队；未来 OK 管家新增的已安装脚本自动出现在同一网格。自定义项目只在 OK 管家原生界面管理，面板会明确提示但不能在这里开关。写入通过 `/control` 的 `set_project` 原子落盘到 OK-Manager `state.json`（先落 `state.json.mas.bak`，临时文件名每次唯一），要求有效面板激活头、`x-plugin-ui-script` 与托管配置同为 `ok_manager`、托管未锁定、OK 管家未运行、前端 `expectedRoot` 与已保存目录解析结果一致，并在目录级互斥锁内且模拟器扫描完成后复查进程后才写盘。字段语义按 OK-Manager 0.1.63 源码：`QueueTask is not None` 判定入队（空字符串 = 默认流程，如 zzz-od），首次入队取清单 `-t` 任务 / 现有 `RunTask` / 空字符串，`PreferredSessionMode` 写 `childSession`/`mainDesktop`。
- **每个脚本的齿轮设置（含内部子任务开关块）**：点亮脚本后才显示齿轮，点开先列出该脚本内部任务网格（同款小胶囊开关；OK-Manager 每个脚本同时只执行一个任务，所以这里是单选——亮着的那块就是保存后的 `QueueTask`，切换先只改弹窗草稿，与其他项一起点「保存设置」才提交到 `RunTask` 与 `QueueTask`，点取消完整回滚）。运行时锁定会同时禁用弹窗控件与确定按钮，提交失败会静默刷新状态。任务/实例来源与 OK-Manager 0.1.63 同口径：ok-script（OK-NTE/OK-WW）只读解析 `config.py` 的 `onetime_tasks`，隐藏 `LauncherTask`；显示名用 `ast` 做纯静态求值（按 `self.name` → `super().__init__(name=...)` → 类属性提取，支持字面量、f-string、字符串拼接、任意 `self.ATTR`/类属性回查、模块常量、`self.tr()`/`_()` 解包，解析失败回退类名），再查项目 gettext；MaaFramework 的 `--autostart` 项目（MaaEnd、M9A）列出 `config/mxu*.json` 或 `config/instances/*.json` 的已保存实例加「默认实例」，`RunTask`/`QueueTask` 写 `instance:<名称>`；其余（ZZZ-OD、AALC、MAA）在 OK 管家卡片上只有默认流程，具体任务在各项目本体配置。混合项目（MAA、M9A 等 `supportsEmulator`）在齿轮里提供「运行目标」：只有这类项目才触发模拟器只读扫描，从注册表定位 MuMuManager/ldconsole 后列出实例，写 `DesktopTargetEnabled` 与 `SelectedEmulatorInstanceKeys`（M9A/BAAH 桌面端与模拟器二选一，MAA 可叠加，模拟器按列表顺序执行）。齿轮还覆盖运行位置（子会话/主桌面）、单项目超时（0=不限，清空输入会提示错误而不是静默存 1 或 0）、队列前自动更新（有下载源时）。
- **子会话死设定（用户不可更改）**：OK 管家「子会话」页的计划任务 `AUTO-MAS_AutoStart` 永远勾选「此会话中不启动」。插件在 MAS 面板以只读、默认勾选且禁用的复选框展示；所有由插件发起的 `state.json` 写回都会保留/补回 `ChildSessionBlockedTasks` 中的 `\AUTO-MAS_AutoStart`（保留用户勾选的其它计划任务、不重复追加），每次冷启动队列前还会再强制校验并补写，防止在 OK 管家界面被手动取消。主动目录锁在整轮运行/写配置期间也会阻止插件被停用或热重载。
- **拖拽排序**：每个脚本胶囊左侧拖拽点可在同一启用分组（启用/未启用）内拖动；松手后 `/control` 的 `set_project_order` 写回 `AddedProjectIds` 顺序（保留未展示/未知项目）。
- **多语言**：面板通过 `panel.locale` 把 MAS 系统语言传给 `/status`（`locale` 参数）；任务名按 OK-Manager 同样的 gettext 口径读取项目 `i18n/<locale>/LC_MESSAGES/ok.po`（zh-CN→zh_CN、zh-TW→zh_TW、ja-JP→ja_JP、en-US→en_US、ko/es/pt 等也支持）；缺失时回退英文目录/源码 `self.name`。已验证中简/繁/日/英输出；de-DE、sv-SE 项目无对应词典回退英文。插件 UI 文案沿用宿主规范（zh-CN/en-US/ja-JP，其余由宿主回退）。
- **边界**：不修改各项目自己的配置目录/游戏账号；MAS 面板胶囊覆盖队列开关，齿轮覆盖任务/实例、混合项目运行目标（PC 端与模拟器）、运行位置、超时和自动更新；ok-script 的队列前分辨率调整（`QueueResize`）尚未暴露；模拟器实例列表只读查询且缓存 10 秒，不负责启动/关闭模拟器；改动在下次开始队列时生效。状态卡只保留只读检测/重新检测与自动状态刷新，不提供「开始队列/停止队列」按钮；面板快捷队列控制器及 `/control` 的 start_queue/stop_queue 后端分支已下线，只保留整队列自动代理这一条执行路径；`/status` 也要求有效面板激活头。
- **界面模式**：整套界面仿照 ZZZ-OD 插件：托管编辑页（script/setup）与账号页（user）都使用自定义 Vue 面板（`ui/manifest.json` + `ui/script.js/css` + `ui/user.js/css`）。托管页为「基础信息 + 只读状态探测（目录解析、主程序、识别/入队项目、运行状态、重新检测）+ 运行设置」；新建托管的 setup 页只预览草稿目录，项目开关/设置暂时禁用，保存托管后再回编辑页管理。账号页用 `BasicInfoBlock` 承载账号名/运行方式/上次结果，附「OK 管家状态」卡片、「这个账号会做什么」说明，并保留宿主 `NotifyBlock`（账号通知渠道与自定义 Webhook 统一写回 `UserEntry.custom_webhooks`；0.1.2 同时落盘默认空 `custom_webhooks` 与非空 `Notify_CustomWebhooks` 的账号会在校验前自动回收旧集合，新集合已有内容时仍以新集合为准）；不再显示不会执行的前后置脚本钩子块。页面在 `running=true`（外部 OK 管家或 MAS 任务运行）时每 3 秒低频刷新，退出后自动解锁；托管/账号页的下拉统一接入 `resolvePluginPopupContainer` 与 `DEFAULT_DROPDOWN_LIST_HEIGHT` 防止弹窗滚动漂移。专项只注册并支持 `AUTO_PROXY`，不再保留不可达的 `SCRIPT_CONFIG` 配置窗口 Worker。
- 整条队列仍只由 OK-Manager 原生 `--run-queue` 执行；MAS 侧不接管各项目游戏内任务、账号、M9A 的 ADB 实例匹配或模拟器启停过程。

## 运行环境

- AUTO-MAS：5.10 系列；发行包声明依赖 `auto-mas-core>=5.10.0b2.dev6,<5.11`（本仓库 clean dev 联调环境为 `5.10.0b2.dev6`；公开 Core `5.10.0b2` 也在此范围内，发布前建议在公开 Core 版本上再跑一遍验收）。
- Windows 10/11 x64；本机安装 OK-Manager 0.1.63，并由 OK-Manager 至少添加一个项目。
- 可选：已安装并被 OK-Manager 识别的 MuMu 12 或雷电模拟器（仅混合项目选择模拟器运行目标时需要）。
- 不需要单独安装 OK-Manager 的 Python 依赖；插件只独占启动 OK-Manager 提供的 `ScriptManager.App.exe`。

## 安装与使用

1. 在 AUTO-MAS 插件中心安装并启用「OK 脚本管家桥接」（发行包 `auto-mas-okmanager-adapter`）。
2. 新建 `ok_manager` 托管，选择包含 `state.json`、`scripts/`、`logs/` 的 OK-Manager 目录并保存。
3. 在托管页或账号页调整受管脚本开关；点亮后点齿轮设置 ok-script 任务、MaaFramework 实例、混合项目 PC 端/模拟器运行目标、运行位置、超时和自动更新。M9A、MAA 首次使用前必须至少选一个运行目标。
4. 保存设置或运行 MAS 自动代理前**完全退出 OK-Manager（含托盘）**；MAS 会独占冷启动 `ScriptManager.App.exe --run-queue`，并把原生日志和结果同步回 MAS。
5. 首次使用建议先在 OK-Manager 本体配好各项目的账号、队伍与子任务；本插件不改各项目自己的配置目录。

## 问题反馈

请通过 [GitHub Issues](https://github.com/kaixinxiaoziqwq/auto-mas-okmanager-adapter/issues) 反馈问题或提交 Pull Request，并附上：

- AUTO-MAS 版本、OK-Manager 版本、插件版本；
- 复现步骤与期望结果；
- 脱敏后的 `debug/app.log`、相关项目 `logs/*.log` 或插件合规检查输出。

请勿附带账号密码、AppSecret、Token、Cookie 或 Windows 凭据。

## 本地安装到 clean dev

1. 本目录已在 `plugins/ok_manager_adapter/`（同 ID 本地源码优先于 `plugins/pypi/` 发行包）。
2. 重启开发宿主，在插件中心启用 `ok_manager`（`auto-mas-id:ok_manager`）。
3. 新建 `ok_manager` 类型托管，在「OK 管家目录」右侧点击文件夹按钮选择包含 `scripts/`、`state.json`、`logs/` 的目录（该字段使用 SDK `FolderPath`，宿主会自动显示目录选择器；本机 v0.1.63 例：`...\ok-manager-v0.1.63-win-x64\OK-Manager`）；主程序文件名默认 `ScriptManager.App.exe`。
4. 先在 OK-Manager 本体里配好项目、队列与子会话；在 MAS 运行自动代理前**完全退出 OK-Manager**。建议同时关闭 OK-Manager 自带定时/自动运行，避免两边重复触发。

## 已知限制与待验证项

- 已在本机 OK-Manager 0.1.63 用真实队列验证 `logs/reports/history.json` 的 `IsQueueRun`/`Outcome`/`Items` 结构（一次整队列：1 成功、1 取消），`monitor.py` 可正确解析；空队列/今日全部已完成时 OK-Manager 是否写新 history 条目仍需实测，当前会以“进程退出但无新记录”报错并附输出末尾。
- 整队列超时默认 240 分钟；如队列很久可按实际调整。
- 自定义界面构建：`frontend/` 用 `pnpm install` 后运行 `node build.mjs` 产出 `src/ok_manager_adapter/ui/script.js`、`user.js` 及对应 CSS；只改 `frontend/src` 后必须重新构建并提交生成的 `ui/` 资源，`node_modules/` 不纳入版本库。
- 版本适配目标为本地 AUTO-MAS clean dev 的 `auto_mas_core 5.10.0b2.dev6`；更新宿主 SDK 后需重新核对 `ScriptTypeDecl` 字段与 `build_worker` 签名。

## 测试

在 `plugins/ok_manager_adapter` 目录，使用宿主 clean dev 的 `.venv` Python：

```powershell
$env:PYTHONPATH = ".;src"
python -m pytest -q tests
```

纯逻辑测试无需启动 MAS 后端；集成前请先在测试环境验证 OK-Manager 真实 history 结构。
