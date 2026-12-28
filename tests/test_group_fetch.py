import unittest
from unittest.mock import patch

from app.services import xtream_api
from app.services.xtream_api import fetch_streams_for_groups, select_categories

CATEGORIES = [
    {"category_id": "1", "category_name": "NETFLIX SERIES"},
    {"category_id": "2", "category_name": "DISNEY+ SERIES"},
    {"category_id": "3", "category_name": "ARABIC SERIES"},
    {"category_id": "4", "category_name": "TURKISH SERIES"},
    {"category_id": "5", "category_name": "KOREAN DRAMA"},
]
LIST = ("http://h/player_api.php?username=u&password=p&action=get_series", "series", 240)


class SelectCategoriesTest(unittest.TestCase):
    def test_picks_matching_categories(self):
        self.assertEqual(select_categories(CATEGORIES, "Series - ", ["NETFLIX SERIES", "DISNEY+"]), ["1", "2"])

    def test_matches_prefixed_group_title(self):
        self.assertEqual(select_categories(CATEGORIES, "Series - ", ["Series - KOREAN*"]), ["5"])

    def test_no_match_is_empty(self):
        self.assertEqual(select_categories(CATEGORIES, "Series - ", ["US| NEWS"]), [])

    def test_most_categories_means_full_list(self):
        # 3 of 5 categories, and nothing that matches "Uncategorized".
        wanted = ["NETFLIX", "DISNEY", "ARABIC"]
        self.assertIsNone(select_categories(CATEGORIES, "Series - ", wanted))

    def test_exactly_half_still_fetches_by_category(self):
        cats = CATEGORIES[:4]
        self.assertEqual(select_categories(cats, "Series - ", ["NETFLIX", "DISNEY"]), ["1", "2"])

    def test_pattern_matching_uncategorized_means_full_list(self):
        # Only one real category matches, so only the Uncategorized rule applies.
        wanted = ["Series - Uncategorized", "NETFLIX"]
        self.assertIsNone(select_categories(CATEGORIES, "Series - ", wanted))

    def test_broad_word_also_catches_uncategorized(self):
        # "SERIES" matches the "Series - " prefix of every group title.
        self.assertIsNone(select_categories(CATEGORIES, "Series - ", ["SERIES"]))

    def test_missing_categories_means_full_list(self):
        self.assertIsNone(select_categories(None, "Series - ", ["NETFLIX"]))


class FetchStreamsForGroupsTest(unittest.TestCase):
    def run_with(self, responder, wanted):
        calls = []

        def fake_endpoint(endpoint):
            calls.append(endpoint[0])
            return endpoint[1], responder(endpoint[0])

        with patch.object(xtream_api, "fetch_api_endpoint", side_effect=fake_endpoint):
            result = fetch_streams_for_groups(LIST, CATEGORIES, "Series - ", wanted)
        return result, calls

    def test_fetches_only_wanted_categories_in_category_order(self):
        def responder(url):
            cid = url.rsplit("category_id=", 1)[1]
            items = [{"series_id": int(cid) * 10 + i, "category_id": cid} for i in range(2)]
            if cid == "2":
                items.append({"series_id": 10, "category_id": "2"})  # also in category 1
            return items

        result, calls = self.run_with(responder, ["NETFLIX", "DISNEY+"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("category_id=" in c for c in calls))
        self.assertEqual([s["series_id"] for s in result], [10, 11, 20, 21])

    def test_provider_ignoring_category_id_falls_back_to_full_list(self):
        everything = [{"series_id": i, "category_id": str(i)} for i in range(1, 6)]
        result, calls = self.run_with(lambda url: everything, ["NETFLIX", "DISNEY+"])
        self.assertEqual(result, everything)
        self.assertEqual(calls, [LIST[0] + "&category_id=1", LIST[0]])  # probe, then full list

    def test_failed_category_falls_back_to_full_list(self):
        def responder(url):
            if url.endswith("category_id=2"):
                return ({"error": "timeout"}, 504)
            if "category_id" in url:
                return [{"series_id": 1, "category_id": "1"}]
            return ["full"]

        result, calls = self.run_with(responder, ["NETFLIX", "DISNEY+"])
        self.assertEqual(result, ["full"])

    def test_no_matching_category_makes_no_calls(self):
        result, calls = self.run_with(lambda url: [], ["US| NEWS"])
        self.assertEqual((result, calls), ([], []))


if __name__ == "__main__":
    unittest.main()
