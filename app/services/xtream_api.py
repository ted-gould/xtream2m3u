"""Xtream Codes API client service"""
import json
import logging
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from fake_useragent import UserAgent

from app.utils import group_matches

from . import cache
from .cache import cached_fetch

# The series list is the index that says which series are new or changed, so
# it is always fetched fresh (the cached copy is only a fallback).
FRESH = {"prefer_fresh": True}

logger = logging.getLogger(__name__)


def fetch_api_data(url, timeout=10):
    """Make a request to an API endpoint"""
    ua = UserAgent()
    headers = {
        "User-Agent": ua.chrome,
        "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
        "Connection": "close",
        "Accept-Encoding": "gzip, deflate",
    }

    hostname = urllib.parse.urlparse(url).netloc.split(":")[0] or "the server"
    logger.debug(f"Making request to host: {hostname}")

    try:
        # Use fresh connection for each request to avoid stale connection issues
        response = requests.get(url, headers=headers, timeout=timeout, stream=True)
        response.raise_for_status()

        # For large responses, use streaming JSON parsing
        try:
            # Check content length to decide parsing strategy
            content_length = response.headers.get('Content-Length')
            if content_length and int(content_length) > 10_000_000:  # > 10MB
                logger.info(f"Large response detected ({content_length} bytes), using optimized parsing")

            # Stream the JSON content for better memory efficiency
            response.encoding = 'utf-8'  # Ensure proper encoding
            return response.json()
        except json.JSONDecodeError:
            # Fallback to text for non-JSON responses
            return response.text

    # Order matters: SSLError/Timeout/ConnectTimeout are subclasses of the more
    # general exceptions below, so the specific cases must come first. Each
    # branch turns a raw urllib3 string into something a user can act on.
    except requests.exceptions.SSLError:
        return {
            "error": "SSL Error",
            "details": f"Could not establish a secure (HTTPS) connection to '{hostname}'. "
                       "Try the http:// version of the server URL.",
        }, 502
    except requests.exceptions.Timeout:
        return {
            "error": "Server Timeout",
            "details": f"'{hostname}' took too long to respond. The server is likely "
                       "overloaded — try again, or use a different server URL from your provider.",
        }, 504
    except requests.exceptions.ConnectionError:
        # DNS resolution failure, connection refused, host unreachable, etc.
        return {
            "error": "Connection Failed",
            "details": f"Could not reach '{hostname}'. The server may be offline or the URL "
                       "may be wrong. Double-check the address, or try a different server URL "
                       "from your provider.",
        }, 502
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else "unknown"
        return {
            "error": "Server Error",
            "details": f"'{hostname}' returned an error (HTTP {status}). The server is likely "
                       "overloaded or blocking this request — try a different server URL from "
                       "your provider.",
        }, 502
    except requests.exceptions.RequestException as e:
        logger.error(f"RequestException: {e}")
        return {"error": "Request Exception", "details": str(e)}, 503


def validate_xtream_credentials(url, username, password):
    """Validate the Xtream API credentials"""
    api_url = f"{url}/player_api.php?username={username}&password={password}"
    data = fetch_api_data(api_url)

    if isinstance(data, tuple):  # Error response
        return None, data[0], data[1]

    if "user_info" not in data or "server_info" not in data:
        return (
            None,
            json.dumps(
                {
                    "error": "Invalid Response",
                    "details": "Server response missing required data (user_info or server_info)",
                }
            ),
            400,
        )

    return data, None, None


def fetch_api_endpoint(url_info):
    """Fetch a single API endpoint - used for concurrent requests"""
    url, name, timeout, *rest = url_info
    cache_options = rest[0] if rest else {}
    try:
        logger.info(f"🚀 Fetching {name}...")
        start_time = time.time()
        data = cached_fetch(url, lambda u: fetch_api_data(u, timeout=timeout), label=name, **cache_options)
        end_time = time.time()

        if isinstance(data, list):
            logger.info(f"✅ Completed {name} in {end_time-start_time:.1f}s - got {len(data)} items")
        else:
            logger.info(f"✅ Completed {name} in {end_time-start_time:.1f}s")
        return name, data
    except Exception as e:
        logger.warning(f"❌ Failed to fetch {name}: {e}")
        return name, None


