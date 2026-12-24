"""Token expiry warnings."""

import unittest
from datetime import timedelta

from app import telegram
from app.db import utcnow

from .test_worker import WorkerCase


class ExpiryWarning(WorkerCase):
    async def warn(self, **remaining) -> int:
        """Warn with this much time left. Returns total messages sent."""
        self.worker.client.token_expires_at = self.now + timedelta(**remaining)
        await self.worker.warn_if_expiring()
        return len(self.sender.sent)

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = utcnow()

    async def test_silent_without_expiry_or_far_from_it(self) -> None:
        await self.worker.warn_if_expiring()
        self.assertEqual(await self.warn(days=8), 0)

    async def test_warns_once_per_threshold(self) -> None:
        self.assertEqual(await self.warn(days=6), 1)
        self.assertEqual(await self.warn(days=6), 1)
        self.assertEqual(await self.warn(hours=20), 2)
        self.assertEqual(await self.warn(hours=20), 2)

    async def test_new_token_warns_again(self) -> None:
        await self.warn(days=5)
        self.assertEqual(await self.warn(days=6), 2)

    async def test_retried_when_telegram_is_down(self) -> None:
        self.sender.error = telegram.TelegramError("down")
        self.assertEqual(await self.warn(days=6), 0)
        self.sender.error = None
        self.assertEqual(await self.warn(days=6), 1)


if __name__ == "__main__":
    unittest.main()
