from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, register

try:
    from .config import PluginSettings
    from .onebot import AiocqhttpOneBotClient
    from .service import GroupCardKeeper
except ImportError:
    from config import PluginSettings
    from onebot import AiocqhttpOneBotClient
    from service import GroupCardKeeper


# 挂在 bot 对象上的注册标记：bot 在热重载后仍是同一实例，用它去重可避免
# 重复注册回调（旧标记若挂在插件实例上会随重载重置，导致回调越挂越多）。
_HOOKS_REGISTERED_ATTR = "_gcard_keeper_hooks_registered"
# 指向当前存活的插件实例。回调只捕获 bot、运行时再动态分发到这里，
# 从而避免闭包长期持有已被卸载的旧实例（内存泄漏 + 分发到失效实例）。
_ACTIVE_PLUGIN: GroupCardKeeperPlugin | None = None


@register(
    "astrbot_plugin_gcard_keeper",
    "Yis_Rime, fiatlux2333",
    "检测群名片变更，支持通知、机器人名片保护、违规名片恢复、成员名片锁定、通用名片恢复和定时轮询检测。",
    "v1.3.4",
)
class GroupCardKeeperPlugin(Star):
    def __init__(
        self, context: Context, config: AstrBotConfig | dict[str, Any]
    ) -> None:
        super().__init__(context)
        self.settings = PluginSettings.from_mapping(config)
        self._keepers: dict[int, GroupCardKeeper] = {}
        self._ready_restored_bots: set[int] = set()
        self._ready_restore_locks: dict[int, asyncio.Lock] = {}
        self._poll_tasks: dict[int, asyncio.Task] = {}
        # 声明自己为当前存活实例，供已注册在 bot 上的回调分发。热重载时新实例
        # 会覆盖此引用，旧实例在 terminate 中让位（见下）。
        global _ACTIVE_PLUGIN
        _ACTIVE_PLUGIN = self

    async def initialize(self) -> None:
        for guild_id, error in self.settings.invalid_patterns.items():
            logger.error("群 %s 的违规名片规则无效：%s", guild_id, error)

    async def terminate(self) -> None:
        """插件卸载/停用时取消后台轮询任务，避免热重载后任务泄漏。"""
        # 让位当前实例引用，使残留在 bot 上的回调在下一个实例接管前不再命中自己。
        # 仅当全局仍指向自己时才清空，避免新实例已在 __init__ 中接管后被误清。
        global _ACTIVE_PLUGIN
        if _ACTIVE_PLUGIN is self:
            _ACTIVE_PLUGIN = None
        tasks = list(self._poll_tasks.values())
        self._poll_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._keepers.clear()
        self._ready_restored_bots.clear()
        self._ready_restore_locks.clear()
        logger.info("群名片守护插件已停止，轮询任务已清理。")

    @filter.on_platform_loaded()
    async def on_platform_loaded(self) -> None:
        for platform in self.context.platform_manager.get_insts():
            if platform.meta().name != "aiocqhttp":
                continue
            bot = platform.bot
            # 去重标记挂在 bot 上：热重载后 bot 不变而插件实例会重建，若在实例上
            # 去重会导致每次重载都重复注册回调（旧回调仍绑在 bot 上无法解除）。
            if getattr(bot, _HOOKS_REGISTERED_ATTR, False):
                continue

            async def on_connect(websocket: Any, current_bot: Any = bot) -> None:
                plugin = _ACTIVE_PLUGIN
                if plugin is not None:
                    await plugin.on_aiocqhttp_connect(current_bot)

            async def on_notice(event: Any, current_bot: Any = bot) -> None:
                plugin = _ACTIVE_PLUGIN
                if plugin is not None:
                    await plugin.on_aiocqhttp_notice(current_bot, event)

            bot.on_websocket_connection(on_connect)
            # 直接在 aiocqhttp 上注册原生 notice 处理器，绕过 AstrBot 消息管线。
            # notice 事件被转换成空消息（message_str=""）后会在管线的唤醒检查阶段
            # 被丢弃，无法到达 @filter.platform_adapter_type 处理器，因此改用原生回调。
            bot.on_notice()(on_notice)
            setattr(bot, _HOOKS_REGISTERED_ATTR, True)

    def _get_keeper(self, self_id: int, client: Any) -> GroupCardKeeper:
        """取得（必要时创建）对应账号的 keeper，事件处理复用它以保留名片基线缓存。"""
        keeper = self._keepers.get(self_id)
        if keeper is None:
            keeper = GroupCardKeeper(self.settings, client, self_id, logger)
            self._keepers[self_id] = keeper
        return keeper

    async def on_aiocqhttp_notice(self, bot: Any, event: Any) -> None:
        """aiocqhttp 原生 notice 回调，直接接收群名片变更事件。"""
        if not isinstance(event, Mapping):
            return
        if (
            event.get("post_type") != "notice"
            or event.get("notice_type") != "group_card"
        ):
            return
        logger.info(
            "收到群名片变更事件：群=%s 用户=%s 旧名片=%s 新名片=%s",
            event.get("group_id"),
            event.get("user_id"),
            event.get("card_old"),
            event.get("card_new"),
        )
        self_id = event.get("self_id")
        try:
            numeric_self_id = int(self_id)
        except (TypeError, ValueError):
            logger.error("无法获取当前 OneBot 账号 ID，已忽略群名片事件。")
            return
        client = AiocqhttpOneBotClient(bot, numeric_self_id)
        keeper = self._get_keeper(numeric_self_id, client)
        await keeper.handle_group_card_notice(event)

    async def on_aiocqhttp_connect(self, bot: Any) -> None:
        try:
            login_client = AiocqhttpOneBotClient(bot, None)
            login_info = await login_client.get_login_info()
            self_id = int(login_info["user_id"])
            lock = self._ready_restore_locks.setdefault(self_id, asyncio.Lock())
            async with lock:
                if self_id in self._ready_restored_bots:
                    return
                client = AiocqhttpOneBotClient(bot, self_id)
                keeper = GroupCardKeeper(self.settings, client, self_id, logger)
                self._keepers[self_id] = keeper
                restored = await keeper.restore_bot_cards_on_ready()
                if restored:
                    self._ready_restored_bots.add(self_id)
                if self.settings.poll_enabled and self_id not in self._poll_tasks:
                    task = asyncio.create_task(self._poll_loop(keeper, self_id))
                    self._poll_tasks[self_id] = task
        except Exception:
            logger.exception("OneBot 连接后恢复机器人群名片失败，将在下次连接时重试。")

    async def _poll_loop(self, keeper: GroupCardKeeper, self_id: int) -> None:
        interval = self.settings.poll_interval
        logger.info(
            "启动群名片定时轮询：账号=%d 间隔=%ds", self_id, interval
        )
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
