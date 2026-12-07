import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from helpers import make_logger

from service import GroupCardKeeper


# 测试只替代 AstrBot 注册层；实际 keeper、OneBot 路由和生命周期代码照常运行。
def load_plugin_class():
    api = ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = make_logger()
    event = ModuleType("astrbot.api.event")
    event.filter = SimpleNamespace(on_platform_loaded=lambda: lambda fn: fn)
    star = ModuleType("astrbot.api.star")
    star.Context = object
    star.Star = type("Star", (), {"__init__": lambda self, context: None})
    star.register = lambda *args: lambda cls: cls
    modules = {
        "astrbot": ModuleType("astrbot"),
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.star": star,
    }
    spec = importlib.util.spec_from_file_location(
        "keeper_test_main", Path(__file__).resolve().parents[1] / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module.GroupCardKeeperPlugin


Plugin = load_plugin_class()


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = Plugin(None, {"poll_enabled": True, "poll_guilds": ["123"]})
        self.bot = Mock()
        self.bot.call_action = AsyncMock(return_value={"user_id": 10})
        self.plugin._poll_loop = AsyncMock(side_effect=self.wait_forever)
        self.poll_keepers = []

    async def wait_forever(self, keeper, self_id):
        self.poll_keepers.append(keeper)
        await asyncio.Event().wait()

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def test_reconnect_keeps_poll_and_notices_on_same_keeper(self):
        keeper = self.plugin._get_keeper(10, Mock())
        keeper.restore_bot_cards_on_ready = AsyncMock(side_effect=[False, True])
        await self.plugin.on_aiocqhttp_connect(self.bot)
        task = self.plugin._poll_tasks[10]
        await asyncio.sleep(0)
        await self.plugin.on_aiocqhttp_connect(self.bot)
        await self.plugin.on_aiocqhttp_notice(
            self.bot,
            {
                "post_type": "notice",
                "notice_type": "group_decrease",
                "self_id": 10,
                "user_id": 10,
                "group_id": 123,
            },
        )
        self.assertIs(self.plugin._keepers[10], keeper)
        self.assertIs(self.plugin._poll_tasks[10], task)
        self.assertEqual(self.poll_keepers, [keeper])
        self.assertIn(123, keeper._departed_guilds)

    async def test_terminated_callbacks_cannot_restart_polling(self):
        await self.plugin.on_aiocqhttp_connect(self.bot)
        task = self.plugin._poll_tasks[10]
        await self.plugin.terminate()
        self.bot.call_action.reset_mock()
        await self.plugin.on_aiocqhttp_connect(self.bot)
        await self.plugin.on_aiocqhttp_notice(
            self.bot,
            {
                "post_type": "notice",
                "notice_type": "group_card",
                "self_id": 10,
                "group_id": 123,
                "user_id": 20,
                "card_old": "a",
                "card_new": "b",
            },
        )
        self.assertTrue(task.done())
        self.assertEqual(self.plugin._poll_tasks, {})
        self.assertEqual(self.plugin._keepers, {})
        self.bot.call_action.assert_not_awaited()

    async def test_terminate_during_connect_does_not_create_new_task(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def login(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"user_id": 10}

        self.bot.call_action.side_effect = login
        connecting = asyncio.create_task(self.plugin.on_aiocqhttp_connect(self.bot))
        await started.wait()
        await self.plugin.terminate()
        finish.set()
        await connecting
        self.assertEqual(self.plugin._poll_tasks, {})
        self.assertEqual(self.plugin._keepers, {})

    async def test_completed_poll_task_can_restart_on_reconnect(self):
        await self.plugin.on_aiocqhttp_connect(self.bot)
        task = self.plugin._poll_tasks[10]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.plugin.on_aiocqhttp_connect(self.bot)
        self.assertIsNot(self.plugin._poll_tasks[10], task)

    async def test_reconnect_rechecks_missed_join_without_polling(self):
        self.plugin = Plugin(None, {"poll_enabled": False})

        async def call_action(action, **params):
            if action == "get_login_info":
                return {"user_id": 10}
            if action == "get_group_member_info":
                self.assertEqual(
                    params,
                    {"group_id": 123, "user_id": 10, "self_id": 10, "no_cache": True},
                )
                return {"group_id": 123, "user_id": 10, "role": "member"}
            self.fail(f"Unexpected action: {action}")

        self.bot.call_action.side_effect = call_action
        await self.plugin.on_aiocqhttp_connect(self.bot)
        keeper = self.plugin._keepers[10]
        self.assertIsInstance(keeper, GroupCardKeeper)
        with patch("service.monotonic", return_value=1000) as clock:
            await self.plugin.on_aiocqhttp_notice(
                self.bot,
                {
                    "post_type": "notice",
                    "notice_type": "group_decrease",
                    "self_id": 10,
                    "user_id": 10,
                    "group_id": 123,
                },
            )
            clock.return_value = 1300
            await self.plugin.on_aiocqhttp_connect(self.bot)
        self.assertIs(self.plugin._keepers[10], keeper)
        self.assertNotIn(123, keeper._departed_guilds)
        self.assertEqual(self.plugin._poll_tasks, {})
        self.bot.call_action.assert_any_await(
            "get_group_member_info", group_id=123, user_id=10, self_id=10, no_cache=True
        )


if __name__ == "__main__":
    unittest.main()
