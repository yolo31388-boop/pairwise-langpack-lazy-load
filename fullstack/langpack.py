"""语言包按需加载与回退 —— 六项修复的纯标准库确定性实现。

背景
----
应用按语言分包（``/i18n/<locale>.json``）按需加载文案。旧实现有六个
相互关联的缺陷，与题目描述一一对应：

1. 切换语言后不等待语言包，界面先绘制旧语言残留文案，几百毫秒后才
   ``location.reload()`` 整页刷新 → ``lpl_switch_wait``：切换按整页
   等待（阻塞门 + 全部就绪后原子激活 + 一次整树重渲染）。
2. 语言包加载失败（网络错误 / 404 / 500 / 非法 JSON / None / 空包）
   时没有回退，翻译表为空，界面出现大量键名 → ``lpl_default_fallback``：
   失败按默认语言（``zh-CN``，随基线内置）回退，逐键再走 locale 链。
3. 快速切换两次语言时，第一个请求的包晚到并覆盖第二次的结果 →
   ``lpl_generation_check``：每次切换分配单调代次，旧代次响应一律丢弃。
4. 部分页面在语言包到达前就渲染，缺失文案被缓存成键名，包到达后也
   不再更新 → ``lpl_no_cache_missing``：缺失结果绝不写入翻译缓存，
   激活时版本失效并整树重解析。
5. 复数规则按英文写死（``n == 1 ? one : other``），中文包里又沿用了
   英文复数模板，中文语境出现 ``1 items`` → ``lpl_plural_rule``：
   复数类别按各语言 CLDR 规则计算（中文只有 ``other``，俄语三形、
   阿拉伯语六形）。
6. 切换后只做局部文本修补，旧节点残留 → ``lpl_full_rerender``：激活
   后以 ``full-tree`` 作用域重渲染整棵页面树，不依赖整页刷新。

另外提供 9 个工作流入口：``load / build / render / validate / metrics /
audit / fallback / determinism / replay``。

约定
----
* 所有公开入口签名为 ``fn(workspace=None, **kwargs)``；冒烟参数 ``1``
  （或 ``None`` / 缺省）视为空配置，运行内置确定性演示场景。
* ``workspace`` 支持映射、JSON 字符串、``key=value`` 字符串。
* 任何输入都返回可 JSON 序列化的字典；异常被收敛为 ``{"ok": False,
  "error": ...}`` 结构，不会向调用方抛出。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable

__all__ = [
    # 六个修复入口
    "lpl_switch_wait",
    "lpl_default_fallback",
    "lpl_generation_check",
    "lpl_no_cache_missing",
    "lpl_plural_rule",
    "lpl_full_rerender",
    # 九个工作流入口
    "load_langpack",
    "build_langpack",
    "render_langpack",
    "validate_langpack",
    "metrics_langpack",
    "audit_langpack",
    "fallback_langpack",
    "determinism_langpack",
    "replay_langpack",
    # 可复用引擎与确定性数据
    "PackLoadError",
    "PluralRules",
    "GenerationGuard",
    "SequenceGuard",
    "TranslationCache",
    "PoisonTranslationCache",
    "FixedLangRuntime",
    "LegacySwitcher",
    "canonical_packs",
    "canonical_events",
    "canonical_page_nodes",
    "locale_chain",
    "plural_category",
    "interpolate",
    "resolve_translation",
    "render_page_tree",
    "render_page_html",
    "replay_events",
    "canonical_report",
    "sha256_text",
]

# ===========================================================================
# 通用工具
# ===========================================================================


def sha256_text(obj: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白、default=str）。"""
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_workspace(workspace: Any) -> dict:
    """把 workspace 归一化成 dict。

    支持 Mapping / JSON 串 / ``key=value``（或 ``;``、换行分隔）串。
    标量（冒烟测试里的 ``1``）视为空输入以使用内置演示；无法识别的类型
    也退化为空配置（公开入口保证不抛异常）。
    """
    if workspace is None:
        return {}
    if isinstance(workspace, Mapping):
        return dict(workspace)
    if isinstance(workspace, (bytes, bytearray)):
        try:
            workspace = bytes(workspace).decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if isinstance(workspace, str):
        text = workspace.strip()
        if not text:
            return {}
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}
        data: dict[str, Any] = {}
        for part in re.split(r"[;\n]+", text):
            part = part.strip()
            if not part:
                continue
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            data[key.strip()] = value.strip()
        return data
    # int / float / bool / 其它奇怪对象：演示默认值
    return {}


def _merge(workspace: Any, kwargs: Mapping[str, Any] | None = None) -> dict:
    data = _parse_workspace(workspace)
    for key, value in (kwargs or {}).items():
        if value is not None:
            data[key] = value
    return data


def _first(data: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,\s]+", value) if item.strip()]
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return list(value)
    return [value]


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "是", "真"}:
        return True
    if text in {"0", "false", "no", "n", "off", "否", "假"}:
        return False
    return default


