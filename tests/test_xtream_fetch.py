"""Xtream client + cache together: what reaches the provider, run after run."""
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from app.services import xtream_api
from app.services.xtream_api import (
    fetch_categories_and_channels,
    fetch_series_episodes,
    fetch_series_listing,
)
from cache_fixture import TempCacheTestCase

URL, USER, PASS = "http://provider", "u", "p"


class FakeProvider:
    """Answers player_api.php calls from in-memory data and records them."""

    def __init__(self, honor_category_id=True):
        self.honor_category_id = honor_category_id
        self.calls = []
        self.failing = set()  # actions that return an error
        cats = ["NETFLIX SERIES", "DISNEY+ SERIES", "ARABIC SERIES", "TURKISH SERIES", "KOREAN DRAMA"]
        self.series_categories = [{"category_id": str(i), "category_name": n} for i, n in enumerate(cats)]
        self.vod_categories = [{"category_id": str(i), "category_name": n.replace("SERIES", "MOVIES")}
                               for i, n in enumerate(cats)]
        self.series = [{"series_id": i * 10 + j, "name": f"S{i}{j}", "category_id": str(i), "last_modified": "100"}
                       for i in range(5) for j in range(2)]
        self.vod = [{"stream_id": i * 10 + j, "name": f"M{i}{j}", "category_id": str(i)}
                    for i in range(5) for j in range(2)]

    def __call__(self, url, timeout=10):
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        action, category = q.get("action", ""), q.get("category_id")
        self.calls.append((action, category or q.get("series_id")))
        if action in self.failing:
            return {"error": "Server Timeout"}, 504
        lists = {
            "get_live_categories": [{"category_id": "900", "category_name": "US| NEWS"}],
            "get_live_streams": [{"stream_id": 1, "name": "News", "category_id": "900"}],
            "get_vod_categories": self.vod_categories,
            "get_series_categories": self.series_categories,
            "get_vod_streams": self.vod,
            "get_series": self.series,
        }
        if action == "get_series_info":
            return {"episodes": {"1": [{"id": f"e{q['series_id']}", "episode_num": 1}]}}
        data = list(lists[action])
        if category is not None and self.honor_category_id:
            data = [d for d in data if d["category_id"] == category]
        return data

    def count(self, action, with_category=None):
        return sum(1 for a, c in self.calls
                   if a == action and (with_category is None or (c is not None) == with_category))


class XtreamFetchTestCase(TempCacheTestCase):
    def setUp(self):
        super().setUp()
        self.provider = FakeProvider()
        patcher = patch.object(xtream_api, "fetch_api_data", side_effect=self.provider)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, **kwargs):
        options = dict(include_live=True, include_vod=True, include_series=True, for_m3u=True)
        options.update(kwargs)
        categories, streams, error, code = fetch_categories_and_channels(URL, USER, PASS, **options)
        self.assertIsNone(error)
        return categories, streams


class WantedGroupsTest(XtreamFetchTestCase):
    def test_fetches_only_wanted_categories(self):
        _, streams = self.fetch(wanted_groups=["NETFLIX", "US| NEWS"])
        self.assertEqual(self.provider.count("get_series", with_category=False), 0)
        self.assertEqual(self.provider.count("get_vod_streams", with_category=False), 0)
        self.assertEqual(self.provider.count("get_series"), 1)
        self.assertEqual(self.provider.count("get_vod_streams"), 1)
        by_type = {}
        for s in streams:
            by_type.setdefault(s["content_type"], set()).add(s["category_id"])
        self.assertEqual(by_type, {"live": {"900"}, "vod": {"0"}, "series": {"0"}})

    def test_no_matching_vod_or_series_categories_skips_those_lists(self):
        _, streams = self.fetch(wanted_groups=["US| NEWS"])
        self.assertEqual(self.provider.count("get_series"), 0)
        self.assertEqual(self.provider.count("get_vod_streams"), 0)
        self.assertEqual({s["content_type"] for s in streams}, {"live"})

    def test_without_wanted_groups_full_lists_are_fetched(self):
        _, streams = self.fetch()
        self.assertEqual(self.provider.count("get_series", with_category=True), 0)
        self.assertEqual(self.provider.count("get_vod_streams", with_category=True), 0)
        self.assertEqual(len([s for s in streams if s["content_type"] == "series"]), 10)

    def test_broad_filter_uses_full_lists(self):
        self.fetch(wanted_groups=["NETFLIX", "DISNEY", "ARABIC"])  # 3 of 5 categories each
        self.assertEqual(self.provider.count("get_series", with_category=True), 0)
        self.assertEqual(self.provider.count("get_series", with_category=False), 1)

    def test_provider_ignoring_category_id_falls_back(self):
        self.provider.honor_category_id = False
        _, streams = self.fetch(wanted_groups=["NETFLIX", "DISNEY+"])
        # One probe per type, then the full list; never one full catalog per category.
        self.assertEqual(self.provider.count("get_series", with_category=True), 1)
        self.assertEqual(self.provider.count("get_series", with_category=False), 1)
        self.assertEqual(len([s for s in streams if s["content_type"] == "series"]), 10)

    def test_ui_category_listing_fetches_no_stream_lists(self):
        self.fetch(for_m3u=False, wanted_groups=["NETFLIX"])
        self.assertEqual(self.provider.count("get_series"), 0)
        self.assertEqual(self.provider.count("get_vod_streams"), 0)


