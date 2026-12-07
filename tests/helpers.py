import asyncio
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


def make_logger() -> Mock:
    """仅模拟插件使用的日志接口，不创建日志器。"""
    return Mock(spec=["debug", "info", "warning", "error", "exception"])


class FakeBot:
    """aiocqhttp 的订阅接口替身；不启动服务器，不发送真实 OneBot 请求。"""

    def __init__(self, accounts=()):
        self.subscribers = defaultdict(set)
        self._wsr_api_clients = {str(account): object() for account in accounts}
        self.call_action = AsyncMock(return_value=[])

    def on_websocket_connection(self, callback):
        self.subscribers["meta_event.lifecycle.connect"].add(callback)

    def on_notice(self):
        def register(callback):
            self.subscribers["notice"].add(callback)
            return callback

        return register

    def unsubscribe(self, event, callback):
        self.subscribers[event].discard(callback)

    async def emit(self, event, payload):
        await asyncio.gather(
            *(callback(payload) for callback in self.subscribers[event])
        )


def context_for(bot):
    platform = SimpleNamespace(bot=bot, meta=lambda: SimpleNamespace(name="aiocqhttp"))
    return SimpleNamespace(
        platform_manager=SimpleNamespace(get_insts=lambda: [platform])
    )
