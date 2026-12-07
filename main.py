from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, register

try:
    from .config import PluginSettings, migrate_rule_config
    from .onebot import AiocqhttpOneBotClient
    from .service import GroupCardKeeper
except ImportError:
    from config import PluginSettings, migrate_rule_config
    from onebot import AiocqhttpOneBotClient
    from service import GroupCardKeeper


@register(
    "astrbot_plugin_gcard_keeper",
    "Yis_Rime, fiatlux2333",
    "检测群名片变更，支持通知、机器人名片保护、违规名片恢复、成员名片锁定、通用名片恢复和定时轮询检测。",
    "1.3.6",
)
class GroupCardKeeperPlugin(Star):
    def __init__(
        self, context: Context, config: AstrBotConfig | dict[str, Any]
    ) -> None:
        super().__init__(context)
        self.context = context
        self.config = config
        self.settings = PluginSettings.from_mapping(config)
        self._keepers: dict[int, GroupCardKeeper] = {}
        self._ready_restored_bots: set[int] = set()
        self._ready_restore_locks: dict[int, asyncio.Lock] = {}
        self._registered_bots: set[int] = set()
        self._poll_tasks: dict[int, asyncio.Task] = {}
        self._retry_tasks: dict[int, asyncio.Task] = {}
        self._subscriptions: list[tuple[Any, str, Any]] = []
        self._callback_tasks: set[asyncio.Task] = set()
        self._connecting: dict[tuple[int, int | None], asyncio.Task] = {}
        self._terminated = False

    async def initialize(self) -> None:
        for guild_id, error in self.settings.invalid_patterns.items():
            logger.error("群 %s 的违规名片规则无效：%s", guild_id, error)
        for error in self.settings.config_errors:
            logger.error("群名片守护配置错误：%s", error)
        for warning in self.settings.config_warnings:
            logger.warning("群名片守护配置提示：%s", warning)
        if migrate_rule_config(self.config):
            save = getattr(self.config, "save_config", None)
            if callable(save):
                try:
                    save()
                except Exception:
                    logger.exception(
                        "保存群名片规则迁移结果失败，当前规则仍会生效，请检查配置文件写入权限。"
                    )
        # 插件热重载不触发平台加载事件，需要主动接管已有适配器。
        await self.on_platform_loaded()

    async def terminate(self) -> None:
        """插件卸载/停用时取消后台轮询任务，避免热重载后任务泄漏。"""
        self._terminated = True
        for keeper in self._keepers.values():
            keeper.close()
        for bot, event_name, callback in self._subscriptions:
            try:
                bot.unsubscribe(event_name, callback)
            except Exception:
                logger.exception("解绑群名片守护回调失败，旧回调已禁止处理事件。")
        self._subscriptions.clear()
        tasks = set(self._poll_tasks.values()) | set(self._retry_tasks.values())
        tasks |= self._callback_tasks | set(self._connecting.values())
        tasks.discard(asyncio.current_task())
        self._poll_tasks.clear()
        self._retry_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._keepers.clear()
        self._ready_restored_bots.clear()
        self._ready_restore_locks.clear()
        self._registered_bots.clear()
        self._connecting.clear()
        self._callback_tasks.clear()
        logger.info("群名片守护插件已停止，轮询任务已清理。")

    @filter.on_platform_loaded()
    async def on_platform_loaded(self) -> None:
        if self._terminated:
            return
        if self.context is None:
            return
        for platform in self.context.platform_manager.get_insts():
            if platform.meta().name != "aiocqhttp":
                continue
            bot = platform.bot
            bot_identity = id(bot)
            if bot_identity in self._registered_bots:
                continue

            async def on_connect(websocket: Any, current_bot: Any = bot) -> None:
                account = (
                    websocket.get("self_id") if isinstance(websocket, Mapping) else None
                )
                self._schedule_connect(current_bot, self._as_account_id(account))

            async def on_notice(event: Any, current_bot: Any = bot) -> None:
                task = asyncio.current_task()
                self._callback_tasks.add(task)
                try:
                    await self.on_aiocqhttp_notice(current_bot, event)
                finally:
                    self._callback_tasks.discard(task)

            bot.on_websocket_connection(on_connect)
            # 直接在 aiocqhttp 上注册原生 notice 处理器，绕过 AstrBot 消息管线。
            # notice 事件被转换成空消息（message_str=""）后会在管线的唤醒检查阶段
            # 被丢弃，无法到达 @filter.platform_adapter_type 处理器，因此改用原生回调。
            bot.on_notice()(on_notice)
            self._subscriptions.extend(
                [
                    (bot, "meta_event.lifecycle.connect", on_connect),
                    (bot, "notice", on_notice),
                ]
            )
            self._registered_bots.add(bot_identity)
            # aiocqhttp 1.4.x 没有公开的在线账号枚举接口。仅在此处读取连接表；
            # 未连接时等待 lifecycle，已有连接则按账号启动，不等待下一次重连。
            connections = getattr(bot, "_wsr_api_clients", {})
            if isinstance(connections, Mapping):
                for account in list(connections):
                    self._schedule_connect(bot, self._as_account_id(account))

    @staticmethod
    def _as_account_id(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _schedule_connect(self, bot: Any, self_id: int | None) -> None:
        if self._terminated:
            return
        key = (id(bot), self_id)
        task = self._connecting.get(key)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(self.on_aiocqhttp_connect(bot, self_id))
        self._connecting[key] = task
        task.add_done_callback(
            lambda done: (
                self._connecting.pop(key, None)
                if self._connecting.get(key) is done
                else None
            )
        )

    def _start_background_tasks(self, keeper: GroupCardKeeper, self_id: int) -> None:
        if self._terminated:
            return
        if self.settings.poll_enabled:
            task = self._poll_tasks.get(self_id)
            if task is None or task.done():
                self._poll_tasks[self_id] = asyncio.create_task(
                    self._poll_loop(keeper, self_id)
                )
        task = self._retry_tasks.get(self_id)
        if task is None or task.done():
            self._retry_tasks[self_id] = asyncio.create_task(
                self._retry_loop(keeper, self_id)
            )

    async def _retry_loop(self, keeper: GroupCardKeeper, self_id: int) -> None:
        while not self._terminated:
            await asyncio.sleep(30)
            try:
                await keeper.retry_pending_cards()
                if self_id not in self._ready_restored_bots:
                    if await keeper.restore_bot_cards_on_ready():
                        self._ready_restored_bots.add(self_id)
            except Exception:
                logger.exception("群名片恢复重试出错，将在下个周期继续。")

    def _get_keeper(self, self_id: int, client: Any) -> GroupCardKeeper:
        """取得（必要时创建）对应账号的 keeper，事件处理复用它以保留名片基线缓存。"""
        keeper = self._keepers.get(self_id)
        if keeper is None:
            keeper = GroupCardKeeper(self.settings, client, self_id, logger)
            self._keepers[self_id] = keeper
        else:
            keeper.client = client
        return keeper

    async def on_aiocqhttp_notice(self, bot: Any, event: Any) -> None:
        """aiocqhttp 原生 notice 回调，接收群名片和自身群成员关系变更。"""
        if self._terminated or not isinstance(event, Mapping):
            return
        if event.get("post_type") != "notice" or event.get("notice_type") not in {
            "group_card",
            "group_decrease",
            "group_increase",
        }:
            return
        self_id = event.get("self_id")
        try:
            numeric_self_id = int(self_id)
        except (TypeError, ValueError):
            logger.error("无法获取当前 OneBot 账号 ID，已忽略群通知事件。")
            return
        client = AiocqhttpOneBotClient(bot, numeric_self_id)
        keeper = self._get_keeper(numeric_self_id, client)
        # 即使协议端漏发连接元事件，也可通过通知启动兜底任务。
        self._start_background_tasks(keeper, numeric_self_id)
        if event.get("notice_type") != "group_card":
            await keeper.handle_group_membership_notice(event)
            return
        logger.info(
            "收到群名片变更事件：群=%s 用户=%s 旧名片=%s 新名片=%s",
            event.get("group_id"),
            event.get("user_id"),
            event.get("card_old"),
            event.get("card_new"),
        )
        await keeper.handle_group_card_notice(event)

    async def on_aiocqhttp_connect(self, bot: Any, self_id: int | None = None) -> None:
        if self._terminated:
            return
        try:
            if self_id is None:
                login_client = AiocqhttpOneBotClient(bot, None)
                login_info = await login_client.get_login_info()
                self_id = int(login_info["user_id"])
            lock = self._ready_restore_locks.setdefault(self_id, asyncio.Lock())
            async with lock:
                if self._terminated:
                    return
                client = AiocqhttpOneBotClient(bot, self_id)
                # 连接重试仍复用原 keeper，确保 notice 与轮询共享退群状态和基线。
                keeper = self._get_keeper(self_id, client)
                keeper.client = client
                await keeper.recheck_departed_groups()
                if self._terminated:
                    return
                if self_id not in self._ready_restored_bots:
                    restored = await keeper.restore_bot_cards_on_ready()
                    if restored:
                        self._ready_restored_bots.add(self_id)
                if self._terminated:
                    return
                self._start_background_tasks(keeper, self_id)
        except Exception:
            logger.exception("OneBot 连接后恢复机器人群名片失败，将在下次连接时重试。")

    async def _poll_loop(self, keeper: GroupCardKeeper, self_id: int) -> None:
        interval = self.settings.poll_interval
        logger.info("启动群名片定时轮询：账号=%d 间隔=%ds", self_id, interval)
        # 启动后先建基线缓存，再按间隔轮询，避免白白等一个完整周期。
        first_pass = True
        while True:
            try:
                if not first_pass:
                    await asyncio.sleep(interval)
                first_pass = False
                await keeper.poll_member_cards()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("群名片轮询出错，将在下个周期重试。")
