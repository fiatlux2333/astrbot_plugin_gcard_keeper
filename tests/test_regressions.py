import asyncio
import gc
import logging
import unittest
import weakref
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from helpers import FakeBot
from test_lifecycle import Plugin

from config import PluginSettings
from service import GroupCardKeeper


def notice(old="original", new="changed", **kwargs):
    return dict(
        dict(
            post_type="notice",
            notice_type="group_card",
            self_id=10,
            group_id=123,
            user_id=20,
            card_old=old,
            card_new=new,
        ),
        **kwargs,
    )


def membership(kind):
    return dict(
        post_type="notice", notice_type=kind, self_id=10, group_id=123, user_id=10
    )


def make_client():
    return SimpleNamespace(
        get_group_list=AsyncMock(return_value=[{"group_id": 123}]),
        get_group_member_list=AsyncMock(
            return_value=[{"user_id": 20, "card": "original"}]
        ),
        get_group_member_info=AsyncMock(
            return_value={"role": "admin", "card": "original"}
        ),
        set_group_card=AsyncMock(),
        send_group_message=AsyncMock(),
        send_private_message=AsyncMock(),
    )


class RegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = make_client()
        self.logger = Mock(spec=logging.Logger)
        self.settings = {"poll_enabled": True, "poll_guilds": ["123"]}

    def keeper(self, **settings):
        return GroupCardKeeper(
            PluginSettings.from_mapping({**self.settings, **settings}),
            self.client,
            10,
            self.logger,
        )

    async def echo_sequence(self, keeper, old, new, limit=6):
        pending = deque([notice(old, new)])
        current = new
        writes = []

        async def write(group_id, user_id, card):
            nonlocal current
            writes.append(card)
            if card != current:
                pending.append(notice(current, card))
                current = card

        self.client.set_group_card.side_effect = write
        processed = 0
        while pending and processed < limit:
            await keeper.handle_group_card_notice(pending.popleft())
            processed += 1
        return writes, len(pending)

    async def test_control_valid_old_card_settles_after_one_restore(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        writes, pending = await self.echo_sequence(keeper, "good", "bad")
        self.assertEqual((writes, pending), (["good"], 0))

    async def test_forbidden_restore_does_not_loop_between_two_invalid_cards(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        writes, pending = await self.echo_sequence(keeper, "bad-A", "bad-B")
        self.assertEqual(pending, 0, f"Unsettled echo loop; writes={writes}")

    async def test_protected_target_is_not_undone_by_forbidden_rule(self):
        keeper = self.keeper(
            revert_protected=True,
            revert_forbidden=True,
            protected_members=[{"guild_id": "123", "user_id": "20", "card": "fixed"}],
            forbidden_keywords=[{"guild_id": "123", "pattern": "fixed"}],
        )
        writes, pending = await self.echo_sequence(keeper, "fixed", "changed")
        self.assertEqual((writes, pending), (["fixed"], 0))

    async def test_terminate_blocks_api_writes_from_inflight_notice(self):
        plugin = Plugin(None, {"revert_all_member_cards": True})
        bot = SimpleNamespace(call_action=AsyncMock())
        started, finish = asyncio.Event(), asyncio.Event()
        writes = []

        async def action(name, **params):
            if name == "get_group_member_info":
                started.set()
                await finish.wait()
                return {"role": "admin"}
            if name == "set_group_card":
                writes.append((plugin._terminated, params["card"]))

        bot.call_action.side_effect = action
        task = asyncio.create_task(plugin.on_aiocqhttp_notice(bot, notice()))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await plugin.terminate()
        finally:
            finish.set()
            await task
        self.assertEqual(writes, [], f"API writes after terminate={writes}")

    async def test_terminate_blocks_remaining_startup_restores(self):
        plugin = Plugin(None, {"revert_on_ready": True, "bot_nickname": "fixed"})
        bot = SimpleNamespace(call_action=AsyncMock())
        started, finish = asyncio.Event(), asyncio.Event()
        writes = []

        async def action(name, **params):
            if name == "get_login_info":
                return {"user_id": 10}
            if name == "get_group_list":
                started.set()
                await finish.wait()
                return [{"group_id": group} for group in (123, 456, 789)]
            if name == "set_group_card":
                writes.append((plugin._terminated, params["group_id"]))

        bot.call_action.side_effect = action
        task = asyncio.create_task(plugin.on_aiocqhttp_connect(bot))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await plugin.terminate()
        finally:
            finish.set()
            await task
        self.assertEqual(writes, [], f"API writes after terminate={writes}")

    async def test_notice_from_previous_membership_cannot_overwrite_new_baseline(self):
        keeper = self.keeper(revert_all_member_cards=True)
        started, finish = asyncio.Event(), asyncio.Event()

        async def info(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"role": "admin"}

        self.client.get_group_member_info.side_effect = info
        task = asyncio.create_task(keeper.handle_group_card_notice(notice()))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await keeper.handle_group_membership_notice(membership("group_decrease"))
            await keeper.handle_group_membership_notice(membership("group_increase"))
            self.client.get_group_member_list.return_value = [
                {"user_id": 20, "card": "after-rejoin"}
            ]
            await keeper.poll_member_cards()
            self.assertEqual(keeper._card_cache[123][20], "after-rejoin")
        finally:
            finish.set()
            await task
        self.assertEqual(
            keeper._card_cache[123][20],
            "after-rejoin",
            f"Old notice wrote {self.client.set_group_card.await_args_list}",
        )

    async def test_poll_does_not_write_old_card_after_membership_changes(self):
        keeper = self.keeper(revert_all_member_cards=True)
        await keeper.poll_member_cards()
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        started, finish = asyncio.Event(), asyncio.Event()

        async def info(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"role": "admin"}

        self.client.get_group_member_info.side_effect = info
        task = asyncio.create_task(keeper.poll_member_cards())
        try:
            await asyncio.wait_for(started.wait(), 2)
            await keeper.handle_group_membership_notice(membership("group_decrease"))
            await keeper.handle_group_membership_notice(membership("group_increase"))
            self.client.get_group_member_list.return_value = [
                {"user_id": 20, "card": "after-rejoin"}
            ]
            await keeper.poll_member_cards()
        finally:
            finish.set()
            await task
        self.client.set_group_card.assert_not_awaited()

    async def test_terminated_plugin_unsubscribes_native_callbacks(self):
        bot = FakeBot()
        platform = SimpleNamespace(
            bot=bot, meta=lambda: SimpleNamespace(name="aiocqhttp")
        )
        context = SimpleNamespace(
            platform_manager=SimpleNamespace(get_insts=lambda: [platform])
        )
        plugin = Plugin(context, {})
        plugin.context = context
        await plugin.on_platform_loaded()
        ref = weakref.ref(plugin)
        await plugin.terminate()
        del plugin
        gc.collect()
        subscriptions = {
            event: len(funcs) for event, funcs in bot.subscribers.items() if funcs
        }
        self.assertIsNone(
            ref(), f"Plugin remains retained by native callbacks: {subscriptions}"
        )

    async def test_poll_and_delayed_notice_do_not_notify_same_change_twice(self):
        keeper = self.keeper(
            revert_all_member_cards=True,
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        await keeper.poll_member_cards()
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        await keeper.poll_member_cards()
        await keeper.handle_group_card_notice(notice())
        messages = [
            call.args[1] for call in self.client.send_group_message.await_args_list
        ]
        self.assertEqual(messages, ["original->changed"])

    async def test_stale_member_list_cannot_replace_newer_allowed_card(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        await keeper.poll_member_cards()
        started, finish = asyncio.Event(), asyncio.Event()

        async def old_members(*args, **kwargs):
            started.set()
            await finish.wait()
            return [{"user_id": 20, "card": "original"}]

        self.client.get_group_member_list.side_effect = old_members
        task = asyncio.create_task(keeper.poll_member_cards())
        try:
            await asyncio.wait_for(started.wait(), 2)
            await keeper.handle_group_card_notice(notice("original", "latest-valid"))
            self.assertEqual(keeper._card_cache[123][20], "latest-valid")
        finally:
            finish.set()
            await task
        self.client.get_group_member_list.side_effect = None
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "bad"}
        ]
        await keeper.poll_member_cards()
        self.client.set_group_card.assert_awaited_once_with(123, 20, "latest-valid")


if __name__ == "__main__":
    unittest.main(verbosity=2)
