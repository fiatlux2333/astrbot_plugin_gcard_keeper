"""v1.3.5 审查回归：事件交错、回声生命周期与普通成员退群。"""

import asyncio
import logging
import unittest
from unittest.mock import Mock, patch

from test_regressions import make_client, notice

from config import PluginSettings
from service import GroupCardKeeper


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = make_client()

    def keeper(self, **options):
        return GroupCardKeeper(
            PluginSettings.from_mapping(options),
            self.client,
            10,
            Mock(spec=logging.Logger),
        )

    async def test_forbidden_uses_latest_legal_old_value_after_queued_valid_notice(
        self,
    ):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        started, release = asyncio.Event(), asyncio.Event()
        first_query = True

        async def info(group_id, user_id, **params):
            nonlocal first_query
            if first_query:
                first_query = False
                started.set()
                await release.wait()
            return {"role": "admin", "card": "A"}

        self.client.get_group_member_info.side_effect = info
        busy = asyncio.create_task(
            keeper.handle_group_card_notice(notice("initial", "A"))
        )
        await asyncio.wait_for(started.wait(), 1)
        valid = asyncio.create_task(keeper.handle_group_card_notice(notice("A", "B")))
        await asyncio.sleep(0)
        invalid = asyncio.create_task(
            keeper.handle_group_card_notice(notice("B", "bad"))
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(busy, valid, invalid)
        self.client.set_group_card.assert_awaited_once_with(123, 20, "B")

    async def test_failed_restore_to_departed_member_is_discarded(self):
        keeper = self.keeper(revert_all_member_cards=True)
        self.client.set_group_card.side_effect = TimeoutError()
        with patch("service.monotonic", return_value=1000) as clock:
            await keeper.handle_group_card_notice(notice("A", "bad"))
            await keeper.handle_group_membership_notice(
                dict(
                    post_type="notice",
                    notice_type="group_decrease",
                    self_id=10,
                    group_id=123,
                    user_id=20,
                )
            )
            self.client.get_group_member_info.reset_mock()
            self.client.get_group_member_info.side_effect = RuntimeError("not a member")
            for iteration in range(10):
                clock.return_value = 2000 + 300 * iteration
                await keeper.retry_pending_cards()
        self.client.get_group_member_info.assert_not_awaited()

    async def test_consumed_echo_does_not_hide_later_manual_correction(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        with patch("service.monotonic", return_value=1000):
            await keeper.handle_group_card_notice(notice("A", "bad"))
            await keeper.handle_group_card_notice(
                notice("bad", "A")
            )  # the real bot echo
            await keeper.handle_group_card_notice(notice("A", "B"))
            self.client.set_group_card.side_effect = TimeoutError()
            await keeper.handle_group_card_notice(notice("B", "bad"))
            self.client.send_group_message.reset_mock()
            await keeper.handle_group_card_notice(
                notice("bad", "A")
            )  # human correction
        self.assertEqual(keeper._card_cache[123][20], "A")
        self.assertNotIn((123, 20), keeper._pending_restores)
        self.client.send_group_message.assert_awaited_once_with(123, "bad->A")

    async def test_failed_restore_discards_failed_echo_after_revision_changes(self):
        # If a duplicate notice arrives during a failing API request, the failed
        # write must not leave behind an echo token capable of swallowing a later
        # successful human correction.
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def fail(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
            raise TimeoutError()

        self.client.set_group_card.side_effect = fail
        original = asyncio.create_task(
            keeper.handle_group_card_notice(notice("A", "bad"))
        )
        await asyncio.wait_for(started.wait(), 1)
        duplicate = asyncio.create_task(
            keeper.handle_group_card_notice(notice("A", "bad"))
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(original, duplicate)
        self.client.send_group_message.reset_mock()
        await keeper.handle_group_card_notice(notice("bad", "A"))
        self.assertNotIn((123, 20), keeper._pending_restores)
        self.client.send_group_message.assert_awaited_once_with(123, "bad->A")

    async def test_generic_lock_keeps_baseline_even_when_event_old_differs(self):
        keeper = self.keeper(
            revert_all_member_cards=True,
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        await keeper.handle_group_card_notice(notice("A", "changed"))
        self.client.set_group_card.reset_mock()
        await keeper.handle_group_card_notice(notice("B", "bad"))
        self.client.set_group_card.assert_awaited_once_with(123, 20, "A")

    async def test_forbidden_old_value_falls_back_to_known_legal_baseline(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        await keeper.handle_group_card_notice(notice("initial", "A"))
        await keeper.handle_group_card_notice(notice("bad-1", "bad-2"))
        self.client.set_group_card.assert_awaited_once_with(123, 20, "A")

    async def test_missing_event_old_card_does_not_clear_known_legal_name(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        await keeper.handle_group_card_notice(notice("initial", "A"))
        event = notice("B", "bad")
        event.pop("card_old")
        await keeper.handle_group_card_notice(event)
        self.client.set_group_card.assert_awaited_once_with(123, 20, "A")

    async def test_legal_old_card_survives_multiple_superseded_notices(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
            notification="original",
            notification_message="{oldCard}->{newCard}",
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def info(*args, **kwargs):
            started.set()
            await release.wait()
            return {"role": "admin"}

        self.client.get_group_member_info.side_effect = info
        busy = asyncio.create_task(
            keeper.handle_group_card_notice(notice("initial", "A"))
        )
        await asyncio.wait_for(started.wait(), 1)
        tasks = [busy]
        for old, new in (("A", "B"), ("B", "bad-1"), ("bad-1", "bad-2")):
            tasks.append(
                asyncio.create_task(keeper.handle_group_card_notice(notice(old, new)))
            )
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*tasks)
        self.client.set_group_card.assert_awaited_once_with(123, 20, "B")

    async def test_new_real_change_invalidates_an_unreceived_old_echo(self):
        keeper = self.keeper(
            revert_forbidden=True,
            forbidden_keywords=[{"guild_id": "123", "pattern": "bad"}],
        )
        await keeper.handle_group_card_notice(notice("A", "bad"))
        # 首次恢复的回声丢失；后续真实修改仍应让该标记失效。
        await keeper.handle_group_card_notice(notice("A", "B"))
        self.client.set_group_card.side_effect = TimeoutError()
        await keeper.handle_group_card_notice(notice("B", "bad"))
        await keeper.handle_group_card_notice(notice("bad", "A"))
        self.assertEqual(keeper._card_cache[123][20], "A")
        self.assertNotIn((123, 20), keeper._pending_restores)

    async def test_duplicate_echoes_before_response_are_consumed_without_deadlock(self):
        keeper = self.keeper(revert_all_member_cards=True)

        async def write(*args):
            await keeper.handle_group_card_notice(notice("changed", "original"))
            await keeper.handle_group_card_notice(notice("changed", "original"))

        self.client.set_group_card.side_effect = write
        await asyncio.wait_for(keeper.handle_group_card_notice(notice()), 1)
        self.client.set_group_card.assert_awaited_once()
        self.assertFalse(keeper._echoes.get((123, 20)))

    async def test_failed_request_cleans_its_echo_when_revision_was_invalidated(self):
        keeper = self.keeper(revert_all_member_cards=True)

        async def fail(*args):
            # 模拟请求中途操作版本已失效，而回声标记尚未被新处理器清理。
            keeper._touch_member((123, 20))
            raise TimeoutError()

        self.client.set_group_card.side_effect = fail
        await keeper.handle_group_card_notice(notice())
        self.assertFalse(keeper._echoes.get((123, 20)))

    async def test_cancelled_request_does_not_leave_an_echo_marker(self):
        keeper = self.keeper(revert_all_member_cards=True)
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        self.client.set_group_card.side_effect = wait
        task = asyncio.create_task(keeper.handle_group_card_notice(notice()))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertFalse(keeper._echoes.get((123, 20)))

    @staticmethod
    def membership(kind, user_id=20):
        return {
            "post_type": "notice",
            "notice_type": kind,
            "self_id": 10,
            "group_id": 123,
            "user_id": user_id,
        }

    async def test_departure_does_not_clear_another_members_retry(self):
        keeper = self.keeper(revert_all_member_cards=True)
        with patch("service.monotonic", return_value=1000) as clock:
            self.client.set_group_card.side_effect = TimeoutError()
            await keeper.handle_group_card_notice(notice())
            await keeper.handle_group_card_notice(notice(user_id=21))
            await keeper.handle_group_membership_notice(
                self.membership("group_decrease")
            )
            self.client.set_group_card.reset_mock(side_effect=True)
            self.client.get_group_member_info.return_value = {
                "card": "changed",
                "role": "admin",
            }
            clock.return_value = 1030
            await keeper.retry_pending_cards()
        self.client.set_group_card.assert_awaited_once_with(123, 21, "original")
        self.assertNotIn(20, keeper._card_cache[123])

    async def test_member_rejoin_invalidates_inflight_permission_query(self):
        keeper = self.keeper(revert_all_member_cards=True)
        started, release = asyncio.Event(), asyncio.Event()

        async def info(*args, **kwargs):
            started.set()
            await release.wait()
            return {"role": "admin"}

        self.client.get_group_member_info.side_effect = info
        old = asyncio.create_task(keeper.handle_group_card_notice(notice()))
        await asyncio.wait_for(started.wait(), 1)
        await keeper.handle_group_membership_notice(self.membership("group_decrease"))
        await keeper.handle_group_membership_notice(self.membership("group_increase"))
        release.set()
        await old
        self.client.set_group_card.assert_not_awaited()
        await keeper.handle_group_card_notice(notice("rejoined", "changed-again"))
        self.client.set_group_card.assert_awaited_once_with(123, 20, "rejoined")

    async def test_member_departure_invalidates_inflight_poll_and_late_notice(self):
        keeper = self.keeper(
            poll_enabled=True,
            poll_guilds=["123"],
            revert_protected=True,
            protected_members=[{"guild_id": "123", "user_id": "20", "card": "fixed"}],
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def members(*args, **kwargs):
            started.set()
            await release.wait()
            return [{"user_id": 20, "card": "changed"}]

        self.client.get_group_member_list.side_effect = members
        old = asyncio.create_task(keeper.poll_member_cards())
        await asyncio.wait_for(started.wait(), 1)
        await keeper.handle_group_membership_notice(self.membership("group_decrease"))
        release.set()
        await old
        await keeper.handle_group_card_notice(notice())
        # 即使后续成员列表还暂时保留该成员，也不能立即重建恢复任务。
        await keeper.poll_member_cards()
        self.client.set_group_card.assert_not_awaited()
        self.client.get_group_member_info.assert_not_awaited()
        self.assertNotIn((123, 20), keeper._pending_restores)

    async def test_membership_recheck_recovers_missed_join_without_using_stale_list(
        self,
    ):
        keeper = self.keeper(
            poll_enabled=True, poll_guilds=["123"], revert_all_member_cards=True
        )
        with patch("service.monotonic", return_value=1000) as clock:
            await keeper.poll_member_cards()
            await keeper.handle_group_membership_notice(
                self.membership("group_decrease")
            )
            clock.return_value = 1300
            self.client.get_group_member_info.return_value = {
                "group_id": 123,
                "user_id": 20,
                "role": "member",
                "card": "rejoined",
            }
            await keeper.poll_member_cards()
            self.assertEqual(keeper._card_cache[123][20], "rejoined")
            self.client.set_group_card.assert_not_awaited()
            self.client.get_group_member_info.return_value = {"role": "admin"}
            self.client.get_group_member_list.return_value = [
                {"user_id": 20, "card": "changed"}
            ]
            await keeper.poll_member_cards()
        self.client.set_group_card.assert_awaited_once_with(123, 20, "rejoined")

    async def test_failed_member_rechecks_are_rate_limited_and_validate_identity(self):
        keeper = self.keeper(
            poll_enabled=True, poll_guilds=["123"], revert_all_member_cards=True
        )
        with patch("service.monotonic", return_value=1000) as clock:
            await keeper.handle_group_membership_notice(
                self.membership("group_decrease")
            )
            # 查到其他账号的成员信息不能解除离群状态。
            self.client.get_group_member_info.return_value = {
                "group_id": 123,
                "user_id": 21,
                "role": "member",
                "card": "wrong",
            }
            clock.return_value = 1300
            await keeper.poll_member_cards()
            for _ in range(3):
                await keeper.handle_group_card_notice(notice())
                await keeper.poll_member_cards()
            self.client.get_group_member_info.assert_awaited_once_with(
                123, 20, no_cache=True
            )
            self.assertIn((123, 20), keeper._departed_members)
            clock.return_value = 1600
            await keeper.poll_member_cards()
            self.assertEqual(self.client.get_group_member_info.await_count, 2)
        self.client.set_group_card.assert_not_awaited()

    async def test_member_rejoin_during_notification_does_not_send_old_notice(self):
        keeper = self.keeper(
            notification="original", notification_message="{oldCard}->{newCard}"
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def info(*args, **kwargs):
            started.set()
            await release.wait()
            return {"card": "changed"}

        self.client.get_group_member_info.side_effect = info
        old = asyncio.create_task(keeper.handle_group_card_notice(notice()))
        await asyncio.wait_for(started.wait(), 1)
        await keeper.handle_group_membership_notice(self.membership("group_decrease"))
        await keeper.handle_group_membership_notice(self.membership("group_increase"))
        release.set()
        await old
        self.client.send_group_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
