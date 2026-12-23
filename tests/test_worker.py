"""Worker failure handling. Run with: python -m unittest"""

import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from app import github, main, telegram
from app.config import (
    DEFAULT_REASONS,
    Account,
    Behaviour,
    Destination,
    PrefixConfig,
    RepoFilter,
)
from app.db import Database

START = "2026-01-01T00:00:00Z"


def note(thread_id: str, updated_at: str) -> github.Notification:
    return github.Notification(
        thread_id, "mention", updated_at, "o/r", "Issue", "title",
        "https://api/issues/1", None, {},
    )


def batch(*notes: github.Notification) -> github.PollResult:
    return github.PollResult(list(notes), 60, "LM", False)


class FakeSender:
    def __init__(self) -> None:
        self.error: Exception | None = None
        self.attempts = 0
        self.sent: list[str] = []

    async def send_message(self, chat_id, text, *, thread_id=None) -> int:
        self.attempts += 1
        if self.error:
            raise self.error
        self.sent.append(text)
        return len(self.sent)


class WorkerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(os.path.join(tmp.name, "state.db"))
        self.addCleanup(self.db.close)
        account = Account(
            "work", True, "https://api", "T", "token", Destination(1),
            frozenset(DEFAULT_REASONS), "all", "failures_only", Destination(),
            RepoFilter(), PrefixConfig(),
        )
        self.sender = FakeSender()
        self.worker = main.AccountWorker(
            account, SimpleNamespace(behaviour=Behaviour()), self.db, self.sender
        )
        self.addAsyncCleanup(self.worker.aclose)
        self.worker.client.get_json = mock.AsyncMock(
            return_value={"html_url": "https://h", "body": "b", "user": {"login": "a"}}
        )
        patcher = mock.patch.object(main, "touch_heartbeat")
        patcher.start()
        self.addCleanup(patcher.stop)


class FailedSends(WorkerCase):
    async def test_cursor_held_then_failures_retried_without_duplicates(self) -> None:
        notes = batch(note("1", "2026-01-01T01:00:00Z"), note("2", "2026-01-01T02:00:00Z"))
        real = self.sender.send_message

        async def fail_first(*args, **kwargs):
            self.sender.send_message = real
            raise telegram.TelegramError("down")

        self.sender.send_message = fail_first
        cursor, failed = await self.worker.handle_result(notes, START)
        self.assertEqual((cursor, failed), ("2026-01-01T00:59:59Z", 1))
        self.assertEqual(len(self.sender.sent), 1)

        cursor, failed = await self.worker.handle_result(notes, cursor)
        self.assertEqual((cursor, failed), ("2026-01-01T02:00:00Z", 0))
        self.assertEqual(len(self.sender.sent), 2)

    async def test_cursor_never_moves_backwards(self) -> None:
        self.sender.error = telegram.TelegramError("down")
        cursor, _ = await self.worker.handle_result(batch(note("1", START)), START)
        self.assertEqual(cursor, START)

    async def test_permanently_rejected_message_does_not_hold_cursor(self) -> None:
        self.sender.error = telegram.TelegramBadRequest("bad html")
        result = await self.worker.handle_result(
            batch(note("1", "2026-01-01T01:00:00Z")), START
        )
        self.assertEqual(result, ("2026-01-01T01:00:00Z", 0))

    async def test_poll_after_failure_is_unconditional(self) -> None:
        stop = asyncio.Event()
        calls = []

        async def poll(**kwargs):
            calls.append(kwargs)
            self.sender.error = (
                telegram.TelegramError("down") if len(calls) == 1 else None
            )
            if len(calls) == 3:
                stop.set()
            return batch(note("1", "2026-01-01T01:00:00Z"))

        self.worker.client.probe = mock.AsyncMock(
            return_value=github.Identity("me", frozenset({"notifications", "repo"}), 5000)
        )
        self.worker.client.poll_notifications = poll
        with mock.patch.object(main, "_sleep_or_stop", mock.AsyncMock()):
            await self.worker.run(stop)
        self.assertEqual([c["last_modified"] for c in calls], [None, None, "LM"])
        self.assertEqual(len(self.sender.sent), 1)


if __name__ == "__main__":
    unittest.main()
