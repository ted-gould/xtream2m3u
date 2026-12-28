"""The routes, generators and CLI hand caching inputs through correctly."""
import io
import sys
import unittest
from unittest.mock import MagicMock, patch

from app.services.m3u_generator import generate_episodes_playlist, generate_m3u_playlist

USER_DATA = {"user_info": {"username": "u", "password": "p"}, "server_info": {"url": "srv", "port": "80"}}
SERIES = [{"series_id": 7, "name": "Show", "category_id": "1", "last_modified": "1700000000", "cover": "c"}]
CATEGORY_NAMES = {"1": "NETFLIX SERIES"}


class GeneratorVersionTest(unittest.TestCase):
    """Episode lists are versioned by the series' last_modified."""

    def test_m3u_playlist_passes_last_modified(self):
        fetch = MagicMock(return_value=(7, None))
        with patch("app.services.m3u_generator.fetch_series_episodes", fetch):
            list(generate_m3u_playlist(
                url="http://h", username="u", password="p", server_url="http://srv",
                categories=[{"category_id": "1", "category_name": "NETFLIX SERIES"}],
                streams=[dict(SERIES[0], content_type="series")],
                include_series=True,
            ))
        fetch.assert_called_once_with("http://h", "u", "p", 7, version="1700000000")

    def test_m3u_playlist_without_last_modified_passes_none(self):
        fetch = MagicMock(return_value=(7, None))
        stream = {"series_id": 7, "name": "Show", "category_id": "1", "content_type": "series"}
        with patch("app.services.m3u_generator.fetch_series_episodes", fetch):
            list(generate_m3u_playlist(
                url="http://h", username="u", password="p", server_url="http://srv",
                categories=[{"category_id": "1", "category_name": "X"}], streams=[stream],
                include_series=True,
            ))
        self.assertIsNone(fetch.call_args.kwargs["version"])

    def test_episodes_playlist_passes_version_from_meta(self):
        fetch = MagicMock(return_value=("7", None))
        with patch("app.services.m3u_generator.fetch_series_episodes", fetch):
            list(generate_episodes_playlist(
                url="http://h", username="u", password="p", server_url="http://srv",
                series_ids=["7"], series_meta={"7": {"name": "Show", "category_id": "1", "version": "42"}},
                category_names=CATEGORY_NAMES,
            ))
        fetch.assert_called_once_with("http://h", "u", "p", "7", version="42")


