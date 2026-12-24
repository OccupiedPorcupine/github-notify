"""Grouping bursts on one thread. Run with: python -m unittest"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from app import main, telegram
from app.config import Behaviour
from app.db import iso, utcnow
from tests.test_worker import IDENTITY, START, WorkerCase, batch, note

T1 = "2026-01-01T01:00:00Z"
T2 = "2026-01-01T02:00:00Z"
T3 = "2026-01-01T03:00:00Z"
T4 = "2026-01-01T04:00:00Z"
BEFORE_T2 = "2026-01-01T01:59:59Z"


class Grouping(WorkerCase):
    def pass_window(self) -> None:
        """Age every sent row past the window."""
        old = iso(utcnow() - timedelta(seconds=91))
        self.db.conn.execute("UPDATE seen SET sent_at = ?", (old,))

    async def poll(self, *notes, cursor=START):
        return await self.worker.handle_result(batch(*notes), cursor)

    async def test_burst_defers_then_sends_once_with_count(self) -> None:
        self.assertEqual(await self.poll(note("1", T1)), (T1, 0))
        self.assertNotIn("earlier", self.sender.sent[0])
        self.worker.client.get_json.reset_mock()

        self.assertEqual(await self.poll(note("1", T2), cursor=T1), (BEFORE_T2, 1))
        await self.poll(note("1", T2), cursor=BEFORE_T2)  # same event, counted once
        cursor, _ = await self.poll(note("1", T3), cursor=BEFORE_T2)
        self.assertEqual(len(self.sender.sent), 1)
        self.worker.client.get_json.assert_not_awaited()

        self.pass_window()
        self.assertEqual(await self.poll(note("1", T4), cursor=cursor), (T4, 0))
        self.assertEqual(len(self.sender.sent), 2)
        self.assertIn("+2 earlier updates", self.sender.sent[1])
        self.assertEqual(self.worker._deferred, {})

    async def test_delivered_event_is_not_counted_as_earlier(self) -> None:
        await self.poll(note("1", T1))
        await self.poll(note("1", T2))
        self.pass_window()
        await self.poll(note("1", T2))
        self.assertEqual(len(self.sender.sent), 2)
        self.assertNotIn("earlier", self.sender.sent[1])

    async def test_other_threads_unaffected(self) -> None:
        await self.poll(note("1", T1))
        result = await self.poll(note("1", T2), note("2", T3), cursor=T1)
        self.assertEqual(result, (BEFORE_T2, 1))
        self.assertEqual(len(self.sender.sent), 2)
        # The held cursor returns thread 2 again; it must not repeat.
        await self.poll(note("1", T2), note("2", T3), cursor=BEFORE_T2)
        self.assertEqual(len(self.sender.sent), 2)

    async def test_restart_mid_window_loses_nothing(self) -> None:
        await self.poll(note("1", T1))
        await self.poll(note("1", T2), cursor=T1)

        old = self.worker
        self.worker = main.AccountWorker(old.account, old.config, self.db, self.sender)
        self.addAsyncCleanup(self.worker.aclose)
        self.worker.client.get_json = old.client.get_json

        result = await self.poll(note("1", T2), cursor=BEFORE_T2)
        self.assertEqual((result, len(self.sender.sent)), ((BEFORE_T2, 1), 1))
        self.pass_window()
        self.assertEqual(await self.poll(note("1", T2), cursor=BEFORE_T2), (T2, 0))
        self.assertEqual(len(self.sender.sent), 2)

    async def test_window_zero_or_less_turns_grouping_off(self) -> None:
        for window in (0, -1):
            self.worker.config = SimpleNamespace(
                behaviour=Behaviour(coalesce_window_seconds=window)
            )
            thread = str(window)
            await self.poll(note(thread, T1))
            self.assertEqual(await self.poll(note(thread, T2), cursor=T1), (T2, 0))
        self.assertEqual(len(self.sender.sent), 4)

    async def test_failed_send_alongside_deferral_holds_for_the_oldest(self) -> None:
        await self.poll(note("1", T1))
        self.sender.error = telegram.TelegramError("down")
        result = await self.poll(note("1", T3), note("2", T2), cursor=T1)
        self.assertEqual(result, (BEFORE_T2, 2))

    async def test_failed_grouped_send_keeps_the_count(self) -> None:
        await self.poll(note("1", T1))
        await self.poll(note("1", T2), cursor=T1)
        self.pass_window()
        self.sender.error = telegram.TelegramError("down")
        _, pending = await self.poll(note("1", T3), cursor=BEFORE_T2)
        self.assertEqual(pending, 1)
        self.sender.error = None
        await self.poll(note("1", T3), cursor=BEFORE_T2)
        self.assertIn("+1 earlier update<", self.sender.sent[1])

    async def test_undelivered_events_do_not_open_a_window(self) -> None:
        self.db.mark_seen("work", "1", T1)  # dropped or rejected: no tg_msg_id
        self.assertEqual(await self.poll(note("1", T2)), (T2, 0))

    async def test_count_forgotten_when_thread_is_read(self) -> None:
        await self.poll(note("1", T1))
        await self.poll(note("1", T2), cursor=T1)
        self.assertIn("1", self.worker._deferred)
        await self.poll(cursor=BEFORE_T2)
        self.assertEqual(self.worker._deferred, {})

    async def test_poll_after_deferral_is_unconditional(self) -> None:
        stop = asyncio.Event()
        calls = []
        events = [T1, T2, T2, T2]

        async def poll(**kwargs):
            calls.append(kwargs)
            if len(calls) == 3:
                self.pass_window()
            if len(calls) == 4:
                stop.set()
            return batch(note("1", events[len(calls) - 1]))

        self.db.init_state("work", iso(utcnow()))
        self.worker.ensure_cursor = lambda: START
        self.worker.client.probe = mock.AsyncMock(return_value=IDENTITY)
        self.worker.client.poll_notifications = poll
        with mock.patch.object(main, "_sleep_or_stop", mock.AsyncMock()):
            await self.worker.run(stop)
        self.assertEqual(
            [(c["since"], c["last_modified"]) for c in calls],
            [(START, None), (T1, "LM"), (BEFORE_T2, None), (T2, "LM")],
        )
        self.assertEqual(len(self.sender.sent), 2)
