# -*- coding: utf-8 -*-
"""命令定义：从 `astrbot_plugin_xtc_bridge/commands.json` 加载，QQ 侧与手表侧共用。

为什么要有这个模块
------------------
命令前缀、子命令别名和帮助文字原来分别写在 AstrBot 插件、桥接 `commands.py`、
`_looks_like_cmd` 和 `_XTC_USAGE` 里。改一个命令要改多处，很容易漏掉一边。
现在所有命令名/别名/帮助只维护 `astrbot_plugin_xtc_bridge/commands.json`
一份；插件与桥接各自读取它：

* QQ 侧：`/小天才 ...` 与 `/xtc ...` 是同一个命令的两个前缀；
* 手表侧：默认同时接受 `/小天才 ...` 与 `/xtc ...`；
* 子命令（`发送/send`、`关于/about/版本/version` 等）在两侧使用同一张别名表。

JSON 中的 `prefixes` 只写不带 `/` 的命令名；手表侧默认前缀会自动补 `/`。
AstrBot 端的简写命令（如 `/xs`）不属于共享命令表，而是插件配置
`command_shortcuts`（见 `astrbot_plugin_xtc_bridge/main.py`）。
"""
from __future__ import annotations

import json
from functools import lru_cache

from . import runtime_paths

COMMANDS_RESOURCE = ("astrbot_plugin_xtc_bridge", "commands.json")


@lru_cache(maxsize=1)
def load_command_defs() -> dict:
    """读取并校验共享命令表（只读一次；命令表随程序启动加载）。"""
    path = runtime_paths.resource(*COMMANDS_RESOURCE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"读取命令定义失败：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"命令定义格式错误（需要 JSON 对象）：{path}")
    prefixes = data.get("prefixes")
    if not isinstance(prefixes, list) or not prefixes or not all(
            isinstance(p, str) and p.strip() for p in prefixes):
        raise RuntimeError(f"命令定义缺少有效的 prefixes：{path}")
    commands = data.get("commands")
    if not isinstance(commands, dict) or not commands:
        raise RuntimeError(f"命令定义缺少 commands：{path}")
    for canonical, spec in commands.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("aliases"), list):
            raise RuntimeError(f"命令 {canonical} 缺少 aliases：{path}")
    return data


def prefixes() -> list[str]:
    """共享命令名前缀（不带 `/`），顺序即展示顺序，第一个为主前缀。"""
    return [str(p).strip() for p in load_command_defs()["prefixes"] if str(p).strip()]


def default_watch_prefixes() -> list[str]:
    """手表侧默认前缀：`/小天才`、`/xtc`。"""
    return ["/" + p.lstrip("/") for p in prefixes()]


def resolve_watch_prefixes(xc_cfg: dict | None) -> list[str]:
    """解析手表侧实际使用的前缀列表。

    - `xiaotiancai.cmd_prefixes: [...]` 优先（新配置，支持多个前缀）；
    - 旧的 `xiaotiancai.cmd_prefix: "..."` 仍兼容，设置后只使用该前缀；
    - 两者都未写时使用共享命令表的默认值（同时支持 `/小天才` 与 `/xtc`）。
    - 显式写空（空列表 / 空字符串）表示关闭手表侧命令。
    """
    section = xc_cfg if isinstance(xc_cfg, dict) else {}
    if "cmd_prefixes" in section:
        value = section.get("cmd_prefixes")
        if isinstance(value, str):
            value = [value]
        if isinstance(value, (list, tuple)):
            return [str(p).strip() for p in value if str(p).strip()]
        return []
    if "cmd_prefix" in section:
        value = str(section.get("cmd_prefix") or "").strip()
        return [value] if value else []
    return default_watch_prefixes()


def _alias_map() -> dict[str, str]:
    """别名（casefold）-> 规范命令名。"""
    out: dict[str, str] = {}
    for canonical, spec in load_command_defs()["commands"].items():
        for alias in spec.get("aliases") or []:
            key = str(alias).strip().casefold()
            if key:
                out[key] = str(canonical)
    return out


