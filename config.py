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
        if (
            separator != ":"
            or kind not in {"guild", "private"}
            or _normalize_id(raw_id) is None
        ):
            return None
        return cls(kind, int(raw_id))


def _coerce_rule_list(
    raw: Any, errors: list[str] | None = None, name: str = "规则"
) -> list[dict[str, Any]]:
    """兼容模板条目、旧对象列表、JSON 字符串和误粘贴为一条的 JSON 数组。"""
    errors = errors if errors is not None else []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            errors.append(f"{name} 不是有效的 JSON。")
            return []
    if not isinstance(raw, list):
        errors.append(f"{name} 必须是列表。")
        return []
    items: list[dict[str, Any]] = []
    for index, entry in enumerate(raw, 1):
        if isinstance(entry, str):
            try:
                entry = json.loads(entry)
            except (ValueError, TypeError):
                errors.append(f"{name} 第 {index} 条不是有效的 JSON 对象。")
                continue
        if isinstance(entry, dict):
            items.append(entry)
        elif isinstance(entry, list):
            items.extend(_coerce_rule_list(entry, errors, f"{name} 第 {index} 条"))
        else:
            errors.append(f"{name} 第 {index} 条必须是对象。")
    return items


def migrate_rule_config(config: dict[str, Any]) -> bool:
    """补齐新版表单的模板标记；有无法解析的条目时保留原始配置供修正。"""
    changed = False
    for key, template in (
        ("forbidden_keywords", "rule"),
        ("protected_members", "member"),
    ):
        errors: list[str] = []
        raw = config.get(key, [])
        rules = _coerce_rule_list(raw, errors, key)
        if errors:
            continue
        migrated = [{**rule, "__template_key": template} for rule in rules]
        if raw != migrated:
            config[key] = migrated
            changed = True
    return changed


def _normalize_id(value: Any) -> str | None:
    text = str(value).strip()
    if not text.isascii() or not text.isdigit() or int(text) <= 0:
        return None
    return str(int(text))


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

    config_errors: tuple[str, ...] = ()
    config_warnings: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, config: Mapping[str, Any]) -> PluginSettings:
        raw_rules_value = config.get("forbidden_keywords", [])
        patterns: dict[str, list[re.Pattern[str]]] = {}
        invalid_patterns: dict[str, str] = {}
        if not isinstance(raw_rules_value, (list, str)):
            invalid_patterns["*"] = "规则必须是列表格式。"
        errors: list[str] = []
        warnings: list[str] = []
        raw_rules = _coerce_rule_list(raw_rules_value, errors, "forbidden_keywords")
        for rule in raw_rules:
            guild_id = _normalize_id(rule.get("guild_id"))
            expression = rule.get("pattern")
            if guild_id is None or not isinstance(expression, str) or not expression:
                errors.append("forbidden_keywords 中的群号和非空正则必须有效。")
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
        poll_guilds = raw_poll_guilds if isinstance(raw_poll_guilds, list) else []
        try:
            poll_interval = int(config.get("poll_interval", 300))
        except (TypeError, ValueError):
            poll_interval = 300
        if poll_interval < 30:
            poll_interval = 30
        protected_cards: dict[tuple[str, str], str] = {}
        raw_protected = _coerce_rule_list(
            config.get("protected_members", []), errors, "protected_members"
        )
        for rule in raw_protected:
            guild_id = _normalize_id(rule.get("guild_id"))
            user_id = _normalize_id(rule.get("user_id"))
            card = rule.get("card")
            if guild_id is None or user_id is None or not isinstance(card, str):
                errors.append("protected_members 中的群号、QQ 号和名片字段必须有效。")
                continue
            protected_cards[(str(guild_id), str(user_id))] = card
        for (guild_id, user_id), card in protected_cards.items():
            if any(pattern.search(card) for pattern in patterns.get(guild_id, [])):
                warnings.append(
                    f"群 {guild_id} 成员 {user_id} 的锁定名片命中违规规则；"
                    "启用锁定时以锁定值为准。"
                )

        def id_set(values: list[Any], name: str) -> frozenset[str]:
            ids = set()
            for value in values:
                normalized = _normalize_id(value)
                if normalized is None:
                    errors.append(f"{name} 包含无效群号：{value!r}。")
                else:
                    ids.add(normalized)
            return frozenset(ids)

        exclude_ids = id_set(excludes, "revert_exclude_guilds")
        poll_ids = id_set(poll_guilds, "poll_guilds")
        # 非空但全部无效的筛选不能退化为“轮询所有群”。
        if poll_guilds and not poll_ids:
            poll_ids = frozenset({"invalid"})
        return cls(
            notification=str(config.get("notification", "")),
            notification_message=str(config.get("notification_message", "")),
            bot_nickname=str(config.get("bot_nickname", "")),
            revert_on_ready=bool(config.get("revert_on_ready", False)),
            revert_on_update=bool(config.get("revert_on_update", False)),
            revert_forbidden=bool(config.get("revert_forbidden", False)),
            revert_protected=bool(config.get("revert_protected", False)),
            revert_all_member_cards=bool(config.get("revert_all_member_cards", False)),
            revert_exclude_guilds=exclude_ids,
            poll_enabled=bool(config.get("poll_enabled", False)),
            poll_interval=poll_interval,
            poll_guilds=poll_ids,
            forbidden_patterns={
                guild_id: tuple(items) for guild_id, items in patterns.items()
            },
            protected_cards=protected_cards,
            invalid_patterns=invalid_patterns,
            config_errors=tuple(errors),
            config_warnings=tuple(warnings),
        )
