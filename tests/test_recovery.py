import asyncio
import logging
import unittest
from unittest.mock import Mock, patch

from test_regressions import make_client, notice

from config import PluginSettings
from service import GroupCardKeeper


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = make_client()
        self.logger = Mock(spec=logging.Logger)

    def keeper(self, **settings):
        return GroupCardKeeper(
            PluginSettings.from_mapping(settings), self.client, 10, self.logger
        )

    async def test_failure_keeps_target_and_retries_all_modes_without_polling(self):
        configs = [
            {"revert_all_member_cards": True},
            {
                "revert_protected": True,
                "protected_members": [
                    {"guild_id": "123", "user_id": "20", "card": "original"}
                ],
            },
            {
                "revert_forbidden": True,
                "forbidden_keywords": [{"guild_id": "123", "pattern": "changed"}],
            },
            {"revert_on_update": True, "bot_nickname": "original"},
        ]
        for config in configs:
            with self.subTest(config=config):
                self.client = make_client()
                self.client.get_group_member_info.return_value = {
                    "role": "admin",
                    "card": "changed",
                }
                self.client.set_group_card.side_effect = TimeoutError()
                keeper = self.keeper(**config)
                user_id = 10 if config.get("revert_on_update") else 20
                with patch("service.monotonic", return_value=1000) as clock:
                    await keeper.handle_group_card_notice(notice(user_id=user_id))
                    self.assertEqual(keeper._card_cache[123][user_id], "original")
                    self.client.set_group_card.assert_awaited_once()
                    self.client.set_group_card.side_effect = None
                    clock.return_value = 1029
                    await keeper.retry_pending_cards()
                    self.client.set_group_card.assert_awaited_once()
                    clock.return_value = 1030
                    await keeper.retry_pending_cards()
                    self.assertEqual(self.client.set_group_card.await_count, 2)
                    self.assertEqual(keeper._pending_restores, {})
                    self.assertEqual(keeper._card_cache[123][user_id], "original")

    async def test_permission_recovery_and_retry_backoff(self):
        keeper = self.keeper(revert_all_member_cards=True)
        self.client.get_group_member_info.return_value = {
            "role": "member",
            "card": "changed",
        }
        now = 1000
        with patch("service.monotonic", return_value=now) as clock:
            await keeper.handle_group_card_notice(notice())
            for delay in (30, 60, 120, 240, 300):
                self.assertEqual(
                    keeper._pending_restores[(123, 20)].retry_at, now + delay
                )
                now += delay
                clock.return_value = now
                await keeper.retry_pending_cards()
            self.client.set_group_card.assert_not_awaited()
            self.client.get_group_member_info.return_value = {
                "role": "admin",
                "card": "changed",
            }
            clock.return_value = keeper._pending_restores[(123, 20)].retry_at
            await keeper.retry_pending_cards()
        self.client.set_group_card.assert_awaited_once_with(123, 20, "original")

    async def test_pending_forbidden_restore_accepts_manual_valid_correction(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "changed"}],
        )
        with patch("service.monotonic", return_value=1000) as clock:
            self.client.set_group_card.side_effect = TimeoutError()
            await keeper.handle_group_card_notice(notice())
            self.client.get_group_member_info.return_value = {"card": "latest-valid"}
            clock.return_value = 1030
            await keeper.retry_pending_cards()
        self.assertEqual(keeper._pending_restores, {})
        self.assertEqual(keeper._card_cache[123][20], "latest-valid")
        self.client.set_group_card.assert_awaited_once()

    async def test_poll_retries_without_repeating_failure_notification(self):
        keeper = self.keeper(
            poll_enabled=True,
            poll_guilds=["123"],
            revert_all_member_cards=True,
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        with patch("service.monotonic", return_value=1000) as clock:
            await keeper.poll_member_cards()
            self.client.get_group_member_list.return_value = [
                {"user_id": 20, "card": "changed"}
            ]
            self.client.set_group_card.side_effect = TimeoutError()
            await keeper.poll_member_cards()
            await keeper.poll_member_cards()
            self.client.set_group_card.assert_awaited_once()
            self.client.set_group_card.side_effect = None
            clock.return_value = 1030
            await keeper.poll_member_cards()
        self.assertEqual(self.client.set_group_card.await_count, 2)
        self.client.send_group_message.assert_awaited_once_with(
            123, "original->changed"
        )

    async def test_fixed_target_is_checked_on_first_poll(self):
        for user_id in (10, 20):
            with self.subTest(user_id=user_id):
                self.client = make_client()
                self.client.get_group_member_list.return_value = [
                    {"user_id": user_id, "card": "wrong"}
                ]
                keeper = self.keeper(
                    poll_enabled=True,
                    poll_guilds=["123"],
                    revert_on_update=True,
                    bot_nickname="fixed",
                    revert_protected=True,
                    protected_members=[
                        {"guild_id": "123", "user_id": "20", "card": "fixed"}
                    ],
                )
                await keeper.poll_member_cards()
                self.client.set_group_card.assert_awaited_once_with(
                    123, user_id, "fixed"
                )

    async def test_correct_protected_card_is_not_undone_by_generic_rule(self):
        keeper = self.keeper(
            revert_all_member_cards=True,
            revert_protected=True,
            protected_members=[{"guild_id": "123", "user_id": "20", "card": "fixed"}],
        )
        await keeper.handle_group_card_notice(notice("old", "fixed"))
        self.client.set_group_card.assert_not_awaited()
        self.assertEqual(keeper._card_cache[123][20], "fixed")

    async def test_duplicate_notice_is_ignored_after_confirming_current_card(self):
        keeper = self.keeper(
            poll_enabled=True,
            poll_guilds=["123"],
            revert_all_member_cards=True,
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        await keeper.poll_member_cards()
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        await keeper.poll_member_cards()
        self.client.get_group_member_info.return_value = {
            "role": "admin",
            "card": "original",
        }
        await keeper.handle_group_card_notice(notice())
        self.client.set_group_card.assert_awaited_once()
        self.client.send_group_message.assert_awaited_once()

    async def test_real_repeated_change_is_not_swallowed_as_duplicate(self):
        keeper = self.keeper(
            poll_enabled=True,
            poll_guilds=["123"],
            revert_all_member_cards=True,
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        await keeper.poll_member_cards()
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        await keeper.poll_member_cards()
        self.client.get_group_member_info.return_value = {
            "role": "admin",
            "card": "changed",
        }
        await keeper.handle_group_card_notice(notice())
        self.assertEqual(self.client.set_group_card.await_count, 2)
        self.assertEqual(self.client.send_group_message.await_count, 2)

    async def test_notice_during_permission_lookup_supersedes_poll(self):
        keeper = self.keeper(
            poll_enabled=True, poll_guilds=["123"], revert_all_member_cards=True
        )
        await keeper.poll_member_cards()
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        started, finish = asyncio.Event(), asyncio.Event()

        async def permission(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"role": "admin"}

        self.client.get_group_member_info.side_effect = permission
        polling = asyncio.create_task(keeper.poll_member_cards())
        await asyncio.wait_for(started.wait(), 1)
        event = asyncio.create_task(
            keeper.handle_group_card_notice(notice("changed", "newer"))
        )
        await asyncio.sleep(0)
        finish.set()
        await asyncio.gather(polling, event)
        self.client.set_group_card.assert_awaited_once_with(123, 20, "original")

    async def test_close_prevents_notification_after_context_lookup(self):
        keeper = self.keeper(notification="original", notification_message="changed")
        started, finish = asyncio.Event(), asyncio.Event()

        async def info(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"card": "changed"}

        self.client.get_group_member_info.side_effect = info
        task = asyncio.create_task(keeper.handle_group_card_notice(notice()))
        await asyncio.wait_for(started.wait(), 1)
        keeper.close()
        finish.set()
        await task
        self.client.send_group_message.assert_not_awaited()

    async def test_overlapping_poll_and_notice_still_notify_once(self):
        keeper = self.keeper(
            poll_enabled=True,
            poll_guilds=["123"],
            revert_all_member_cards=True,
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        await keeper.poll_member_cards()
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        started, finish = asyncio.Event(), asyncio.Event()

        async def info(group_id, user_id, **kwargs):
            if user_id == 10:
                started.set()
                await finish.wait()
            return {"role": "admin", "card": "changed"}

        self.client.get_group_member_info.side_effect = info
        polling = asyncio.create_task(keeper.poll_member_cards())
        await asyncio.wait_for(started.wait(), 1)
        event = asyncio.create_task(keeper.handle_group_card_notice(notice()))
        await asyncio.sleep(0)
        finish.set()
        await asyncio.gather(polling, event)
        self.client.set_group_card.assert_awaited_once_with(123, 20, "original")
        self.client.send_group_message.assert_awaited_once_with(
            123, "original->changed"
        )

    async def test_partial_startup_failure_does_not_rewrite_successful_groups(self):
        keeper = self.keeper(revert_on_ready=True, bot_nickname="fixed")
        self.client.get_group_list.return_value = [{"group_id": 123}, {"group_id": 456}]

        async def write(group_id, *args):
            if group_id == 456:
                raise TimeoutError()

        self.client.set_group_card.side_effect = write
        with patch("service.monotonic", return_value=1000) as clock:
            self.assertFalse(await keeper.restore_bot_cards_on_ready())
            self.client.set_group_card.reset_mock()
            self.assertFalse(await keeper.restore_bot_cards_on_ready())
            self.client.set_group_card.assert_not_awaited()
            clock.return_value = 1030
            self.client.set_group_card.side_effect = None
            self.assertTrue(await keeper.restore_bot_cards_on_ready())
        self.client.set_group_card.assert_awaited_once_with(456, 10, "fixed")
