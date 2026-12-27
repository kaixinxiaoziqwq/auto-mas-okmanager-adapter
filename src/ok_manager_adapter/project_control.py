"""在 MAS 面板里读写 OK-Manager 的项目卡片/任务与队列配置（仅在其完全退出时原子写 state.json）。"""

from __future__ import annotations

import ast
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from .discovery import read_state
from .emulator_scan import scan_emulator_instances

_QUEUE_TASK_RE = re.compile(r"(?:^|\s)-t\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))")
_ONETIME_KEY_RE = re.compile(r"""["']onetime_tasks["']\s*:\s*\[""")
_TASK_ENTRY_RE = re.compile(r"""[\[(]\s*["']([^"']+)["']\s*,\s*["']([^"']+)["']""")
_INSTANCE_PREFIX = "instance:"
# OK-Manager 里这两个适配器在桌面端沿用项目自己保存的连接，选了模拟器就不再选桌面端。
_SAVED_DESKTOP_CONNECTION_ADAPTERS = {"m9a", "baah"}
# 死设定：OK 管家子会话绝不允许启动 AUTO-MAS 的登录自启动计划任务。
# 对应 OK-Manager「子会话」页里计划任务 AUTO-MAS_AutoStart 的「此会话中不启动」勾选。
FORCED_CHILD_SESSION_BLOCKED_TASKS = (r"\AUTO-MAS_AutoStart",)


class ProjectControlError(ValueError):
    """面板里的项目设置无法应用（可安全展示给用户的原因）。"""


def _manifest(root: Path, project_id: str) -> dict[str, Any]:
    path = root / "scripts" / f"{project_id}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise ProjectControlError(f"读取项目清单失败：{project_id}（{error}）") from error
    if not isinstance(raw, dict):
        raise ProjectControlError(f"项目清单格式无效：{project_id}")
    return raw


def default_queue_task(manifest: dict[str, Any], script_state: dict[str, Any]) -> str:
    """返回首次“加入队列”时写入 QueueTask 的值。

    与 OK-Manager 的选择顺序一致：已有 RunTask（用户上次选的任务）优先，
    否则取清单 queueArguments 里的 ``-t <Task>``；两者都没有（非 ok-script /
    默认工作流，如 zzz-od）用空字符串。空字符串同样表示已入队。
    """

    saved = script_state.get("RunTask")
    if isinstance(saved, str) and saved != "":
        return saved
    match = _QUEUE_TASK_RE.search(str(manifest.get("queueArguments") or ""))
    if match:
        return next(group for group in match.groups() if group is not None)
    return ""


def _resolve_install_directory(
    root: Path, manifest: dict[str, Any], script_state: dict[str, Any]
) -> Path | None:
    local_directory = str(script_state.get("LocalDirectory") or "").strip()
    if local_directory:
        return Path(local_directory)
    install_directory = str(manifest.get("installDirectory") or "").strip()
    if install_directory:
        candidate = Path(install_directory)
        return candidate if candidate.is_absolute() else root / candidate
    return None


def supports_instances(manifest: dict[str, Any]) -> bool:
    """OK-Manager 的 MaaFramework 项目：队列参数含 ``--autostart`` 时可选择已保存实例。"""

    arguments = str(manifest.get("queueArguments") or "")
    return any(item.lower() == "--autostart" for item in arguments.split())


def project_supports_emulator(root: Path, project_id: str) -> bool:
    """该项目是否声明模拟器实例目标；清单不存在/无法读取时由后续写操作报明确错误。"""

    try:
        return bool(_manifest(root, project_id).get("supportsEmulator", False))
    except ProjectControlError:
        return False


def _load_json_config(path: Path) -> Any | None:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        # OK-Manager 用 System.Text.Json 并允许尾随逗号；配置里偶尔会被手动加逗号。
        return json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
    except ValueError:
        return None