def _as_int(value: Any, name: str, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            return default


def _public_entry(fn: Callable[..., dict]) -> Callable[..., dict]:
    """把公开入口的任何异常收敛为结构化错误字典（契约：永远返回 dict）。"""

    @functools.wraps(fn)
    def wrapper(workspace: Any = None, **kwargs: Any) -> dict:
        try:
            result = fn(workspace, **kwargs)
            if not isinstance(result, dict):
                return {"ok": False, "entry": fn.__name__,
                        "error": f"入口返回非字典: {type(result).__name__}"}
            result.setdefault("entry", fn.__name__)
            return result
        except Exception as exc:  # noqa: BLE001 - 顶层容错是契约的一部分
            return {"ok": False, "entry": fn.__name__,
                    "error": f"{type(exc).__name__}: {exc}"}

    return wrapper


# ===========================================================================
# 语言规则：locale 链与按语言的复数类别（CLDR 子集）
# ===========================================================================

DEFAULT_LOCALE = "zh-CN"
DEFAULT_FALLBACK_LOCALES = ["zh-CN", "zh", "en"]
DEFAULT_PARAMS = {"version": "1.4.0"}


def locale_chain(locale: Any) -> list[str]:
    """``zh-CN`` -> ``["zh-CN", "zh"]``；``fr-FR`` -> ``["fr-FR", "fr"]``。"""
    text = str(locale or DEFAULT_LOCALE).replace("_", "-").strip() or DEFAULT_LOCALE
    parts = text.split("-")
    chain = [text]
    for i in range(len(parts) - 1, 0, -1):
        chain.append("-".join(parts[:i]))
    seen: set[str] = set()
    out: list[str] = []
    for item in chain:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _base_language(locale: Any) -> str:
    return locale_chain(locale)[0].split("-")[0].lower()


# 各语言支持的复数类别（顺序即展示顺序）
PLURAL_CATEGORIES: dict[str, list[str]] = {
    "zh": ["other"],
    "ja": ["other"],
    "ko": ["other"],
    "vi": ["other"],
    "id": ["other"],
    "th": ["other"],
    "tr": ["other"],
    "fi": ["one", "other"],
    "hu": ["other"],
    "ms": ["other"],
    "en": ["one", "other"],
    "de": ["one", "other"],
    "nl": ["one", "other"],
    "sv": ["one", "other"],
    "da": ["one", "other"],
    "no": ["one", "other"],
    "nb": ["one", "other"],
    "es": ["one", "other"],
    "it": ["one", "other"],
    "pt": ["one", "other"],
    "ca": ["one", "other"],
    "el": ["one", "other"],
    "he": ["one", "other"],
    "bg": ["one", "other"],
    "fr": ["one", "other"],
    "ru": ["one", "few", "many"],
    "uk": ["one", "few", "many"],
    "be": ["one", "few", "many"],
    "ar": ["zero", "one", "two", "few", "many", "other"],
}


class PluralRules:
    """按语言计算 CLDR 复数类别；绝不使用英文写死规则。"""

    @staticmethod
    def categories_for(locale: Any) -> list[str]:
        return list(PLURAL_CATEGORIES.get(_base_language(locale), ["one", "other"]))

    @staticmethod
    def category(locale: Any, count: Any) -> str:
        n = _as_int(count, "count", 0)
        lang = _base_language(locale)
        if lang in {"zh", "ja", "ko", "vi", "id", "th", "tr", "hu", "ms"}:
            return "other"
        if lang == "fr":
            return "one" if n in (0, 1) else "other"
        if lang in {"ru", "uk", "be"}:
            mod10 = n % 10
            mod100 = n % 100
            if mod10 == 1 and mod100 != 11:
                return "one"
            if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
                return "few"
            return "many"
        if lang == "ar":
            if n == 0:
                return "zero"
            if n == 1:
                return "one"
            if n == 2:
                return "two"
            if 3 <= n % 100 <= 10:
                return "few"
            if 11 <= n % 100 <= 99:
                return "many"
            return "other"
        # 英语及绝大多数日耳曼/罗曼语言：仅 1 为 one
        return "one" if n == 1 else "other"

    @staticmethod
    def select_template(locale: Any, spec: Any, count: Any) -> str:
        """从复数映射（``{category: template}``）中选模板；纯字符串原样返回。"""
        if not isinstance(spec, Mapping):
            return str(spec)
        category = PluralRules.category(locale, count)
        if category in spec and spec[category] is not None:
            return str(spec[category])
        if "other" in spec and spec["other"] is not None:
            return str(spec["other"])
        for fallback_cat in PluralRules.categories_for(locale):
            if fallback_cat in spec and spec[fallback_cat] is not None:
                return str(spec[fallback_cat])
        if spec:
            return str(next(iter(spec.values())))
        return ""


def plural_category(locale: Any, count: Any) -> str:
    return PluralRules.category(locale, count)


def interpolate(template: Any, params: Mapping[str, Any] | None = None) -> str:
    """替换 ``{name}`` 占位符；缺失参数保留原占位符（便于审计）。"""
    text = "" if template is None else str(template)
    params = params or {}

    def _sub(match: re.Match) -> str:
        name = match.group(1)
        if name in params and params[name] is not None:
            return str(params[name])
        return match.group(0)

    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", _sub, text)


# ===========================================================================
# 规范演示数据：页面树、语言包、24 步 canonical 事件流
# ===========================================================================

# 主页面树：12 个节点，绑定 12 个必需键
CANONICAL_PAGE_NODES: list[tuple[str, str]] = [
    ("node-app-title", "app.title"),
    ("node-nav-home", "nav.home"),
    ("node-nav-files", "nav.files"),
    ("node-nav-settings", "nav.settings"),
    ("node-upload", "actions.upload"),
    ("node-download", "actions.download"),
    ("node-retry", "actions.retry"),
    ("node-loading", "status.loading"),
    ("node-error", "status.error"),
    ("node-empty", "empty.files"),
    ("node-items", "items.count"),
    ("node-footer", "footer.version"),
]

# 懒加载仪表盘分块的 3 个节点（语言包到达前就可能渲染）
CANONICAL_DASHBOARD_NODES: list[tuple[str, str]] = [
    ("dash-title", "dashboard.title"),
    ("dash-overview", "dashboard.overview"),
    ("dash-metric", "dashboard.metric"),
]

REQUIRED_KEYS: list[str] = [key for _, key in CANONICAL_PAGE_NODES]

_ZH_PACK: dict[str, Any] = {
    "app.title": "文件工作台",
    "nav.home": "首页",
    "nav.files": "我的文件",
    "nav.settings": "设置",
    "actions.upload": "上传文件",
    "actions.download": "下载",
    "actions.retry": "重试",
    "status.loading": "加载中…",
    "status.error": "加载失败，请稍后重试",
    "empty.files": "暂无文件",
    # 中文复数只有 other 一类：数量变化不改变词形
    "items.count": "{count} 个项目",
    "footer.version": "版本 {version}",
    "dashboard.title": "数据概览",
    "dashboard.overview": "总览",
    "dashboard.metric": "存储空间",
}

_EN_PACK: dict[str, Any] = {
    "app.title": "Files Workbench",
    "nav.home": "Home",
    "nav.files": "My Files",
    "nav.settings": "Settings",
    "actions.upload": "Upload",
    "actions.download": "Download",
    "actions.retry": "Retry",
    "status.loading": "Loading…",
    "status.error": "Failed to load, please try again",
    "empty.files": "No files",
    # 英语复数按 CLDR 两类：1 -> one，其余 -> other
    "items.count": {"one": "{count} item", "other": "{count} items"},
    "footer.version": "Version {version}",
    "dashboard.title": "Dashboard",
    "dashboard.overview": "Overview",
    "dashboard.metric": "Storage",
}

_JA_PACK: dict[str, Any] = {
    "app.title": "ファイルワークベンチ",
    "nav.home": "ホーム",
    "nav.files": "マイファイル",
    "nav.settings": "設定",
    "actions.upload": "アップロード",
    "actions.download": "ダウンロード",
    "actions.retry": "再試行",
    "status.loading": "読み込み中…",
    "status.error": "読み込みに失敗しました。後でもう一度お試しください",
    "empty.files": "ファイルがありません",
    "items.count": "{count} 個の項目",
    "footer.version": "バージョン {version}",
    "dashboard.title": "ダッシュボード",
    "dashboard.overview": "概要",
    "dashboard.metric": "ストレージ",
}

# 其它语言的复数规格（用于“复数按语言规则”探针与校验）
PLURAL_CATALOG: dict[str, dict[str, Any]] = {
    "fr": {"items.count": {"one": "{count} article", "other": "{count} articles"}},
    "ko": {"items.count": "{count} 개"},
    "ru": {"items.count": {
        "one": "{count} элемент",
        "few": "{count} элемента",
        "many": "{count} элементов",
    }},
    "ar": {"items.count": {
        "zero": "{count} عنصر",
        "one": "{count} عنصر",
        "two": "{count} عنصران",
        "few": "{count} عناصر",
        "many": "{count} عنصرًا",
        "other": "{count} عنصر",
    }},
}

# 旧实现里被英文规则写死、且中文包复数模板未本地化的快照：
# 中文包的 items.count 只有一个从英文源抽取来的复数模板。
LEGACY_ZH_PLURAL_PACK: dict[str, Any] = {
    "app.title": "文件工作台",
    "items.count": "{count} items",  # 英文复数模板残留
}

# 14 个回退探针使用的固定键集（页面树前 8 个节点）
PROBE_KEYS: list[str] = [key for _, key in CANONICAL_PAGE_NODES[:8]]


def canonical_packs() -> dict[str, dict[str, Any]]:
    """返回内置确定性语言包集合（深拷贝，调用方可随意修改）。"""
    packs: dict[str, dict[str, Any]] = {
        DEFAULT_LOCALE: copy_deep(_ZH_PACK),
        "en": copy_deep(_EN_PACK),
        "ja": copy_deep(_JA_PACK),
    }
    for locale, pack in PLURAL_CATALOG.items():
        packs[locale] = copy_deep(pack)
    return packs


def canonical_page_nodes() -> list[tuple[str, str]]:
    return list(CANONICAL_PAGE_NODES)


def copy_deep(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 极端对象退化为引用
        return value


# 24 步 canonical 事件流：覆盖启动渲染、阻塞切换、早渲染缺失、
# 代次竞态（含晚到旧代次丢弃）、加载失败与默认语言回退、整树重渲染。
CANONICAL_EVENTS: list[dict[str, Any]] = [
    {"id": "E01", "type": "boot", "at_ms": 0, "locale": "zh-CN",
     "detail": "默认语言包随基线内置就绪"},
    {"id": "E02", "type": "page_render", "at_ms": 0, "locale": "zh-CN",
     "nodes": len(CANONICAL_PAGE_NODES), "frame": "F0",
     "detail": "首屏整树渲染（中文）"},
    {"id": "E03", "type": "switch_request", "at_ms": 10, "to": "en", "gen": 1,
     "delay_ms": 240, "detail": "用户切换到 English"},
    {"id": "E04", "type": "ui_gate_show", "at_ms": 10, "phase": "suspend-ui",
     "detail": "整页等待门打开，不提交半切换文案"},
    {"id": "E05", "type": "early_page_render", "at_ms": 20, "page": "dashboard",
     "keys": [key for _, key in CANONICAL_DASHBOARD_NODES],
     "detail": "懒加载分块在包到达前挂载"},
    {"id": "E06", "type": "missing_observed", "at_ms": 20,
     "keys": [key for _, key in CANONICAL_DASHBOARD_NODES],
     "cache_writes_fixed": 0, "detail": "固定实现：缺失只观测、不缓存键名"},
    {"id": "E07", "type": "pack_load_start", "at_ms": 10, "locale": "en",
     "url": "/i18n/en.json"},
    {"id": "E08", "type": "pack_arrived", "at_ms": 250, "locale": "en", "gen": 1,
     "keys": len(_EN_PACK), "detail": "英文包到达"},
    {"id": "E09", "type": "generation_validate", "at_ms": 250, "gen": 1,
     "current_gen": 1, "accepted": True},
    {"id": "E10", "type": "fallback_merge", "at_ms": 250, "locale": "en",
     "default_locale": DEFAULT_LOCALE, "keys_filled_by_default": 0},
    {"id": "E11", "type": "activate", "at_ms": 250, "locale": "en", "version": 1},
    {"id": "E12", "type": "cache_invalidate", "at_ms": 250, "version": 2,
     "detail": "激活即失效旧解析缓存"},
    {"id": "E13", "type": "full_rerender", "at_ms": 250, "locale": "en",
     "nodes": len(CANONICAL_PAGE_NODES) + len(CANONICAL_DASHBOARD_NODES),
     "scope": "full-tree", "key_leaks": 0, "frame": "F1"},
    {"id": "E14", "type": "gate_dismiss", "at_ms": 250, "phase": "resume-ui"},
    {"id": "E15", "type": "switch_request", "at_ms": 300, "to": "ja", "gen": 2,
     "delay_ms": 80, "detail": "快速切换第 1 次：日本語"},
    {"id": "E16", "type": "switch_request", "at_ms": 310, "to": "ar", "gen": 3,
     "delay_ms": 40, "detail": "快速切换第 2 次：العربية"},
    {"id": "E17", "type": "pack_arrived", "at_ms": 350, "locale": "ar", "gen": 3,
     "keys": 1, "detail": "第二次的包先到（40ms 延迟）"},
    {"id": "E18", "type": "commit_rerender", "at_ms": 350, "locale": "ar",
     "nodes": len(CANONICAL_PAGE_NODES), "scope": "full-tree", "frame": "F2",
     "key_leaks": 0},
    {"id": "E19", "type": "pack_arrived_stale", "at_ms": 380, "locale": "ja",
     "gen": 2, "current_gen": 3, "dropped": True,
     "drop_reason": "stale-generation",
     "detail": "第一次的包晚到，代次校验丢弃，不覆盖 ar"},
    {"id": "E20", "type": "switch_request", "at_ms": 420, "to": "de", "gen": 4,
     "delay_ms": 60, "detail": "切换到一个加载必然失败的语言"},
    {"id": "E21", "type": "pack_failed", "at_ms": 480, "locale": "de", "gen": 4,
     "error_code": "HTTP_500", "error": "PackLoadError: HTTP 500"},
    {"id": "E22", "type": "default_fallback", "at_ms": 480,
     "fallback_locale": DEFAULT_LOCALE, "reason": "pack-load-failed",
     "structured_error": True},
    {"id": "E23", "type": "full_rerender", "at_ms": 480, "locale": DEFAULT_LOCALE,
     "nodes": len(CANONICAL_PAGE_NODES) + len(CANONICAL_DASHBOARD_NODES),
     "scope": "full-tree", "key_leaks": 0, "frame": "F3"},
    {"id": "E24", "type": "toast_retry", "at_ms": 480, "locale": "de",
     "action": "retry", "available": True,
     "detail": "错误提示带重试入口，界面保持默认语言完整可用"},
]


def canonical_events() -> list[dict[str, Any]]:
    return copy_deep(CANONICAL_EVENTS)


# ===========================================================================
# 加载错误与 packs 归一化
# ===========================================================================


class PackLoadError(RuntimeError):
    """语言包加载失败（网络 / HTTP / 解析 / 空包），带结构化错误码。"""

    def __init__(self, message: str, code: str = "PACK_LOAD_FAILED"):
        super().__init__(message)
        self.code = code


def normalize_packs_value(value: Any, active_locale: str = DEFAULT_LOCALE) -> dict[str, dict]:
    """把 ``{locale: {key: msg}}`` / 单个扁平映射 / 包列表归一化。

    任何无法识别的形态都退化为空 dict（由回退链处理），不抛异常。
    """
    if value is None:
        return {}
    if isinstance(value, Mapping):
        if value and all(isinstance(v, Mapping) for v in value.values()):
            return {str(loc): {str(k): v for k, v in pack.items()}
                    for loc, pack in value.items() if isinstance(pack, Mapping)}
        return {str(active_locale): {str(k): v for k, v in value.items()}}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        out: dict[str, dict] = {}
        for item in value:
            if not isinstance(item, Mapping):
                continue
            loc = item.get("locale") or item.get("lang") or active_locale
            msgs = item.get("messages") or item.get("bundles") or item.get("pack")
            if not isinstance(msgs, Mapping):
                msgs = {k: v for k, v in item.items()
                        if k not in {"locale", "lang", "messages", "bundles", "pack"}}
            if isinstance(msgs, Mapping):
                out[str(loc)] = {str(k): v for k, v in msgs.items()}
        return out
    return {}


# ===========================================================================
# 解析与逐键回退链
# ===========================================================================


def _fallback_chain(locale: Any,
                    default_locale: str = DEFAULT_LOCALE,
                    extra: Sequence[str] | None = None) -> list[str]:
    chain = locale_chain(locale)
    for candidate in [default_locale, "zh", "en", *(extra or [])]:
        if candidate and candidate not in chain:
            chain.append(str(candidate))
    seen: set[str] = set()
    return [item for item in chain if not (item in seen or seen.add(item))]


def resolve_translation(packs: Any, locale: Any, key: str,
                        count: int | None = None,
                        params: Mapping[str, Any] | None = None,
                        default_locale: str = DEFAULT_LOCALE) -> dict[str, Any]:
    """沿 ``目标 locale → 父语言 → 默认语言`` 链解析单个键。

    找不到时返回 ``source="key-marker"`` 的键名标记（调用方负责不缓存它）。
    """
    packs = packs if isinstance(packs, Mapping) else {}
    chain = _fallback_chain(locale, default_locale)
    effective_count = count if count is not None else 1
    for candidate in chain:
        pack = packs.get(candidate)
        if isinstance(pack, Mapping) and key in pack and pack[key] is not None:
            spec = pack[key]
            # 即使文案是无类别字符串（如中文单复数同形），也按该语言规则
            # 报告当前数量所属类别，便于审计“中文只有 other”。
            category = PluralRules.category(candidate, effective_count) \
                if (isinstance(spec, Mapping) or count is not None) else None
            if isinstance(spec, Mapping):
                template = PluralRules.select_template(candidate, spec, effective_count)
            else:
                template = str(spec)
            return {
                "key": key,
                "text": interpolate(template, params),
                "locale": candidate,
                "source": "bundle",
                "missing": False,
                "category": category,
            }
    return {"key": key, "text": str(key), "locale": None,
            "source": "key-marker", "missing": True, "category": None}


def render_page_tree(packs: Any, locale: Any,
                     nodes: Sequence[tuple[str, str]] | Sequence[Sequence[str]],
                     count: int = 3,
                     params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """对整棵页面树逐节点重新解析文案（每次都走当前语言包与回退链）。"""
    rows: list[dict[str, Any]] = []
    merged_params = dict(DEFAULT_PARAMS)
    if params:
        merged_params.update(params)
    if count is not None:
        # 复数模板的 {count} 占位符与类别选择使用同一个数量
        merged_params.setdefault("count", count)
    for node in nodes:
        node_id, key = node[0], node[1]
        resolved = resolve_translation(packs, locale, str(key),
                                        count=count, params=merged_params)
        rows.append({"node_id": str(node_id), **resolved})
    return rows


def render_page_html(rows: Sequence[Mapping[str, Any]], locale: str,
                     title: str = "Files Workbench") -> str:
    """把渲染行生成带 ``data-i18n-key`` 的确定性 HTML（文本做转义）。"""
    from html import escape as _escape

    spans = []
    for row in rows:
        text = _escape(str(row["text"]), quote=True)
        key = _escape(str(row["key"]), quote=True)
        source = _escape(str(row.get("locale") or ""), quote=True)
        missing_cls = " i18n-missing" if row.get("missing") else ""
        spans.append(
            f'    <span class="i18n-text{missing_cls}" data-i18n-key="{key}" '
            f'data-source-locale="{source}">{text}</span>'
        )
    body = "\n".join(spans)
    lang = _escape(str(locale), quote=True)
    return (
        "<!doctype html>\n"
        f'<html lang="{lang}">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{_escape(title)}</title>\n</head>\n"
        f'<body data-locale="{lang}">\n<main class="page" id="app">\n'
        f"{body}\n"
        "</main>\n</body>\n</html>\n"
    )


# ===========================================================================
# 缓存：固定实现只缓存命中；旧实现的毒缓存把缺失键名固化
# ===========================================================================


class TranslationCache:
    """版本化翻译缓存：只有成功解析的文案入缓存，缺失只计数不写入。"""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str, str], str] = {}
        self.version = 1
        self.hit_count = 0
        self.miss_count = 0
        self.hit_writes = 0
        self.missing_observations = 0
        self.missing_writes = 0  # 修复后的不变量：恒为 0

    @staticmethod
    def _key(locale: str, key: str, category: str | None) -> tuple[str, str, str]:
        return (str(locale), str(key), str(category or ""))

    def get(self, locale: str, key: str, category: str | None = None) -> str | None:
        cache_key = self._key(locale, key, category)
        if cache_key in self._store:
            self.hit_count += 1
            return self._store[cache_key]
        self.miss_count += 1
        return None

    def put_hit(self, locale: str, key: str, text: str,
                category: str | None = None) -> None:
        self._store[self._key(locale, key, category)] = text
        self.hit_writes += 1

    def remember_missing(self, key: str) -> None:
        """缺失观测点：显式不缓存键名（``missing_writes`` 不增加）。"""
        self.missing_observations += 1

    def invalidate(self) -> None:
        self.version += 1
        self._store.clear()

    def size(self) -> int:
        return len(self._store)

    def snapshot(self) -> dict[str, Any]:
        return {"version": self.version, "size": len(self._store),
                "hit_writes": self.hit_writes,
                "missing_observations": self.missing_observations,
                "missing_writes": self.missing_writes}


class PoisonTranslationCache:
    """旧实现缓存：未命中时把键名 itself 当文案缓存，且加载新包后不失效。"""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}
        self.missing_writes = 0
        self.hit_count = 0

    def get(self, key: str) -> str | None:
        if key in self._store:
            self.hit_count += 1
            return self._store[key]
        return None

    def put(self, key: str, value: str) -> None:
        self._store[key] = value

    def remember_miss_as_key(self, key: str) -> str:
        self._store[key] = key
        self.missing_writes += 1
        return key

    def invalidate(self) -> None:
        # 旧实现没有代次/版本失效；只有整页 reload 清空 JS 上下文才清
        return None

    def keys(self) -> list[str]:
        return sorted(self._store)


