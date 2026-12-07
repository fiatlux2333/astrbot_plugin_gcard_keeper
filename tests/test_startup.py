import asyncio
import unittest
from unittest.mock import AsyncMock

from helpers import FakeBot, context_for
from test_lifecycle import Plugin
from test_regressions import notice


class StartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugins = []

    def plugin(self, bot, **config):
        plugin = Plugin(context_for(bot), config)
        self.plugins.append(plugin)
        return plugin

    async def asyncTearDown(self):
        for plugin in self.plugins:
            await plugin.terminate()

    async def settle(self, plugin):
        await asyncio.gather(*list(plugin._connecting.values()))
        await asyncio.sleep(0)

    async def test_reload_attaches_online_bot_and_restarts_polling(self):
        bot = FakeBot([10])
        old = self.plugin(bot, poll_enabled=True)
        await old.initialize()
        await self.settle(old)
        old_task = old._poll_tasks[10]
        await old.terminate()
        new = self.plugin(bot, poll_enabled=True)
        await new.initialize()
        await self.settle(new)
        self.assertTrue(old_task.done())
        self.assertIn(10, new._poll_tasks)
        self.assertEqual(len(bot.subscribers["notice"]), 1)
        self.assertEqual(len(bot.subscribers["meta_event.lifecycle.connect"]), 1)
        self.assertTrue(
            any(
                call.args[0] == "get_group_list"
                for call in bot.call_action.await_args_list
            )
        )

    async def test_cold_start_waits_for_connection_then_routes_each_account(self):
        bot = FakeBot()
        plugin = self.plugin(bot, poll_enabled=True)
        await plugin.initialize()
        bot.call_action.assert_not_awaited()
        for self_id in (10, 11):
            await bot.emit("meta_event.lifecycle.connect", {"self_id": self_id})
        await self.settle(plugin)
        self.assertEqual(set(plugin._poll_tasks), {10, 11})
        self.assertEqual(
            {call.kwargs["self_id"] for call in bot.call_action.await_args_list},
            {10, 11},
        )

    async def test_repeated_platform_hooks_are_idempotent(self):
        bot = FakeBot([10])
        plugin = self.plugin(bot, poll_enabled=True)
        await plugin.initialize()
        await self.settle(plugin)
        task = plugin._poll_tasks[10]
        await plugin.on_platform_loaded()
        await plugin.on_platform_loaded()
        await self.settle(plugin)
        self.assertIs(plugin._poll_tasks[10], task)
        self.assertEqual(len(bot.subscribers["notice"]), 1)

    async def test_notice_recovers_missing_connection_event(self):
        bot = FakeBot()
        bot.call_action.return_value = {"role": "admin"}
        plugin = self.plugin(bot, poll_enabled=False, revert_all_member_cards=True)
        await plugin.initialize()
        await bot.emit("notice", notice())
        bot.call_action.assert_any_await(
            "set_group_card", group_id=123, user_id=20, card="original", self_id=10
        )
        self.assertIn(10, plugin._retry_tasks)

    async def test_terminate_cancels_native_callback_and_removes_subscriptions(self):
        bot = FakeBot()
        plugin = self.plugin(bot, revert_all_member_cards=True)
        await plugin.initialize()
        started = asyncio.Event()

        async def wait_for_permission(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        bot.call_action.side_effect = wait_for_permission
        event = asyncio.create_task(bot.emit("notice", notice()))
        await asyncio.wait_for(started.wait(), 1)
        await plugin.terminate()
        await asyncio.gather(event, return_exceptions=True)
        self.assertTrue(event.cancelled())
        self.assertFalse(any(bot.subscribers.values()))
        self.assertEqual(plugin._callback_tasks, set())
        bot.call_action.assert_awaited_once()

    async def test_terminate_cancels_pending_startup(self):
        bot = FakeBot([10])
        plugin = self.plugin(bot, revert_on_ready=True, bot_nickname="fixed")
        started = asyncio.Event()

        async def wait_for_groups(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        bot.call_action.side_effect = wait_for_groups
        await plugin.initialize()
        await asyncio.wait_for(started.wait(), 1)
        tasks = list(plugin._connecting.values())
        await plugin.terminate()
        self.assertTrue(all(task.done() for task in tasks))
        self.assertEqual(plugin._retry_tasks, {})
        bot.call_action.assert_awaited_once()

    async def test_online_startup_restores_bot_without_waiting_for_reconnect(self):
        bot = FakeBot([10])
        bot.call_action.return_value = [{"group_id": 123}]
        plugin = self.plugin(bot, revert_on_ready=True, bot_nickname="fixed")
        await plugin.initialize()
        await self.settle(plugin)
        bot.call_action.assert_any_await(
            "set_group_card", group_id=123, user_id=10, card="fixed", self_id=10
        )

    async def test_maintenance_retries_with_full_polling_disabled(self):
        bot = FakeBot()
        plugin = self.plugin(bot)
        keeper = plugin._get_keeper(10, bot)
        keeper.retry_pending_cards = AsyncMock(
            side_effect=lambda: setattr(plugin, "_terminated", True)
        )
        # 单次定时唤醒，避免真实等待 30 秒。
        from unittest.mock import patch

        with patch("asyncio.sleep", new=AsyncMock()):
            await plugin._retry_loop(keeper, 10)
        keeper.retry_pending_cards.assert_awaited_once()
