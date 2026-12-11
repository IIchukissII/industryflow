# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ended-session record (ADR-0004 dec 2): which access tokens no longer stand for a session."""
import asyncio

import pytest

from industryflow_contracts import denials, sessions, testing

USER = "7d0c1f4e-2b8a-4c39-9f61-0a5e3b2d4c11"


def _ended(records, checks, rebuilt=True):
    """Write ``records`` to an empty store, then answer each (user, session, issued_at) in ``checks``."""
    async def run():
        store = await testing.async_redis(rebuilt=rebuilt)
        try:
            for key, value in records.items():
                await store.set(key, value)
            return [await sessions.session_ended(store, *check) for check in checks]
        finally:
            await store.aclose()

    return asyncio.run(run())


def test_a_session_with_no_record_has_not_ended():
    assert _ended({}, [(USER, "s", 100), (USER, None, 100)]) == [False, False]


def test_a_token_with_no_issue_time_counts_as_ended_by_the_rebuild():
    # The rebuild ends every session; a token that cannot be placed after it is one of them.
    assert _ended({}, [(USER, "s", None), (USER, "s", "not a time")]) == [True, True]


# Rebuilt at 500.4 (ADR-0015 dec 8): every token issued up to CLOCK_SKEW_SECONDS after it is ended.
@pytest.mark.parametrize("issued_at, ended", [(499, True), (502.4, True), (503, False)])
def test_the_rebuild_ends_every_session_issued_before_it(issued_at, ended):
    records = {denials.STORE_REBUILT_KEY: "500.4"}
    assert _ended(records, [(USER, "s", issued_at), ("someone-else", None, issued_at)]) == [ended, ended]


def test_a_store_not_rebuilt_answers_nothing():
    with pytest.raises(denials.StoreNotRebuilt):
        _ended({}, [(USER, "s", 100)], rebuilt=False)
    with pytest.raises(denials.StoreNotRebuilt, match="unreadable"):
        _ended({denials.STORE_REBUILT_KEY: "garbage"}, [(USER, "s", 100)], rebuilt=False)


def test_a_session_ended_by_itself_is_ended_whatever_its_issue_time():
    records = {sessions.ended_session_key("s"): "1"}
    assert _ended(records, [(USER, "s", 10**12), (USER, "other", 10**12)]) == [True, False]


# Ended at 100.4: a token issued up to CLOCK_SKEW_SECONDS after it counts as issued before it.
@pytest.mark.parametrize("issued_at, ended", [(99, True), (100, True), (102, True), (102.4, True),
                                              (103, False), (None, True), ("not a time", True)])
def test_ending_all_sessions_ends_the_tokens_issued_at_or_before_it(issued_at, ended):
    records = {sessions.user_ended_key(USER): "100.4"}
    # Another user is ended only by an issue time the rebuild cannot place (the test above).
    other = issued_at is None or isinstance(issued_at, str)
    assert _ended(records, [(USER, "s", issued_at), ("someone-else", "s", issued_at)]) == [ended, other]


def test_an_unreadable_end_time_counts_as_ended():
    assert _ended({sessions.user_ended_key(USER): "garbage"}, [(USER, "s", 10**12)]) == [True]


def test_a_store_error_propagates():
    class Down:
        async def get(self, key):
            raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        asyncio.run(sessions.session_ended(Down(), USER, "s", 1))


def test_the_key_layout():
    assert sessions.ended_session_key("abc") == "session-ended:abc"
    assert sessions.user_ended_key(USER) == f"sessions-ended-at:{USER}"
    # The notebook session bound to the platform session it was opened from (ADR-0048 dec 4).
    assert sessions.NOTEBOOK_SESSION_PREFIX == "notebook-session:"


def test_a_read_that_hangs_propagates_as_a_timeout():
    class Hung:
        async def get(self, key):
            await asyncio.sleep(60)

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(sessions.session_ended(Hung(), USER, "s", 1, timeout=0.05))