def episode_version(series):
    """The version of a series' episode list, from its entry in get_series.

    Xtream panels bump last_modified when episodes change. Returns None when
    the provider doesn't send a usable value.
    """
    value = series.get("last_modified") if isinstance(series, dict) else None
    if value in (None, "", "0", 0):
        return None
    return str(value)


def fetch_series_episodes(url, username, password, series_id, version=None):
    """Fetch episodes for a specific series

    version is the series' last_modified (see episode_version). With it, the
    episode list is reused until the series changes; a new or changed series is
    fetched straight away. A randomized safety refresh still runs in the
    background now and then, in case the provider forgets to bump it.
    Without a version, the normal time-based cache refresh applies.
    """
    api_url = f"{url}/player_api.php?username={username}&password={password}&action=get_series_info&series_id={series_id}"
    start_time = time.time()
    try:
        # Use a shorter timeout for individual series as we might fetch many
        data = cached_fetch(
            api_url,
            lambda u: fetch_api_data(u, timeout=20),
            label=f"episodes for series {series_id}",
            version=version,
            refresh_after=cache.episode_safety_refresh() if version else None,
        )

        # Check if we got a valid response with episodes
        # The API returns 'episodes' as a dict {season_num: [episodes]}
        if isinstance(data, dict) and "episodes" in data and data["episodes"]:
            logger.info(f"✅ Fetched episodes for series {series_id} in {time.time() - start_time:.1f}s")
            return series_id, data["episodes"]
        else:
            logger.error(f"No episodes found for series {series_id}")
            return series_id, None
    except Exception as e:
        logger.error(f"Failed to fetch episodes for series {series_id} in {time.time() - start_time:.1f}s: {e}")
        return series_id, None


# Above this share of a type's categories, one full list beats many small calls.
PER_CATEGORY_MAX_SHARE = 0.5


def select_categories(categories, prefix, wanted_groups):
    """The category IDs of one content type that the playlist filter keeps.

    Applies the same test as generate_m3u_playlist: a stream is kept when a
    wanted group matches its category name or its group title (prefix +
    name). Returns None when fetching by category isn't worth it or isn't
    safe, meaning: fetch the full list.
    """
    if not isinstance(categories, list) or not categories:
        return None

    def wanted(name):
        return any(group_matches(name, w) or group_matches(f"{prefix}{name}", w) for w in wanted_groups)

    # Streams with an unknown category are filed as "Uncategorized"; only the
    # full list can find those.
    if wanted("Uncategorized"):
        return None

    ids = [str(c.get("category_id")) for c in categories if wanted(c.get("category_name", ""))]
    if len(ids) > len(categories) * PER_CATEGORY_MAX_SHARE:
        return None
    return ids


def fetch_streams_for_groups(list_endpoint, categories, prefix, wanted_groups):
    """Fetch a VOD or series list for just the categories the filter keeps.

    list_endpoint is the full-list endpoint tuple (url, name, timeout[, cache
    options]); each category is fetched as that URL plus &category_id=, with
    the same cache options, so each category has its own cache entry and
    (jittered) refresh time. Falls back to the full list when the filter keeps
    most categories, when a category fetch fails, or when the provider
    ignores category_id.
    """
    list_url, name, timeout, *rest = list_endpoint
    cache_options = rest[0] if rest else {}

    def full_list():
        logger.warning(f"🐌 Fetching the full {name} list...")
        return fetch_api_endpoint(list_endpoint)[1]

    ids = select_categories(categories, prefix, wanted_groups)
    if ids is None:
        return full_list()
    if not ids:
        logger.info(f"⚡ No {name} categories match the wanted groups; skipping {name}")
        return []

    logger.info(f"⚡ Fetching {name} for {len(ids)} of {len(categories)} categories")
    endpoints = [
        (f"{list_url}&category_id={urllib.parse.quote(cid)}", f"{name} [category {cid}]", timeout, cache_options)
        for cid in ids
    ]

    def check(cid, data):
        if not isinstance(data, list):
            return False
        if any(str(item.get("category_id")) != cid for item in data if isinstance(item, dict)):
            logger.warning(f"Provider ignores category_id for {name}; using the full list instead")
            return False
        return True

    # Probe with one category first: a provider that ignores category_id would
    # otherwise send the whole catalog once per category.
    first = fetch_api_endpoint(endpoints[0])[1]
    if not check(ids[0], first):
        return full_list()

    by_category = {ids[0]: first}
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(fetch_api_endpoint, ep): cid for ep, cid in zip(endpoints[1:], ids[1:])}
        for future in as_completed(futures):
            data = future.result()[1]
            if not check(futures[future], data):
                return full_list()
            by_category[futures[future]] = data

    # Keep the provider's category order so the playlist is stable run to run,
    # and list a series or movie that is in two wanted categories only once.
    unique, seen = [], set()
    for item in (item for cid in ids for item in by_category[cid]):
        item_id = item.get("series_id") or item.get("stream_id")
        if item_id is None or item_id not in seen:
            seen.add(item_id)
            unique.append(item)
    return unique