class CachingAcrossRunsTest(XtreamFetchTestCase):
    def test_series_list_is_fresh_every_run_other_lists_are_cached(self):
        for _ in range(3):
            self.fetch(wanted_groups=["NETFLIX", "US| NEWS"])
        self.assertEqual(self.provider.count("get_series"), 3)  # fresh each run
        for cached in ("get_vod_streams", "get_live_streams", "get_live_categories",
                       "get_vod_categories", "get_series_categories"):
            self.assertEqual(self.provider.count(cached), 1, cached)

    def test_full_series_list_is_also_fresh_every_run(self):
        self.fetch()
        self.fetch()
        self.assertEqual(self.provider.count("get_series"), 2)
        self.assertEqual(self.provider.count("get_vod_streams"), 1)

    def test_new_series_shows_up_on_the_next_run(self):
        self.fetch(wanted_groups=["NETFLIX"])
        self.provider.series.append({"series_id": 99, "name": "New", "category_id": "0"})
        _, streams = self.fetch(wanted_groups=["NETFLIX"])
        self.assertIn(99, [s.get("series_id") for s in streams])

    def test_series_list_failure_uses_last_good_copy(self):
        self.fetch(wanted_groups=["NETFLIX"])
        self.provider.failing.add("get_series")
        _, streams = self.fetch(wanted_groups=["NETFLIX"])
        self.assertEqual(len([s for s in streams if s["content_type"] == "series"]), 2)

    def test_callers_mutating_results_do_not_corrupt_the_cache(self):
        _, first = self.fetch(include_vod=False, include_series=False)
        first[0]["name"] = "changed"
        _, second = self.fetch(include_vod=False, include_series=False)
        self.assertEqual(second[0]["name"], "News")


class SeriesListingTest(XtreamFetchTestCase):
    def test_listing_is_fresh_and_falls_back_to_cache(self):
        series, names, error, _ = fetch_series_listing(URL, USER, PASS)
        self.assertIsNone(error)
        fetch_series_listing(URL, USER, PASS)
        self.assertEqual(self.provider.count("get_series"), 2)
        self.assertEqual(self.provider.count("get_series_categories"), 1)

        self.provider.failing.add("get_series")
        series, names, error, _ = fetch_series_listing(URL, USER, PASS)
        self.assertIsNone(error)
        self.assertEqual(len(series), 10)

    def test_listing_error_without_cache(self):
        self.provider.failing.add("get_series")
        series, names, error, code = fetch_series_listing(URL, USER, PASS)
        self.assertIsNone(series)
        self.assertEqual(code, 504)


class EpisodeCachingTest(XtreamFetchTestCase):
    def episodes(self, series_id, version):
        return fetch_series_episodes(URL, USER, PASS, series_id, version=version)

    def test_unchanged_series_is_not_refetched(self):
        for _ in range(3):
            sid, episodes = self.episodes(5, "100")
            self.assertEqual(sid, 5)
            self.assertTrue(episodes)
        self.assertEqual(self.provider.count("get_series_info"), 1)

    def test_changed_series_is_refetched_straight_away(self):
        self.episodes(5, "100")
        self.episodes(5, "200")
        self.assertEqual(self.provider.count("get_series_info"), 2)

    def test_versioned_entry_gets_safety_refresh_window(self):
        from app.services import cache

        self.episodes(5, "100")
        url = (f"{URL}/player_api.php?username={USER}&password={PASS}"
               f"&action=get_series_info&series_id=5")
        stored_at, refresh_at, _ = cache._get_cache().get(cache._key(url, "100"))
        low, high = cache.episode_safety_refresh()
        self.assertTrue(low <= refresh_at - stored_at <= high)

    def test_unversioned_series_uses_hourly_rule(self):
        from app.services import cache

        self.episodes(5, None)
        url = (f"{URL}/player_api.php?username={USER}&password={PASS}"
               f"&action=get_series_info&series_id=5")
        stored_at, refresh_at, _ = cache._get_cache().get(cache._key(url))
        self.assertTrue(cache.REFRESH_AFTER * 0.8 <= refresh_at - stored_at <= cache.REFRESH_AFTER * 1.2)

    def test_episode_errors_are_not_cached(self):
        self.provider.failing.add("get_series_info")
        self.assertEqual(self.episodes(5, "100"), (5, None))
        self.provider.failing.clear()
        self.assertTrue(self.episodes(5, "100")[1])
        self.assertEqual(self.provider.count("get_series_info"), 2)


if __name__ == "__main__":
    unittest.main()
