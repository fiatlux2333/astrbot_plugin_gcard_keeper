from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class NotificationTarget:
    kind: Literal["original", "guild", "private"]
    id: int | None

    @classmethod
    def parse(cls, value: str) -> NotificationTarget | None:
        value = value.strip()
        if not value:
            return None
        if value == "original":
            return cls("original", None)
        kind, separator, raw_id = value.partition(":")
        if separator != ":" or kind not in {"guild", "private"} or not raw_id.isdigit():
            return None
        return cls(kind, int(raw_id))


def _coerce_rule_list(raw: Any) -> list[dict[str, Any]]:
    """将配置项规范化为 dict 列表。

    AstrBot WebUI 对 ``list[object]`` 类型在不同版本下序列化方式不一致：
    较新版本会渲染嵌套子字段并直接存为 dict 列表，部分版本则把每条规则
    以 JSON 字符串形式存进列表。这里两种形态都兼容，并额外兼容「整个
    配置值本身就是一个 JSON 字符串」的退化情况。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, dict):
            items.append(entry)
        elif isinstance(entry, str):
            try:
                parsed = json.loads(entry)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict):
                items.append(parsed)
    return items


@dataclass(frozen=True)
class PluginSettings:
    notification: str = ""
    notification_message: str = ""
    bot_nickname: str = ""
    revert_on_ready: bool = False
    revert_on_update: bool = False
    revert_forbidden: bool = False
    revert_protected: bool = False
    revert_all_member_cards: bool = False
    revert_exclude_guilds: frozenset[str] = frozenset()
    poll_enabled: bool = False
    poll_interval: int = 300
    poll_guilds: frozenset[str] = frozenset()
    forbidden_patterns: dict[str, tuple[re.Pattern[str], ...]] = field(
        default_factory=dict
    )
    protected_cards: dict[tuple[str, str], str] = field(default_factory=dict)
    invalid_patterns: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, config: Mapping[str, Any]) -> PluginSettings:
        raw_rules_value = config.get("forbidden_keywords", [])
        patterns: dict[str, list[re.Pattern[str]]] = {}
        invalid_patterns: dict[str, str] = {}
        if not isinstance(raw_rules_value, (list, str)):
            invalid_patterns["*"] = "规则必须是列表格式。"
        raw_rules = _coerce_rule_list(raw_rules_value)
        for rule in raw_rules:
            guild_id = rule.get("guild_id")
            expression = rule.get("pattern")
            if guild_id is None or expression is None:
                continue
            if not isinstance(expression, str):
                invalid_patterns[str(guild_id)] = "正则表达式必须是字符串。"
                continue
            try:
                compiled = re.compile(expression)
            except re.error as exc:
                invalid_patterns[str(guild_id)] = str(exc)
                continue
            patterns.setdefault(str(guild_id), []).append(compiled)
        raw_excludes = config.get("revert_exclude_guilds", [])
        excludes = raw_excludes if isinstance(raw_excludes, list) else []
        raw_poll_guilds = config.get("poll_guilds", [])
        poll_guilds = (
            raw_poll_guilds if isinstance(raw_poll_guilds, list) else []
        )
        try:
            poll_interval = int(config.get("poll_interval", 300))
        except (TypeError, ValueError):
            poll_interval = 300
        if poll_interval < 30:
            poll_interval = 30
        protected_cards: dict[tuple[str, str], str] = {}
        raw_protected = _coerce_rule_list(config.get("protected_members", []))
        for rule in raw_protected:
            guild_id = rule.get("guild_id")
            user_id = rule.get("user_id")
            card = rule.get("card")
            if guild_id is None or user_id is None or not isinstance(card, str):
                continue
            protected_cards[(str(guild_id), str(user_id))] = card
        return cls(
            notification=str(config.get("notification", "")),
            notification_message=str(config.get("notification_message", "")),
            bot_nickname=str(config.get("bot_nickname", "")),
            revert_on_ready=bool(config.get("revert_on_ready", False)),
            revert_on_update=bool(config.get("revert_on_update", False)),
            revert_forbidden=bool(config.get("revert_forbidden", False)),
            revert_protected=bool(config.get("revert_protected", False)),
            revert_all_member_cards=bool(
                config.get("revert_all_member_cards", False)
            ),
            revert_exclude_guilds=frozenset(str(item) for item in excludes),
            poll_enabled=bool(config.get("poll_enabled", False)),
            poll_interval=poll_interval,
            poll_guilds=frozenset(str(item) for item in poll_guilds),
            forbidden_patterns={
                guild_id: tuple(items) for guild_id, items in patterns.items()
            },
            protected_cards=protected_cards,
            invalid_patterns=invalid_patterns,
        )