def fetch_categories_and_channels(
    url, username, password,
    include_live=True, include_vod=False, include_series=False,
    for_m3u=False, wanted_groups=None,
):
    """Fetch categories and channels from the Xtream API using concurrent requests

    Each content type can be toggled independently. Set for_m3u=True to fetch
    the heavy VOD/series stream lists needed for M3U generation; the /categories
    endpoint leaves this off so the UI loads quickly.

    With wanted_groups, the VOD and series lists are fetched only for the
    categories the playlist filter would keep (see fetch_streams_for_groups);
    nothing outside them would make it into the playlist anyway.
    """
    all_categories = []
    all_streams = []

    try:
        # Prepare all API endpoints to fetch concurrently
        api_endpoints = []
        # Stream lists that wait for their category list, to fetch by group
        deferred = []

        if include_live:
            api_endpoints.extend([
                (f"{url}/player_api.php?username={username}&password={password}&action=get_live_categories",
                 "live_categories", 60),
                (f"{url}/player_api.php?username={username}&password={password}&action=get_live_streams",
                 "live_streams", 180),
            ])

        if include_vod or include_series:
            logger.warning("⚠️  Including VOD/Series content - this will take significantly longer!")

        if include_vod:
            api_endpoints.append(
                (f"{url}/player_api.php?username={username}&password={password}&action=get_vod_categories",
                 "vod_categories", 60),
            )
            if for_m3u:
                vod_list = (f"{url}/player_api.php?username={username}&password={password}&action=get_vod_streams",
                            "vod_streams", 240)
                if wanted_groups:
                    deferred.append((vod_list, "vod_categories", "VOD - "))
                else:
                    logger.warning("🐌 Fetching massive VOD streams for M3U generation...")
                    api_endpoints.append(vod_list)

        if include_series:
            api_endpoints.append(
                (f"{url}/player_api.php?username={username}&password={password}&action=get_series_categories",
                 "series_categories", 60),
            )
            if for_m3u:
                series_list = (f"{url}/player_api.php?username={username}&password={password}&action=get_series",
                               "series", 240, FRESH)
                if wanted_groups:
                    deferred.append((series_list, "series_categories", "Series - "))
                else:
                    logger.warning("🐌 Fetching massive series list for M3U generation...")
                    api_endpoints.append(series_list)

        # Fetch all endpoints concurrently using ThreadPoolExecutor
        logger.info(f"Starting concurrent fetch of {len(api_endpoints)} API endpoints...")
        results = {}

        with ThreadPoolExecutor(max_workers=10) as executor:  # Increased workers for better concurrency
            # Submit all API calls
            future_to_name = {executor.submit(fetch_api_endpoint, endpoint): endpoint[1]
                             for endpoint in api_endpoints}

            # Collect results as they complete
            for future in as_completed(future_to_name):
                name, data = future.result()
                results[name] = data

        if deferred:
            with ThreadPoolExecutor(max_workers=len(deferred)) as executor:
                futures = {
                    executor.submit(
                        fetch_streams_for_groups,
                        list_endpoint, results.get(categories_name), prefix, wanted_groups,
                    ): list_endpoint[1]
                    for list_endpoint, categories_name, prefix in deferred
                }
                for future in as_completed(futures):
                    results[futures[future]] = future.result()

        logger.info("All concurrent API calls completed!")

        # Process live content if requested
        if include_live:
            live_categories = results.get("live_categories")
            live_streams = results.get("live_streams")

            if isinstance(live_categories, tuple):  # Error response
                return None, None, live_categories[0], live_categories[1]
            if isinstance(live_streams, tuple):  # Error response
                return None, None, live_streams[0], live_streams[1]

            if not isinstance(live_categories, list) or not isinstance(live_streams, list):
                return (
                    None,
                    None,
                    json.dumps(
                        {
                            "error": "Invalid Data Format",
                            "details": "Live categories or streams data is not in the expected format",
                        }
                    ),
                    500,
                )

            logger.info("Processing live content...")
            for category in live_categories:
                category["content_type"] = "live"
            all_categories.extend(live_categories)
            for stream in live_streams:
                stream["content_type"] = "live"
            all_streams.extend(live_streams)
            logger.info(f"✅ Added {len(live_categories)} live categories and {len(live_streams)} live streams")

        # Process VOD (movies) content if requested
        if include_vod:
            logger.info("Processing VOD (movies) content...")
            vod_categories = results.get("vod_categories")
            if isinstance(vod_categories, list) and vod_categories:
                for category in vod_categories:
                    category["content_type"] = "vod"
                all_categories.extend(vod_categories)
                logger.info(f"✅ Added {len(vod_categories)} VOD categories")

            vod_streams = results.get("vod_streams")
            if isinstance(vod_streams, list) and vod_streams:
                logger.info(f"🔥 Processing {len(vod_streams)} VOD streams (this is the slow part)...")
                batch_size = 5000
                for i in range(0, len(vod_streams), batch_size):
                    batch = vod_streams[i:i + batch_size]
                    for stream in batch:
                        stream["content_type"] = "vod"
                    if i + batch_size < len(vod_streams):
                        logger.info(f"  Processed {i + batch_size}/{len(vod_streams)} VOD streams...")
                all_streams.extend(vod_streams)
                logger.info(f"✅ Added {len(vod_streams)} VOD streams")

        # Process series content if requested
        if include_series:
            logger.info("Processing series content...")
            series_categories = results.get("series_categories")
            if isinstance(series_categories, list) and series_categories:
                for category in series_categories:
                    category["content_type"] = "series"
                all_categories.extend(series_categories)
                logger.info(f"✅ Added {len(series_categories)} series categories")

            series = results.get("series")
            if isinstance(series, list) and series:
                logger.info(f"🔥 Processing {len(series)} series (this is also slow)...")
                batch_size = 5000
                for i in range(0, len(series), batch_size):
                    batch = series[i:i + batch_size]
                    for show in batch:
                        show["content_type"] = "series"
                    if i + batch_size < len(series):
                        logger.info(f"  Processed {i + batch_size}/{len(series)} series...")
                all_streams.extend(series)
                logger.info(f"✅ Added {len(series)} series")

    except Exception as e:
        logger.error(f"Critical error fetching API data: {e}")
        return (
            None,
            None,
            json.dumps(
                {
                    "error": "API Fetch Error",
                    "details": f"Failed to fetch data from IPTV service: {str(e)}",
                }
            ),
            500,
        )

    logger.info(f"🚀 CONCURRENT FETCH COMPLETE: {len(all_categories)} total categories and {len(all_streams)} total streams")
    return all_categories, all_streams, None, None


