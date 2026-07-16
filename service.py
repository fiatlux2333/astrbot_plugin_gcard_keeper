from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

try:
    from .config import NotificationTarget, PluginSettings
    from .onebot import OneBotClient
except ImportError:
    from config import NotificationTarget, PluginSettings
    from onebot import OneBotClient


class GroupCardKeeper:
    def __init__(
        self,
        settings: PluginSettings,
        client: OneBotClient,
        self_id: int,
        logger: logging.Logger,
    ) -> None:
        self.settings = settings
        self.client = client
        self.self_id = self_id
        self.logger = logger
        self._card_cache: dict[int, dict[int, str]] = {}
        self._group_name_cache: dict[int, str] = {}
        self._cache_lock = asyncio.Lock()
        self._warned_no_permission: set[int] = set()
        # 记录本插件最近一次主动写入的名片值，用于识别并忽略随之而来的回声 notice，
        # 避免机器人自己改名片被当成一次真实变更而重复通知。键为 (群号, 成员)。
        self._self_set_cards: dict[tuple[int, int], str] = {}

    async def restore_bot_cards_on_ready(self) -> bool:
        if not self.settings.revert_on_ready or not self.settings.bot_nickname:
            return True
        try:
            groups = await self.client.get_group_list()
        except Exception as exc:
            self.logger.error("获取群列表失败：%s", exc)
            return False
        restored = True
        for group in groups:
            guild_id = self._as_id(group.get("group_id"))
            if guild_id is None or str(guild_id) in self.settings.revert_exclude_guilds:
                continue
            group_name = self._as_text(group.get("group_name"))
            if group_name:
                self._group_name_cache[guild_id] = group_name
            try:
                await self._apply_card(
                    guild_id, self.self_id, self.settings.bot_nickname
                )
            except Exception as exc:
                restored = False
                self.logger.error("恢复群 %s 的机器人名片失败：%s", guild_id, exc)
        return restored

    async def poll_member_cards(self) -> int:
        """定时轮询群成员名片，和缓存对比找出变化并恢复。

        首次轮询只建立缓存不触发恢复，避免启动时把所有名片都“恢复”一遍。
        返回本轮检测到名片变化的成员数量。
        """
        if not self.settings.poll_enabled:
            return 0
        try:
            guild_ids = await self._resolve_poll_guilds()
        except Exception as exc:
            self.logger.error("轮询群名片：获取群列表失败：%s", exc)
            return 0
        changed = 0
        for guild_id in guild_ids:
            changed += await self._poll_single_group(guild_id)
        if changed:
            self.logger.info("轮询检测到 %d 名成员名片变化。", changed)
        return changed

    async def _resolve_poll_guilds(self) -> list[int]:
        if self.settings.poll_guilds:
            # 逐条解析：单个非数字群号只跳过并告警，不影响其余群的轮询。
            result: list[int] = []
            for gid in self.settings.poll_guilds:
                if str(gid) in self.settings.revert_exclude_guilds:
                    continue
                guild_id = self._as_id(gid)
                if guild_id is None:
                    self.logger.warning("轮询群号 %r 不是有效数字，已跳过。", gid)
                    continue
                result.append(guild_id)
            return result
        groups = await self.client.get_group_list()
        result: list[int] = []
        for group in groups:
            guild_id = self._as_id(group.get("group_id"))
            if (
                guild_id is None
                or str(guild_id) in self.settings.revert_exclude_guilds
            ):
                continue
            group_name = self._as_text(group.get("group_name"))
            if group_name:
                self._group_name_cache[guild_id] = group_name
            result.append(guild_id)
        return result

    async def _poll_single_group(self, guild_id: int) -> int:
        try:
            members = await self.client.get_group_member_list(
                guild_id, no_cache=True
            )
        except Exception as exc:
            self.logger.error("轮询群 %s 成员列表失败：%s", guild_id, exc)
            return 0
        changed = 0
        for member in members:
            if not isinstance(member, dict):
                continue
            user_id = self._as_id(member.get("user_id"))
            if user_id is None:
                continue
            new_card = self._as_text(member.get("card"))
            async with self._cache_lock:
                cache = self._card_cache.setdefault(guild_id, {})
                if user_id not in cache:
                    # 首次见到该成员（首轮轮询或新入群）：以当前名片建立基线，不触发恢复，
                    # 避免把尚未记录基线的成员误“恢复”成空名片。
                    cache[user_id] = new_card
                    continue
                old_card = cache[user_id]
                if old_card == new_card:
                    continue
            changed += 1
            restored_to = await self._restore_on_poll(
                guild_id, user_id, old_card, new_card
            )
            async with self._cache_lock:
                self._card_cache.setdefault(guild_id, {})[user_id] = restored_to
            await self._notify(guild_id, user_id, old_card, new_card)
        return changed

    async def _restore_on_poll(
        self,
        guild_id: int,
        user_id: int,
        old_card: str,
        new_card: str,
    ) -> str:
        """执行恢复并返回应当写入缓存的值（恢复目标值或当前值）。"""
        if user_id == self.self_id:
            if await self._restore_bot_card(guild_id, new_card):
                return self.settings.bot_nickname
            return new_card
        if await self._restore_protected_card(guild_id, user_id, new_card):
            return self.settings.protected_cards.get(
                (str(guild_id), str(user_id)), new_card
            )
        if await self._restore_all_card(guild_id, user_id, new_card, old_card):
            return old_card
        if await self._restore_forbidden_card(guild_id, user_id, old_card, new_card):
            return old_card
        return new_card

    async def handle_group_card_notice(self, raw_event: Mapping[str, Any]) -> None:
        if (
            raw_event.get("post_type") != "notice"
            or raw_event.get("notice_type") != "group_card"
        ):
            return
        guild_id = self._as_id(raw_event.get("group_id"))
        user_id = self._as_id(raw_event.get("user_id"))
        old_card = self._as_text(raw_event.get("card_old"))
        new_card = self._as_text(raw_event.get("card_new"))
        if guild_id is None or user_id is None or old_card == new_card:
            return

        if self._consume_self_echo(guild_id, user_id, new_card):
            # 回声事件：名片已是本插件刚写入的值，只刷新缓存基线，不重复恢复/通知。
            await self._set_cached_card(guild_id, user_id, new_card)
            return

        cache_value = new_card
        if user_id == self.self_id:
            if await self._restore_bot_card(guild_id, new_card):
                cache_value = self.settings.bot_nickname
        else:
            reverted = await self._restore_protected_card(guild_id, user_id, new_card)
            if reverted:
                cache_value = self.settings.protected_cards.get(
                    (str(guild_id), str(user_id)), new_card
                )
            else:
                # 「通用名片恢复」以基线（被改动前应恢复成的值）为准，避免因机器人自己
                # 调用 set_group_card 触发的回声事件而在新旧名片之间反复横跳。
                baseline = await self._ensure_baseline(guild_id, user_id, old_card)
                reverted = await self._restore_all_card(
                    guild_id, user_id, new_card, baseline
                )
                if reverted:
                    cache_value = baseline
                else:
                    if await self._restore_forbidden_card(
                        guild_id, user_id, old_card, new_card
                    ):
                        cache_value = old_card

        await self._set_cached_card(guild_id, user_id, cache_value)
        await self._notify(guild_id, user_id, old_card, new_card)

    async def _restore_bot_card(self, guild_id: int, new_card: str) -> bool:
        if (
            not self.settings.revert_on_update
            or not self.settings.bot_nickname
            or str(guild_id) in self.settings.revert_exclude_guilds
            or new_card == self.settings.bot_nickname
        ):
            return False
        try:
            await self._apply_card(guild_id, self.self_id, self.settings.bot_nickname)
        except Exception as exc:
            self.logger.error("恢复群 %s 的机器人名片失败：%s", guild_id, exc)
            return False
        return True

    async def _restore_protected_card(
        self, guild_id: int, user_id: int, new_card: str
    ) -> bool:
        expected = self.settings.protected_cards.get(
            (str(guild_id), str(user_id))
        )
        if (
            not self.settings.revert_protected
            or expected is None
            or new_card == expected
        ):
            return False
        if not await self._bot_is_admin(guild_id):
            return False
        try:
            await self._apply_card(guild_id, user_id, expected)
            self.logger.info(
                "已恢复群 %s 成员 %s 的名片为锁定值：%s",
                guild_id,
                user_id,
                expected,
            )
        except Exception as exc:
            self.logger.error("恢复群 %s 的成员名片失败：%s", guild_id, exc)
            return False
        return True

    async def _restore_all_card(
        self,
        guild_id: int,
        user_id: int,
        new_card: str,
        baseline: str,
    ) -> bool:
        if (
            not self.settings.revert_all_member_cards
            or str(guild_id) in self.settings.revert_exclude_guilds
            or new_card == baseline
        ):
            return False
        if not await self._bot_is_admin(guild_id):
            return False
        try:
            await self._apply_card(guild_id, user_id, baseline)
            self.logger.info(
                "已恢复群 %s 成员 %s 的名片为基线值：%s",
                guild_id,
                user_id,
                baseline,
            )
        except Exception as exc:
            self.logger.error("恢复群 %s 的成员名片失败：%s", guild_id, exc)
            return False
        return True

    async def _restore_forbidden_card(
        self,
        guild_id: int,
        user_id: int,
        old_card: str,
        new_card: str,
    ) -> bool:
        patterns = self.settings.forbidden_patterns.get(str(guild_id), ())
        if (
            not self.settings.revert_forbidden
            or not patterns
            or not any(pattern.search(new_card) for pattern in patterns)
        ):
            return False
        if not await self._bot_is_admin(guild_id):
            return False
        try:
            await self._apply_card(guild_id, user_id, old_card)
        except Exception as exc:
            self.logger.error("恢复群 %s 的成员名片失败：%s", guild_id, exc)
            return False
        return True

    async def _bot_is_admin(self, guild_id: int) -> bool:
        """检查机器人在该群是否为管理员/群主，不足权限时打印一次诊断日志。"""
        try:
            self_member = await self.client.get_group_member_info(
                guild_id, self.self_id, no_cache=True
            )
        except Exception as exc:
            self.logger.error("获取群 %s 机器人自身信息失败：%s", guild_id, exc)
            return False
        role = self_member.get("role")
        if role in {"admin", "owner"}:
            return True
        if guild_id not in self._warned_no_permission:
            self._warned_no_permission.add(guild_id)
            self.logger.warning(
                "群 %s 的机器人身份为 %r（非管理员/群主），无法为他人恢复名片，已跳过。"
                "如需恢复成员名片，请让机器人成为该群管理员或群主。",
                guild_id,
                role,
            )
        return False

    async def _ensure_baseline(
        self, guild_id: int, user_id: int, event_old_card: str
    ) -> str:
        """返回成员名片基线（被改动前应恢复成的值），首次见到该成员时以事件旧值初始化。"""
        async with self._cache_lock:
            cache = self._card_cache.setdefault(guild_id, {})
            if user_id not in cache:
                cache[user_id] = event_old_card
            return cache[user_id]

    async def _set_cached_card(
        self, guild_id: int, user_id: int, card: str
    ) -> None:
        async with self._cache_lock:
            self._card_cache.setdefault(guild_id, {})[user_id] = card

    async def _apply_card(self, guild_id: int, user_id: int, card: str) -> None:
        """由本插件主动写名片：写入后记录期望值，用于识别随之而来的回声 notice。

        记录放在写入成功之后，回声事件必然晚于本次调用返回，因此不存在先收到
        回声再落记录的竞态。异常沿用调用方原有的 try/except 处理。
        """
        await self.client.set_group_card(guild_id, user_id, card)
        self._self_set_cards[(guild_id, user_id)] = card

    def _consume_self_echo(
        self, guild_id: int, user_id: int, new_card: str
    ) -> bool:
        """识别并消费机器人自身 set_group_card 触发的回声 notice。

        协议端在机器人改名片后会再推一条 group_card 通知；若不区分会导致
        重复通知（及无意义的二次恢复判定）。以最近一次主动写入的期望值比对，
        命中即视为回声并消费该记录（同步无 await，事件循环内为原子操作）。
        """
        key = (guild_id, user_id)
        expected = self._self_set_cards.get(key)
        if expected is not None and expected == new_card:
            del self._self_set_cards[key]
            return True
        return False

    async def _notify(
        self,
        guild_id: int,
        user_id: int,
        old_card: str,
        new_card: str,
    ) -> None:
        if not self.settings.notification.strip():
            return
        target = NotificationTarget.parse(self.settings.notification)
        if target is None:
            self.logger.warning(
                "通知目标 %r 无效，将发送到原群", self.settings.notification
            )
            target = NotificationTarget("original", None)
        if not self.settings.notification_message.strip():
            return
        try:
            member, group_name = await self._get_notification_context(
                guild_id, user_id
            )
            message = self._render_message(
                member, group_name, guild_id, user_id, old_card, new_card
            )
            if not message.strip():
                return
            if target.kind == "private":
                await self.client.send_private_message(target.id, message)
            else:
                target_id = guild_id if target.kind == "original" else target.id
                await self.client.send_group_message(target_id, message)
        except Exception as exc:
            self.logger.error("发送群名片变更通知失败：%s", exc)

    async def _get_notification_context(
        self, guild_id: int, user_id: int
    ) -> tuple[dict[str, Any], str]:
        member = await self.client.get_group_member_info(guild_id, user_id)
        group_name = self._group_name_cache.get(guild_id)
        if group_name is None:
            groups = await self.client.get_group_list()
            for item in groups:
                item_id = self._as_id(item.get("group_id"))
                if item_id is None:
                    continue
                name = self._as_text(item.get("group_name"))
                if name:
                    self._group_name_cache[item_id] = name
            group_name = self._group_name_cache.get(guild_id, "")
        return member, group_name

    def _render_message(
        self,
        member: Mapping[str, Any],
        group_name: str,
        guild_id: int,
        user_id: int,
        old_card: str,
        new_card: str,
    ) -> str:
        values = {
            "{userName}": str(member.get("card") or member.get("nickname") or user_id),
            "{userId}": str(user_id),
            "{guildName}": group_name or str(guild_id),
            "{guildId}": str(guild_id),
            "{oldCard}": old_card or "无",
            "{newCard}": new_card or "无",
        }
        message = self.settings.notification_message
        for variable, value in values.items():
            message = message.replace(variable, value)
        return message

    @staticmethod
    def _as_id(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _as_text(value: Any) -> str:
        return "" if value is None else str(value)
