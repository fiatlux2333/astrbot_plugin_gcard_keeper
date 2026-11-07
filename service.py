from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from time import monotonic
from typing import Any

try:
    from .config import NotificationTarget, PluginSettings
    from .onebot import OneBotClient
except ImportError:
    from config import NotificationTarget, PluginSettings
    from onebot import OneBotClient


class GroupCardKeeper:
    _MEMBERSHIP_RECHECK_INTERVAL = 300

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
        self._departed_guilds: set[int] = set()
        self._missing_poll_guilds: set[int] = set()
        self._poll_retry_after: dict[int, float] = {}
        self._poll_retry_delay: dict[int, int] = {}
        # revision 保护查询期间的新缓存，generation 隔离退群/重入前后的请求。
        self._group_revisions: dict[int, int] = {}
        self._group_generations: dict[int, int] = {}
        self._membership_retry_after: dict[int, float] = {}

    def _touch_group_state(self, guild_id: int) -> None:
        self._group_revisions[guild_id] = self._group_revisions.get(guild_id, 0) + 1

    def _clear_group_state(self, guild_id: int) -> None:
        """同步清理群状态，调用时不跨越 await，避免与 notice/轮询交错。"""
        self._group_generations[guild_id] = self._group_generations.get(guild_id, 0) + 1
        self._touch_group_state(guild_id)
        self._card_cache.pop(guild_id, None)
        self._group_name_cache.pop(guild_id, None)
        self._warned_no_permission.discard(guild_id)
        self._poll_retry_after.pop(guild_id, None)
        self._poll_retry_delay.pop(guild_id, None)

    async def handle_group_membership_notice(
        self, raw_event: Mapping[str, Any]
    ) -> None:
        """仅处理当前账号自身的退群/入群，防止协议端旧群列表重新启用已退群。"""
        if (
            raw_event.get("post_type") != "notice"
            or self._as_id(raw_event.get("user_id")) != self.self_id
        ):
            return
        guild_id = self._as_id(raw_event.get("group_id"))
        notice_type = raw_event.get("notice_type")
        if guild_id is None or notice_type not in {"group_decrease", "group_increase"}:
            return
        self._clear_group_state(guild_id)
        if notice_type == "group_decrease":
            if guild_id not in self._departed_guilds:
                self.logger.info(
                    "账号 %s 已退出群 %s，停止该群轮询并清理名片缓存。",
                    self.self_id,
                    guild_id,
                )
            self._departed_guilds.add(guild_id)
            self._membership_retry_after[guild_id] = (
                monotonic() + self._MEMBERSHIP_RECHECK_INTERVAL
            )
        else:
            self._departed_guilds.discard(guild_id)
            self._missing_poll_guilds.discard(guild_id)
            self._membership_retry_after.pop(guild_id, None)

    async def _recheck_departed_group(self, guild_id: int) -> bool:
        """限频复核自身成员信息，避免漏掉入群通知后永久停用该群。"""
        if guild_id not in self._departed_guilds:
            return True
        now = monotonic()
        if now < self._membership_retry_after.get(guild_id, 0):
            return False
        generation = self._group_generations.get(guild_id, 0)
        # await 前预留下一次复核时间，使并发轮询/notice 共用限频。
        self._membership_retry_after[guild_id] = now + self._MEMBERSHIP_RECHECK_INTERVAL
        try:
            member = await self.client.get_group_member_info(
                guild_id, self.self_id, no_cache=True
            )
        except Exception as exc:
            self.logger.debug(
                "账号 %s 群 %s 的成员身份复核失败，保持暂停：%s",
                self.self_id,
                guild_id,
                str(exc) or repr(exc),
            )
            return False
        if self._group_generations.get(guild_id, 0) != generation:
            return False
        if (
            not isinstance(member, Mapping)
            or self._as_id(member.get("group_id")) != guild_id
            or self._as_id(member.get("user_id")) != self.self_id
            or member.get("role") not in {"member", "admin", "owner"}
        ):
            return False
        self._clear_group_state(guild_id)
        self._departed_guilds.discard(guild_id)
        self._missing_poll_guilds.discard(guild_id)
        self._membership_retry_after.pop(guild_id, None)
        self.logger.info(
            "账号 %s 已确认在群 %s 中，解除退群暂停并重新建立名片基线。",
            self.self_id,
            guild_id,
        )
        return True

    async def recheck_departed_groups(self) -> None:
        """重连时复核已到期的退群标记，也适用于未开启轮询的账号。"""
        for guild_id in list(self._departed_guilds):
            await self._recheck_departed_group(guild_id)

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
                await self.client.set_group_card(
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
            self.logger.error(
                "账号 %s 轮询群名片：获取群列表失败：%s",
                self.self_id,
                str(exc) or repr(exc),
            )
            return 0
        changed = 0
        for guild_id in guild_ids:
            changed += await self._poll_single_group(guild_id)
        if changed:
            self.logger.info("轮询检测到 %d 名成员名片变化。", changed)
        return changed

    async def _resolve_poll_guilds(self) -> list[int]:
        # 配置是筛选条件，不能代替当前账号实际加入的群列表。
        revisions = self._group_revisions.copy()
        groups = await self.client.get_group_list()
        joined: dict[int, str] = {}
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            guild_id = self._as_id(group.get("group_id"))
            if guild_id is None:
                continue
            if not await self._recheck_departed_group(guild_id):
                continue
            joined[guild_id] = self._as_text(group.get("group_name"))
        configured = {
            guild_id
            for value in self.settings.poll_guilds
            if (guild_id := self._as_id(value)) is not None
        }
        excluded = {
            guild_id
            for value in self.settings.revert_exclude_guilds
            if (guild_id := self._as_id(value)) is not None
        }
        missing = configured - joined.keys() - excluded
        for guild_id in sorted(missing - self._missing_poll_guilds):
            self.logger.info(
                "账号 %s 的群列表中没有配置的轮询群 %s，已跳过；请核对是否已退群。",
                self.self_id,
                guild_id,
            )
        self._missing_poll_guilds = missing
        active = set(joined) - excluded
        if self.settings.poll_guilds:
            active &= configured
        tracked = (
            self._card_cache.keys()
            | self._group_name_cache.keys()
            | self._poll_retry_after.keys()
            | self._warned_no_permission
        )
        # 未列入轮询的已加入群仍可能通过 notice 守护，不能清掉它们的基线。
        for guild_id in tracked - joined.keys():
            # 旧列表不应覆盖查询期间刚收到的通知或刚写入的基线。
            if self._group_revisions.get(guild_id, 0) == revisions.get(guild_id, 0):
                self._clear_group_state(guild_id)
        for guild_id in active:
            group_name = joined[guild_id]
            if group_name:
                self._group_name_cache[guild_id] = group_name
        return sorted(active)

    async def _poll_single_group(self, guild_id: int) -> int:
        if (
            guild_id in self._departed_guilds
            or monotonic() < self._poll_retry_after.get(guild_id, 0)
        ):
            return 0
        generation = self._group_generations.get(guild_id, 0)
        try:
            members = await self.client.get_group_member_list(guild_id, no_cache=True)
        except Exception as exc:
            if self._group_generations.get(guild_id, 0) != generation:
                return 0
            detail = str(exc) or repr(exc)
            error = f"{detail} {getattr(exc, 'result', '')}".upper()
            if "AUTHORITY_FAIL" in error or "0X899" in error:
                previous_delay = self._poll_retry_delay.get(guild_id, 0)
                delay = min(
                    max(1800, self.settings.poll_interval, previous_delay * 2), 21600
                )
                self._poll_retry_delay[guild_id] = delay
                self._poll_retry_after[guild_id] = monotonic() + delay
                log = self.logger.debug if previous_delay else self.logger.warning
                log(
                    "账号 %s 轮询群 %s 成员列表被拒绝，%s 秒后重试"
                    "（持续失败时退避至最长 6 小时）；请核对群成员身份及接口权限：%s",
                    self.self_id,
                    guild_id,
                    delay,
                    detail,
                )
            else:
                self.logger.error(
                    "账号 %s 轮询群 %s 成员列表失败：%s", self.self_id, guild_id, detail
                )
            return 0
        if self._group_generations.get(guild_id, 0) != generation:
            return 0
        if self._poll_retry_delay.pop(guild_id, None) is not None:
            self._poll_retry_after.pop(guild_id, None)
            self.logger.info(
                "账号 %s 群 %s 的成员列表轮询已恢复。", self.self_id, guild_id
            )
        changed = 0
        for member in members:
            if self._group_generations.get(guild_id, 0) != generation:
                break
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
                    self._touch_group_state(guild_id)
                    continue
                old_card = cache[user_id]
                if old_card == new_card:
                    continue
            changed += 1
            restored_to = await self._restore_on_poll(
                guild_id, user_id, old_card, new_card
            )
            if self._group_generations.get(guild_id, 0) != generation:
                break
            await self._set_cached_card(guild_id, user_id, restored_to)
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
        if not await self._recheck_departed_group(guild_id):
            return
        self._touch_group_state(guild_id)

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
            await self.client.set_group_card(
                guild_id, self.self_id, self.settings.bot_nickname
            )
        except Exception as exc:
            self.logger.error("恢复群 %s 的机器人名片失败：%s", guild_id, exc)
            return False
        return True

    async def _restore_protected_card(
        self, guild_id: int, user_id: int, new_card: str
    ) -> bool:
        expected = self.settings.protected_cards.get((str(guild_id), str(user_id)))
        if (
            not self.settings.revert_protected
            or expected is None
            or new_card == expected
        ):
            return False
        if not await self._bot_is_admin(guild_id):
            return False
        try:
            await self.client.set_group_card(guild_id, user_id, expected)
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
            await self.client.set_group_card(guild_id, user_id, baseline)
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
            await self.client.set_group_card(guild_id, user_id, old_card)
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
                self._touch_group_state(guild_id)
            return cache[user_id]

    async def _set_cached_card(self, guild_id: int, user_id: int, card: str) -> None:
        async with self._cache_lock:
            if guild_id not in self._departed_guilds:
                self._card_cache.setdefault(guild_id, {})[user_id] = card
                self._touch_group_state(guild_id)

    async def _notify(
        self,
        guild_id: int,
        user_id: int,
        old_card: str,
        new_card: str,
    ) -> None:
        if guild_id in self._departed_guilds or not self.settings.notification.strip():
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
            member, group_name = await self._get_notification_context(guild_id, user_id)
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
