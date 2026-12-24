"""GitHub client, against a fake transport."""

import unittest
from datetime import datetime, timezone

import httpx

from app import github


def page_of(count: int, start: int) -> list[dict]:
    return [{"id": str(n), "updated_at": "x"} for n in range(start, start + count)]


class ClientCase(unittest.IsolatedAsyncioTestCase):
    def client(self, handler) -> github.GitHubClient:
        client = github.GitHubClient("https://api", "token")
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return client


class Pagination(ClientCase):
    async def test_reads_every_page_and_keeps_first_page_headers(self) -> None:
        requests = []

        def handler(request):
            requests.append(request)
            page = int(request.url.params.get("page", "1"))
            headers = {"Last-Modified": f"LM{page}"}
            if page < 3:
                headers["Link"] = f'<https://api/notifications?page={page + 1}>; rel="next"'
            return httpx.Response(200, json=page_of(2, page * 10), headers=headers)

        result = await self.client(handler).poll_notifications(
            since="S", last_modified="LM0"
        )
        self.assertEqual(
            [n.thread_id for n in result.notifications],
            ["10", "11", "20", "21", "30", "31"],
        )
        self.assertEqual(result.last_modified, "LM1")
        self.assertEqual({r.url.params["since"] for r in requests}, {"S"})
        self.assertEqual(
            [r.headers.get("If-Modified-Since") for r in requests], ["LM0", None, None]
        )

    async def test_failure_on_later_page_fails_the_poll(self) -> None:
        def handler(request):
            if "page" in request.url.params:
                return httpx.Response(502)
            return httpx.Response(
                200, json=page_of(1, 1), headers={"Link": '<https://api/x>; rel="next"'}
            )

        with self.assertRaises(github.TransientError):
            await self.client(handler).poll_notifications()

    async def test_page_cap(self) -> None:
        def handler(request):
            return httpx.Response(
                200, json=page_of(1, 1), headers={"Link": '<https://api/x>; rel="next"'}
            )

        with self.assertLogs("github", "WARNING"):
            result = await self.client(handler).poll_notifications()
        self.assertEqual(len(result.notifications), github.MAX_PAGES)


class TokenExpiry(ClientCase):
    async def expiry(self, headers: dict) -> datetime | None:
        client = self.client(lambda _: httpx.Response(304, headers=headers))
        await client.poll_notifications()
        return client.token_expires_at

    async def test_header_formats(self) -> None:
        name = "github-authentication-token-expiration"
        expected = datetime(2026, 11, 28, 12, 37, tzinfo=timezone.utc)
        self.assertEqual(await self.expiry({name: "2026-11-28 12:37:00 UTC"}), expected)
        self.assertEqual(await self.expiry({name: "2026-11-28 20:37:00 +0800"}), expected)
        self.assertIsNone(await self.expiry({}))
        with self.assertLogs("github", "WARNING"):
            self.assertIsNone(await self.expiry({name: "soon"}))


if __name__ == "__main__":
    unittest.main()
