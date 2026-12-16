"""Persistent per-source retry policy for the daily collection."""
from datetime import datetime, timedelta


# One scheduled run, then a retry after five minutes and one after 30 more.
RETRY_DELAYS = (timedelta(minutes=5), timedelta(minutes=30))


def is_due(previous, now: datetime) -> bool:
    today = now.date().isoformat()
    if previous is None or previous["day"] != today:
        return True
    if (previous["last_success_at"] or "").startswith(today):
        return False
    if previous["attempts"] > len(RETRY_DELAYS):
        return False
    retry_at = previous["retry_at"]
    return retry_at is None or datetime.fromisoformat(retry_at) <= now


def advance(previous, now: datetime, *, success: bool, scheduled: bool):
    today = now.date().isoformat()
    last_success = previous["last_success_at"] if previous is not None else None
    attempts, retry_at = 0, None
    if previous is not None and previous["day"] == today:
        attempts, retry_at = previous["attempts"], previous["retry_at"]
    if scheduled:
        attempts += 1
        retry_at = None
        if not success and attempts <= len(RETRY_DELAYS):
            retry_at = (now + RETRY_DELAYS[attempts - 1]).isoformat(timespec="seconds")
    if success:
        last_success, retry_at = now.isoformat(timespec="seconds"), None
    return today, attempts, last_success, retry_at