def _saved_instance_names(install_dir: Path) -> list[str]:
    """按 OK-Manager MaaInstanceService 的顺序枚举 MXU / MFAAvalonia 已保存实例名。"""

    config_dir = install_dir / "config"
    if not config_dir.is_dir():
        return []
    names: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and stripped not in names:
                names.append(stripped)

    try:
        entries = sorted(config_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return []
    for path in entries:
        if not path.is_file() or path.suffix.lower() != ".json":
            continue
        stem = path.stem.lower()
        if not (stem == "mxu" or stem.startswith("mxu-")) or "-unsaved-" in stem:
            continue
        document = _load_json_config(path)
        if not isinstance(document, dict):
            continue
        instances = document.get("instances")
        if not isinstance(instances, list):
            continue
        for instance in instances:
            if isinstance(instance, dict):
                add(instance.get("name"))

    instances_dir = config_dir / "instances"
    if not instances_dir.is_dir():
        return names
    saved: list[tuple[str, str]] = []
    try:
        files = sorted(instances_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return names
    for path in files:
        if not path.is_file() or path.suffix.lower() != ".json":
            continue
        document = _load_json_config(path)
        name = path.stem
        if isinstance(document, dict):
            raw_name = document.get("InstanceName")
            if isinstance(raw_name, str) and raw_name.strip():
                name = raw_name.strip()
        saved.append((path.stem, name))

    order_ids: list[str] = []
    global_config = _load_json_config(config_dir / "config.json")
    if isinstance(global_config, dict):
        order_value = global_config.get("Instances.Order")
        if isinstance(order_value, list):
            order_ids = [item for item in order_value if isinstance(item, str)]
        elif isinstance(order_value, str):
            order_ids = [item.strip() for item in order_value.split(",") if item.strip()]
    by_id = {instance_id.lower(): index for index, (instance_id, _) in enumerate(saved)}
    taken = [False] * len(saved)
    for order_id in order_ids:
        index = by_id.get(order_id.strip().lower())
        if index is not None and not taken[index]:
            add(saved[index][1])
            taken[index] = True
    for index, (_, name) in enumerate(saved):
        if not taken[index]:
            add(name)
    return names


def _default_instance_label(locale: str | None) -> str:
    language = (locale or "zh-CN").strip().lower()
    if language.startswith("zh"):
        return "默认实例"
    if language.startswith("ja"):
        return "デフォルトインスタンス"
    return "Default instance"


def load_project_instances(
    root: Path,
    manifest: dict[str, Any],
    script_state: dict[str, Any],
    locale: str | None = None,
) -> list[dict[str, Any]]:
    """MaaFramework 项目的「任务 / 实例」选项：默认实例 + 软件里保存的实例名。

    状态值与 OK-Manager 一致：默认实例为 ``""``，具名实例为 ``"instance:<名称>"``，
    仍写入 ``RunTask`` / ``QueueTask``。项目本体里的具体任务勾选不在插件里改动。
    """

    if not supports_instances(manifest):
        return []
    options: list[dict[str, Any]] = [
        {"index": 0, "class_name": "", "module": "", "label": _default_instance_label(locale)}
    ]
    install_dir = _resolve_install_directory(root, manifest, script_state)
    if install_dir is None:
        return options
    try:
        names = _saved_instance_names(install_dir)
    except Exception:  # noqa: BLE001 - 实例配置读不了时仍保留默认实例，不让状态接口失败
        names = []
    for ordinal, name in enumerate(names, start=1):
        options.append(
            {"index": ordinal, "class_name": f"{_INSTANCE_PREFIX}{name}", "module": "", "label": name}
        )
    return options


def _strip_comments(text: str) -> str:
    """只移除字符串字面量之外的 # 注释，保留括号/引号结构给后续解析。"""

    result_lines: list[str] = []
    for line in text.splitlines():
        quote: str | None = None
        escaped = False
        kept: list[str] = []
        for char in line:
            if quote is not None:
                kept.append(char)
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
                kept.append(char)
            elif char == "#":
                break
            else:
                kept.append(char)
        result_lines.append("".join(kept))
    return "\n".join(result_lines)


def _extract_bracket_body(text: str, open_index: int) -> str | None:
    depth = 0
    quote: str | None = None
    escaped = False
    for index in range(open_index, len(text)):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : index]
    return None


def _find_task_config(root: Path, manifest: dict[str, Any], script_state: dict[str, Any]) -> tuple[Path, str] | None:
    local_directory = str(script_state.get("LocalDirectory") or "").strip()
    roots: list[Path] = []
    if local_directory:
        roots.append(Path(local_directory))
    install_directory = str(manifest.get("installDirectory") or "").strip()
    if install_directory:
        candidate = Path(install_directory)
        if not candidate.is_absolute():
            candidate = root / candidate
        roots.append(candidate)
    candidates: list[Path] = []
    for install_root in roots:
        candidates.extend([install_root / "config.py", install_root / "src" / "config.py"])
        apps_dir = install_root / "data" / "apps"
        if apps_dir.is_dir():
            for app_dir in sorted(apps_dir.iterdir()):
                if not app_dir.is_dir():
                    continue
                for sub in ("working", "repo"):
                    candidates.extend(
                        [app_dir / sub / "config.py", app_dir / sub / "src" / "config.py"]
                    )
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        cleaned = _strip_comments(text)
        if _ONETIME_KEY_RE.search(cleaned):
            return resolved, cleaned
    return None


def _unescape_po(value: str) -> str:
    return value.replace("\\n", "\n").replace("\\t", "\t").replace("\\r", "\r").replace('\\"', '"').replace("\\\\", "\\")


def _parse_po(text: str) -> dict[str, str]:
    """解析 gettext .po 的 msgid/msgstr（忽略 fuzzy、注释与复数条目）。"""

    catalog: dict[str, str] = {}
    current: str | None = None
    msgid: list[str] = []
    msgstr: list[str] = []
    fuzzy = False
    has_entry = False

    def flush() -> None:
        nonlocal current, fuzzy, has_entry
        if has_entry and not fuzzy and msgid and msgstr:
            key = _unescape_po("".join(msgid))
            value = _unescape_po("".join(msgstr))
            if key and value:
                catalog[key] = value
        msgid.clear()
        msgstr.clear()
        current = None
        fuzzy = False
        has_entry = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("#") and "fuzzy" in line:
            flush()
            fuzzy = True
            continue
        if not line:
            flush()
            continue
        if line.startswith("#"):
            continue
        if line.startswith("msgid "):
            if current == "msgstr":
                flush()
            current = "msgid"
            has_entry = True
            msgid.append(line[6:].strip().strip('"'))
        elif line.startswith("msgstr "):
            current = "msgstr"
            msgstr.append(line[7:].strip().strip('"'))
        elif line.startswith('"'):
            chunk = line.strip('"')
            if current == "msgid":
                msgid.append(chunk)
            elif current == "msgstr":
                msgstr.append(chunk)
        else:
            current = None
    flush()
    return catalog


def _catalog_locales(locale: str | None) -> tuple[str, ...]:
    """把 MAS 的系统语言代码映射成项目 gettext 目录名候选（与 OK-Manager 规则一致并扩展）。"""

    normalized = (locale or "zh-CN").strip().lower().replace("_", "-")
    if normalized.startswith("zh"):
        if any(tag in normalized for tag in ("tw", "hk", "mo", "hant")):
            return ("zh_TW", "zh_Hant", "zh_HK", "zh")
        return ("zh_CN", "zh_Hans", "zh_SG", "zh")
    language = normalized.split("-", 1)[0]
    mapping: dict[str, tuple[str, ...]] = {
        "en": ("en_US", "en_GB", "en"),
        "ja": ("ja_JP", "ja"),
        "ko": ("ko_KR", "ko"),
        "es": ("es_ES", "es"),
        "de": ("de_DE", "de"),
        "sv": ("sv_SE", "sv"),
        "pt": ("pt_BR", "pt_PT", "pt"),
        "fr": ("fr_FR", "fr"),
        "ru": ("ru_RU", "ru"),
    }
    return mapping.get(language, (normalized.replace("-", "_"), language))


def _read_project_catalog(roots: list[Path], locales: tuple[str, ...]) -> dict[str, str]:
    seen: set[Path] = set()
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        i18n_dir = root / "i18n"
        if not i18n_dir.is_dir():
            continue
        for locale in locales:
            po = i18n_dir / locale / "LC_MESSAGES" / "ok.po"
            if po.is_file():
                try:
                    catalog = _parse_po(po.read_text(encoding="utf-8"))
                except (OSError, UnicodeError):
                    continue
                if catalog:
                    return catalog
    return {}


def _load_task_catalog(config_path: Path, working_root: Path, locale: str | None = None) -> dict[str, str]:
    """按 MAS 当前系统语言读取项目 gettext 目录；缺失时按 OK-Manager 口径回退英文目录。

    返回空字典时调用方保留任务源码里的 self.name（OK-WW 的默认名就是英文，
    OK-NTE 等自带 en_US 词典的项目会先回退到英文词典而不是中文）。
    """

    roots = [working_root, config_path.parent]
    catalog = _read_project_catalog(roots, _catalog_locales(locale))
    if catalog:
        return catalog
    if (locale or "").lower().startswith("en"):
        return {}
    return _read_project_catalog(roots, ("en_US", "en_GB", "en"))


# 没有 self.name / super().__init__(name=...) 时，类属性兜底的候选名（按优先级）。
_TASK_CLASS_ATTR_FALLBACKS = (
    "name",
    "TASK_NAME",
    "NAME",
    "TASK_DISPLAY_NAME",
    "DISPLAY_NAME",
    "TITLE",
)


def _collect_attr_exprs(body: list[ast.stmt]) -> dict[str, ast.expr]:
    """收集一段顶层语句里的 ``名字 = 表达式`` / ``名字: 类型 = 表达式``（后者覆盖前者）。"""

    attrs: dict[str, ast.expr] = {}
    for node in body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    attrs[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            attrs[node.target.id] = node.value
    return attrs


class _StaticTaskNameEvaluator:
    """对任务类源码做纯 AST 静态求值，不 import、不 exec、不执行任何项目代码。

    只认识字符串字面量、f-string、字符串拼接、名称/属性回查（模块常量 → 类属性 →
    方法内局部变量 / 已赋值的 self.ATTR），以及 ``_("…")`` / ``self.tr(…)`` 的透明解包。
    其余表达式一律视为无法静态解析，由调用方回退到类名。
    """

    def __init__(
        self,
        module_attrs: dict[str, ast.expr],
        class_attrs: dict[str, ast.expr],
        class_node: ast.ClassDef,
    ) -> None:
        self._module_attrs = module_attrs
        self._class_attrs = class_attrs
        self._class_node = class_node
        self._named_cache: dict[tuple[str, str], str | None] = {}
        self._resolving: set[tuple[str, str]] = set()

    def _resolve_named(self, scope: str, name: str) -> str | None:
        key = (scope, name)
        if key in self._named_cache:
            return self._named_cache[key]
        if key in self._resolving:
            return None
        attrs = self._module_attrs if scope == "module" else self._class_attrs
        expr = attrs.get(name)
        if expr is None:
            self._named_cache[key] = None
            return None
        self._resolving.add(key)
        try:
            value = self._eval(expr, {}, {}, scope)
        finally:
            self._resolving.discard(key)
        self._named_cache[key] = value
        return value

    def _eval(
        self,
        node: ast.expr,
        locals_map: dict[str, str | None],
        self_map: dict[str, str | None],
        scope: str,
    ) -> str | None:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None

        if isinstance(node, ast.Name):
            if node.id in locals_map:
                return locals_map[node.id]
            if scope == "module":
                return self._resolve_named("module", node.id) if node.id in self._module_attrs else None
            if scope == "class":
                if node.id in self._class_attrs:
                    return self._resolve_named("class", node.id)
                if node.id in self._module_attrs:
                    return self._resolve_named("module", node.id)
                return None
            # 方法体内：局部变量已查过，裸名字按 Python 语义先模块全局；类属性仅作静态兜底。
            if node.id in self._module_attrs:
                return self._resolve_named("module", node.id)
            if node.id in self._class_attrs:
                return self._resolve_named("class", node.id)
            return None

        if isinstance(node, ast.Attribute):
            base = node.value
            if not isinstance(base, ast.Name):
                return None
            if base.id == "self":
                if node.attr in self_map:
                    return self_map[node.attr]
                if node.attr in self._class_attrs:
                    return self._resolve_named("class", node.attr)
                return None
            if base.id in {"cls", self._class_node.name}:
                if node.attr in self._class_attrs:
                    return self._resolve_named("class", node.attr)
            return None

        if isinstance(node, ast.Call):
            func = node.func
            is_translation = isinstance(func, ast.Name) and func.id == "_"
            if (
                not is_translation
                and isinstance(func, ast.Attribute)
                and func.attr == "tr"
                and isinstance(func.value, ast.Name)
                and func.value.id == "self"
            ):
                is_translation = True
            if not is_translation:
                return None
            target: ast.expr | None = None
            if node.args and not isinstance(node.args[0], ast.Starred):
                target = node.args[0]
            else:
                for keyword in node.keywords:
                    if keyword.arg in {"text", "message", "s", "msg"}:
                        target = keyword.value
                        break
            if target is None:
                return None
            return self._eval(target, locals_map, self_map, scope)

        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._eval(node.left, locals_map, self_map, scope)
            if left is None:
                return None
            right = self._eval(node.right, locals_map, self_map, scope)
            return None if right is None else left + right

        if isinstance(node, ast.JoinedStr):
            pieces: list[str] = []
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    pieces.append(part.value)
                elif isinstance(part, ast.FormattedValue):
                    if part.conversion != -1 or part.format_spec is not None:
                        return None
                    resolved = self._eval(part.value, locals_map, self_map, scope)
                    if resolved is None:
                        return None
                    pieces.append(resolved)
                else:
                    return None
            return "".join(pieces)

        return None

    @staticmethod
    def _assign_target(
        target: ast.expr,
        value: str | None,
        locals_map: dict[str, str | None],
        self_map: dict[str, str | None],
    ) -> None:
        if isinstance(target, ast.Name):
            locals_map[target.id] = value
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
        ):
            self_map[target.attr] = value

    def _super_init_name(
        self,
        call: ast.Call,
        locals_map: dict[str, str | None],
        self_map: dict[str, str | None],
    ) -> str | None:
        func = call.func
        if not isinstance(func, ast.Attribute) or func.attr != "__init__":
            return None
        receiver = func.value
        if not (
            isinstance(receiver, ast.Call)
            and isinstance(receiver.func, ast.Name)
            and receiver.func.id == "super"
        ):
            return None
        for keyword in call.keywords:
            if keyword.arg == "name":
                value = self._eval(keyword.value, locals_map, self_map, "method")
                return value if isinstance(value, str) and value != "" else None
        return None

    def _scan_method(
        self, method: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> tuple[str | None, list[str]]:
        """顺序模拟一个方法顶层的赋值与 super().__init__(name=...)。"""

        locals_map: dict[str, str | None] = {}
        self_map: dict[str, str | None] = {}
        super_names: list[str] = []
        for statement in method.body:
            if isinstance(statement, ast.Assign):
                value = self._eval(statement.value, locals_map, self_map, "method")
                for target in statement.targets:
                    self._assign_target(target, value, locals_map, self_map)
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                value = self._eval(statement.value, locals_map, self_map, "method")
                self._assign_target(statement.target, value, locals_map, self_map)
            elif isinstance(statement, ast.AugAssign) and isinstance(statement.op, ast.Add):
                current = self._eval(statement.target, locals_map, self_map, "method")
                right = self._eval(statement.value, locals_map, self_map, "method")
                value = current + right if current is not None and right is not None else None
                self._assign_target(statement.target, value, locals_map, self_map)
            elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
                value = self._super_init_name(statement.value, locals_map, self_map)
                if value is not None:
                    super_names.append(value)
        name = self_map.get("name")
        return (name if isinstance(name, str) and name != "" else None), super_names

    def resolve_task_name(self) -> str | None:
        methods = [
            node
            for node in self._class_node.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        ordered = [method for method in methods if method.name == "__init__"] + [
            method for method in methods if method.name != "__init__"
        ]
        self_names: list[str] = []
        super_names: list[str] = []
        for method in ordered:
            name_value, method_supers = self._scan_method(method)
            if name_value is not None:
                self_names.append(name_value)
            super_names.extend(method_supers)

        # 提取顺序：self.name → super().__init__(name=...) → 类属性兜底。
        for value in (*self_names, *super_names):
            if value:
                return value
        for attr in _TASK_CLASS_ATTR_FALLBACKS:
            if attr in self._class_attrs:
                value = self._resolve_named("class", attr)
                if isinstance(value, str) and value != "":
                    return value
        return None


def _task_label(
    config_path: Path, working_root: Path, module: str, class_name: str, catalog: dict[str, str]
) -> str:
    raw_name: str | None = None
    try:
        task_file = working_root.joinpath(*module.split(".")).with_suffix(".py")
        tree = ast.parse(task_file.read_text(encoding="utf-8"))
        class_node = next(
            (
                node
                for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == class_name
            ),
            None,
        )
        if class_node is not None:
            evaluator = _StaticTaskNameEvaluator(
                _collect_attr_exprs(tree.body), _collect_attr_exprs(class_node.body), class_node
            )
            raw_name = evaluator.resolve_task_name()
    except Exception:  # noqa: BLE001 - 语法/编码/结构异常都只回退显示原名
        raw_name = None
    if not raw_name:
        # 有些任务类只有翻译目录里的 key，用类名作为 msgid 兜底查找
        return catalog.get(class_name, class_name)
    return catalog.get(raw_name) or raw_name


def load_project_tasks(
    root: Path,
    project_id: str,
    manifest: dict[str, Any],
    script_state: dict[str, Any],
    locale: str | None = None,
) -> list[dict[str, Any]]:
    """只读解析 ok-script 项目 config.py 的 onetime_tasks，得到可选的单任务列表。

    - 与 OK-Manager 的 OkScriptTaskService 口径一致：忽略注释，按条目顺序计 -t 序号；
    - 隐藏 LauncherTask（只启动游戏、不执行日常流程）；
    - 显示名优先取任务类里的 self.name / TASK_NAME，取不到回退类名；
    - 非 ok-script（如 zzz-od）或缺少 config.py 时返回空列表。
    """

    found = _find_task_config(root, manifest, script_state)
    if found is None:
        return []
    config_path, cleaned = found
    working_root = config_path.parent.parent if config_path.parent.name == "src" else config_path.parent
    key_match = _ONETIME_KEY_RE.search(cleaned)
    if not key_match:
        return []
    open_index = cleaned.find("[", key_match.start())
    if open_index < 0:
        return []
    body = _extract_bracket_body(cleaned, open_index)
    if body is None:
        return []
    catalog = _load_task_catalog(config_path, working_root, locale)
    tasks: list[dict[str, Any]] = []
    for ordinal, match in enumerate(_TASK_ENTRY_RE.finditer(body), start=1):
        module, class_name = match.groups()
        if class_name.lower() == "launchertask":
            continue
        tasks.append(
            {
                "index": ordinal,
                "class_name": class_name,
                "module": module,
                "label": _task_label(config_path, working_root, module, class_name, catalog),
            }
        )
    return tasks


def _session_mode(manifest: dict[str, Any], script_state: dict[str, Any]) -> tuple[str, bool]:
    supports_child = bool(manifest.get("supportsChildSession", False))
    raw = script_state.get("PreferredSessionMode")
    if isinstance(raw, str) and raw in {"childSession", "mainDesktop"}:
        mode = raw
    else:
        default = str(manifest.get("defaultSessionMode") or "").lower()
        mode = "childSession" if default == "childsession" and supports_child else "mainDesktop"
    if mode == "childSession" and not supports_child:
        mode = "mainDesktop"
    return mode, supports_child


def _selected_emulator_keys(script_state: dict[str, Any]) -> list[str]:
    raw = script_state.get("SelectedEmulatorInstanceKeys")
    if not isinstance(raw, list):
        return []
    keys: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        key = item.strip()
        if key and key.lower() not in seen:
            keys.append(key)
            seen.add(key.lower())
    return keys


def _project_view(
    root: Path,
    project_id: str,
    script_state: dict[str, Any],
    manifest: dict[str, Any],
    locale: str | None = None,
    emulators: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    queue_task = script_state.get("QueueTask")
    queued = queue_task is not None
    run_task = script_state.get("RunTask")
    mode, supports_child = _session_mode(manifest, script_state)
    timeout = script_state.get("QueueTimeoutMinutes")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = 60

    adapter = str(manifest.get("appAdapter") or "")
    supports_desktop = bool(manifest.get("supportsDesktop", True))
    supports_emulator = bool(manifest.get("supportsEmulator", False))
    desktop_exclusive = supports_emulator and adapter.lower() in _SAVED_DESKTOP_CONNECTION_ADAPTERS
    selected_emulator_keys = _selected_emulator_keys(script_state)

    if supports_instances(manifest):
        option_kind = "instances"
        try:
            tasks = load_project_instances(root, manifest, script_state, locale)
        except Exception:  # noqa: BLE001 - 实例配置异常只回退默认实例块
            tasks = [
                {"index": 0, "class_name": "", "module": "", "label": _default_instance_label(locale)}
            ]
    else:
        option_kind = "default"
        try:
            tasks = load_project_tasks(root, project_id, manifest, script_state, locale)
        except Exception:  # noqa: BLE001 - 任何新脚本的解析异常都不能拖垮整个状态接口
            tasks = []
        if tasks:
            option_kind = "okscript"

    labels = {task["class_name"]: task["label"] for task in tasks}
    if queued and isinstance(queue_task, str) and queue_task != "":
        selected = queue_task
    elif not queued and isinstance(run_task, str) and run_task != "":
        selected = run_task
    elif queued and queue_task == "":
        selected = ""
    else:
        selected = default_queue_task(manifest, script_state)
    if tasks:
        task_label = labels.get(selected, selected or labels.get(tasks[0]["class_name"], ""))
    else:
        task_label = selected

    # 与 OK-Manager 0.1.63 ScriptItemViewModel 相同的有效值口径：
    # 只有混合项目（支持模拟器）才需要额外选择桌面端；M9A/BAAH 保存的连接与模拟器二选一。
    if supports_emulator:
        raw_desktop = script_state.get("DesktopTargetEnabled")
        desktop_enabled = (
            raw_desktop
            if isinstance(raw_desktop, bool)
            else bool(manifest.get("desktopTargetEnabledByDefault", True))
        )
    else:
        desktop_enabled = supports_desktop
    desktop_enabled = supports_desktop and desktop_enabled
    if desktop_exclusive and selected_emulator_keys:
        desktop_enabled = False

    emulator_targets: list[dict[str, Any]] = []
    if supports_emulator:
        selected_lower = {key.lower() for key in selected_emulator_keys}
        seen: set[str] = set()
        for item in emulators or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key or key.lower() in seen:
                continue
            seen.add(key.lower())
            emulator_targets.append(
                {
                    "key": key,
                    "label": str(item.get("label") or key),
                    "short_label": str(item.get("short_label") or item.get("label") or key),
                    "brand": str(item.get("brand") or ""),
                    "type": str(item.get("type") or ""),
                    "index": str(item.get("index") or ""),
                    "name": str(item.get("name") or ""),
                    "adb_address": str(item.get("adb_address") or ""),
                    "adb_inferred": bool(item.get("adb_inferred", False)),
                    "status": str(item.get("status") or "unknown"),
                    "available": True,
                    "selected": key.lower() in selected_lower,
                }
            )
        # 已选但当前扫描不到的实例也展示为不可用，用户取消勾选后才能写回被移除。
        for key in selected_emulator_keys:
            if key.lower() in seen:
                continue
            emulator_targets.append(
                {
                    "key": key,
                    "label": key,
                    "short_label": key,
                    "brand": "",
                    "type": "",
                    "index": "",
                    "name": "",
                    "adb_address": "",
                    "adb_inferred": False,
                    "status": "unavailable",
                    "available": False,
                    "selected": True,
                }
            )
    has_run_target = desktop_enabled if supports_emulator else True
    if supports_emulator:
        has_run_target = desktop_enabled or any(
            target["selected"] and target["available"] for target in emulator_targets
        )

    return {
        "id": project_id,
        "name": str(manifest.get("name") or project_id),
        "version": str(script_state.get("InstalledVersion") or ""),
        "local_directory": str(script_state.get("LocalDirectory") or ""),
        "queued": queued,
        "queue_task": queue_task,
        "run_task": run_task,
        "default_queue_task": default_queue_task(manifest, script_state),
        "task_label": task_label,
        "selected_task": selected,
        "tasks": tasks,
        "task_option_kind": option_kind,
        "preferred_session_mode": mode,
        "supports_child_session": supports_child,
        "supports_desktop": supports_desktop,
        "supports_emulator": supports_emulator,
        "desktop_target_enabled": desktop_enabled,
        "desktop_target_exclusive": desktop_exclusive,
        "emulator_instance_keys": selected_emulator_keys,
        "emulator_targets": emulator_targets,
        "run_target_missing": supports_emulator and not has_run_target,
        "queue_timeout_minutes": timeout,
        "auto_update_before_queue": bool(script_state.get("AutoUpdateBeforeQueue", False)),
        "can_download": bool(manifest.get("sources")),
    }


def list_project_modules(
    root: Path,
    state: dict[str, Any] | None = None,
    locale: str | None = None,
    emulators: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """列出已安装项目的可编辑模块字段（只读；启用项在前、保持相对顺序）。"""

    if state is None:
        state = read_state(root)
    scripts_state = state.get("Scripts") or {}
    if not isinstance(scripts_state, dict):
        return []
    added = state.get("AddedProjectIds") or []
    order = [str(item) for item in added] if isinstance(added, list) else []
    for project_id in scripts_state:
        if project_id not in order:
            order.append(str(project_id))
    modules: list[dict[str, Any]] = []
    scanned_emulators = emulators
    scan_attempted = emulators is not None
    for project_id in order:
        script_state = scripts_state.get(project_id)
        if not isinstance(script_state, dict):
            continue
        try:
            manifest = _manifest(root, project_id)
        except ProjectControlError:
            continue
        if manifest.get("supportsEmulator") and not scan_attempted:
            try:
                scanned_emulators = scan_emulator_instances()
            except Exception:  # noqa: BLE001 - 模拟器扫描失败只表现为暂无可选实例
                scanned_emulators = []
            scan_attempted = True
        modules.append(
            _project_view(root, project_id, script_state, manifest, locale, emulators=scanned_emulators or [])
        )
    modules.sort(key=lambda module: not module["queued"])
    return modules


def ensure_child_session_blocked_tasks(state: dict[str, Any]) -> bool:
    """强制把 AUTO-MAS 登录自启动任务加入 OK 管家子会话拦截列表（保留用户其他勾选项）。

    返回是否补写了内容。已有同路径（不区分大小写）时不重复追加。
    """

    original = state.get("ChildSessionBlockedTasks")
    tasks: list[Any] = list(original) if isinstance(original, list) else []
    existing = {item.casefold() for item in tasks if isinstance(item, str)}
    changed = not isinstance(original, list)
    for forced in FORCED_CHILD_SESSION_BLOCKED_TASKS:
        if forced.casefold() not in existing:
            tasks.append(forced)
            existing.add(forced.casefold())
            changed = True
    if changed:
        state["ChildSessionBlockedTasks"] = tasks
    return changed


def enforce_child_session_blocks(root: Path) -> bool:
    """在启动 OK 管家前确保死设定已落盘；只有缺失时才原子写回 state.json。

    调用方必须已确认 OK 管家完全退出（含托盘），否则可能被它内存里的旧状态覆盖。
    """

    state, _ = _load_state_for_write(root)
    if not ensure_child_session_blocked_tasks(state):
        return False
    _write_state_atomic(root, state)
    return True


def child_session_guard_status(state: dict[str, Any]) -> dict[str, Any]:
    """只读展示子会话死设定的当前落盘状态。"""

    raw = state.get("ChildSessionBlockedTasks")
    tasks = [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []
    folded = {item.casefold() for item in tasks}
    return {
        "forced_blocked_tasks": list(FORCED_CHILD_SESSION_BLOCKED_TASKS),
        "blocked_tasks": tasks,
        "enforced": all(item.casefold() in folded for item in FORCED_CHILD_SESSION_BLOCKED_TASKS),
    }


def _write_state_atomic(root: Path, state: dict[str, Any]) -> None:
    # 任何由插件发起的 state.json 写回都带上子会话死设定，避免被手动取消后继续沿用。
    ensure_child_session_blocked_tasks(state)
    target = root / "state.json"
    # 每次写入使用独立临时文件；即使多个 MAS 实例/游离协作方同时写，也不会互相截断同一个临时文件。
    temporary = root / f".state.json.mas.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    backup = root / "state.json.mas.bak"
    try:
        backup.write_bytes(target.read_bytes())
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, target)
    except OSError as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise ProjectControlError(f"写入 state.json 失败：{error}") from error


def _load_state_for_write(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    target = root / "state.json"
    try:
        state = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise ProjectControlError(f"读取 state.json 失败：{error}") from error
    if not isinstance(state, dict):
        raise ProjectControlError("state.json 结构无效")
    scripts_state = state.get("Scripts")
    if not isinstance(scripts_state, dict):
        raise ProjectControlError("state.json 缺少 Scripts 配置")
    return state, scripts_state


def update_project(
    root: Path,
    project_id: str,
    changes: dict[str, Any],
    locale: str | None = None,
    emulators: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把项目卡片的字段改动原子写回 state.json。

    调用方必须已确认 OK-Manager 不在运行且没有由 MAS 面板启动的队列。
    不修改其他项目，不触碰项目自己的配置目录。
    """

    if not isinstance(changes, dict) or not changes:
        raise ProjectControlError("没有要保存的项目设置")
    allowed = {
        "queued",
        "selected_task",
        "session_mode",
        "desktop_target_enabled",
        "emulator_instance_keys",
        "queue_timeout_minutes",
        "auto_update_before_queue",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise ProjectControlError(f"不支持的设置项：{', '.join(sorted(unknown))}")
    state, scripts_state = _load_state_for_write(root)
    if not isinstance(scripts_state.get(project_id), dict):
        raise ProjectControlError(f"OK 管家尚未安装或添加项目：{project_id}")
    script_state: dict[str, Any] = scripts_state[project_id]
    manifest = _manifest(root, project_id)

    if "selected_task" in changes:
        selected = changes["selected_task"]
        if not isinstance(selected, str):
            raise ProjectControlError("selected_task 必须是字符串")
        instance_options = supports_instances(manifest)
        try:
            if instance_options:
                options = load_project_instances(root, manifest, script_state, locale)
            else:
                options = load_project_tasks(root, project_id, manifest, script_state, locale)
        except Exception as error:  # noqa: BLE001
            raise ProjectControlError(f"解析项目任务列表失败：{error}") from error
        option_values = {option["class_name"] for option in options}
        if options and selected not in option_values:
            label = "实例" if instance_options else "任务"
            raise ProjectControlError(f"{label}不属于该项目：{selected or '（空）'}")
        if not options and selected != "":
            raise ProjectControlError("该项目没有可切换的子任务")
        script_state["RunTask"] = selected
        if script_state.get("QueueTask") is not None:
            script_state["QueueTask"] = selected

    if "queued" in changes:
        queued = changes["queued"]
        if not isinstance(queued, bool):
            raise ProjectControlError("queued 必须是布尔值")
        if queued:
            if script_state.get("QueueTask") is None:
                script_state["QueueTask"] = default_queue_task(manifest, script_state)
        else:
            script_state["QueueTask"] = None

    if "session_mode" in changes:
        mode = changes["session_mode"]
        if mode not in {"childSession", "mainDesktop"}:
            raise ProjectControlError("运行位置只能是子会话或主桌面")
        if mode == "childSession" and not bool(manifest.get("supportsChildSession", False)):
            raise ProjectControlError("该项目不支持子会话运行")
        script_state["PreferredSessionMode"] = mode

    targets_supported = bool(manifest.get("supportsEmulator", False))
    desktop_changed = "desktop_target_enabled" in changes
    keys_changed = "emulator_instance_keys" in changes
    if (desktop_changed or keys_changed) and not targets_supported:
        raise ProjectControlError("该项目不支持选择模拟器运行目标")
    desktop_change: bool | None = None
    canonical_keys: list[str] | None = None
    exclusive = targets_supported and str(manifest.get("appAdapter") or "").lower() in _SAVED_DESKTOP_CONNECTION_ADAPTERS
    if desktop_changed:
        desktop_change = changes["desktop_target_enabled"]
        if not isinstance(desktop_change, bool):
            raise ProjectControlError("desktop_target_enabled 必须是布尔值")
        if desktop_change and not bool(manifest.get("supportsDesktop", True)):
            raise ProjectControlError("该项目不支持在 PC 端运行")
    if keys_changed:
        raw_keys = changes["emulator_instance_keys"]
        if not isinstance(raw_keys, list):
            raise ProjectControlError("emulator_instance_keys 必须是实例键列表")
        existing_keys = _selected_emulator_keys(script_state)
        existing_by_lower = {key.lower(): key for key in existing_keys}
        if emulators is None:
            try:
                emulators = scan_emulator_instances()
            except Exception:  # noqa: BLE001 - 扫描失败时仅允许保留原已选实例或清空
                emulators = []
        available_by_lower: dict[str, str] = {}
        for item in emulators or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if key:
                available_by_lower.setdefault(key.lower(), key)
        canonical_keys = []
        seen_keys: set[str] = set()
        for item in raw_keys:
            if not isinstance(item, str):
                raise ProjectControlError("模拟器实例键必须是字符串")
            key = item.strip()
            if not key:
                raise ProjectControlError("模拟器实例键不能为空")
            lowered = key.lower()
            if lowered in seen_keys:
                continue
            if lowered in available_by_lower:
                canonical_keys.append(available_by_lower[lowered])
                seen_keys.add(lowered)
            elif lowered in existing_by_lower:
                # 本次扫描不到、但之前已经选过的实例：允许原样保留，避免刷新抖动时被悄悄清掉。
                canonical_keys.append(existing_by_lower[lowered])
                seen_keys.add(lowered)
            else:
                raise ProjectControlError(f"模拟器实例不存在或未被 OK 管家识别：{key}")
    if exclusive and desktop_changed and desktop_change is True and canonical_keys:
        raise ProjectControlError("该项目的 PC 端与模拟器实例在 OK 管家中只能二选一")

    if targets_supported and (desktop_changed or keys_changed):
        if keys_changed:
            script_state["SelectedEmulatorInstanceKeys"] = canonical_keys or []
        if exclusive:
            if desktop_changed and desktop_change is True:
                # OK-Manager 的 M9A/BAAH 桌面端沿用项目自己的连接，选桌面会清空模拟器选择。
                script_state["DesktopTargetEnabled"] = True
                script_state["SelectedEmulatorInstanceKeys"] = []
            elif keys_changed and canonical_keys:
                script_state["DesktopTargetEnabled"] = False
            elif desktop_changed:
                script_state["DesktopTargetEnabled"] = False
        elif desktop_changed:
            script_state["DesktopTargetEnabled"] = desktop_change

    if "queue_timeout_minutes" in changes:
        timeout = changes["queue_timeout_minutes"]
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not (0 <= timeout <= 1440):
            raise ProjectControlError("单项目超时必须是 0~1440 的整数分钟（0 表示不限）")
        # 旧版本写入 null 会回落到 60；显式保存整数让 0（不限）和自定义值生效。
        script_state["QueueTimeoutMinutes"] = timeout

    if "auto_update_before_queue" in changes:
        auto_update = changes["auto_update_before_queue"]
        if not isinstance(auto_update, bool):
            raise ProjectControlError("auto_update_before_queue 必须是布尔值")
        script_state["AutoUpdateBeforeQueue"] = auto_update

    _write_state_atomic(root, state)
    if emulators is None and targets_supported:
        try:
            emulators = scan_emulator_instances()
        except Exception:  # noqa: BLE001
            emulators = []
    return _project_view(root, project_id, script_state, manifest, locale, emulators=emulators or [])


def reorder_projects(root: Path, order: list[str]) -> list[str]:
    """按面板拖拽后的顺序写回 AddedProjectIds（未展示/缺失清单的项目保留在后面）。"""

    if not isinstance(order, list) or not all(isinstance(item, str) for item in order):
        raise ProjectControlError("order 必须是项目 ID 列表")
    if len(order) != len(set(order)):
        raise ProjectControlError("排序列表包含重复项目")
    state, scripts_state = _load_state_for_write(root)
    unknown = [item for item in order if item not in scripts_state]
    if unknown:
        raise ProjectControlError(f"排序列表包含未知项目：{', '.join(unknown)}")
    existing = state.get("AddedProjectIds")
    existing_order = [str(item) for item in existing] if isinstance(existing, list) else []
    remaining_existing = [item for item in existing_order if item not in order]
    remaining = [
        item for item in scripts_state if item not in order and item not in remaining_existing
    ]
    state["AddedProjectIds"] = [*order, *remaining_existing, *remaining]
    _write_state_atomic(root, state)
    return list(state["AddedProjectIds"])


__all__ = [
    "FORCED_CHILD_SESSION_BLOCKED_TASKS",
    "ProjectControlError",
    "child_session_guard_status",
    "default_queue_task",
    "enforce_child_session_blocks",
    "ensure_child_session_blocked_tasks",
    "list_project_modules",
    "load_project_instances",
    "load_project_tasks",
    "reorder_projects",
    "supports_instances",
    "update_project",
]
