"""CI notifications, which arrive without a subject URL."""

import unittest
from types import SimpleNamespace
from unittest import mock

from app import enrich, formatter, github
from app.config import (
    DEFAULT_REASONS,
    Account,
    Behaviour,
    Destination,
    PrefixConfig,
    RepoFilter,
)

ACCOUNT = Account(
    "work", True, "https://api", "T", "token", Destination(1),
    frozenset(DEFAULT_REASONS), "all", "failures_only", Destination(),
    RepoFilter(), PrefixConfig(),
)
SUITE_URL = "https://api/repos/o/r/check-suites/1"


def note(title: str, url: str | None = None) -> github.Notification:
    return github.Notification(
        "1", "ci_activity", "2026-01-01T00:00:00Z", "o/r", "CheckSuite", title,
        url, None, {},
    )


class TitleOutcome(unittest.TestCase):
    def test_outcomes(self) -> None:
        for title, expected in {
            "CI workflow run failed for main branch": "failure",
            "Deploy workflow run, Attempt #2 failed for main branch": "failure",
            "CI workflow run failed at startup for main branch": "startup_failure",
            "CI workflow run startup failure for main branch": "startup_failure",
            "CI workflow run timed out for main branch": "timed_out",
            "CI workflow run cancelled for main branch": "cancelled",
            "CI workflow run succeeded for main branch": "success",
            "CI workflow run skipped for main branch": "skipped",
            # Names that mention an outcome must not decide it.
            "Retry failed jobs workflow run succeeded for main branch": "success",
            "On workflow run succeeded workflow run failed for main branch": "failure",
            "CI workflow run failed for fix/succeeded branch": "failure",
            "Retry failed jobs workflow run exploded for failed branch": None,
            "CI workflow run failedish for main branch": None,
            "Something failed": None,
        }.items():
            with self.subTest(title):
                self.assertEqual(enrich.ci_title_outcome(title), expected)


class CiNotifications(unittest.IsolatedAsyncioTestCase):
    async def enrich(self, n: github.Notification, response=None) -> enrich.Enriched:
        self.get_json = mock.AsyncMock(return_value=response)
        return await enrich.enrich(SimpleNamespace(get_json=self.get_json), n)

    async def test_filter_without_url(self) -> None:
        for outcome, dropped in {
            "failed": False, "timed out": False, "cancelled": False,
            "exploded": False, "succeeded": True, "skipped": True, "neutral": True,
        }.items():
            with self.subTest(outcome):
                result = await self.enrich(
                    note(f"CI workflow run {outcome} for main branch")
                )
                self.get_json.assert_not_awaited()
                self.assertEqual(enrich.ci_should_drop(result, "failures_only"), dropped)
                self.assertFalse(enrich.ci_should_drop(result, "all"))
                self.assertTrue(enrich.ci_should_drop(result, "off"))

    async def test_url_without_conclusion_is_in_progress(self) -> None:
        result = await self.enrich(note("CI", SUITE_URL), {"conclusion": None})
        self.assertTrue(enrich.ci_should_drop(result, "failures_only"))

    async def test_api_conclusion_wins_over_title(self) -> None:
        n = note("CI workflow run failed for main branch", SUITE_URL)
        result = await self.enrich(n, {"conclusion": "success"})
        self.assertTrue(enrich.ci_should_drop(result, "failures_only"))

    async def render(self, n: github.Notification, response=None) -> str:
        result = await self.enrich(n, response)
        return formatter.build_message(ACCOUNT, Behaviour(), n, result)[0]

    async def test_message_without_url(self) -> None:
        message = await self.render(note("CI workflow run failed for main branch"))
        lines = message.split("\n")
        self.assertEqual(
            lines[:2],
            ['<a href="https://github.com/o/r/actions">CI</a> · o/r',
             "<b>CI workflow run failed for main branch</b>"],
        )
        self.assertNotIn("could not read", message)

    async def test_message_adds_outcome_only_when_title_lacks_it(self) -> None:
        message = await self.render(note("CI", SUITE_URL), {"conclusion": "timed_out"})
        self.assertIn("o/r · timed out\n", message)
        self.assertNotIn("unknown", await self.render(note("CI")))


if __name__ == "__main__":
    unittest.main()
