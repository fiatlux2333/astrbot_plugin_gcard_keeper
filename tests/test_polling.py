import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from helpers import make_logger

from config import PluginSettings
from service import GroupCardKeeper


class PollingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Mock()
        self.client.get_group_list = AsyncMock(
            return_value=[
                {"group_id": 123, "group_name": "test"},
                {"group_id": 456},
            ]
        )
        self.client.get_group_member_list = AsyncMock(
            return_value=[
                {"user_id": 20, "card": "original"},
            ]
        )
        self.client.get_group_member_info = AsyncMock(return_value={"role": "admin"})
        self.client.set_group_card = AsyncMock()
        self.logger = make_logger()
        self.keeper = self.make_keeper(poll_guilds=["123"])

    def make_keeper(self, self_id=10, **config):
        settings = PluginSettings.from_mapping({"poll_enabled": True, **config})
        return GroupCardKeeper(settings, self.client, self_id, self.logger)

    def notice(self, kind, user_id=10, **extra):
        return {
            "post_type": "notice",
            "notice_type": kind,
            "self_id": 10,
            "group_id": 123,
            "user_id": user_id,
            **extra,
        }

    async def test_configured_departed_group_is_never_requested(self):
        self.client.get_group_list.return_value = []
        for _ in range(3):
            await self.keeper.poll_member_cards()
        self.assertEqual(self.client.get_group_list.await_count, 3)
        self.client.get_group_member_list.assert_not_awaited()
        self.logger.info.assert_called_once()
        self.logger.error.assert_not_called()

    async def test_each_account_intersects_its_own_groups(self):
        first = self.make_keeper(10, poll_guilds=["123", "456"])
        second = self.make_keeper(11, poll_guilds=["123", "456"])
        second.client = Mock()
        second.client.get_group_list = AsyncMock(return_value=[{"group_id": 456}])
        second.client.get_group_member_list = AsyncMock(return_value=[])
        self.client.get_group_list.return_value = [{"group_id": 123}]
        await first.poll_member_cards()
        await second.poll_member_cards()
        self.client.get_group_member_list.assert_awaited_once_with(123, no_cache=True)
        second.client.get_group_member_list.assert_awaited_once_with(456, no_cache=True)

    async def test_exclusions_apply_to_explicit_and_all_groups(self):
        for configured in ([], ["123", "456"]):
            with self.subTest(configured=configured):
                self.client.get_group_member_list.reset_mock()
                keeper = self.make_keeper(
                    poll_guilds=configured, revert_exclude_guilds=["123"]
                )
                await keeper.poll_member_cards()
                self.client.get_group_member_list.assert_awaited_once_with(
                    456, no_cache=True
                )

    async def test_group_list_failure_does_not_fall_back_to_config(self):
        self.client.get_group_list.side_effect = TimeoutError()
        await self.keeper.poll_member_cards()
        self.client.get_group_member_list.assert_not_awaited()
        self.logger.error.assert_called_once()

    async def test_poll_filter_preserves_other_joined_groups_notice_baselines(self):
        self.keeper._card_cache[456] = {20: "notice baseline"}
        self.keeper._group_name_cache[456] = "notice group"
        await self.keeper.poll_member_cards()
        self.assertEqual(self.keeper._card_cache[456], {20: "notice baseline"})
        self.assertEqual(self.keeper._group_name_cache[456], "notice group")

    async def test_old_group_list_preserves_new_notice_baseline_and_restore_echo(self):
        for receive_join_notice in (False, True):
            with self.subTest(receive_join_notice=receive_join_notice):
                self.keeper = self.make_keeper(
                    poll_guilds=["123"], revert_all_member_cards=True
                )
                self.client.set_group_card.reset_mock()
                started, finish = asyncio.Event(), asyncio.Event()

                async def old_groups(started=started, finish=finish):
                    started.set()
                    await finish.wait()
                    return []

                self.client.get_group_list.side_effect = old_groups
                task = asyncio.create_task(self.keeper.poll_member_cards())
                await started.wait()
                if receive_join_notice:
                    await self.keeper.handle_group_membership_notice(
                        self.notice("group_increase")
                    )
                await self.keeper.handle_group_card_notice(
                    self.notice(
                        "group_card", user_id=20, card_old="fixed", card_new="changed"
                    )
                )
                finish.set()
                await task
                await self.keeper.handle_group_card_notice(
                    self.notice(
                        "group_card", user_id=20, card_old="changed", card_new="fixed"
                    )
                )
                self.client.set_group_card.assert_awaited_once_with(123, 20, "fixed")
                self.assertEqual(self.keeper._card_cache[123][20], "fixed")

    async def test_poll_recovers_missed_join_notice_after_membership_check(self):
        self.keeper = self.make_keeper(
            poll_guilds=["123"], revert_all_member_cards=True
        )
        self.client.get_group_member_info.return_value = {
            "group_id": 123,
            "user_id": 10,
            "role": "admin",
        }
        with patch("service.monotonic", return_value=1000) as clock:
            await self.keeper.poll_member_cards()
            await self.keeper.handle_group_membership_notice(
                self.notice("group_decrease")
            )
            self.client.get_group_member_list.reset_mock()
            await self.keeper.poll_member_cards()
            self.client.get_group_member_list.assert_not_awaited()
            self.client.get_group_member_info.assert_not_awaited()
            clock.return_value = 1300
            self.client.get_group_member_list.return_value = [
                {"user_id": 20, "card": "rejoined"}
            ]
            self.assertEqual(await self.keeper.poll_member_cards(), 0)
            self.client.get_group_member_info.assert_awaited_once_with(
                123, 10, no_cache=True
            )
            self.client.get_group_member_list.assert_awaited_once_with(
                123, no_cache=True
            )
            self.client.set_group_card.assert_not_awaited()
            self.client.get_group_member_list.return_value = [
                {"user_id": 20, "card": "changed"}
            ]
            await self.keeper.poll_member_cards()
            self.client.set_group_card.assert_awaited_once_with(123, 20, "rejoined")

    async def test_card_notice_can_recover_membership_with_polling_disabled(self):
        self.keeper = self.make_keeper(poll_enabled=False, revert_all_member_cards=True)
        self.client.get_group_member_info.return_value = {
            "group_id": 123,
            "user_id": 10,
            "role": "admin",
        }
        with patch("service.monotonic", return_value=1000) as clock:
            await self.keeper.handle_group_membership_notice(
                self.notice("group_decrease")
            )
            clock.return_value = 1300
            await self.keeper.handle_group_card_notice(
                self.notice(
                    "group_card", user_id=20, card_old="rejoined", card_new="changed"
                )
            )
        self.client.set_group_card.assert_awaited_once_with(123, 20, "rejoined")
        self.assertNotIn(123, self.keeper._departed_guilds)

    async def test_failed_membership_checks_remain_blocked_and_rate_limited(self):
        responses = [
            {},
            {"group_id": 456, "user_id": 10, "role": "member"},
            {"group_id": 123, "user_id": 99, "role": "member"},
            {"group_id": 123, "user_id": 10, "role": "unknown"},
            RuntimeError("AUTHORITY_FAIL"),
        ]
        for response in responses:
            with self.subTest(response=response):
                self.keeper = self.make_keeper(poll_guilds=["123"])
                self.client.get_group_member_info.reset_mock(side_effect=True)
                self.client.get_group_member_list.reset_mock()
                if isinstance(response, Exception):
                    self.client.get_group_member_info.side_effect = response
                else:
                    self.client.get_group_member_info.return_value = response
                with patch("service.monotonic", return_value=1000) as clock:
                    await self.keeper.handle_group_membership_notice(
                        self.notice("group_decrease")
                    )
                    clock.return_value = 1300
                    await self.keeper.poll_member_cards()
                    clock.return_value = 1599
                    await self.keeper.poll_member_cards()
                    self.client.get_group_member_info.assert_awaited_once_with(
                        123, 10, no_cache=True
                    )
                    clock.return_value = 1600
                    await self.keeper.poll_member_cards()
                self.assertEqual(self.client.get_group_member_info.await_count, 2)
                self.client.get_group_member_list.assert_not_awaited()
                self.assertIn(123, self.keeper._departed_guilds)
        self.logger.error.assert_not_called()

    async def test_late_membership_check_cannot_undo_another_departure(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def old_membership(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"group_id": 123, "user_id": 10, "role": "member"}

        self.client.get_group_member_info.side_effect = old_membership
        with patch("service.monotonic", return_value=1000) as clock:
            await self.keeper.handle_group_membership_notice(
                self.notice("group_decrease")
            )
            clock.return_value = 1300
            task = asyncio.create_task(self.keeper.poll_member_cards())
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                await self.keeper.handle_group_membership_notice(
                    self.notice("group_decrease")
                )
            finally:
                finish.set()
                await task
        self.assertIn(123, self.keeper._departed_guilds)
        self.client.get_group_member_list.assert_not_awaited()

    async def test_rejoin_invalidates_member_response_from_previous_membership(self):
        for response in (
            [{"user_id": 20, "card": "before-leave"}],
            RuntimeError("AUTHORITY_FAIL"),
        ):
            with self.subTest(response=response):
                self.keeper = self.make_keeper(
                    poll_guilds=["123"], revert_all_member_cards=True
                )
                self.client.set_group_card.reset_mock()
                started, finish = asyncio.Event(), asyncio.Event()

                async def old_members(
                    *args, started=started, finish=finish, response=response, **kwargs
                ):
                    started.set()
                    await finish.wait()
                    if isinstance(response, Exception):
                        raise response
                    return response

                self.client.get_group_member_list.side_effect = old_members
                task = asyncio.create_task(self.keeper.poll_member_cards())
                await started.wait()
                await self.keeper.handle_group_membership_notice(
                    self.notice("group_decrease")
                )
                await self.keeper.handle_group_membership_notice(
                    self.notice("group_increase")
                )
                finish.set()
                await task
                self.client.get_group_member_list.side_effect = None
                self.client.get_group_member_list.return_value = [
                    {"user_id": 20, "card": "after-rejoin"}
                ]
                await self.keeper.poll_member_cards()
                self.assertEqual(self.keeper._card_cache[123][20], "after-rejoin")
                self.client.set_group_card.assert_not_awaited()
                self.assertEqual(self.keeper._poll_retry_after, {})

    async def test_disappearance_clears_baseline_and_rejoin_rebuilds_it(self):
        self.keeper = self.make_keeper(revert_all_member_cards=True)
        await self.keeper.poll_member_cards()
        self.client.get_group_list.return_value = []
        await self.keeper.poll_member_cards()
        self.assertEqual(self.keeper._card_cache, {})
        self.assertEqual(self.keeper._group_name_cache, {})
        self.client.get_group_list.return_value = [{"group_id": 123}]
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "rejoined"}
        ]
        self.assertEqual(await self.keeper.poll_member_cards(), 0)
        self.client.set_group_card.assert_not_awaited()

    async def test_departure_notice_blocks_stale_list_until_rejoin(self):
        for sub_type in ("leave", "kick_me"):
            with self.subTest(sub_type=sub_type):
                await self.keeper.poll_member_cards()
                await self.keeper.handle_group_membership_notice(
                    self.notice("group_decrease", sub_type=sub_type)
                )
                self.client.get_group_member_list.reset_mock()
                await self.keeper.poll_member_cards()
                self.client.get_group_member_list.assert_not_awaited()
                self.assertNotIn(123, self.keeper._card_cache)
                await self.keeper.handle_group_membership_notice(
                    self.notice("group_increase")
                )
                await self.keeper.poll_member_cards()
                self.client.get_group_member_list.assert_awaited_once_with(
                    123, no_cache=True
                )

    async def test_other_members_departure_does_not_stop_polling(self):
        await self.keeper.handle_group_membership_notice(
            self.notice("group_decrease", user_id=20)
        )
        await self.keeper.poll_member_cards()
        self.client.get_group_member_list.assert_awaited_once_with(123, no_cache=True)

    async def test_departure_during_member_request_ignores_late_result(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed_members(*args, **kwargs):
            started.set()
            await finish.wait()
            return [{"user_id": 20, "card": "late"}]

        self.client.get_group_member_list.side_effect = delayed_members
        task = asyncio.create_task(self.keeper.poll_member_cards())
        await started.wait()
        await self.keeper.handle_group_membership_notice(self.notice("group_decrease"))
        finish.set()
        self.assertEqual(await task, 0)
        self.assertNotIn(123, self.keeper._card_cache)
        self.client.set_group_card.assert_not_awaited()

    async def test_late_card_notice_after_departure_is_ignored(self):
        self.keeper = self.make_keeper(revert_all_member_cards=True)
        await self.keeper.handle_group_membership_notice(self.notice("group_decrease"))
        await self.keeper.handle_group_card_notice(
            self.notice("group_card", user_id=20, card_old="original", card_new="late")
        )
        self.client.set_group_card.assert_not_awaited()
        self.assertNotIn(123, self.keeper._card_cache)

    async def test_authority_failure_backs_off_without_blocking_other_groups(self):
        self.keeper = self.make_keeper()

        async def members(group_id, **kwargs):
            if group_id == 123:
                raise RuntimeError("0x899 AUTHORITY_FAIL")
            return []

        self.client.get_group_member_list.side_effect = members
        now = 1000
        with patch("service.monotonic", return_value=now) as clock:
            for delay in (1800, 3600, 7200, 14400, 21600, 21600):
                await self.keeper.poll_member_cards()
                self.assertEqual(self.keeper._poll_retry_after[123], now + delay)
                self.client.get_group_member_list.reset_mock()
                clock.return_value = now + delay - 1
                await self.keeper.poll_member_cards()
                self.client.get_group_member_list.assert_awaited_once_with(
                    456, no_cache=True
                )
                now += delay
                clock.return_value = now
        self.logger.warning.assert_called_once()
        self.logger.error.assert_not_called()

    async def test_authority_result_is_recognized_even_with_empty_exception_text(self):
        error = RuntimeError()
        error.result = {"message": "AUTHORITY_FAIL"}
        self.client.get_group_member_list.side_effect = error
        await self.keeper.poll_member_cards()
        await self.keeper.poll_member_cards()
        self.client.get_group_member_list.assert_awaited_once()
        self.logger.warning.assert_called_once()

    async def test_permission_recovery_resumes_normal_polling(self):
        self.client.get_group_member_list.side_effect = RuntimeError("AUTHORITY_FAIL")
        with patch("service.monotonic", return_value=1000) as clock:
            await self.keeper.poll_member_cards()
            clock.return_value = 2800
            self.client.get_group_member_list.side_effect = None
            await self.keeper.poll_member_cards()
            self.assertEqual(self.keeper._poll_retry_after, {})
            self.assertEqual(self.keeper._poll_retry_delay, {})
            self.client.get_group_member_list.reset_mock()
            await self.keeper.poll_member_cards()
            self.client.get_group_member_list.assert_awaited_once()

    async def test_transient_error_retries_next_cycle_and_has_diagnostic(self):
        self.client.get_group_member_list.side_effect = [TimeoutError(), []]
        await self.keeper.poll_member_cards()
        await self.keeper.poll_member_cards()
        self.assertEqual(self.client.get_group_member_list.await_count, 2)
        self.assertIn("TimeoutError", self.logger.error.call_args.args[-1])

    async def test_normal_card_change_still_restores_baseline(self):
        self.keeper = self.make_keeper(
            poll_guilds=["123"], revert_all_member_cards=True
        )
        self.assertEqual(await self.keeper.poll_member_cards(), 0)
        self.client.get_group_member_list.return_value = [
            {"user_id": 20, "card": "changed"}
        ]
        self.assertEqual(await self.keeper.poll_member_cards(), 1)
        self.client.set_group_card.assert_awaited_once_with(123, 20, "original")


if __name__ == "__main__":
    unittest.main()
