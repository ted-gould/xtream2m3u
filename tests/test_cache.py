import os
import threading
import time
import unittest
from unittest.mock import patch

from app.services import cache
from cache_fixture import TempCacheTestCase


class CacheBase(TempCacheTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []

    def fetcher(self, result):
        def fetch(url):
            self.calls.append(url)
            return result() if callable(result) else result
        return fetch


class CacheTestCase(CacheBase):
    def test_miss_then_hit(self):
        fetch = self.fetcher([{"id": 1}])
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), [{"id": 1}])
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), [{"id": 1}])
        self.assertEqual(len(self.calls), 1)

    def test_hit_returns_independent_copy(self):
        fetch = self.fetcher([{"id": 1}])
        first = cache.cached_fetch("http://a/x", fetch)
        first[0]["content_type"] = "live"  # callers mutate what they get
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), [{"id": 1}])

    def test_errors_are_not_cached(self):
        fetch = self.fetcher(({"error": "Server Timeout"}, 504))
        cache.cached_fetch("http://a/x", fetch)
        cache.cached_fetch("http://a/x", fetch)
        self.assertEqual(len(self.calls), 2)

    def test_key_does_not_store_url(self):
        cache.cached_fetch("http://a/x?password=secret", self.fetcher([1]))
        keys = list(cache._get_cache().iterkeys())
        self.assertTrue(keys)
        self.assertFalse(any("secret" in k for k in keys))

    def test_stale_hit_served_then_refreshed_in_background(self):
        versions = iter([["old"], ["new"]])
        fetch = self.fetcher(lambda: next(versions))
        cache.cached_fetch("http://a/x", fetch, refresh_after=0)  # stale at once

        # Stale: still the old data, straight away, while a refresh runs.
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["old"])
        cache.wait_for_refreshes(timeout=5)

        self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["new"])
        self.assertEqual(len(self.calls), 2)

    def test_failed_refresh_keeps_cached_copy(self):
        results = iter([["good"], ({"error": "x"}, 502)])
        fetch = self.fetcher(lambda: next(results))
        cache.cached_fetch("http://a/x", fetch, refresh_after=0)
        cache.cached_fetch("http://a/x", fetch)
        cache.wait_for_refreshes(timeout=5)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["good"])

    def test_refresh_times_are_jittered(self):
        delays = {round(cache._refresh_delay(1000)) for _ in range(50)}
        self.assertGreater(len(delays), 10)
        self.assertTrue(all(800 <= d <= 1200 for d in delays))
        ranged = [cache._refresh_delay((100, 200)) for _ in range(50)]
        self.assertTrue(all(100 <= d <= 200 for d in ranged))

    def test_new_version_is_fetched_old_version_reused(self):
        fetch = self.fetcher({"episodes": {}})
        cache.cached_fetch("http://a/info", fetch, version="100")
        cache.cached_fetch("http://a/info", fetch, version="100")
        self.assertEqual(len(self.calls), 1)
        cache.cached_fetch("http://a/info", fetch, version="200")  # series changed
        self.assertEqual(len(self.calls), 2)

    def test_prefer_fresh_always_fetches(self):
        versions = iter([["a"], ["a", "b"]])
        fetch = self.fetcher(lambda: next(versions))
        self.assertEqual(cache.cached_fetch("http://a/s", fetch, prefer_fresh=True), ["a"])
        self.assertEqual(cache.cached_fetch("http://a/s", fetch, prefer_fresh=True), ["a", "b"])

    def test_prefer_fresh_falls_back_to_cache_on_error(self):
        results = iter([["a"], ({"error": "x"}, 504)])
        fetch = self.fetcher(lambda: next(results))
        cache.cached_fetch("http://a/s", fetch, prefer_fresh=True)
        self.assertEqual(cache.cached_fetch("http://a/s", fetch, prefer_fresh=True), ["a"])

    def test_prefer_fresh_without_cache_returns_error(self):
        err = ({"error": "x"}, 504)
        self.assertEqual(cache.cached_fetch("http://a/s", self.fetcher(err), prefer_fresh=True), err)

    def test_entries_expire_after_ttl(self):
        with patch.object(cache, "TTL", 1):
            cache.cached_fetch("http://a/x", self.fetcher([1]))
        time.sleep(1.1)
        cache.cached_fetch("http://a/x", self.fetcher([1]))
        self.assertEqual(len(self.calls), 2)

    def test_disabled_always_fetches(self):
        with patch.object(cache, "ENABLED", False):
            cache.cached_fetch("http://a/x", self.fetcher([1]))
            cache.cached_fetch("http://a/x", self.fetcher([1]))
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(os.listdir(self._tmp.name))