def fetch_series_listing(url, username, password):
    """Fetch the series catalog (category map + series list) without episode data.

    Returns (series_list, category_names_dict, error_json, error_code).
    Used by the /series and /episodes endpoints.
    """
    endpoints = [
        (f"{url}/player_api.php?username={username}&password={password}&action=get_series_categories",
         "series_categories", 60),
        (f"{url}/player_api.php?username={username}&password={password}&action=get_series",
         "series", 240, FRESH),
    ]

    results = {}
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            future_to_name = {executor.submit(fetch_api_endpoint, ep): ep[1] for ep in endpoints}
            for future in as_completed(future_to_name):
                name, data = future.result()
                results[name] = data
    except Exception as e:
        logger.error(f"Failed to fetch series listing: {e}")
        return None, None, json.dumps({"error": "API Fetch Error", "details": str(e)}), 500

    series_categories = results.get("series_categories")
    series = results.get("series")

    if isinstance(series_categories, tuple):
        return None, None, series_categories[0], series_categories[1]
    if isinstance(series, tuple):
        return None, None, series[0], series[1]

    if not isinstance(series_categories, list) or not isinstance(series, list):
        return (
            None,
            None,
            json.dumps({
                "error": "Invalid Data Format",
                "details": "Series categories or series list not in expected format",
            }),
            500,
        )

    category_names = {cat["category_id"]: cat["category_name"] for cat in series_categories}
    logger.info(f"✅ Fetched {len(series_categories)} series categories and {len(series)} series")
    return series, category_names, None, None