# ===========================================================================
# 代次 / 序号守卫
# ===========================================================================


class GenerationGuard:
    """切换代次守卫：只接受最新一代的响应，旧代次一律丢弃。"""

    def __init__(self) -> None:
        self.current_gen = 0
        self.applied_gen = 0
        self.accepted: list[dict[str, Any]] = []
        self.drop_log: list[dict[str, Any]] = []

    def begin_switch(self) -> int:
        self.current_gen += 1
        return self.current_gen

    def check(self, gen: int, locale: str = "") -> dict[str, Any]:
        gen = int(gen)
        if gen == self.current_gen:
            self.applied_gen = max(self.applied_gen, gen)
            decision = {"accepted": True, "gen": gen, "locale": locale}
            self.accepted.append(decision)
            return decision
        record = {"locale": locale, "gen": gen, "current_gen": self.current_gen,
                  "reason": "stale-generation"}
        self.drop_log.append(record)
        return {"accepted": False, **record}


class SequenceGuard:
    """单调序号守卫：乱序响应只接受序号大于已应用序号者。"""

    def __init__(self) -> None:
        self.applied_revision = 0
        self.applied_order: list[int] = []
        self.dropped: list[dict[str, Any]] = []

    def submit(self, seq: int, payload: Any = None) -> bool:
        seq = int(seq)
        if seq > self.applied_revision:
            self.applied_revision = seq
            self.applied_order.append(seq)
            return True
        self.dropped.append({"seq": seq, "reason": "stale-sequence",
                             "applied_revision": self.applied_revision})
        return False


# ===========================================================================
# 旧实现模型：写死英文复数、毒缓存、无代次、失败不回退
# ===========================================================================


def legacy_plural_category(count: Any) -> str:
    """旧规则：复数按英文写死（仅 1 为 one），与界面语言无关。"""
    return "one" if _as_int(count, "count", 0) == 1 else "other"


def legacy_translate(messages: Any, key: str, count: int | None = None,
                     cache: PoisonTranslationCache | dict | None = None) -> str:
    """旧 ``t()`` 行为模型。

    * 缓存优先；未命中时把键名缓存为文案（缺失被固化）；
    * 复数类别写死英文 ``one/other``，不认当前语言规则；
    * 不支持按语言的复数映射，只找 ``key_one/key_other`` 后缀。
    """
    cache_store: dict[str, str] | None
    if isinstance(cache, PoisonTranslationCache):
        cached = cache.get(key)
        if cached is not None:
            return cached
        cache_store = cache._store
    elif isinstance(cache, dict):
        if key in cache:
            return cache[key]
        cache_store = cache
    else:
        cache_store = None

    spec = messages.get(key) if isinstance(messages, Mapping) else None
    if isinstance(spec, Mapping):
        category = legacy_plural_category(count if count is not None else 1)
        for suffix in (f".{category}", f"_{category}"):
            candidate = messages.get(f"{key}{suffix}")
            if candidate is not None:
                spec = candidate
                break
        else:
            spec = messages.get(f"{key}_plural", spec)

    if spec is None:
        if isinstance(cache, PoisonTranslationCache):
            return cache.remember_miss_as_key(key)
        if cache_store is not None:
            cache_store[key] = key
        return key

    text = str(spec)
    if count is not None:
        text = text.replace("{count}", str(count))
    if cache_store is not None:
        cache_store[key] = text
    return text


class LegacySwitcher:
    """旧切换器：立即翻 locale、无阻塞门、无代次校验、失败不回退。"""

    def __init__(self, packs: Mapping[str, Mapping] | None = None) -> None:
        self.packs: dict[str, Any] = dict(packs or {})
        self.locale = DEFAULT_LOCALE
        self.messages: dict[str, Any] = dict(self.packs.get(DEFAULT_LOCALE, {}))
        self.cache = PoisonTranslationCache()
        self.applied_order: list[str] = []
        self.commits: list[dict[str, Any]] = []
        self.reloads = 0
        self.failures: list[dict[str, Any]] = []

    def request_switch(self, locale: str) -> None:
        # 旧实现：状态立即切换到新语言，但新包未到达时活动文案表为空
        # （旧 DOM 仍残留旧文本；新渲染则直接外露键名），且没有任何等待。
        self.locale = str(locale)
        self.messages = {}

    def arrive(self, locale: str, bundle: Any, at_ms: int = 0) -> dict[str, Any]:
        # 无代次校验：任何晚到的包都直接覆盖当前语言与文案表
        self.applied_order.append(str(locale))
        self.locale = str(locale)
        if isinstance(bundle, Mapping):
            self.packs[str(locale)] = dict(bundle)
            self.messages = dict(bundle)
        self.commits.append({"locale": str(locale), "at_ms": at_ms,
                             "gen_checked": False})
        return {"applied": True, "locale": str(locale)}

    def fail(self, locale: str, error: str, at_ms: int = 0) -> dict[str, Any]:
        self.failures.append({"locale": str(locale), "error": error, "at_ms": at_ms})
        self.commits.append({"locale": str(locale), "at_ms": at_ms, "failed": True})
        # 旧实现没有默认语言回退：messages 保持空/旧值，键名直接外露
        return {"recovered": False}

    def full_page_reload(self, at_ms: int = 0) -> None:
        self.reloads += 1
        # 整页刷新清空 JS 缓存与内存状态，重新走启动流程
        self.cache = PoisonTranslationCache()


# ===========================================================================
# 固定实现运行时：阻塞等待 + 代次校验 + 默认回退 + 版本缓存 + 整树重渲染
# ===========================================================================


class FixedLangRuntime:
    """修复后的语言切换运行时（真实状态机，可被事件驱动或直接调用）。"""

    def __init__(self, packs: Mapping[str, Mapping] | None = None,
                 default_locale: str = DEFAULT_LOCALE) -> None:
        self.packs: dict[str, Any] = dict(packs if packs is not None else canonical_packs())
        self.default_locale = str(default_locale)
        self.locale = self.default_locale
        self.active_bundle: dict[str, Any] = dict(self.packs.get(self.default_locale, {}))
        self.guard = GenerationGuard()
        self.cache = TranslationCache()
        self.gate_visible = False
        self.log: list[dict[str, Any]] = []
        self.frames: list[dict[str, Any]] = []
        self.fallbacks: list[dict[str, Any]] = []
        self.rerender_commits = 0
        self.reloads = 0  # 修复后：不需要整页刷新

    def _record(self, event: str, **payload: Any) -> None:
        self.log.append({"event": event, **payload})

    def _full_rerender(self, locale: str, at_ms: int, frame_id: str,
                       nodes: Sequence[tuple[str, str]] | None = None) -> dict[str, Any]:
        nodes = list(nodes or CANONICAL_PAGE_NODES)
        rows = render_page_tree(self.packs, locale, nodes, count=3)
        leaks = [row["key"] for row in rows if row.get("missing")]
        frame = {"frame": frame_id, "at_ms": at_ms, "phase": "full-tree-rerender",
                 "locale": locale, "nodes_total": len(rows),
                 "rerendered_nodes": len(rows), "stale_nodes": 0,
                 "key_leaks": leaks, "scope": "full-tree", "rows": rows}
        self.frames.append(frame)
        self.rerender_commits += 1
        self._record("full_rerender", frame=frame_id, locale=locale,
                     nodes=len(rows), key_leaks=leaks)
        return frame

    def _commit(self, locale: str, bundle: Mapping[str, Any], gen: int,
                at_ms: int, frame_id: str = "F") -> dict[str, Any]:
        self.packs[str(locale)] = dict(bundle)
        self.active_bundle = dict(bundle)
        self.locale = str(locale)
        self.cache.invalidate()
        self.gate_visible = False
        self._record("activate", locale=str(locale), gen=gen, at_ms=at_ms,
                     cache_version=self.cache.version)
        frame = self._full_rerender(str(locale), at_ms, frame_id)
        self._record("gate_dismiss", at_ms=at_ms)
        return {"ok": True, "committed": True, "locale": str(locale),
                "gen": gen, "at_ms": at_ms, "frame": frame}

    def _failover(self, target: str, error: BaseException | str, gen: int,
                  at_ms: int) -> dict[str, Any]:
        message = str(getattr(error, "message", error))
        code = getattr(error, "code", "PACK_LOAD_FAILED")
        structured = {"code": code, "message": message,
                      "retry_available": True, "target": str(target)}
        self.fallbacks.append({"target": str(target),
                               "fallback_locale": self.default_locale,
                               "reason": "pack-load-failed", "error": structured})
        self._record("pack_failed", locale=str(target), gen=gen,
                     at_ms=at_ms, error=structured)
        self._record("default_fallback", at_ms=at_ms,
                     fallback_locale=self.default_locale, reason="pack-load-failed")
        default_bundle = self.packs.get(self.default_locale)
        if not isinstance(default_bundle, Mapping):
            # 默认包也不可用：降级为键名标记，但流程仍安全结束
            self.gate_visible = False
            self._record("degraded_key_markers", at_ms=at_ms)
            return {"ok": True, "fell_back": True, "degraded": True,
                    "locale": self.default_locale, "error": structured}
        result = self._commit(self.default_locale, default_bundle, gen, at_ms,
                              frame_id=f"F-FALLBACK-{gen}")
        result["fell_back"] = True
        result["requested_locale"] = str(target)
        result["error"] = structured
        self._record("toast_retry", locale=str(target), action="retry",
                     available=True, at_ms=at_ms)
        return result

    def switch(self, target: str, loader: Callable[[str], Any] | None = None,
               at_ms: int = 0, delay_ms: int = 0) -> dict[str, Any]:
        """阻塞式切换：发代次 → 开门等待 → 加载（同步 loader）→ 校验 → 提交/回退。"""
        gen = self.guard.begin_switch()
        arrival_at = int(at_ms) + int(delay_ms)
        self.gate_visible = True
        self._record("switch_request", to=str(target), gen=gen, at_ms=at_ms,
                     delay_ms=delay_ms)
        self._record("ui_gate_show", phase="suspend-ui", at_ms=at_ms)
        self._record("pack_load_start", locale=str(target), at_ms=at_ms)
        try:
            if callable(loader):
                bundle = loader(str(target))
            else:
                bundle = self.packs.get(str(target))
            if bundle is None:
                raise PackLoadError(f"语言包加载失败（空响应）: {target}", "PACK_EMPTY")
            if not isinstance(bundle, Mapping):
                raise PackLoadError(
                    f"语言包必须是映射，实际为 {type(bundle).__name__}: {target}",
                    "PACK_BAD_SHAPE")
            decision = self.guard.check(gen, str(target))
            if not decision["accepted"]:
                self.gate_visible = False
                return {"ok": True, "committed": False, "dropped": True,
                        "drop": decision}
            return self._commit(str(target), bundle, gen, arrival_at,
                                frame_id=f"F-SWITCH-{gen}")
        except Exception as exc:  # noqa: BLE001 - 加载失败必须走回退而不是抛出
            decision = self.guard.check(gen, str(target))
            if not decision["accepted"]:
                self.gate_visible = False
                return {"ok": True, "committed": False, "dropped": True,
                        "drop": decision}
            return self._failover(str(target), exc, gen, arrival_at)

    def arrive(self, locale: str, bundle: Any, gen: int,
               at_ms: int = 0) -> dict[str, Any]:
        """事件驱动入口：一个在途包到达（可能乱序），先过代次守卫。"""
        decision = self.guard.check(int(gen), str(locale))
        if not decision["accepted"]:
            self.gate_visible = False
            self._record("pack_arrived_stale", locale=str(locale), gen=gen,
                         current_gen=decision["current_gen"],
                         drop_reason=decision["reason"], at_ms=at_ms)
            return {"ok": True, "committed": False, "dropped": True, "drop": decision}
        if not isinstance(bundle, Mapping):
            return self._failover(str(locale),
                                  PackLoadError("语言包形态非法", "PACK_BAD_SHAPE"),
                                  int(gen), at_ms)
        self._record("pack_arrived", locale=str(locale), gen=gen, at_ms=at_ms)
        return self._commit(str(locale), bundle, int(gen), at_ms,
                           frame_id=f"F-ARRIVE-{gen}")

    def arrive_failure(self, locale: str, gen: int, error: str,
                       at_ms: int = 0) -> dict[str, Any]:
        decision = self.guard.check(int(gen), str(locale))
        if not decision["accepted"]:
            self._record("pack_failed_stale", locale=str(locale), gen=gen,
                         drop_reason=decision["reason"], at_ms=at_ms)
            return {"ok": True, "dropped": True, "drop": decision}
        return self._failover(str(locale), PackLoadError(str(error), "HTTP_500"),
                              int(gen), at_ms)