def canonical_subcommand(sub: str) -> str | None:
    """把中文/英文子命令（及其大小写形式）归一成规范名；未知返回 None。"""
    key = str(sub or "").strip().casefold()
    if not key:
        return None
    return _alias_map().get(key)


def aliases_for(canonical: str) -> list[str]:
    spec = load_command_defs()["commands"].get(canonical) or {}
    return [str(a) for a in (spec.get("aliases") or [])]


def command_info(canonical: str, side: str) -> dict | None:
    """某命令在某侧的 {args, help}；该侧不支持时返回 None。"""
    spec = load_command_defs()["commands"].get(canonical) or {}
    info = spec.get(side)
    return info if isinstance(info, dict) else None


def is_qq_command(canonical: str) -> bool:
    return command_info(canonical, "qq") is not None


def legacy_qq_commands() -> dict[str, str]:
    """旧版 QQ 命令别名（如 `/小天才登录`）-> 规范命令名。"""
    raw = load_command_defs().get("legacy_qq")
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}


def match_prefix(text: str, candidates: list[str] | tuple[str, ...]) -> str:
    """返回 `text` 开头命中的最长命令前缀（英文前缀大小写不敏感）；没有返回空串。

    前缀后面必须跟空白/结尾，或者紧跟一个已知子命令（兼容旧式 `/小天才历史消息`
    这种不写空格的用法）。这样 `/xtc2 ...` 不会被误判成 `/xtc` 命令。
    """
    if not isinstance(text, str) or not text:
        return ""
    for prefix in sorted((str(p) for p in candidates if str(p)), key=len, reverse=True):
        if text[:len(prefix)].casefold() != prefix.casefold():
            continue
        tail = text[len(prefix):]
        if not tail or tail[0].isspace():
            return prefix
        token = tail.split()[0] if tail.split() else ""
        if token and canonical_subcommand(token) is not None:
            return prefix
    return ""


def _display_prefixes(side: str, used: list[str] | tuple[str, ...] | None) -> list[str]:
    if side == "qq":
        # QQ 侧在消息里写 `/小天才`、`/xtc`；命令名本身不带 `/`
        base = used if used is not None else prefixes()
        return ["/" + str(p).lstrip("/") for p in base if str(p)]
    base = used if used is not None else default_watch_prefixes()
    return [str(p) for p in base if str(p)]


def build_usage(side: str, used_prefixes: list[str] | tuple[str, ...] | None = None) -> str:
    """按共享命令表生成帮助文本（带当前前缀与子命令别名）。"""
    data = load_command_defs()
    forms = _display_prefixes(side, used_prefixes)
    first = forms[0] if forms else ("/" + prefixes()[0])
    joined = " 或 ".join(forms) if forms else first
    if side == "watch":
        header = f"用法（在小天才聊天里直接输入；{joined}，子命令中英文均可）："
    else:
        header = f"用法（{joined}，子命令中英文均可）："
    lines = [header]
    order = (data.get("usage") or {}).get(side) or []
    for canonical in order:
        spec = (data.get("commands") or {}).get(canonical) or {}
        info = spec.get(side)
        if not isinstance(info, dict) or not info.get("help"):
            continue
        aliases = "/".join(str(a) for a in (spec.get("aliases") or []))
        if not aliases:
            continue
        args = str(info.get("args") or "").strip()
        line = f"{first} {aliases}" + (f" {args}" if args else "")
        lines.append(f"{line}    {info['help']}")
    return "\n".join(lines)


def build_ai_usage_line(used_prefixes: list[str] | tuple[str, ...] | None = None) -> str:
    """AI 对话命令的帮助行（单独拼接在 `_XTC_USAGE` 末尾；与 AI 功能一起演进）。"""
    spec = (load_command_defs().get("commands") or {}).get("ai") or {}
    info = spec.get("watch")
    if not isinstance(info, dict) or not info.get("help"):
        return ""
    forms = _display_prefixes("watch", used_prefixes)
    first = forms[0] if forms else ("/" + prefixes()[0])
    aliases = "/".join(str(a) for a in (spec.get("aliases") or []))
    args = str(info.get("args") or "").strip()
    line = f"{first} {aliases}" + (f" {args}" if args else "")
    return f"{line}    {info['help']}"