class RouteTest(unittest.TestCase):
    def setUp(self):
        from run import app
        self.client = app.test_client()
        patcher = patch("app.routes.api.validate_xtream_credentials", return_value=(USER_DATA, None, None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_m3u_passes_wanted_groups_to_fetch(self):
        fetch = MagicMock(return_value=([], [], None, None))
        with patch("app.routes.api.fetch_categories_and_channels", fetch):
            r = self.client.get("/m3u?url=http://h&username=u&password=p&include_vod=true"
                                "&wanted_groups=NETFLIX%20SERIES,US%7C%20NEWS")
            r.get_data()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(fetch.call_args.kwargs["wanted_groups"], ["NETFLIX SERIES", "US| NEWS"])
        self.assertTrue(fetch.call_args.kwargs["include_series"])  # legacy include_vod implies series

    def test_m3u_sends_headers_before_fetching(self):
        fetch = MagicMock(return_value=([], [], None, None))
        with patch("app.routes.api.fetch_categories_and_channels", fetch):
            r = self.client.get("/m3u?url=http://h&username=u&password=p&include_vod=true")
            self.assertEqual(r.status_code, 200)
            chunks = iter(r.response)
            self.assertEqual(next(chunks), b"#EXTM3U\n")
            fetch.assert_not_called()  # slow work happens after the headers are out
            rest = b"".join(chunks)
        fetch.assert_called_once()
        self.assertNotIn(b"#EXTM3U", rest)  # header emitted exactly once

    def test_m3u_fetch_error_is_reported_in_body(self):
        fetch = MagicMock(return_value=(None, None, '{"error": "API Fetch Error"}', 500))
        with patch("app.routes.api.fetch_categories_and_channels", fetch):
            r = self.client.get("/m3u?url=http://h&username=u&password=p")
            body = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(body.startswith("#EXTM3U\n# ERROR 500: "))
        self.assertIn("API Fetch Error", body)

    def test_m3u_post_passes_wanted_groups(self):
        fetch = MagicMock(return_value=([], [], None, None))
        with patch("app.routes.api.fetch_categories_and_channels", fetch):
            r = self.client.post("/m3u", json={"url": "http://h", "username": "u", "password": "p",
                                               "wanted_groups": "NETFLIX SERIES"})
            r.get_data()
        self.assertEqual(fetch.call_args.kwargs["wanted_groups"], ["NETFLIX SERIES"])

    def test_episodes_route_passes_series_version(self):
        captured = {}

        def fake_playlist(**kwargs):
            captured.update(kwargs)
            yield "#EXTM3U\n"

        with patch("app.routes.api.fetch_series_listing", return_value=(SERIES, CATEGORY_NAMES, None, None)), \
             patch("app.routes.api.generate_episodes_playlist", side_effect=fake_playlist):
            r = self.client.get("/episodes?url=http://h&username=u&password=p&series=7")
            r.get_data()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(captured["series_meta"]["7"]["version"], "1700000000")

    def test_xmltv_has_cache_control(self):
        guide = '<tv><icon src="http://x/a.png"/></tv>'
        for proxy in ("", "&proxy_url=http://me"):
            with patch("app.routes.api.fetch_api_data", return_value=guide):
                r = self.client.get(f"/xmltv?url=http://h&username=u&password=p{proxy}")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["Cache-Control"], "public, max-age=3600")
            self.assertIn("guide.xml", r.headers["Content-Disposition"])

    def test_image_proxy_has_cache_control(self):
        upstream = MagicMock()
        upstream.headers = {"Content-Type": "image/png", "Content-Length": "3"}
        upstream.iter_content.return_value = [b"png"]
        with patch("app.routes.proxy.requests.get", return_value=upstream):
            r = self.client.get("/image-proxy/http%3A%2F%2Fx%2Fa.png")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Cache-Control"], "public, max-age=259200")
        self.assertEqual(r.get_data(), b"png")

    def test_stream_proxy_has_no_cache_control(self):
        upstream = MagicMock()
        upstream.headers = {"Content-Type": "video/mp4", "Content-Length": "1"}
        upstream.iter_content.return_value = [b"v"]
        with patch("app.routes.proxy.stream_request", return_value=upstream):
            r = self.client.get("/stream-proxy/http%3A%2F%2Fx%2Fmovie%2Fu%2Fp%2F1.mp4")
        self.assertNotIn("Cache-Control", r.headers)


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        import cli

        events = []
        fetch = MagicMock(return_value=([], [], None, None))

        def playlist(**kwargs):
            yield "#EXTM3U\n"
            events.append("playlist written")

        with patch.object(sys, "argv", ["cli.py", "--url", "http://h", "--username", "u",
                                        "--password", "p", *args]), \
             patch.object(cli, "validate_xtream_credentials", return_value=(USER_DATA, None, None)), \
             patch.object(cli, "fetch_categories_and_channels", fetch), \
             patch.object(cli, "fetch_series_listing", return_value=(SERIES, CATEGORY_NAMES, None, None)), \
             patch.object(cli, "generate_m3u_playlist", side_effect=playlist), \
             patch.object(cli, "generate_episodes_playlist", side_effect=playlist) as episodes, \
             patch.object(cli, "setup_custom_dns"), \
             patch.object(cli.cache, "wait_for_refreshes", side_effect=lambda: events.append("waited")), \
             patch("sys.stdout", new_callable=io.StringIO):
            cli.main()
        return events, fetch, episodes

    def test_waits_for_refreshes_after_writing_the_playlist(self):
        events, _, _ = self.run_cli()
        self.assertEqual(events, ["playlist written", "waited"])

    def test_passes_wanted_groups(self):
        _, fetch, _ = self.run_cli("--wanted-groups", "NETFLIX SERIES,US| NEWS")
        self.assertEqual(fetch.call_args.kwargs["wanted_groups"], ["NETFLIX SERIES", "US| NEWS"])

    def test_list_series_waits_for_refreshes(self):
        events, _, _ = self.run_cli("--list-series")
        self.assertEqual(events, ["waited"])

    def test_series_ids_pass_version(self):
        _, _, episodes = self.run_cli("--series", "7")
        self.assertEqual(episodes.call_args.kwargs["series_meta"]["7"]["version"], "1700000000")


if __name__ == "__main__":
    unittest.main()
