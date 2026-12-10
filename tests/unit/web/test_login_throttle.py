from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from agento.web import api


def test_parallel_attempts_admit_at_most_the_limit():
    throttle = api.LoginThrottle()
    with ThreadPoolExecutor(32) as pool:
        admitted = sum(pool.map(lambda _: throttle.attempt("k"), range(100)))
    assert admitted == throttle.LIMIT


def test_a_success_keeps_the_reservations_still_in_flight():
    throttle = api.LoginThrottle()
    for _ in range(throttle.LIMIT):
        assert throttle.attempt("k")
    throttle.finish("k", "ok")  # one request succeeds while nine are still checking
    for _ in range(throttle.LIMIT - 1):
        throttle.finish("k", "wrong")  # their failures still count after the success
    assert throttle.attempt("k")  # nine failures, one slot left
    assert not throttle.attempt("k")


def test_other_only_releases_and_ok_clears_the_failures():
    throttle = api.LoginThrottle()
    for outcome in ("wrong", "wrong", "other"):
        throttle.attempt("k")
        throttle.finish("k", outcome)
    assert throttle._keys["k"] == (throttle._keys["k"][0], 0) and len(throttle._keys["k"][0]) == 2
    throttle.attempt("k")
    throttle.finish("k", "ok")
    assert "k" not in throttle._keys  # an emptied key is removed


def test_a_full_store_evicts_only_idle_keys():
    throttle = api.LoginThrottle()
    throttle.MAX_KEYS = 2
    assert throttle.attempt("busy")  # in flight: never evicted
    assert throttle.attempt("idle")
    throttle.finish("idle", "wrong")
    assert throttle.attempt("new")  # evicts "idle"
    assert set(throttle._keys) == {"busy", "new"}
    assert not throttle.attempt("third")  # every key is in flight: refused


def test_login_traffic_cannot_evict_a_confirmation_key():
    for _ in range(api.CONFIRM_THROTTLE.LIMIT):
        api.CONFIRM_THROTTLE.attempt("password:1")
        api.CONFIRM_THROTTLE.finish("password:1", "wrong")
    try:
        for i in range(api.THROTTLE.MAX_KEYS + 5):
            api.THROTTLE.attempt(f"user{i}")
            api.THROTTLE.finish(f"user{i}", "wrong")
        assert not api.CONFIRM_THROTTLE.attempt("password:1")
    finally:
        api.THROTTLE.clear()
        api.CONFIRM_THROTTLE.clear()