class CacheFailureTest(CacheBase):
    """The cache must never turn a working provider into a failed request."""

    def test_invalid_env_setting_uses_default(self):
        with patch.dict(os.environ, {"CACHE_TTL": "three days"}):
            self.assertEqual(cache._env_int("CACHE_TTL", 42), 42)
        with patch.dict(os.environ, {"CACHE_TTL": "60"}):
            self.assertEqual(cache._env_int("CACHE_TTL", 42), 60)

    def test_write_failure_still_returns_data(self):
        with patch.object(cache._get_cache(), "set", side_effect=OSError("disk full")):
            self.assertEqual(cache.cached_fetch("http://a/x", self.fetcher([1])), [1])

    def test_unavailable_cache_fetches_directly(self):
        with patch.object(cache, "_get_cache", side_effect=OSError("no such dir")):
            self.assertEqual(cache.cached_fetch("http://a/x", self.fetcher([1])), [1])
            self.assertEqual(cache.cached_fetch("http://a/x", self.fetcher([1])), [1])
        self.assertEqual(len(self.calls), 2)

    def test_background_fetch_exception_keeps_cached_copy(self):
        def fetch(url):
            self.calls.append(url)
            if len(self.calls) > 1:
                raise RuntimeError("provider exploded")
            return ["good"]

        cache.cached_fetch("http://a/x", fetch, refresh_after=0)
        cache.cached_fetch("http://a/x", fetch)
        cache.wait_for_refreshes(timeout=5)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(cache._pending, {})
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["good"])


class RefreshCoordinationTest(CacheBase):
    def test_refresh_skipped_while_another_worker_holds_the_lock(self):
        fetch = self.fetcher(["v"])
        cache.cached_fetch("http://a/x", fetch, refresh_after=0)
        key = cache._key("http://a/x")
        cache._get_cache().add(cache._LOCK_PREFIX + key, "other-worker")
        cache.cached_fetch("http://a/x", fetch)
        cache.wait_for_refreshes(timeout=5)
        self.assertEqual(len(self.calls), 1)  # only the original fetch

    def test_lock_is_released_so_the_next_refresh_runs(self):
        fetch = self.fetcher(["v"])
        cache.cached_fetch("http://a/x", fetch, refresh_after=0)
        for _ in range(2):
            cache.cached_fetch("http://a/x", fetch, refresh_after=0)
            cache.wait_for_refreshes(timeout=5)
        self.assertEqual(len(self.calls), 3)

    def test_repeated_stale_hits_queue_one_refresh(self):
        release = threading.Event()

        def slow_fetch(url):
            self.calls.append(url)
            if len(self.calls) > 1:
                release.wait(5)
            return ["v"]

        cache.cached_fetch("http://a/x", slow_fetch, refresh_after=0)
        for _ in range(5):
            cache.cached_fetch("http://a/x", slow_fetch)
        release.set()
        cache.wait_for_refreshes(timeout=5)
        self.assertEqual(len(self.calls), 2)


class EpisodeSafetyRefreshTest(CacheBase):
    def test_window_is_inside_the_ttl(self):
        low, high = cache.episode_safety_refresh()
        self.assertEqual((low, high), (cache.TTL / 3, cache.TTL * 5 / 6))
        self.assertLess(high, cache.TTL)

    def test_stored_refresh_time_falls_in_the_window(self):
        low, high = cache.episode_safety_refresh()
        for i in range(20):
            cache.cached_fetch(f"http://a/{i}", self.fetcher({}), version="1", refresh_after=(low, high))
            stored_at, refresh_at, _ = cache._get_cache().get(cache._key(f"http://a/{i}", "1"))
            self.assertTrue(low <= refresh_at - stored_at <= high)


class EpisodeVersionTest(unittest.TestCase):
    def test_versions(self):
        from app.services.xtream_api import episode_version
        self.assertEqual(episode_version({"last_modified": "1700000000"}), "1700000000")
        self.assertEqual(episode_version({"last_modified": 1700000000}), "1700000000")
        for missing in ({}, {"last_modified": ""}, {"last_modified": "0"}, {"last_modified": None}):
            self.assertIsNone(episode_version(missing))


if __name__ == "__main__":
    unittest.main()
