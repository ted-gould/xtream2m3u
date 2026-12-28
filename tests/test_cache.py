import os
import tempfile
import time
import unittest
from unittest.mock import patch

from app.services import cache


class CacheTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(cache, "CACHE_DIR", self._tmp.name),
            patch.object(cache, "ENABLED", True),
            patch.object(cache, "REFRESH_AFTER", 3600),
            patch.object(cache, "_cache", None),
        ]
        for p in self._patches:
            p.start()
        self.calls = []

    def tearDown(self):
        cache.wait_for_refreshes(timeout=5)
        if cache._cache is not None:
            cache._cache.close()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def fetcher(self, result):
        def fetch(url):
            self.calls.append(url)
            return result() if callable(result) else result
        return fetch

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


class EpisodeVersionTest(unittest.TestCase):
    def test_versions(self):
        from app.services.xtream_api import episode_version
        self.assertEqual(episode_version({"last_modified": "1700000000"}), "1700000000")
        self.assertEqual(episode_version({"last_modified": 1700000000}), "1700000000")
        for missing in ({}, {"last_modified": ""}, {"last_modified": "0"}, {"last_modified": None}):
            self.assertIsNone(episode_version(missing))


if __name__ == "__main__":
    unittest.main()
