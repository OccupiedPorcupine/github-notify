"""github-notify: poll GitHub notifications and deliver them to Telegram.

One worker per account, plus the Telegram command listener, in one process.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import signal
import sys
from collections import Counter
from datetime import timedelta

from . import enrich, filters, formatter, github, telegram
from .bot import CommandBot
from .config import Account, Config, ConfigError, load_config
from .db import Database, iso, parse_iso, utcnow
from .format import clamp, escape_html
from .github import GitHubClient
from .logging_setup import setup_logging
from .telegram import TelegramClient

log = logging.getLogger("main")

HEARTBEAT_PATH = os.environ.get("GHN_HEARTBEAT", "/data/heartbeat")
LOCK_PATH = os.environ.get("GHN_LOCK", "/data/github-notify.lock")

# How long to wait after an error the operator has to fix by hand. Long, because
# retrying a revoked token faster changes nothing and just fills the log (§9).
FATAL_RETRY_SECONDS = 900.0
MAX_BACKOFF_SECONDS = 600.0

# Days before token expiry at which to warn. One message for each.
EXPIRY_WARNING_DAYS = (7, 1)

# How often to log during a quiet stretch, so silence still proves liveness.
QUIET_LOG_INTERVAL = timedelta(minutes=15)


def acquire_single_instance_lock() -> "object":
    """§9: two instances double-send. Fail fast rather than racing."""
    os.makedirs(os.path.dirname(LOCK_PATH) or ".", exist_ok=True)
    handle = open(LOCK_PATH, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(
            f"another github-notify already holds {LOCK_PATH}. Refusing to start "
            f"a second instance."
        ) from None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def touch_heartbeat() -> None:
    """§9/§10: deadman signal. Stale mtime means the poller is wedged."""
    try:
        with open(HEARTBEAT_PATH, "w") as handle:
            handle.write(iso(utcnow()))
    except OSError as exc:
        log.warning("heartbeat write failed", extra={"error": str(exc)})


class AccountWorker:
    def __init__(
        self,
        account: Account,
        config: Config,
        db: Database,
        sender: TelegramClient | None = None,
    ) -> None:
        self.account = account
        self.config = config
        self.db = db
        self.client = GitHubClient(account.api_base, account.token)
        self.sender = sender
        self.identity: github.Identity | None = None
        self.backoff = 5.0
        self._alerted_fatal: str | None = None
        self._last_status_log = utcnow()
        # Events held back per thread, only to say how many a message covers.
        self._deferred: dict[str, set[str]] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    # ---- startup -----------------------------------------------------------

    async def probe_until_ready(self, stop: asyncio.Event) -> bool:
        while not stop.is_set():
            try:
                self.identity = await self.client.probe()
                if self.identity.rate_limit == 60:
                    raise github.AuthError(
                        "rate limit is 60, which means the token is not being "
                        "read at all — requests are going out unauthenticated "
                        "(§12 D6)"
                    )
            except github.RateLimited as exc:
                log.warning(
                    "rate limited during probe",
                    extra={
                        "account": self.account.name,
                        "retry_after": exc.retry_after,
                    },
                )
                await _sleep_or_stop(exc.retry_after, stop)
                continue
            except github.TransientError as exc:
                log.warning(
                    "probe failed, retrying",
                    extra={"account": self.account.name, "error": str(exc)},
                )
                await _sleep_or_stop(self.backoff, stop)
                self.backoff = min(self.backoff * 2, MAX_BACKOFF_SECONDS)
                continue
            except github.GitHubError as exc:
                # 401, scope, SSO, org policy. Keep retrying slowly: SSO and org
                # policy can be fixed on GitHub's side without a restart.
                await self.report_fatal(exc)
                await _sleep_or_stop(FATAL_RETRY_SECONDS, stop)
                continue

            self.backoff = 5.0
            missing_recommended = sorted(
                github.RECOMMENDED_SCOPES - self.identity.scopes
            )
            log.info(
                "authenticated",
                extra={
                    "account": self.account.name,
                    "login": self.identity.login,
                    "scopes": sorted(self.identity.scopes),
                    "rate_limit": self.identity.rate_limit,
                },
            )
            if missing_recommended and self.identity.scopes:
                log.warning(
                    "token lacks `repo`; private issue and comment bodies will "
                    "not be readable, so those messages arrive title-only",
                    extra={
                        "account": self.account.name,
                        "missing": missing_recommended,
                    },
                )
            return True
        return False

    async def report_fatal(self, exc: github.GitHubError) -> None:
        """Record an error only the operator can fix, and alert the chat once.

        The alert counts as given only when Telegram accepts it, so an outage
        there means another attempt on the next retry.
        """
        name = self.account.name
        # The row may not exist yet if the very first probe is what failed.
        self.db.init_state(name, iso(utcnow()))
        self.db.update_state(name, last_error=str(exc))

        signature = f"{type(exc).__name__}:{exc}"
        if signature == self._alerted_fatal:
            return

        authorize_url = getattr(exc, "authorize_url", None)
        log.error(
            "GitHub rejected the token or request — needs operator action",
            extra={
                "account": name,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "authorize_url": authorize_url,
            },
        )

        lines = [
            f"<b>github-notify stopped forwarding</b> ({escape_html(name)})",
            escape_html(str(exc)),
        ]
        if authorize_url:
            lines.append(escape_html(authorize_url))
        if isinstance(exc, (github.AuthError, github.ScopeError)):
            lines.append(
                "After updating .env, run "
                "<code>docker compose up -d --force-recreate</code>. "
                "A plain restart does not reload it."
            )
        if await self.send_alert(lines):
            self._alerted_fatal = signature

    async def warn_if_expiring(self) -> None:
        """Warn ahead of token expiry. Remembered in the database across restarts."""
        expires = self.client.token_expires_at
        if expires is None:
            return
        remaining = expires - utcnow()
        due = [d for d in EXPIRY_WARNING_DAYS if remaining <= timedelta(days=d)]
        if not due:
            return

        name = self.account.name
        key = f"expiry_warned:{name}"
        # Includes the date, so a replacement token gets its own warnings.
        marker = f"{iso(expires)}/{min(due)}"
        if self.db.get_meta(key) == marker:
            return

        lines = [
            f"<b>GitHub token expires soon</b> ({escape_html(name)})",
            f"It stops working at {iso(expires)}, and so does this bot.",
            f"Create a new classic token, set {escape_html(self.account.token_env)} "
            "in .env, then run "
            "<code>docker compose up -d --force-recreate</code>.",
        ]
        if await self.send_alert(lines):
            self.db.set_meta(key, marker)
            log.info(
                "warned about token expiry",
                extra={"account": name, "expires_at": iso(expires)},
            )

    async def send_alert(self, lines: list[str]) -> bool:
        """Tell the account's chat about a problem with the bot itself."""
        destination = self.account.destination
        try:
            await self.sender.send_message(
                destination.chat_id,
                clamp("\n".join(lines)),
                thread_id=destination.thread_id,
            )
        except telegram.TelegramError as exc:
            log.warning(
                "could not deliver the alert, will retry",
                extra={"account": self.account.name, "error": str(exc)},
            )
            return False
        return True

    def ensure_cursor(self) -> str:
        """§9: first ever run sets the cursor to now. Never backfill cold."""
        state = self.db.get_state(self.account.name)
        if state is None:
            cursor = iso(utcnow())
            self.db.init_state(self.account.name, cursor)
            log.info(
                "cold start — cursor set to now, no backfill",
                extra={"account": self.account.name, "cursor_ts": cursor},
            )
            return cursor

        cursor = state["cursor_ts"] or iso(utcnow())
        parsed = parse_iso(cursor)
        max_gap = timedelta(hours=self.config.behaviour.backfill_max_hours)
        if parsed and utcnow() - parsed > max_gap:
            gap_hours = round((utcnow() - parsed).total_seconds() / 3600, 1)
            # §9: don't replay days of history. Skip forward and say so.
            fresh = iso(utcnow())
            self.db.update_state(
                self.account.name, cursor_ts=fresh, last_modified=""
            )
            log.warning(
                "downtime exceeded backfill_max_hours — skipping the gap "
                "instead of replaying it; check https://github.com/notifications",
                extra={
                    "account": self.account.name,
                    "gap_hours": gap_hours,
                    "backfill_max_hours": self.config.behaviour.backfill_max_hours,
                    "cursor_ts": fresh,
                },
            )
            return fresh
        return cursor

    # ---- poll loop ---------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        if not await self.probe_until_ready(stop):
            return  # shutting down

        cursor = self.ensure_cursor()
        state = self.db.get_state(self.account.name)
        last_modified = (state["last_modified"] or None) if state else None
        last_prune = utcnow()

        while not stop.is_set():
            try:
                result = await self.client.poll_notifications(
                    since=cursor, last_modified=last_modified
                )
            except github.RateLimited as exc:
                log.warning(
                    "rate limited",
                    extra={
                        "account": self.account.name,
                        "retry_after": exc.retry_after,
                    },
                )
                self.db.update_state(self.account.name, last_error=str(exc))
                await _sleep_or_stop(exc.retry_after, stop)
                continue
            except github.TransientError as exc:
                log.warning(
                    "poll failed, backing off — cursor not advanced",
                    extra={
                        "account": self.account.name,
                        "error": str(exc),
                        "backoff": self.backoff,
                    },
                )
                self.db.update_state(self.account.name, last_error=str(exc))
                await _sleep_or_stop(self.backoff, stop)
                self.backoff = min(self.backoff * 2, MAX_BACKOFF_SECONDS)
                continue
            except github.GitHubError as exc:
                # Auth, SSO, scope, org policy. Alert once, then slow-retry.
                await self.report_fatal(exc)
                await _sleep_or_stop(FATAL_RETRY_SECONDS, stop)
                continue

            self.backoff = 5.0
            self._alerted_fatal = None
            cursor, pending = await self.handle_result(result, cursor)

            # A 304 logs nothing, so a healthy quiet stretch and a wedged poller
            # look identical in the log. Say something occasionally.
            if not result.not_modified:
                self._last_status_log = utcnow()
            elif utcnow() - self._last_status_log > QUIET_LOG_INTERVAL:
                log.info(
                    "polling, nothing new",
                    extra={"account": self.account.name, "cursor_ts": cursor},
                )
                self._last_status_log = utcnow()
            # After a failure or deferral the next poll must be unconditional: a 304
            # would hide the very notifications that still need delivering.
            last_modified = None if pending else result.last_modified
            self.db.update_state(
                self.account.name,
                last_modified=last_modified or "",
                cursor_ts=cursor,
                last_poll_at=iso(utcnow()),
                last_error=None,
            )
            touch_heartbeat()
            await self.warn_if_expiring()

            if utcnow() - last_prune > timedelta(hours=24):
                pruned = self.db.prune_seen(self.config.behaviour.seen_retention_days)
                last_prune = utcnow()
                log.info(
                    "pruned seen table",
                    extra={"account": self.account.name, "rows": pruned},
                )

            await _sleep_or_stop(float(result.poll_interval), stop)

    async def handle_result(
        self, result: github.PollResult, cursor: str
    ) -> tuple[str, int]:
        """Deliver a batch. Returns the next cursor and how many events are still
        undelivered, whether the send failed or was deferred to group a burst."""
        if result.not_modified:
            log.debug("304 not modified", extra={"account": self.account.name})
            return cursor, 0

        sent = 0
        failed = 0
        deferred = 0
        duplicates = 0
        dropped: Counter[str] = Counter()
        previous = parse_iso(cursor)
        newest = previous
        oldest_pending = None

        for note in result.notifications:
            updated = parse_iso(note.updated_at)
            if updated and (newest is None or updated > newest):
                newest = updated

            drop_reason = filters.drop_reason(self.account, self.config, note)
            if drop_reason:
                dropped[drop_reason.split(":", 1)[0]] += 1
                log.debug(
                    "filtered",
                    extra={
                        "account": self.account.name,
                        "thread_id": note.thread_id,
                        "reason": note.reason,
                        "drop": drop_reason,
                    },
                )
                continue

            # Check, don't claim. The row is only written once the message is
            # actually delivered, so a send failure retries on the next poll.
            if self.db.is_seen(self.account.name, note.thread_id, note.dedupe_key):
                duplicates += 1
                continue

            # Before enrichment, so a waiting event costs no API calls. That means
            # self-authored and filtered CI events wait too, and may be counted.
            if self.in_group_window(note.thread_id):
                self._deferred.setdefault(note.thread_id, set()).add(note.dedupe_key)
                outcome = "deferred"
            else:
                outcome = await self.deliver(note)

            if outcome in ("failed", "deferred"):
                if outcome == "failed":
                    failed += 1
                else:
                    deferred += 1
                if updated and (oldest_pending is None or updated < oldest_pending):
                    oldest_pending = updated
                continue

            self._deferred.pop(note.thread_id, None)
            if outcome == "sent":
                sent += 1
            else:
                dropped[outcome] += 1

        # A thread read on GitHub stops being returned. Forget its count.
        returned = {note.thread_id for note in result.notifications}
        self._deferred = {t: k for t, k in self._deferred.items() if t in returned}

        log.info(
            "poll complete",
            extra={
                "account": self.account.name,
                "received": len(result.notifications),
                "sent": sent,
                "failed": failed,
                "deferred": deferred,
                "duplicate": duplicates,
                "dropped": dict(dropped),
                "poll_interval": result.poll_interval,
            },
        )

        # §9 clock skew: the cursor comes from GitHub's timestamps, not ours.
        pending = failed + deferred
        if pending:
            # Stop just short of the oldest undelivered event so the next poll
            # returns it again. `seen` stops the ones that did send from repeating.
            if oldest_pending is None:
                return cursor, pending
            held = oldest_pending - timedelta(seconds=1)
            return iso(max(held, previous) if previous else held), pending
        return (iso(newest) if newest else cursor), 0

    def in_group_window(self, thread_id: str) -> bool:
        """True if this thread was messaged too recently to message again.

        Runs from the last delivered message, not the last event, so constant
        activity cannot postpone delivery forever.
        """
        window = self.config.behaviour.coalesce_window_seconds
        if window <= 0:
            return False
        last = parse_iso(self.db.last_delivered_at(self.account.name, thread_id))
        # The lower bound keeps a clock stepped backwards from muting the thread.
        return last is not None and (
            timedelta(0) <= utcnow() - last < timedelta(seconds=window)
        )

    async def deliver(self, note: github.Notification) -> str:
        """Enrich → format → send one notification. Returns an outcome label."""
        try:
            enriched = await enrich.enrich(self.client, note)
        except github.GitHubError as exc:
            log.warning(
                "enrichment failed, will retry next poll",
                extra={"thread_id": note.thread_id, "error": str(exc)},
            )
            return "failed"

        viewer = self.identity.login if self.identity else ""
        if viewer and enrich.is_self_authored(enriched, viewer):
            # §5: without this you ping yourself for your own comments.
            self.db.mark_seen(self.account.name, note.thread_id, note.dedupe_key)
            return "self_authored"

        if note.subject_type == "CheckSuite" and enrich.ci_should_drop(
            enriched, self.account.ci_filter
        ):
            self.db.mark_seen(self.account.name, note.thread_id, note.dedupe_key)
            return "ci_filtered"

        earlier = self._deferred.get(note.thread_id, set()) - {note.dedupe_key}
        message, tier = formatter.build_message(
            self.account,
            self.config.behaviour,
            note,
            enriched,
            earlier_updates=len(earlier),
        )

        destination = self.account.destination
        if note.subject_type == "CheckSuite" and self.account.ci_destination.chat_id:
            destination = self.account.ci_destination

        try:
            message_id = await self.sender.send_message(
                destination.chat_id, message, thread_id=destination.thread_id
            )
        except telegram.TelegramBadRequest as exc:
            # Malformed HTML for this specific message. Retrying sends the same
            # bytes and fails identically, so record it and move on.
            log.error(
                "telegram rejected the message, skipping it",
                extra={
                    "thread_id": note.thread_id,
                    "error": str(exc),
                    "title": note.subject_title,
                },
            )
            self.db.mark_seen(self.account.name, note.thread_id, note.dedupe_key)
            return "rejected"
        except telegram.TelegramError as exc:
            log.warning(
                "send failed, will retry next poll",
                extra={"thread_id": note.thread_id, "error": str(exc)},
            )
            return "failed"

        self.db.mark_seen(
            self.account.name, note.thread_id, note.dedupe_key, tg_msg_id=message_id
        )
        log.info(
            "sent",
            extra={
                "account": self.account.name,
                "thread_id": note.thread_id,
                "reason": note.reason,
                "subject_type": note.subject_type,
                "repo": note.repo_full_name,
                "number": note.number,
                "prefix_tier": tier,
                "chat_id": destination.chat_id,
                "tg_msg_id": message_id,
                "degraded": enriched.degraded,
            },
        )
        return "sent"


async def _sleep_or_stop(seconds: float, stop: asyncio.Event) -> None:
    """Sleep, but wake immediately on shutdown."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def amain() -> int:
    setup_logging()

    try:
        # Sending is live now, so the chat allowlist and destinations are
        # enforced at startup rather than warned about (§11.1).
        config = load_config(require_telegram=True)
    except ConfigError as exc:
        log.error("config error", extra={"error": str(exc)})
        return 2

    lock = acquire_single_instance_lock()
    db = Database()

    log.info(
        "starting",
        extra={
            "accounts": [a.name for a in config.accounts],
            "timezone": config.behaviour.timezone,
            "db": db.path,
        },
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    sender = TelegramClient(config.telegram.bot_token or "")
    workers = [AccountWorker(a, config, db, sender) for a in config.accounts]
    command_bot = CommandBot(config, db, workers)
    try:
        await asyncio.gather(
            *(w.run(stop) for w in workers),
            command_bot.run(stop),
        )
    finally:
        for worker in workers:
            await worker.aclose()
        await command_bot.aclose()
        await sender.aclose()
        db.close()
        lock.close()
        log.info("stopped")
    return 0


def main() -> None:
    try:
        sys.exit(asyncio.run(amain()))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
