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
        cache.cached_fetch("http://a/x", fetch)

        with patch.object(cache, "REFRESH_AFTER", 0):
            # Stale: still the old data, straight away, while a refresh runs.
            self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["old"])
            cache.wait_for_refreshes(timeout=5)

        self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["new"])
        self.assertEqual(len(self.calls), 2)

    def test_failed_refresh_keeps_cached_copy(self):
        results = iter([["good"], ({"error": "x"}, 502)])
        fetch = self.fetcher(lambda: next(results))
        cache.cached_fetch("http://a/x", fetch)
        with patch.object(cache, "REFRESH_AFTER", 0):
            cache.cached_fetch("http://a/x", fetch)
            cache.wait_for_refreshes(timeout=5)
        self.assertEqual(cache.cached_fetch("http://a/x", fetch), ["good"])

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


if __name__ == "__main__":
    unittest.main()