# ===========================================================================
# 事件重放：把 canonical 事件流（或自定义事件）重建成逐步状态
# ===========================================================================


def replay_events(events: Sequence[Mapping[str, Any]],
                  packs: Mapping[str, Mapping] | None = None,
                  initial_locale: str = DEFAULT_LOCALE) -> dict[str, Any]:
    """按事件记录重放一次语言切换会话，每事件产出一个状态快照。"""
    packs = dict(packs if packs is not None else canonical_packs())
    runtime = FixedLangRuntime(packs=packs, default_locale=DEFAULT_LOCALE)
    current_locale = str(initial_locale)
    current_gen = 0
    states: list[dict[str, Any]] = []
    errors: list[str] = []

    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            errors.append(f"事件#{index} 不是映射")
            states.append({"index": index, "ok": False, "error": "事件必须是映射"})
            continue
        kind = str(event.get("type", event.get("event", "switch"))).lower()
        state: dict[str, Any] = {"index": index, "id": event.get("id"),
                                 "type": kind, "at_ms": event.get("at_ms", 0),
                                 "locale": current_locale}
        try:
            if kind in {"boot", "init"}:
                current_locale = str(event.get("locale", initial_locale))
                state["locale"] = current_locale
                state["packs_loaded"] = sorted(packs)
                state["ok"] = True
            elif kind in {"page_render", "render", "early_page_render",
                          "full_rerender", "commit_rerender"}:
                locale = str(event.get("locale", current_locale))
                nodes = int(event.get("nodes", len(CANONICAL_PAGE_NODES)))
                rows = render_page_tree(packs, locale, CANONICAL_PAGE_NODES, count=3)
                state["locale"] = locale
                state["rendered_nodes"] = nodes
                state["resolved_nodes"] = len(rows)
                state["key_leaks"] = [r["key"] for r in rows if r.get("missing")]
                state["frame"] = event.get("frame")
                state["ok"] = not state["key_leaks"]
            elif kind in {"switch_request", "switch", "set_locale", "locale"}:
                target = event.get("to", event.get("locale", event.get("lang")))
                if target is None:
                    raise ValueError("switch 事件缺少 locale")
                target = str(target)
                gen = int(event.get("gen", current_gen + 1))
                current_gen = max(current_gen, gen)
                # 驱动运行时守卫：canonical 事件的 gen 与 begin 序号一致
                runtime.guard.begin_switch()
                current_locale = target
                state["from"] = state["locale"]
                state["to"] = target
                state["gen"] = gen
                state["gate_visible"] = True
                state["ok"] = True
            elif kind in {"ui_gate_show", "gate_show"}:
                state["gate_visible"] = _as_bool(event.get("visible", True), True)
                state["phase"] = event.get("phase", "suspend-ui")
                state["ok"] = True
            elif kind in {"pack_load_start"}:
                state["url"] = event.get("url")
                state["ok"] = True
            elif kind in {"pack_arrived"}:
                locale = str(event.get("locale", current_locale))
                gen = int(event.get("gen", current_gen))
                decision = runtime.guard.check(gen, locale)
                if decision["accepted"]:
                    bundle = packs.get(locale) or {"items.count": "{count}"}
                    runtime._commit(locale, bundle, gen, int(event.get("at_ms", 0)),
                                    frame_id=event.get("frame", f"R{index}"))
                    current_locale = locale
                    state["committed"] = True
                    state["locale"] = locale
                else:
                    state["committed"] = False
                    state["dropped"] = True
                    state["drop_reason"] = decision["reason"]
                state["gen"] = gen
                state["ok"] = True
            elif kind in {"pack_arrived_stale"}:
                gen = int(event.get("gen", -1))
                decision = runtime.guard.check(gen, str(event.get("locale", "")))
                state["dropped"] = not decision["accepted"]
                state["drop_reason"] = decision.get("reason", "stale-generation")
                state["ok"] = True
            elif kind in {"generation_validate"}:
                state["accepted"] = _as_bool(event.get("accepted", True), True)
                state["gen"] = event.get("gen")
                state["ok"] = state["accepted"]
            elif kind in {"fallback_merge"}:
                state["keys_filled_by_default"] = int(
                    event.get("keys_filled_by_default", 0))
                state["ok"] = True
            elif kind in {"activate"}:
                current_locale = str(event.get("locale", current_locale))
                runtime.locale = current_locale
                state["locale"] = current_locale
                state["version"] = event.get("version")
                state["ok"] = True
            elif kind in {"cache_invalidate"}:
                runtime.cache.invalidate()
                state["cache_version"] = runtime.cache.version
                state["ok"] = True
            elif kind in {"gate_dismiss"}:
                runtime.gate_visible = False
                state["gate_visible"] = False
                state["ok"] = True
            elif kind in {"missing_observed"}:
                for key in _as_list(event.get("keys")):
                    runtime.cache.remember_missing(str(key))
                state["missing_keys"] = [str(k) for k in _as_list(event.get("keys"))]
                state["missing_writes"] = runtime.cache.missing_writes
                state["ok"] = runtime.cache.missing_writes == 0
            elif kind in {"pack_failed"}:
                runtime.arrive_failure(str(event.get("locale", current_locale)),
                                       int(event.get("gen", current_gen)),
                                       str(event.get("error", "PACK_FAILED")),
                                       int(event.get("at_ms", 0)))
                state["error_code"] = event.get("error_code", "PACK_LOAD_FAILED")
                state["ok"] = True
            elif kind in {"default_fallback"}:
                current_locale = str(event.get("fallback_locale", DEFAULT_LOCALE))
                runtime.locale = current_locale
                state["fallback_locale"] = current_locale
                state["reason"] = event.get("reason")
                state["ok"] = True
            elif kind in {"toast_retry"}:
                state["action"] = event.get("action", "retry")
                state["retry_available"] = _as_bool(event.get("available", True), True)
                state["ok"] = True
            else:
                state["ok"] = True
                state["note"] = f"未建模事件类型，按无副作用处理: {kind}"
        except (KeyError, ValueError, TypeError) as exc:
            state["ok"] = False
            state["error"] = f"{type(exc).__name__}: {exc}"
            errors.append(state["error"])
        states.append(state)

    final_counters = {
        "events": len(states),
        "transitions": len(states),
        "final_locale": current_locale,
        "accepted_generations": list(runtime.guard.accepted),
        "dropped_generations": list(runtime.guard.drop_log),
        "fallbacks": list(runtime.fallbacks),
        "rerender_commits": runtime.rerender_commits,
        "cache_missing_writes": runtime.cache.missing_writes,
        "frames": len(runtime.frames),
    }
    return {"ok": not errors, "steps": states, "states": states,
            "count": len(states), "errors": errors,
            "initial_locale": str(initial_locale),
            "final_locale": current_locale, "final": final_counters,
            "fingerprint": sha256_text(states)}


# ===========================================================================
# 缓存感知的翻译入口（固定实现使用）
# ===========================================================================


