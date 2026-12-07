from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Any

try:
    from .config import NotificationTarget, PluginSettings
    from .onebot import OneBotClient
except ImportError:
    from config import NotificationTarget, PluginSettings
    from onebot import OneBotClient


@dataclass
class PendingRestore:
    target: str
    generation: int
    retry_at: float = 0
    attempts: int = 0
    startup: bool = False


@dataclass
class RestoreEcho:
    old_card: str
    new_card: str
    expires_at: float
    awaiting_response: bool = True
    consumed: bool = False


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
        self._closed = False
        self._member_revisions: dict[tuple[int, int], int] = {}
        self._member_generations: dict[tuple[int, int], int] = {}
        self._departed_members: dict[tuple[int, int], float] = {}
        self._member_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._observed_cards: dict[tuple[int, int], str] = {}
        self._pending_restores: dict[tuple[int, int], PendingRestore] = {}
        self._echoes: dict[tuple[int, int], list[RestoreEcho]] = {}
        self._poll_changes: dict[tuple[int, int], tuple[str, str, float]] = {}
        self._pending_notifications: dict[tuple[int, int], tuple[str, str]] = {}
        self._notice_baselines: dict[tuple[int, int], str] = {}
        self._warned_unsafe_baseline: set[tuple[int, int]] = set()
        self._ready_completed_groups: set[int] = set()

    def close(self) -> None:
        """立即阻止等待中的操作发起后续 API 写入。"""
        self._closed = True
        self._pending_restores.clear()

    def _active(self, guild_id: int, generation: int) -> bool:
        return (
            not self._closed
            and guild_id not in self._departed_guilds
            and self._group_generations.get(guild_id, 0) == generation
        )

    def _operation_active(
        self, key: tuple[int, int], generation: int, revision: int
    ) -> bool:
        return (
            self._active(key[0], generation)
            and key not in self._departed_members
            and self._member_revisions.get(key, 0) == revision
        )

    def _touch_member(self, key: tuple[int, int]) -> int:
        revision = self._member_revisions.get(key, 0) + 1
        self._member_revisions[key] = revision
        self._touch_group_state(key[0])
        return revision

    def _member_lock(self, key: tuple[int, int]) -> asyncio.Lock:
        return self._member_locks.setdefault(key, asyncio.Lock())

    def _touch_group_state(self, guild_id: int) -> None:
        self._group_revisions[guild_id] = self._group_revisions.get(guild_id, 0) + 1

    def _clear_member_state(self, key: tuple[int, int]) -> None:
        """失效该成员的旧操作，保留递增版本，避免重入后旧请求重新匹配。"""
        self._touch_member(key)
        self._member_generations[key] = self._member_generations.get(key, 0) + 1
        self._card_cache.get(key[0], {}).pop(key[1], None)
        for store in (
            self._member_locks,
            self._observed_cards,
            self._pending_restores,
            self._echoes,
            self._poll_changes,
            self._pending_notifications,
            self._notice_baselines,
        ):
            store.pop(key, None)
        self._warned_unsafe_baseline.discard(key)

    def _clear_group_state(self, guild_id: int) -> None:
        """同步清理群状态，调用时不跨越 await，避免与 notice/轮询交错。"""
        self._group_generations[guild_id] = self._group_generations.get(guild_id, 0) + 1
        self._touch_group_state(guild_id)
        self._card_cache.pop(guild_id, None)
        self._group_name_cache.pop(guild_id, None)
        self._warned_no_permission.discard(guild_id)
        self._ready_completed_groups.discard(guild_id)
        self._poll_retry_after.pop(guild_id, None)
        self._poll_retry_delay.pop(guild_id, None)
        for store in (
            self._member_revisions,
            self._member_generations,
            self._departed_members,
            self._member_locks,
            self._observed_cards,
            self._pending_restores,
            self._echoes,
            self._poll_changes,
            self._pending_notifications,
            self._notice_baselines,
        ):
            for key in [key for key in store if key[0] == guild_id]:
                store.pop(key, None)
        self._warned_unsafe_baseline = {
            key for key in self._warned_unsafe_baseline if key[0] != guild_id
        }

    async def handle_group_membership_notice(
        self, raw_event: Mapping[str, Any]
    ) -> None:
        """自身离群清理全群，其他成员离群只失效其基线和恢复任务。"""
        if self._closed or raw_event.get("post_type") != "notice":
            return
        guild_id = self._as_id(raw_event.get("group_id"))
        user_id = self._as_id(raw_event.get("user_id"))
        notice_type = raw_event.get("notice_type")
        if (
            guild_id is None
            or user_id is None
            or notice_type not in {"group_decrease", "group_increase"}
        ):
            return
        if user_id != self.self_id:
            key = (guild_id, user_id)
            self._clear_member_state(key)
            if notice_type == "group_decrease":
                self._departed_members[key] = (
                    monotonic() + self._MEMBERSHIP_RECHECK_INTERVAL
                )
            else:
                self._departed_members.pop(key, None)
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

    async def _recheck_departed_member(self, key: tuple[int, int]) -> bool:
        """仅有新 notice/成员列表线索时限频复核，重试定时器不查询已退群成员。"""
        if key not in self._departed_members:
            return True
        now = monotonic()
        if now < self._departed_members[key]:
            return False
        generation = self._group_generations.get(key[0], 0)
        revision = self._member_revisions.get(key, 0)
        self._departed_members[key] = now + self._MEMBERSHIP_RECHECK_INTERVAL
        try:
            member = await self.client.get_group_member_info(*key, no_cache=True)
        except Exception:
            return False
        if (
            not self._active(key[0], generation)
            or self._member_revisions.get(key, 0) != revision
        ):
            return False
        if (
            not isinstance(member, Mapping)
            or self._as_id(member.get("group_id")) != key[0]
            or self._as_id(member.get("user_id")) != key[1]
            or member.get("role") not in {"member", "admin", "owner"}
            or "card" not in member
        ):
            return False
        self._clear_member_state(key)
        self._departed_members.pop(key, None)
        # 使用复核得到的当前值重新建基线，不继承离群前的目标。
        card = self._as_text(member["card"])
        await self._set_cached_card(*key, card)
        self._observed_cards[key] = card
        return True

    async def _recheck_departed_group(self, guild_id: int) -> bool:
        """限频复核自身成员信息，避免漏掉入群通知后永久停用该群。"""
        if self._closed:
            return False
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
        if self._closed or self._group_generations.get(guild_id, 0) != generation:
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
        if self._closed:
            return False
        if not self.settings.revert_on_ready or not self.settings.bot_nickname:
            return True
        generations = self._group_generations.copy()
        try:
            groups = await self.client.get_group_list()
        except Exception as exc:
            self.logger.error("获取群列表失败：%s", str(exc) or repr(exc))
            return False
        restored = True
        for group in groups:
            if self._closed:
                return False
            if not isinstance(group, Mapping):
                continue
            guild_id = self._as_id(group.get("group_id"))
            if guild_id is None or str(guild_id) in self.settings.revert_exclude_guilds:
                continue
            if guild_id in self._ready_completed_groups:
                continue
            generation = generations.get(guild_id, 0)
            if not self._active(guild_id, generation):
                restored = False
                continue
            key = (guild_id, self.self_id)
            async with self._member_lock(key):
                if not self._active(guild_id, generation):
                    restored = False
                    continue
                group_name = self._as_text(group.get("group_name"))
                if group_name:
                    self._group_name_cache[guild_id] = group_name
                revision = self._touch_member(key)
                pending = self._pending_for(
                    key, self.settings.bot_nickname, generation, startup=True
                )
                await self._set_cached_card(guild_id, self.self_id, pending.target)
                if not await self._attempt_restore(key, pending, revision):
                    restored = False
        return restored

    async def poll_member_cards(self) -> int:
        """定时轮询群成员名片，和缓存对比找出变化并恢复。

        首次轮询为通用恢复建立缓存；有明确固定目标的名片可以立即纠正。
        返回本轮检测到名片变化的成员数量。
        """
        if self._closed or not self.settings.poll_enabled:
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
        if self._closed:
            return []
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
            self._closed
            or guild_id in self._departed_guilds
            or monotonic() < self._poll_retry_after.get(guild_id, 0)
        ):
            return 0
        generation = self._group_generations.get(guild_id, 0)
        revisions = self._member_revisions.copy()
        try:
            members = await self.client.get_group_member_list(guild_id, no_cache=True)
        except Exception as exc:
            if not self._active(guild_id, generation):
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
        if not self._active(guild_id, generation):
            return 0
        if self._poll_retry_delay.pop(guild_id, None) is not None:
            self._poll_retry_after.pop(guild_id, None)
            self.logger.info(
                "账号 %s 群 %s 的成员列表轮询已恢复。", self.self_id, guild_id
            )
        changed = 0
        for member in members:
            if not self._active(guild_id, generation):
                break
            if not isinstance(member, Mapping):
                continue
            user_id = self._as_id(member.get("user_id"))
            if user_id is None or "card" not in member:
                continue
            key = (guild_id, user_id)
            async with self._member_lock(key):
                if key in self._departed_members:
                    if self._active(
                        guild_id, generation
                    ) and self._member_revisions.get(key, 0) == revisions.get(key, 0):
                        await self._recheck_departed_member(key)
                    # 即使已确认重新入群，也不使用复核前的旧列表继续处理。
                    continue
                if not self._operation_active(key, generation, revisions.get(key, 0)):
                    continue
                revision = self._touch_member(key)
                new_card = self._as_text(member["card"])
                changed += await self._process_card(
                    key, new_card, new_card, generation, revision, "poll"
                )
        return changed

    def _consume_echo(self, key: tuple[int, int], old_card: str, new_card: str) -> bool:
        now = monotonic()
        recent = [
            entry for entry in self._echoes.get(key, []) if entry.expires_at > now
        ]
        self._echoes[key] = recent
        for index, entry in enumerate(recent):
            if entry.old_card == old_card and entry.new_card == new_card:
                entry.consumed = True
                # API 仍在等待时允许同次回声重复上报；响应结束后移除已消费标记。
                if not entry.awaiting_response:
                    recent.pop(index)
                return True
        return False

    def _discard_echo(self, key: tuple[int, int], echo: RestoreEcho) -> None:
        # 仅移除本次请求的标记；即使期间发生新事件或退出重入也必须清理。
        recent = self._echoes.get(key)
        if recent is not None:
            self._echoes[key] = [entry for entry in recent if entry is not echo]

    async def handle_group_card_notice(self, raw_event: Mapping[str, Any]) -> None:
        if (
            self._closed
            or raw_event.get("post_type") != "notice"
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
        generation = self._group_generations.get(guild_id, 0)
        key = (guild_id, user_id)
        if not await self._recheck_departed_member(key):
            return
        if not self._active(guild_id, generation):
            return
        if self._consume_echo(key, old_card, new_card):
            return
        # 后续真实变更使历史回声失效，不能只凭五分钟内相同的新旧值吞事件。
        self._echoes.pop(key, None)
        # 入锁前保留最早的旧名片，并标记新通知已到达，阻止等待中的旧轮询写回。
        await self._ensure_baseline(guild_id, user_id, old_card)
        patterns = self.settings.forbidden_patterns.get(str(guild_id), ())
        if (
            self.settings.revert_forbidden
            and patterns
            and "card_old" in raw_event
            and not any(pattern.search(old_card) for pattern in patterns)
        ):
            # 保留排队事件携带的合法旧值，即使该处理器之后被更新版本跳过。
            self._notice_baselines[key] = old_card
        revision = self._touch_member(key)
        async with self._member_lock(key):
            if not self._operation_active(key, generation, revision):
                return
            if self._consume_echo(key, old_card, new_card):
                self._notice_baselines.pop(key, None)
                return
            previous = self._poll_changes.get(key)
            notify_change = True
            if (
                previous
                and previous[:2] == (old_card, new_card)
                and previous[2] > monotonic()
            ):
                notify_change = False
                # 时间窗口内再次真实改名也可能具有同样的新旧值；查询当前值，
                # 只忽略已被轮询处理、而当前名片不再等于事件新值的迟到通知。
                try:
                    member = await self.client.get_group_member_info(
                        guild_id, user_id, no_cache=True
                    )
                    if not self._operation_active(key, generation, revision):
                        return
                    if isinstance(member, Mapping) and "card" in member:
                        if self._as_text(member["card"]) != new_card:
                            self._notice_baselines.pop(key, None)
                            return
                        notify_change = True
                except Exception:
                    # 无法确认时优先守护，不能因为去重而吞掉真实变更。
                    pass
            if self._operation_active(key, generation, revision):
                await self._process_card(
                    key,
                    new_card,
                    self._notice_baselines.pop(
                        key, old_card if "card_old" in raw_event else None
                    ),
                    generation,
                    revision,
                    "notice",
                    notify_change,
                )

    def _target_for(
        self,
        key: tuple[int, int],
        baseline: str,
        new_card: str,
        event_old_card: str | None = None,
    ) -> str | None:
        guild_id, user_id = key
        excluded = str(guild_id) in self.settings.revert_exclude_guilds
        if user_id == self.self_id:
            if (
                self.settings.revert_on_update
                and self.settings.bot_nickname
                and not excluded
            ):
                return self.settings.bot_nickname
            return None
        expected = self.settings.protected_cards.get((str(guild_id), str(user_id)))
        if self.settings.revert_protected and expected is not None:
            return expected
        if self.settings.revert_all_member_cards and not excluded:
            return baseline
        patterns = self.settings.forbidden_patterns.get(str(guild_id), ())
        if self.settings.revert_forbidden and any(
            pattern.search(new_card) for pattern in patterns
        ):
            if event_old_card is not None and not any(
                pattern.search(event_old_card) for pattern in patterns
            ):
                # 缓存可能漏掉排队或丢失的合法变更；当前事件的合法旧值更接近本次修改。
                return event_old_card
            if not any(pattern.search(baseline) for pattern in patterns):
                return baseline
            if key not in self._warned_unsafe_baseline:
                self._warned_unsafe_baseline.add(key)
                self.logger.warning(
                    "群 %s 成员 %s 的新旧名片均违规，"
                    "没有安全的恢复目标，已跳过以避免循环。",
                    guild_id,
                    user_id,
                )
        return None

    async def _process_card(
        self,
        key: tuple[int, int],
        new_card: str,
        old_hint: str | None,
        generation: int,
        revision: int,
        source: str,
        notify_change: bool = True,
    ) -> int:
        guild_id, user_id = key
        if not self._operation_active(key, generation, revision):
            return 0
        cache = self._card_cache.setdefault(guild_id, {})
        first_seen = user_id not in cache
        baseline = cache.get(user_id, old_hint or "")
        observed = self._observed_cards.get(key, baseline)
        if source != "notice" and observed != new_card:
            self._echoes.pop(key, None)
        changed = observed != new_card and not (first_seen and source == "poll")
        self._observed_cards[key] = new_card
        if changed and notify_change:
            # 被新 notice 中断的 poll 可以由后续同成员操作接续通知，避免漏报。
            self._pending_notifications[key] = (observed, new_card)
            if source == "poll":
                self._poll_changes[key] = (observed, new_card, monotonic() + 300)
        target = self._target_for(
            key, baseline, new_card, old_hint if source == "notice" else None
        )
        pending = self._pending_restores.get(key)
        if pending and pending.startup:
            target = pending.target
        await self._set_cached_card(
            guild_id, user_id, new_card if target is None else target
        )
        if target is not None and new_card != target:
            pending = self._pending_for(key, target, generation)
            await self._attempt_restore(key, pending, revision)
        else:
            self._pending_restores.pop(key, None)
            if pending and pending.startup and new_card == pending.target:
                self._ready_completed_groups.add(guild_id)
        if notify_change and self._operation_active(key, generation, revision):
            notification = self._pending_notifications.pop(key, None)
            if notification:
                await self._notify(guild_id, user_id, *notification, generation)
        return int(changed)

    def _pending_for(
        self,
        key: tuple[int, int],
        target: str,
        generation: int,
        startup: bool = False,
    ) -> PendingRestore:
        pending = self._pending_restores.get(key)
        if (
            pending is None
            or pending.target != target
            or pending.generation != generation
        ):
            pending = PendingRestore(target, generation, startup=startup)
            self._pending_restores[key] = pending
        elif startup:
            pending.startup = True
        return pending

    def _defer_restore(
        self, key: tuple[int, int], pending: PendingRestore, detail: str
    ) -> None:
        pending.attempts += 1
        delay = min(30 * 2 ** min(pending.attempts - 1, 4), 300)
        pending.retry_at = monotonic() + delay
        log = self.logger.warning if pending.attempts == 1 else self.logger.debug
        log(
            "恢复群 %s 成员 %s 的名片失败，保留目标并在 %s 秒后重试：%s",
            *key,
            delay,
            detail,
        )

    async def _attempt_restore(
        self, key: tuple[int, int], pending: PendingRestore, revision: int
    ) -> bool:
        guild_id, user_id = key
        if (
            not self._operation_active(key, pending.generation, revision)
            or monotonic() < pending.retry_at
        ):
            return False
        if user_id != self.self_id:
            permitted = await self._bot_is_admin(guild_id)
            if not self._operation_active(key, pending.generation, revision):
                return False
            if not permitted:
                self._defer_restore(key, pending, "机器人权限不足或查询失败")
                return False
        # 修改 API 之前登记回声，兼容事件先于 API 响应到达。
        echo = RestoreEcho(
            self._observed_cards.get(key, ""), pending.target, monotonic() + 300
        )
        self._echoes[key] = [*self._echoes.get(key, [])[-7:], echo]
        try:
            await self.client.set_group_card(guild_id, user_id, pending.target)
        except asyncio.CancelledError:
            self._discard_echo(key, echo)
            raise
        except Exception as exc:
            self._discard_echo(key, echo)
            if self._operation_active(key, pending.generation, revision):
                self._defer_restore(key, pending, str(exc) or repr(exc))
            return False
        echo.awaiting_response = False
        if echo.consumed:
            self._discard_echo(key, echo)
        if not self._operation_active(key, pending.generation, revision):
            return False
        self._pending_restores.pop(key, None)
        if pending.startup:
            self._ready_completed_groups.add(guild_id)
        self._observed_cards[key] = pending.target
        self.logger.info(
            "已恢复群 %s 成员 %s 的名片为：%s", guild_id, user_id, pending.target
        )
        return True

    async def retry_pending_cards(self) -> None:
        """仅复查失败的成员；即使关闭全群轮询，也能限频重试恢复。"""
        for key, pending in list(self._pending_restores.items()):
            if self._closed:
                return
            if monotonic() < pending.retry_at:
                continue
            async with self._member_lock(key):
                if self._pending_restores.get(key) is not pending or not self._active(
                    key[0], pending.generation
                ):
                    continue
                revision = self._member_revisions.get(key, 0)
                try:
                    member = await self.client.get_group_member_info(
                        *key, no_cache=True
                    )
                    if not isinstance(member, Mapping) or "card" not in member:
                        raise ValueError("成员信息缺少 card 字段，暂不修改名片")
                except Exception as exc:
                    if self._operation_active(key, pending.generation, revision):
                        self._defer_restore(key, pending, str(exc) or repr(exc))
                    continue
                if not self._operation_active(key, pending.generation, revision):
                    continue
                revision = self._touch_member(key)
                await self._process_card(
                    key,
                    self._as_text(member["card"]),
                    pending.target,
                    pending.generation,
                    revision,
                    "retry",
                )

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
            if (
                not self._closed
                and guild_id not in self._departed_guilds
                and (guild_id, user_id) not in self._departed_members
            ):
                self._card_cache.setdefault(guild_id, {})[user_id] = card
                self._touch_group_state(guild_id)

    async def _notify(
        self,
        guild_id: int,
        user_id: int,
        old_card: str,
        new_card: str,
        generation: int | None = None,
    ) -> None:
        if generation is None:
            generation = self._group_generations.get(guild_id, 0)
        key = (guild_id, user_id)
        member_generation = self._member_generations.get(key, 0)
        if (
            not self._active(guild_id, generation)
            or key in self._departed_members
            or not self.settings.notification.strip()
        ):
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
            if (
                not message.strip()
                or not self._active(guild_id, generation)
                or key in self._departed_members
                or self._member_generations.get(key, 0) != member_generation
            ):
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
