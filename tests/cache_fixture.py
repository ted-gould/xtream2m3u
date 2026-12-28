"""A throwaway on-disk cache for tests, so they never touch the real one."""
import tempfile
import unittest
from unittest.mock import patch

from app.services import cache


class TempCacheTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(cache, "CACHE_DIR", self._tmp.name),
            patch.object(cache, "ENABLED", True),
            patch.object(cache, "REFRESH_AFTER", 3600),
            patch.object(cache, "TTL", 3 * 24 * 3600),
            patch.object(cache, "_cache", None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        cache.wait_for_refreshes(timeout=5)
        if cache._cache is not None:
            cache._cache.close()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()
