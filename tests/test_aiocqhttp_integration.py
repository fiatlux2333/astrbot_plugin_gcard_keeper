"""安装了 aiocqhttp 时额外验证真实事件总线；QQ API 使用替身。"""

import asyncio
import unittest
from unittest.mock import AsyncMock

from helpers import context_for
from test_lifecycle import Plugin
from test_regressions import notice

try:
    from aiocqhttp import CQHttp
except ImportError:
    CQHttp = None


@unittest.skipIf(CQHttp is None, "aiocqhttp 的可选集成测试依赖未安装完整")
class AiocqhttpIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_notice_works_before_and_after_reload(self):
        bot = CQHttp("gcard_integration")
        bot._wsr_api_clients["10"] = object()
        bot.call_action = AsyncMock(return_value={"role": "admin", "card": "original"})
        context = context_for(bot)
        for _ in range(2):
            plugin = Plugin(context, {"revert_all_member_cards": True})
            try:
                await plugin.initialize()
                await asyncio.gather(*list(plugin._connecting.values()))
                bot.call_action.reset_mock()
                await bot._handle_event(notice())
                bot.call_action.assert_any_await(
                    "set_group_card",
                    group_id=123,
                    user_id=20,
                    card="original",
                    self_id=10,
                )
            finally:
                await plugin.terminate()
            self.assertFalse(any(bot._bus._subscribers.values()))

    async def test_echo_before_api_response_does_not_deadlock_or_loop(self):
        bot = CQHttp("gcard_echo")
        plugin = Plugin(context_for(bot), {"revert_all_member_cards": True})
        bot.call_action = AsyncMock()

        async def action(name, **params):
            if name == "get_group_member_info":
                return {"role": "admin"}
            if name == "set_group_card":
                # 协议端可能在 set_group_card 响应返回之前上报名片通知。
                await bot._handle_event(notice("changed", "original"))

        bot.call_action.side_effect = action
        try:
            await plugin.initialize()
            await asyncio.wait_for(bot._handle_event(notice()), 1)
            self.assertEqual(
                sum(
                    call.args[0] == "set_group_card"
                    for call in bot.call_action.await_args_list
                ),
                1,
            )
        finally:
            await plugin.terminate()