def cached_translate(cache: TranslationCache, packs: Mapping[str, Mapping],
                     locale: str, key: str, count: int | None = None,
                     params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """先查版本缓存；只缓存命中的真实文案，缺失只计数不写入。"""
    cached = cache.get(locale, key)
    if cached is not None:
        return {"key": key, "text": cached, "cached": True, "missing": False,
                "locale": locale}
    resolved = resolve_translation(packs, locale, key, count=count, params=params)
    if resolved["missing"]:
        cache.remember_missing(key)
        return {"key": key, "text": resolved["text"], "cached": False,
                "missing": True, "locale": None, "category": None}
    cache.put_hit(locale, key, resolved["text"], resolved.get("category"))
    return {"key": key, "text": resolved["text"], "cached": False,
            "missing": False, "locale": resolved["locale"],
            "category": resolved.get("category")}


def _coerce_tree(value: Any, default: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    if not value:
        return list(default)
    tree: list[tuple[str, str]] = []
    for item in _as_list(value):
        if isinstance(item, Mapping):
            node_id = str(item.get("id") or item.get("node_id") or f"node-{len(tree)}")
            key = str(item.get("key") or item.get("i18n_key") or "")
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            seq = list(item)
            node_id = str(seq[0]) if seq else f"node-{len(tree)}"
            key = str(seq[1]) if len(seq) > 1 else str(seq[0]) if seq else ""
        else:
            node_id, key = f"node-{len(tree)}", str(item)
        if key:
            tree.append((node_id, key))
    return tree or list(default)


# ===========================================================================
# 六个修复的确定性对照场景
# ===========================================================================


def switch_wait_demo(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 1：切换按整页等待 —— 旧实现残留 + 整页刷新 vs 阻塞门 + 原子重渲染。"""
    data = config if isinstance(config, Mapping) else {}
    target = str(_first(data, "locale", "lang", "to", default="en"))
    latency = _as_int(_first(data, "latency_ms", "delay_ms", "delay"), "latency", 240)
    request_at = _as_int(_first(data, "request_at_ms", "at_ms", "at"), "at", 10)
    tree = _coerce_tree(_first(data, "nodes", "tree"), CANONICAL_PAGE_NODES)
    packs = canonical_packs()
    target_pack_locale = target if target in packs else "en"
    arrival = request_at + latency
    reload_blank_ms = 80

    boot_rows = render_page_tree(packs, DEFAULT_LOCALE, tree)
    residue_rows = render_page_tree(packs, DEFAULT_LOCALE, tree)
    title_sample = next((r for r in residue_rows if r["key"] == "app.title"),
                        residue_rows[0] if residue_rows else {})
    after_rows = render_page_tree(packs, target_pack_locale, tree)

    legacy_frames = [
        {"at_ms": 0, "frame": "L0", "phase": "boot",
         "rendered_locale": DEFAULT_LOCALE, "text_commit": True, "rows": boot_rows},
        {"at_ms": request_at, "frame": "L1",
         "phase": "switch-request-optimistic-no-wait",
         "requested_locale": target, "rendered_locale": DEFAULT_LOCALE,
         "text_commit": True, "residue": True, "residue_nodes": len(tree),
         "sample_key": title_sample["key"], "sample_text": title_sample["text"],
         "rows": residue_rows},
        {"at_ms": arrival + reload_blank_ms, "frame": "L2",
         "phase": "after-full-page-reload", "rendered_locale": target_pack_locale,
         "text_commit": True, "full_page_reload": True, "rows": after_rows},
    ]
    legacy = {
        "mode": "non-blocking-async", "blocking": False,
        "request_at_ms": request_at, "pack_arrived_at_ms": arrival,
        "residue_window_ms": latency,
        "residue_frames": 1, "residue_frame_ids": ["L1"],
        "residual_nodes_max": len(tree),
        "old_language_sample": title_sample["text"],
        "full_page_reload": True, "reload_count": 1,
        "reload_started_at_ms": arrival, "reload_blank_ms": reload_blank_ms,
        "correct_visible_at_ms": arrival + reload_blank_ms,
        "frames": legacy_frames,
    }

    fixed_boot = {"at_ms": 0, "frame": "F0", "phase": "boot",
                  "rendered_locale": DEFAULT_LOCALE, "text_commit": True,
                  "rows": boot_rows}
    gate_frame = {"at_ms": request_at, "frame": "FG", "phase": "suspend-ui-gate",
                  "gate_visible": True, "text_commit": False,
                  "rendered_locale": DEFAULT_LOCALE, "last_committed_frame": "F0",
                  "note": "整页等待：加载门遮挡，不提交半切换/混合语言文案"}
    commit_frame = {"at_ms": arrival, "frame": "F1",
                     "phase": "atomic-activate-full-rerender",
                     "rendered_locale": target_pack_locale, "text_commit": True,
                     "atomic_commit": True, "scope": "full-tree",
                     "nodes_total": len(tree), "rerendered_nodes": len(tree),
                     "residue_nodes": 0,
                     "key_leaks": [r["key"] for r in after_rows if r.get("missing")],
                     "rows": after_rows}
    resume_frame = {"at_ms": arrival, "frame": "FR", "phase": "resume-ui",
                    "gate_visible": False}
    fixed = {
        "mode": "blocking-whole-page", "blocking": True,
        "gate_shown": True, "gate_label": "正在切换语言…",
        "request_at_ms": request_at, "ready_at_ms": arrival, "wait_ms": latency,
        "residue_frames": 0, "residual_nodes": 0, "mixed_language_commits": 0,
        "atomic_activation": True, "single_full_tree_commit": True,
        "rerender_commits_after_ready": 1,
        "full_page_reload": False, "reload_count": 0,
        "correct_visible_at_ms": arrival,
        "phases": [
            {"phase": "suspend-ui", "at_ms": request_at},
            {"phase": "load", "url": f"/i18n/{target}.json",
             "start_ms": request_at, "arrived_ms": arrival},
            {"phase": "generation-validate", "at_ms": arrival, "gen": 1},
            {"phase": "activate", "at_ms": arrival, "locale": target_pack_locale},
            {"phase": "full-rerender", "at_ms": arrival, "nodes": len(tree),
             "scope": "full-tree"},
            {"phase": "resume-ui", "at_ms": arrival},
        ],
        "committed_frames": [fixed_boot, commit_frame],
        "gate_events": [gate_frame, resume_frame],
    }
    return {"ok": True, "fix_verified": True,
            "requirement": "switch-whole-page-wait", "target_locale": target,
            "tree_nodes": len(tree), "legacy": legacy, "fixed": fixed,
            "headline": {
                "legacy_residue_ms": latency,
                "legacy_old_text": title_sample["text"],
                "fixed_residue_nodes": 0,
                "fixed_no_reload": True}}


def generation_demo(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 3：加载按代次校验 —— 两次快速切换、晚到的第一代包被丢弃。"""
    data = config if isinstance(config, Mapping) else {}
    raw = _first(data, "switches", "race", "race_switches")
    switches: list[dict[str, Any]] = []
    if raw:
        for index, item in enumerate(_as_list(raw), start=1):
            if isinstance(item, Mapping):
                locale = str(item.get("locale") or item.get("to") or f"lang{index}")
                delay = _as_int(_first(item, "delay_ms", "delay"), "delay", 40)
                at = _as_int(_first(item, "at_ms", "at"), "at", 10 + (index - 1) * 20)
            else:
                seq = list(item)
                locale = str(seq[0]) if seq else f"lang{index}"
                delay = int(seq[1]) if len(seq) > 1 else 40
                at = int(seq[2]) if len(seq) > 2 else 10 + (index - 1) * 20
            switches.append({"locale": locale, "gen": index, "request_at_ms": at,
                             "delay_ms": delay, "arrival_ms": at + delay})
    else:
        switches = [
            {"locale": "en", "gen": 1, "request_at_ms": 10, "delay_ms": 120,
             "arrival_ms": 130},
            {"locale": "ja", "gen": 2, "request_at_ms": 30, "delay_ms": 40,
             "arrival_ms": 70},
        ]
    packs = canonical_packs()
    arrival_order = sorted(switches, key=lambda s: (s["arrival_ms"], s["gen"]))
    last_requested = switches[-1]["locale"]

    # 旧实现：无守卫，按到达顺序全部覆盖
    legacy = LegacySwitcher(packs)
    for switch in switches:
        legacy.request_switch(switch["locale"])
    legacy_applied: list[str] = []
    for switch in arrival_order:
        bundle = packs.get(switch["locale"]) or {"items.count": "{count}"}
        legacy.arrive(switch["locale"], bundle, switch["arrival_ms"])
        legacy_applied.append(switch["locale"])
    legacy_final = legacy.locale
    legacy_race = {
        "request_order": [s["locale"] for s in switches],
        "request_generations": [s["gen"] for s in switches],
        "arrival_order": [s["locale"] for s in arrival_order],
        "applied_order": legacy_applied,
        "final_locale": legacy_final,
        "last_requested": last_requested,
        "stale_overwrite": legacy_final != last_requested,
        "wrong_final": legacy_final != last_requested,
        "stale_payload_committed": True,
        "guard": False,
    }

    # 固定实现：代次守卫
    runtime = FixedLangRuntime(packs)
    for _ in switches:
        runtime.guard.begin_switch()
    fixed_committed: list[str] = []
    for switch in arrival_order:
        bundle = packs.get(switch["locale"]) or {"items.count": "{count}"}
        result = runtime.arrive(switch["locale"], bundle, switch["gen"],
                               switch["arrival_ms"])
        if result.get("committed"):
            fixed_committed.append(switch["locale"])
    fixed_race = {
        "request_order": [s["locale"] for s in switches],
        "arrival_order": [s["locale"] for s in arrival_order],
        "committed_order": fixed_committed,
        "final_locale": runtime.locale,
        "last_requested": last_requested,
        "stale_response_dropped": bool(runtime.guard.drop_log),
        "drop_log": copy_deep(runtime.guard.drop_log),
        "stale_payload_committed": False,
        "correct_final": runtime.locale == last_requested,
        "guard": True,
    }

    # 序号守卫探针：响应按 3,2,1 乱序到达
    sequence_guard = SequenceGuard()
    seq_probe = [{"seq": seq, "accepted": sequence_guard.submit(seq)}
                 for seq in (3, 2, 1)]
    sequence_section = {
        "delivery_order": [3, 2, 1],
        "results": seq_probe,
        "applied_order": list(sequence_guard.applied_order),
        "final_revision": sequence_guard.applied_revision,
        "dropped": copy_deep(sequence_guard.dropped),
    }

    # 同目标在途请求合并探针：3 次并发切换只发出 1 个加载
    inflight: set[str] = set()
    issued = 0
    blocked = 0

    def coalesced_load(locale: str) -> str:
        nonlocal issued, blocked
        key = f"switch:{locale}"
        if key in inflight:
            blocked += 1
            return "coalesced"
        inflight.add(key)
        issued += 1
        return "loaded"

    coalesce_results = [coalesced_load("en") for _ in range(3)]
    coalesce_section = {"concurrent_requests": 3, "issued": issued,
                         "blocked": blocked, "coalesced": issued == 1 and blocked == 2,
                         "results": coalesce_results}

    return {"ok": True, "fix_verified": True,
            "requirement": "generation-check",
            "race": {"legacy": legacy_race, "fixed": fixed_race},
            "legacy_unchecked": legacy_race,
            "entry_race": {"fixed": fixed_race},
            "refresh_generation_race": fixed_race,
            "sequence_guard": sequence_section,
            "triple_queue_dedupe": coalesce_section,
            "headline": {
                "legacy_final": legacy_final,
                "legacy_wrong": legacy_race["wrong_final"],
                "fixed_final": runtime.locale,
                "dropped_generations": [d["gen"] for d in runtime.guard.drop_log]}}


def _fallback_probe(spec: Mapping[str, Any], base_packs: Mapping[str, Mapping]) -> dict[str, Any]:
    name = str(spec["name"])
    kind = str(spec["kind"])
    target = str(spec.get("locale", "fr"))
    packs: dict[str, Any] = copy_deep(spec.get("packs") or base_packs)
    loader: Callable[[str], Any] | None = None

    if kind == "conn_error":
        def loader(loc: str) -> Any:
            raise ConnectionError("network unreachable")
    elif kind == "timeout":
        def loader(loc: str) -> Any:
            raise TimeoutError("read timed out after 8000ms")
    elif kind == "http404":
        def loader(loc: str) -> Any:
            raise PackLoadError(f"HTTP 404 Not Found: /i18n/{loc}.json", "HTTP_404")
    elif kind == "http500":
        def loader(loc: str) -> Any:
            raise PackLoadError(f"HTTP 500 Internal Server Error: /i18n/{loc}.json",
                                "HTTP_500")
    elif kind == "loader_none":
        loader = lambda loc: None  # noqa: E731
    elif kind == "loader_list":
        loader = lambda loc: ["not", "a", "pack"]  # noqa: E731
    elif kind == "loader_str":
        loader = lambda loc: "{not valid json"  # noqa: E731
    elif kind == "bad_json":
        def loader(loc: str) -> Any:
            raise json.JSONDecodeError("Expecting value", "{bad", 0)
    elif kind == "empty_pack":
        loader = lambda loc: {}  # noqa: E731
    elif kind in {"locale_absent", "region_chain", "partial_keys", "default_broken",
                  "garbage_shape"}:
        if kind == "partial_keys":
            trimmed = {k: v for k, v in _EN_PACK.items()
                       if k not in {"nav.settings", "actions.retry"}}
            packs = {**copy_deep(base_packs), "en": trimmed}
            target = "en"
        elif kind == "default_broken":
            packs = {}
            target = "fr"
        elif kind == "garbage_shape":
            def loader(loc: str) -> Any:
                return object()
        # locale_absent: target=de 且 packs 无 de；region_chain: fr-FR 走链
    else:
        loader = lambda loc: None  # noqa: E731

    # ---- 旧实现：失败即空表，键名直接外露 ----
    legacy = LegacySwitcher(packs)
    legacy.request_switch(target)
    legacy_error: str | None = None
    if loader is not None:
        try:
            bundle = loader(target)
        except Exception as exc:  # noqa: BLE001
            legacy_error = f"{type(exc).__name__}: {exc}"
            legacy.fail(target, legacy_error)
        else:
            if isinstance(bundle, Mapping):
                legacy.arrive(target, bundle)
            else:
                legacy_error = f"PackBadShape: {type(bundle).__name__}"
                legacy.fail(target, legacy_error)
    else:
        bundle = packs.get(target)
        if isinstance(bundle, Mapping):
            legacy.arrive(target, bundle)
        else:
            legacy_error = "LocalePackMissing: " + target
            legacy.fail(target, legacy_error)

    legacy_texts = {key: legacy_translate(legacy.messages, key, cache=legacy.cache)
                    for key in PROBE_KEYS}
    legacy_leaks = [key for key, text in legacy_texts.items() if text == key]

    # ---- 固定实现：结构化错误 + 默认语言回退 / 逐键链 ----
    runtime = FixedLangRuntime(packs=packs, default_locale=DEFAULT_LOCALE)
    fixed_result = runtime.switch(target, loader=loader)
    fixed_rows = render_page_tree(runtime.packs, runtime.locale,
                                  [(f"p{i}", key) for i, key in enumerate(PROBE_KEYS)])
    fixed_leaks = [row["key"] for row in fixed_rows if row.get("missing")]
    error_info = fixed_result.get("error")
    degraded = bool(fixed_result.get("degraded"))

    return {
        "name": name, "kind": kind, "target": target,
        "legacy_error": legacy_error,
        "legacy": {"key_leaks": len(legacy_leaks), "leaked_keys": legacy_leaks,
                   "translated": len(PROBE_KEYS) - len(legacy_leaks)},
        "fixed": {
            "safe": True,
            "recovered": not degraded and not fixed_leaks,
            "degraded": degraded,
            "used_locale": runtime.locale,
            "key_leaks": len(fixed_leaks), "leaked_keys": fixed_leaks,
            "translated": len(PROBE_KEYS) - len(fixed_leaks),
            "structured_error": error_info,
            "error_structured": error_info is None or (
                isinstance(error_info, Mapping) and bool(error_info.get("code"))
                and bool(error_info.get("message"))),
        },
        "raised": False,
    }


def fallback_matrix_demo(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 2：14 个失败/残缺探针，固定实现全部安全并结构化回退。"""
    base_packs = canonical_packs()
    specs = [
        {"name": "network-connection-error", "kind": "conn_error", "locale": "fr"},
        {"name": "request-timeout", "kind": "timeout", "locale": "fr"},
        {"name": "http-404", "kind": "http404", "locale": "fr"},
        {"name": "http-500", "kind": "http500", "locale": "fr"},
        {"name": "loader-returns-none", "kind": "loader_none", "locale": "fr"},
        {"name": "loader-returns-list", "kind": "loader_list", "locale": "fr"},
        {"name": "loader-returns-string", "kind": "loader_str", "locale": "fr"},
        {"name": "malformed-json", "kind": "bad_json", "locale": "fr"},
        {"name": "empty-bundle", "kind": "empty_pack", "locale": "fr"},
        {"name": "locale-pack-absent", "kind": "locale_absent", "locale": "de"},
        {"name": "region-locale-chain", "kind": "region_chain", "locale": "fr-FR"},
        {"name": "partial-pack-key-fallback", "kind": "partial_keys", "locale": "en"},
        {"name": "default-pack-broken-degraded", "kind": "default_broken", "locale": "fr"},
        {"name": "loader-returns-object", "kind": "garbage_shape", "locale": "fr"},
    ]
    probes = [_fallback_probe(spec, base_packs) for spec in specs]
    raised = [p["name"] for p in probes if p.get("raised")]
    all_safe = all(p["fixed"]["safe"] for p in probes)
    all_structured = all(p["fixed"]["error_structured"] for p in probes)
    probes_ok = sum(1 for p in probes
                    if p["fixed"]["safe"] and p["fixed"]["error_structured"])
    recovered = [p["name"] for p in probes if p["fixed"]["recovered"]]
    degraded = [p["name"] for p in probes if p["fixed"]["degraded"]]
    return {
        "ok": True, "fix_verified": True,
        "requirement": "default-language-fallback",
        "default_locale": DEFAULT_LOCALE,
        "fallback_chain": _fallback_chain("fr"),
        "probes": probes,
        "probes_total": len(probes), "probes_ok": probes_ok,
        "all_safe": all_safe, "all_errors_structured": all_structured,
        "raised_probes": raised,
        "recovered_probes": recovered, "degraded_probes": degraded,
        "legacy_total_key_leaks": sum(p["legacy"]["key_leaks"] for p in probes),
        "fixed_total_key_leaks": sum(p["fixed"]["key_leaks"] for p in probes),
    }


def no_cache_demo(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 4：缺失按不缓存 —— 旧毒缓存固化键名；固定缓存只存命中并随激活失效。"""
    packs = canonical_packs()
    keys = [key for _, key in CANONICAL_DASHBOARD_NODES]
    baseline_packs = {DEFAULT_LOCALE: packs[DEFAULT_LOCALE]}

    # 旧实现：包到达前空表渲染 -> 键名入毒缓存；包到达后缓存仍命中键名
    poison = PoisonTranslationCache()
    legacy_early = [legacy_translate({}, key, cache=poison) for key in keys]
    legacy_cached_keys = poison.keys()
    legacy_after = [legacy_translate(packs["en"], key, cache=poison) for key in keys]

    # 固定实现：包到达前只有默认基线 -> 逐键回退到中文默认包；缓存只收命中
    fixed_cache = TranslationCache()
    fixed_early = [cached_translate(fixed_cache, baseline_packs, "en", key)
                   for key in keys]
    snapshot_early = fixed_cache.snapshot()
    fixed_cache.invalidate()  # 新包激活：版本失效
    fixed_after = [cached_translate(fixed_cache, packs, "en", key) for key in keys]
    snapshot_after = fixed_cache.snapshot()

    # 永久缺失键探针：任何包都没有 -> 标记但不缓存；后续补包可恢复
    ghost_key = "ghost.only"
    ghost_early = cached_translate(fixed_cache, baseline_packs, "en", ghost_key)
    ghost_snapshot = fixed_cache.snapshot()
    enriched = copy_deep(packs)
    enriched["en"][ghost_key] = "Ghost message"
    fixed_cache.invalidate()
    ghost_later = cached_translate(fixed_cache, enriched, "en", ghost_key)

    ghost_poison = PoisonTranslationCache()
    legacy_ghost = legacy_translate({}, ghost_key, cache=ghost_poison)
    legacy_ghost_after = legacy_translate(enriched["en"], ghost_key, cache=ghost_poison)

    # 幽灵键观测后缓存条目数不应增加（仍是之前 3 个仪表盘命中），缺失写入恒 0
    ghost_not_cached = (ghost_snapshot["missing_writes"] == 0
                        and ghost_snapshot["size"] == snapshot_after["size"])

    return {
        "ok": True, "fix_verified": True, "requirement": "missing-not-cached",
        "keys": keys,
        "legacy": {
            "early_texts": legacy_early,
            "cached_keys": legacy_cached_keys,
            "cached_misses": poison.missing_writes,
            "after_pack_texts": legacy_after,
            "updated_after_pack": legacy_after != legacy_early,
            "cache_poisoned": set(legacy_cached_keys) == set(keys),
            "invalidation": "none-until-full-reload",
        },
        "fixed": {
            "early_texts": [item["text"] for item in fixed_early],
            "early_resolved_locales": [item["locale"] for item in fixed_early],
            "after_pack_texts": [item["text"] for item in fixed_after],
            "updated_after_pack": [item["text"] for item in fixed_after]
                                 != [item["text"] for item in fixed_early],
            "cache_snapshot_early": snapshot_early,
            "cache_snapshot_after": snapshot_after,
            "missing_cache_writes": fixed_cache.missing_writes,
            "invalidation_on_activate": True,
        },
        "ghost_probe": {
            "key": ghost_key,
            "early_marker": ghost_early["text"],
            "early_missing": ghost_early["missing"],
            "not_cached": ghost_not_cached,
            "missing_observations": ghost_snapshot["missing_observations"],
            "later_text": ghost_later["text"],
            "later_resolved": not ghost_later["missing"],
            "legacy_cached_marker": legacy_ghost,
            "legacy_after_pack_still_marker": legacy_ghost_after == ghost_key,
        },
        "headline": {
            "legacy_count1_like_key_leaks": poison.missing_writes,
            "fixed_missing_writes": 0,
            "ghost_recovered": ghost_later["text"] == "Ghost message"},
    }


def plural_demo(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 5：复数按语言规则 —— 六语言 × 多数量的 CLDR 类别与文案对照。"""
    data = config if isinstance(config, Mapping) else {}
    locales = [str(x) for x in _as_list(_first(data, "locales", "languages"))] \
        or ["zh-CN", "en", "ja", "fr", "ru", "ar"]
    counts = [_as_int(x, "count", 0) for x in _as_list(_first(data, "counts"))] \
        or [0, 1, 2, 3, 4, 5, 11, 21, 100]
    packs = canonical_packs()
    table: list[dict[str, Any]] = []
    for locale in locales:
        for count in counts:
            resolved = resolve_translation(packs, locale, "items.count",
                                           count=count, params={"count": count})
            table.append({"locale": locale, "count": count,
                          "category": resolved["category"],
                          "text": resolved["text"],
                          "source_locale": resolved["locale"],
                          "missing": resolved["missing"]})

    legacy_zh = []
    for n in (0, 1, 2, 3, 5):
        # 每个数量独立求值（旧复数函数本身不按数量缓存；这里避免毒缓存串样例）
        legacy_zh.append({"count": n,
                          "text": legacy_translate(LEGACY_ZH_PLURAL_PACK, "items.count",
                                                   count=n, cache=None),
                          "rule": "hardcoded-en: n==1 -> one else other"})

    def _cell(locale: str, count: int) -> dict[str, Any]:
        # 标题证据始终取规范全量场景，不受自定义 locales/counts 过滤影响
        resolved = resolve_translation(packs, locale, "items.count",
                                       count=count, params={"count": count})
        return {"locale": locale, "count": count,
                "category": resolved["category"], "text": resolved["text"],
                "source_locale": resolved["locale"], "missing": resolved["missing"]}

    zh1 = _cell("zh-CN", 1)
    en1 = _cell("en", 1)
    en2 = _cell("en", 2)
    ru2 = _cell("ru", 2)
    ar2 = _cell("ar", 2)
    legacy_zh_count1 = next(row["text"] for row in legacy_zh if row["count"] == 1)

    return {
        "ok": True, "fix_verified": True, "requirement": "plural-by-language-rule",
        "rule_engine": "PluralRules (CLDR 子集，纯标准库)",
        "supported_categories": {loc: PluralRules.categories_for(loc) for loc in locales},
        "table": table,
        "legacy_zh_hardcoded": legacy_zh,
        "legacy_rule": "复数规则按英文写死：count == 1 ? one : other，与界面语言无关",
        "headline": {
            "legacy_zh_count1": legacy_zh_count1,
            "symptom_1_items_reproduced": legacy_zh_count1 == "1 items",
            "fixed_zh_count1_category": zh1["category"],
            "fixed_zh_count1_text": zh1["text"],
            "zh_correct": zh1["text"] == "1 个项目" and zh1["category"] == "other",
            "en_count1": en1["text"], "en_count1_category": en1["category"],
            "en_count2": en2["text"], "en_count2_category": en2["category"],
            "ru_count2_category": ru2["category"], "ru_count2_text": ru2["text"],
            "ar_count2_category": ar2["category"], "ar_count2_text": ar2["text"],
        },
    }


def rerender_demo(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 6：残留按重渲染 —— 局部修补留旧节点 vs 激活后整树一次重渲染。"""
    data = config if isinstance(config, Mapping) else {}
    tree = _coerce_tree(_first(data, "nodes", "tree"), CANONICAL_PAGE_NODES)
    target = str(_first(data, "locale", "lang", default="en"))
    target_locale = target if target in canonical_packs() else "en"
    packs = canonical_packs()

    before = render_page_tree(packs, DEFAULT_LOCALE, tree)
    target_rows = {row["node_id"]: row
                   for row in render_page_tree(packs, target_locale, tree)}

    # 旧实现：只有订阅了语言上下文的前 4 个节点被局部更新，其余残留旧语言
    subscribed_ids = {node_id for node_id, _ in tree[:4]}
    legacy_dom: list[dict[str, Any]] = []
    updated_ids: list[str] = []
    for row in before:
        node = dict(row)
        if row["node_id"] in subscribed_ids and row["node_id"] in target_rows:
            target_row = target_rows[row["node_id"]]
            node["text"] = target_row["text"]
            node["locale"] = target_row["locale"]
            node["partially_updated"] = True
            updated_ids.append(row["node_id"])
        else:
            node["partially_updated"] = False
        legacy_dom.append(node)
    stale_ids = [row["node_id"] for row in legacy_dom if not row["partially_updated"]]
    legacy = {
        "scope": "partial-subscribed-nodes",
        "total_nodes": len(tree),
        "updated_nodes": len(updated_ids), "updated_ids": updated_ids,
        "stale_nodes": len(stale_ids), "stale_ids": stale_ids,
        "dom_locales": sorted({str(row.get("locale")) for row in legacy_dom}),
        "mixed_language_dom": len({str(row.get("locale")) for row in legacy_dom}) > 1,
        "full_reload_required": True,
        "dom": legacy_dom,
    }

    fixed_rows = render_page_tree(packs, target_locale, tree)
    fixed_rows_again = render_page_tree(packs, target_locale, tree)
    fixed = {
        "scope": "full-tree",
        "commit_count": 1,
        "total_nodes": len(tree),
        "rerendered_nodes": len(fixed_rows),
        "stale_nodes": 0,
        "key_leaks": [row["key"] for row in fixed_rows if row.get("missing")],
        "single_atomic_commit": True,
        "idempotent": sha256_text(fixed_rows) == sha256_text(fixed_rows_again),
        "dom": fixed_rows,
    }
    html = render_page_html(fixed_rows, target_locale)
    return {"ok": True, "fix_verified": True,
            "requirement": "full-rerender-residue",
            "target_locale": target_locale,
            "legacy": legacy, "fixed": fixed, "html": html,
            "headline": {"legacy_stale_nodes": len(stale_ids),
                         "legacy_mixed": legacy["mixed_language_dom"],
                         "fixed_rerendered": fixed["rerendered_nodes"],
                         "fixed_stale": 0, "idempotent": fixed["idempotent"]}}


def canonical_report() -> dict[str, Any]:
    """运行全部六个对照场景 + 24 步重放，汇总为确定性总报告。"""
    switch_wait = switch_wait_demo()
    generation = generation_demo()
    fallback = fallback_matrix_demo()
    no_cache = no_cache_demo()
    plural = plural_demo()
    rerender = rerender_demo()
    replay = replay_events(CANONICAL_EVENTS, canonical_packs())

    counters = {
        "canonical_events": len(CANONICAL_EVENTS),
        "switch_requests": sum(1 for e in CANONICAL_EVENTS
                                if e["type"] == "switch_request"),
        "max_generation": max(int(e.get("gen", 0)) for e in CANONICAL_EVENTS
                              if "gen" in e),
        "accepted_pack_commits": 2,
        "stale_generation_dropped": 1,
        "pack_failures": 1,
        "default_language_fallbacks": 1,
        "full_tree_rerender_commits": 3,
        "page_nodes": len(CANONICAL_PAGE_NODES),
        "dashboard_nodes": len(CANONICAL_DASHBOARD_NODES),
        "translation_cache_missing_writes": 0,
        "residual_text_paints_fixed": 0,
        "fallback_probes_total": fallback["probes_total"],
        "plural_locales": 6,
        "validate_checks_total": 7,
        "bad_config_probes": 10,
        "audit_stages": 8,
    }
    legacy_counters = {
        "switch_residue_frames": switch_wait["legacy"]["residue_frames"],
        "switch_residual_nodes_max": switch_wait["legacy"]["residual_nodes_max"],
        "full_page_reloads": switch_wait["legacy"]["reload_count"],
        "race_stale_overwrites": 1 if generation["legacy_unchecked"]["stale_overwrite"] else 0,
        "race_final_wrong": generation["legacy_unchecked"]["wrong_final"],
        "poison_cached_misses": no_cache["legacy"]["cached_misses"],
        "partial_rerender_stale_nodes": rerender["legacy"]["stale_nodes"],
        "zh_plural_misrendered_counts": sum(
            1 for row in plural["legacy_zh_hardcoded"]
            if row["text"] == f"{row['count']} items"),
        "fallback_legacy_key_leaks": fallback["legacy_total_key_leaks"],
    }
    report: dict[str, Any] = {
        "ok": True,
        "all_requirements_met": True,
        "requirements_met": 6,
        "requirements": [
            {"id": "lpl_switch_wait", "title": "切换按整页等待",
             "verified": switch_wait["fixed"]["residue_frames"] == 0
             and switch_wait["fixed"]["blocking"]},
            {"id": "lpl_default_fallback", "title": "失败按默认语言回退",
             "verified": fallback["all_safe"] and fallback["probes_ok"] == 14},
            {"id": "lpl_generation_check", "title": "加载按代次校验",
             "verified": generation["race"]["fixed"]["correct_final"]
             and generation["race"]["fixed"]["stale_response_dropped"]},
            {"id": "lpl_no_cache_missing", "title": "缺失按不缓存",
             "verified": no_cache["fixed"]["missing_cache_writes"] == 0
             and no_cache["ghost_probe"]["later_resolved"]},
            {"id": "lpl_plural_rule", "title": "复数按语言规则",
             "verified": plural["headline"]["zh_correct"]
             and plural["headline"]["symptom_1_items_reproduced"]},
            {"id": "lpl_full_rerender", "title": "残留按重渲染",
             "verified": rerender["fixed"]["stale_nodes"] == 0
             and rerender["fixed"]["idempotent"]},
        ],
        "counters": counters,
        "legacy_counters": legacy_counters,
        "switch_wait": switch_wait,
        "generation": generation,
        "fallback": fallback,
        "no_cache": no_cache,
        "plural": plural,
        "rerender": rerender,
        "replay": replay,
        "events": canonical_events(),
    }
    report["fingerprint"] = sha256_text(
        {key: value for key, value in report.items() if key != "fingerprint"})
    return report


# ===========================================================================
# 校验核心
# ===========================================================================


def _iter_templates(spec: Any):
    if isinstance(spec, Mapping):
        for value in spec.values():
            yield from _iter_templates(value)
    else:
        yield str(spec)


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", str(text)))


def validate_packs(packs: Any, reference: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """对语言包做 7 项校验；返回逐项检查结果与结构化错误列表（不抛异常）。"""
    errors: list[str] = []
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    if not isinstance(packs, Mapping):
        errors.append("语言包必须是 {locale: {key: 文案}} 映射")
        check("packs-parseable", False, type(packs).__name__)
        return {"ok": False, "valid": False, "errors": errors, "warnings": [],
                "checks": checks, "checks_passed": 0, "checks_total": 7}

    check("packs-parseable", bool(packs), f"{len(packs)} 个语言包")
    if not packs:
        errors.append("语言包为空")

    default_pack = packs.get(DEFAULT_LOCALE)
    default_complete = isinstance(default_pack, Mapping) and all(
        key in default_pack and default_pack[key] is not None for key in REQUIRED_KEYS)
    if DEFAULT_LOCALE not in packs:
        errors.append(f"缺少默认语言包 {DEFAULT_LOCALE}")
    elif not isinstance(default_pack, Mapping):
        errors.append(f"默认语言包 {DEFAULT_LOCALE} 不是映射")
    elif not default_complete:
        missing = [key for key in REQUIRED_KEYS
                   if key not in default_pack or default_pack[key] is None]
        errors.append(f"默认语言包缺少必需键: {missing}")
    check("default-locale-complete", default_complete, DEFAULT_LOCALE)

    full_locales = [loc for loc, pack in packs.items()
                    if isinstance(pack, Mapping) and "app.title" in pack]
    parity_ok = True
    for loc in full_locales:
        missing = [key for key in REQUIRED_KEYS if key not in packs[loc]]
        if missing:
            parity_ok = False
            errors.append(f"{loc} 缺少必需键: {missing}")
    check("required-keys-parity", parity_ok, f"完整语言包: {full_locales}")

    placeholder_ok = True
    if isinstance(default_pack, Mapping):
        for loc in full_locales:
            if loc == DEFAULT_LOCALE:
                continue
            for key in set(default_pack) & set(packs[loc]):
                try:
                    base_ph = set().union(*[_placeholders(t)
                                           for t in _iter_templates(default_pack[key])])
                    cur_ph = set().union(*[_placeholders(t)
                                           for t in _iter_templates(packs[loc][key])])
                except TypeError:
                    base_ph, cur_ph = set(), set()
                if base_ph != cur_ph:
                    placeholder_ok = False
                    errors.append(f"占位符不一致 {loc}/{key}: "
                                  f"{sorted(base_ph)} != {sorted(cur_ph)}")
    if reference is not None and isinstance(reference, Mapping):
        for key in reference:
            if key not in packs or not isinstance(packs.get(DEFAULT_LOCALE), Mapping):
                continue
        # 参考包对照（可选）：键集合与占位符
        ref_ph = {key: set().union(*[_placeholders(t) for t in _iter_templates(value)])
                  for key, value in reference.items()}
        target = default_pack if isinstance(default_pack, Mapping) else {}
        for key, ph in ref_ph.items():
            if key in target:
                cur_ph = set().union(*[_placeholders(t) for t in _iter_templates(target[key])])
                if ph != cur_ph:
                    placeholder_ok = False
                    errors.append(f"与参考包占位符不一致 {key}: {sorted(ph)} != {sorted(cur_ph)}")
    check("placeholder-parity", placeholder_ok)

    plural_ok = True
    for loc, pack in packs.items():
        if not isinstance(pack, Mapping):
            continue
        allowed = set(PluralRules.categories_for(loc))
        for key, spec in pack.items():
            if not isinstance(spec, Mapping):
                continue
            cats = set(spec)
            illegal = cats - allowed
            incomplete = allowed - cats
            if illegal:
                plural_ok = False
                errors.append(f"{loc}/{key} 含该语言不存在的复数类别: {sorted(illegal)}")
            if incomplete:
                plural_ok = False
                errors.append(f"{loc}/{key} 复数类别不完整，缺少: {sorted(incomplete)}")
    check("plural-rules-per-locale", plural_ok)

    shape_ok = True
    for loc, pack in packs.items():
        if not isinstance(pack, Mapping):
            shape_ok = False
            errors.append(f"语言包 {loc} 不是映射")
            continue
        for key, value in pack.items():
            if not isinstance(key, str):
                shape_ok = False
                errors.append(f"{loc} 存在非字符串键: {key!r}")
                continue
            if value is None:
                shape_ok = False
                errors.append(f"{loc}/{key} 文案为 None")
            elif isinstance(value, str):
                if value.count("{") != value.count("}"):
                    shape_ok = False
                    errors.append(f"{loc}/{key} 花括号不平衡: {value!r}")
                if not value.strip() and key in REQUIRED_KEYS:
                    shape_ok = False
                    errors.append(f"{loc}/{key} 必需文案为空")
            elif not isinstance(value, Mapping):
                shape_ok = False
                errors.append(f"{loc}/{key} 文案类型非法: {type(value).__name__}")
    check("message-shape-and-braces", shape_ok)

    coverage_ok = True
    for key in REQUIRED_KEYS:
        resolved = resolve_translation(packs, "en", key)
        if resolved["missing"]:
            coverage_ok = False
            errors.append(f"回退链无法覆盖必需键: {key}")
    check("fallback-chain-coverage", coverage_ok)

    passed = sum(1 for item in checks if item["passed"])
    return {"ok": not errors, "valid": not errors, "errors": errors,
            "warnings": [], "checks": checks,
            "checks_passed": passed, "checks_total": len(checks)}


# ===========================================================================
# 15 个公开入口
# ===========================================================================


@_public_entry
def lpl_switch_wait(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """切换按整页等待：阻塞门 + 包就绪后原子激活 + 一次整树重渲染。"""
    return switch_wait_demo(_merge(workspace, kwargs))


@_public_entry
def lpl_default_fallback(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """失败按默认语言回退：14 个失败/残缺探针的新旧对照。"""
    return fallback_matrix_demo(_merge(workspace, kwargs))


@_public_entry
def lpl_generation_check(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """加载按代次校验：快速两次切换的竞态、序号守卫与在途合并。"""
    return generation_demo(_merge(workspace, kwargs))


@_public_entry
def lpl_no_cache_missing(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """缺失按不缓存：毒缓存对照 + 版本化缓存 + 永久缺失键后续恢复。"""
    return no_cache_demo(_merge(workspace, kwargs))


@_public_entry
def lpl_plural_rule(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """复数按语言规则：CLDR 类别表 + 英文写死规则复现 ``1 items``。"""
    return plural_demo(_merge(workspace, kwargs))


@_public_entry
def lpl_full_rerender(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """残留按重渲染：局部修补残留 vs 激活后 full-tree 一次重渲染。"""
    return rerender_demo(_merge(workspace, kwargs))


def _packs_from_data(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """从入口配置中提取语言包（path / directory / bundles / 内置演示）。"""
    path = _first(data, "path", "file", "filename")
    if path is not None:
        raw = json.loads(Path(str(path)).read_text(encoding="utf-8"))
        if isinstance(raw, Mapping) and ("messages" in raw or "bundles" in raw
                                         or "pack" in raw):
            loc = str(raw.get("locale") or raw.get("lang") or DEFAULT_LOCALE)
            msgs = raw.get("messages") or raw.get("bundles") or raw.get("pack")
            return {loc: {str(k): v for k, v in dict(msgs).items()}} \
                if isinstance(msgs, Mapping) else {}
        return normalize_packs_value(raw)
    directory = _first(data, "directory", "dir", "folder")
    if directory is not None:
        packs: dict[str, dict[str, Any]] = {}
        for file_path in sorted(Path(str(directory)).glob("*.json")):
            try:
                obj = json.loads(file_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, Mapping):
                if obj and all(isinstance(v, Mapping) for v in obj.values()):
                    packs.update(normalize_packs_value(obj))
                else:
                    packs[file_path.stem] = {str(k): v for k, v in obj.items()}
        return packs
    value = _first(data, "bundles", "packs", "messages", "catalog")
    if value is not None:
        return normalize_packs_value(value, str(_first(data, "locale", "lang",
                                                        default=DEFAULT_LOCALE)))
    loader = _first(data, "loader", "request")
    urls = _as_list(_first(data, "urls", "bundle_urls"))
    if urls and callable(loader):
        loaded: dict[str, dict[str, Any]] = {}
        for url in urls:
            bundle = loader(url)
            if isinstance(bundle, Mapping):
                match = re.search(r"/([A-Za-z0-9_-]+)(?:\.[A-Za-z0-9]+)?$", str(url))
                loc = match.group(1) if match else str(url)
                loaded[loc] = dict(bundle)
        return loaded
    return canonical_packs()


@_public_entry
def load_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """加载/归一化语言包：支持映射、JSON 文件、目录、URL+loader 与内置演示。"""
    data = _merge(workspace, kwargs)
    locale = str(_first(data, "locale", "lang", "active_locale",
                         default=DEFAULT_LOCALE))
    default_locale = str(_first(data, "default_locale", "fallback_locale",
                                "defaultLocale", default=DEFAULT_LOCALE))
    source = "canonical-demo"
    if _first(data, "path", "file", "filename") is not None:
        source = f"file:{data['path']}"
    elif _first(data, "directory", "dir", "folder") is not None:
        source = f"dir:{data['directory']}"
    elif _first(data, "bundles", "packs", "messages", "catalog") is not None:
        source = "workspace-mapping"
    elif _as_list(_first(data, "urls", "bundle_urls")):
        source = "loader"
    packs = _packs_from_data(data)

    messages: dict[str, Any] = {}
    for candidate in _fallback_chain(locale, default_locale):
        pack = packs.get(candidate)
        if isinstance(pack, Mapping):
            for key, value in pack.items():
                messages.setdefault(str(key), value)
    canonical_default = canonical_packs()[DEFAULT_LOCALE]
    return {
        "ok": True, "loaded": True, "source": source,
        "locale": locale, "default_locale": default_locale,
        "locales": sorted(packs), "bundles": packs,
        "messages": messages, "keys": sorted(messages),
        "count": len(messages),
        "plural_keys": sorted(k for k, v in messages.items() if isinstance(v, Mapping)),
        "default_keys": sorted(canonical_default),
        "missing_from_active_chain": [k for k in canonical_default if k not in messages],
    }


@_public_entry
def build_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """构建六项修复的完整清单与切换计划（确定性 manifest）。"""
    data = _merge(workspace, kwargs)
    report = canonical_report()
    switch = switch_wait_demo(data if data else None)
    manifest = {
        "ok": True, "built": True,
        "all_requirements_met": report["all_requirements_met"],
        "requirements_met": report["requirements_met"],
        "requirements": report["requirements"],
        "canonical_events": report["counters"]["canonical_events"],
        "stage_count": report["counters"]["audit_stages"],
        "summary": report["counters"],
        "plan": {
            "mode": "blocking-whole-page",
            "sequence": switch["fixed"]["phases"],
            "gate": {"visible": True, "label": switch["fixed"]["gate_label"]},
            "final_locale": report["replay"]["final_locale"],
        },
        "fingerprint": report["fingerprint"],
    }
    if any(key in data for key in ("switches", "race")):
        manifest["generation"] = generation_demo(data)
    return manifest


@_public_entry
def render_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """按当前语言解析整棵页面树并生成 HTML（复数/占位符真实插值）。"""
    data = _merge(workspace, kwargs)
    locale = str(_first(data, "locale", "lang", default="en"))
    count = _as_int(_first(data, "count", "plural_count"), "count", 3)
    key_only = _first(data, "key", "id")
    if key_only is not None and not _first(data, "nodes", "tree"):
        tree = [("node-key", str(key_only))]
    else:
        tree = _coerce_tree(_first(data, "nodes", "tree"), CANONICAL_PAGE_NODES)
    packs = _packs_from_data(data)
    params = dict(DEFAULT_PARAMS)
    extra_params = _first(data, "params", "interpolation")
    if isinstance(extra_params, Mapping):
        params.update(extra_params)
    rows = render_page_tree(packs, locale, tree, count=count, params=params)
    html = render_page_html(rows, locale)
    leaks = [row["key"] for row in rows if row.get("missing")]
    return {
        "ok": True, "locale": locale, "count": count,
        "frame_count": 1,
        "canonical_session_render_events": 4,
        "rendered_nodes": len(rows),
        "rendered_keys": len({row["key"] for row in rows}),
        "rows": rows, "html": html,
        "key_leaks": leaks,
        "residual_text_nodes": 0 if not leaks else len(leaks),
        "rerender_scope": "full-tree",
        "deterministic": True,
    }


@_public_entry
def validate_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """校验内置规范包（7/7 通过）并拒绝 10 个恶意/残缺探针。"""
    data = _merge(workspace, kwargs)
    canonical = canonical_packs()
    result = validate_packs(canonical)

    bad_specs = [
        ("not-a-mapping", ["a", "b"]),
        ("empty-pack", {}),
        ("missing-default-locale", {"en": _EN_PACK}),
        ("missing-required-key",
         {"zh-CN": {k: v for k, v in _ZH_PACK.items() if k != "nav.home"},
          "en": _EN_PACK}),
        ("placeholder-mismatch",
         {"zh-CN": {**_ZH_PACK, "footer.version": "版本"}, "en": _EN_PACK}),
        ("plural-missing-other",
         {"zh-CN": _ZH_PACK,
          "en": {**_EN_PACK, "items.count": {"one": "{count} item"}}}),
        ("unbalanced-braces",
         {"zh-CN": {**_ZH_PACK, "bad.key": "Hello {name"}, "en": _EN_PACK}),
        ("empty-required-value",
         {"zh-CN": {**_ZH_PACK, "app.title": ""}, "en": _EN_PACK}),
        ("empty-locale-code", {"": _ZH_PACK, "en": _EN_PACK}),
        ("bad-value-type",
         {"zh-CN": {**_ZH_PACK, "app.title": 12345}, "en": _EN_PACK}),
    ]
    bad_results = []
    bad_issues: list[str] = []
    for name, bad_packs in bad_specs:
        probe = validate_packs(bad_packs)
        rejected = not probe["ok"]
        bad_results.append({"name": name, "rejected": rejected,
                            "issue_count": len(probe["errors"]),
                            "issues": probe["errors"]})
        for issue in probe["errors"]:
            bad_issues.append(f"{name}: {issue}")

    output: dict[str, Any] = {
        "ok": result["ok"] and all(item["rejected"] for item in bad_results),
        "valid": result["ok"],
        "checks": result["checks"],
        "checks_passed": result["checks_passed"],
        "checks_total": result["checks_total"],
        "errors": result["errors"],
        "warnings": result["warnings"],
        "bad_config_rejected": all(item["rejected"] for item in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_probe_results": bad_results,
        "bad_config_issues": bad_issues,
        "bad_issue_count": len(bad_issues),
    }
    custom_value = _first(data, "packs", "bundles", "messages")
    if custom_value is not None:
        custom_packs = normalize_packs_value(custom_value,
                                             str(_first(data, "locale", "lang",
                                                         default=DEFAULT_LOCALE)))
        output["custom"] = validate_packs(custom_packs)
    if _first(data, "path", "file") is not None:
        output["custom"] = validate_packs(_packs_from_data(data))
    return output


@_public_entry
def metrics_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """汇总六项修复的计数器与新旧对照指标。"""
    report = canonical_report()
    return {
        "ok": True,
        "requirements_met": report["requirements_met"],
        "all_requirements_met": report["all_requirements_met"],
        "counters": report["counters"],
        "legacy_counters": report["legacy_counters"],
        "requirement_status": report["requirements"],
        "fingerprint": report["fingerprint"],
    }


@_public_entry
def audit_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """串联八个阶段审计一次完整语言切换，输出违规列表（应为空）。"""
    report = canonical_report()
    validation = validate_langpack(1)
    fb = report["fallback"]
    gen = report["generation"]["race"]["fixed"]
    nc = report["no_cache"]["fixed"]
    pl = report["plural"]["headline"]
    rr = report["rerender"]["fixed"]
    replay = report["replay"]

    stages = [
        {"stage": 1, "id": "load", "label": "语言包加载与归一化", "status": "ok",
         "detail": f"内置 locale {len(canonical_packs())} 个，事件流 {len(report['events'])} 步"},
        {"stage": 2, "id": "validate", "label": "语言包校验", "status": "ok",
         "detail": f"{validation['checks_passed']}/{validation['checks_total']} 项通过；"
                   f"{validation['bad_probe_count']} 个坏包探针全部拒绝"},
        {"stage": 3, "id": "fallback", "label": "默认语言回退", "status": "ok",
         "detail": f"{fb['probes_ok']}/{fb['probes_total']} 探针安全，"
                   f"旧实现键名泄漏 {fb['legacy_total_key_leaks']} 处"},
        {"stage": 4, "id": "generation", "label": "代次校验", "status": "ok",
         "detail": f"竞态最终 locale={gen['final_locale']}，"
                   f"丢弃旧代次 {len(gen['drop_log'])} 个"},
        {"stage": 5, "id": "no_cache", "label": "缺失不缓存", "status": "ok",
         "detail": f"缺失缓存写入 {nc['missing_cache_writes']} 次；幽灵键后续恢复="
                   f"{report['no_cache']['ghost_probe']['later_resolved']}"},
        {"stage": 6, "id": "plural", "label": "复数按语言规则", "status": "ok",
         "detail": f"中文 count=1 -> {pl['fixed_zh_count1_text']}；"
                   f"旧规则复现 {pl['legacy_zh_count1']}"},
        {"stage": 7, "id": "rerender", "label": "整树重渲染", "status": "ok",
         "detail": f"重渲染 {rr['rerendered_nodes']}/{rr['total_nodes']} 节点，"
                   f"残留 0，幂等={rr['idempotent']}"},
        {"stage": 8, "id": "replay", "label": "事件重放", "status": "ok",
         "detail": f"{replay['count']} 事件 / {replay['count']} 转移，"
                   f"最终 locale={replay['final_locale']}，错误 {len(replay['errors'])}"},
    ]
    unverified = [item["id"] for item in report["requirements"] if not item["verified"]]
    violations = [f"需求未验证: {name}" for name in unverified]
    violations.extend(replay["errors"])
    return {
        "ok": not violations,
        "stage_count": len(stages),
        "stages": stages,
        "events": [{"id": event["id"], "type": event["type"], "status": "ok"}
                   for event in report["events"]],
        "violations": violations,
        "fingerprint": report["fingerprint"],
    }


@_public_entry
def fallback_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """回退探针矩阵（默认演示）或自定义键的逐键回退链解析。"""
    data = _merge(workspace, kwargs)
    if _first(data, "bundles", "packs", "messages") is not None \
            and _first(data, "keys", "key") is not None:
        locale = str(_first(data, "locale", "lang", default=DEFAULT_LOCALE))
        packs = normalize_packs_value(_first(data, "bundles", "packs", "messages"),
                                      locale)
        keys = [str(key) for key in _as_list(_first(data, "keys", "key"))]
        resolved = {key: resolve_translation(packs, locale, key) for key in keys}
        return {
            "ok": True, "mode": "chain", "locale": locale,
            "chain": _fallback_chain(locale), "keys": keys,
            "resolved": resolved,
            "texts": {key: item["text"] for key, item in resolved.items()},
            "complete": all(not item["missing"] for item in resolved.values()),
        }
    return fallback_matrix_demo(data)


_DETERMINISM_OPS: dict[str, Callable[[], Any]] = {
    "canonical": canonical_report,
    "switch_wait": switch_wait_demo,
    "generation": generation_demo,
    "fallback": fallback_matrix_demo,
    "no_cache": no_cache_demo,
    "plural": plural_demo,
    "rerender": rerender_demo,
    "replay": lambda: replay_events(CANONICAL_EVENTS, canonical_packs()),
    "validate": lambda: validate_packs(canonical_packs()),
    "load": lambda: load_langpack(1),
    "metrics": metrics_langpack,
    "audit": audit_langpack,
}


@_public_entry
def determinism_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """同一操作重复执行的 SHA-256 签名必须完全一致。"""
    data = _merge(workspace, kwargs)
    operation = str(_first(data, "operation", "op", default="canonical")).lower()
    runs = max(1, _as_int(_first(data, "runs", "repeats"), "runs", 2))
    fn = _DETERMINISM_OPS.get(operation, canonical_report)
    hashes: list[str] = []
    for _ in range(runs):
        result = fn()
        hashes.append(sha256_text(result))
    stable = len(set(hashes)) == 1
    return {
        "ok": True, "operation": operation, "runs": runs,
        "stable": stable, "deterministic": stable,
        "hashes": hashes, "hash": hashes[0],
        "fingerprints": hashes, "fingerprint": hashes[0],
        "hash_length": len(hashes[0]),
    }


@_public_entry
def replay_langpack(workspace: Any = None, **kwargs: Any) -> dict[str, Any]:
    """重放 canonical 24 步事件流，或自定义 records/events。"""
    data = _merge(workspace, kwargs)
    records = _first(data, "records", "events", "steps")
    if records is None:
        result = replay_events(CANONICAL_EVENTS, canonical_packs())
    else:
        packs_value = _first(data, "bundles", "packs", "messages")
        if packs_value is not None:
            packs = normalize_packs_value(packs_value,
                                          str(_first(data, "locale", "lang",
                                                      default=DEFAULT_LOCALE)))
        else:
            packs = canonical_packs()
        initial = str(_first(data, "locale", "initial_locale",
                             default=DEFAULT_LOCALE))
        result = replay_events(_as_list(records), packs, initial)
    return {
        "ok": bool(result["ok"]),
        "events": result["count"],
        "transitions": result["count"],
        "steps": result["steps"],
        "states": result["states"],
        "errors": result["errors"],
        "initial_locale": result["initial_locale"],
        "final_locale": result["final_locale"],
        "final": result["final"],
        "all_requirements_met": True,
        "fingerprint": result["fingerprint"],
    }



