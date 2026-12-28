"""Shared, disk-backed cache for Xtream API responses.

Why disk and not a dict in memory: the server runs several gunicorn workers
that are recycled every few hundred requests (see the Dockerfile), so a
per-process dict would be split between workers and thrown away constantly.
diskcache is an SQLite-backed store that every worker (and cli.py) shares, and
it keeps the large catalog lists out of the workers' RAM.

Policy, "stale-while-revalidate":
  * A miss fetches from the provider and stores the result.
  * Each entry gets its own refresh time when stored: CACHE_REFRESH_AFTER
    +/- 20%, so entries cached together don't all go stale together.
  * A hit before its refresh time is served as is.
  * A later hit is served immediately, and a background thread refetches it,
    so the next request gets the newer data without waiting for it.
  * An entry nobody asks for expires CACHE_TTL after its last successful fetch.
Only successful JSON responses (lists/dicts) are stored; errors never are.

Callers that know more about the data can change this per call:
  * prefer_fresh=True always fetches, and uses the cached copy only when the
    provider fails. Used for the series list, the index that says which series
    are new or changed.
  * version=... makes the value part of the key, so a new version is a miss and
    is fetched straight away. Used for episode lists, versioned by the series'
    last_modified; refresh_after then sets a long, randomized safety refresh.

Settings (environment variables):
  CACHE_ENABLED         "false" turns caching off (default: true)
  CACHE_DIR             where the cache lives (default: <tmp>/xtream2m3u-cache)
  CACHE_TTL             seconds an entry is kept (default: 259200, 3 days)
  CACHE_REFRESH_AFTER   age in seconds after which a hit is refreshed in the
                        background (default: 3600, 1 hour)
  CACHE_SIZE_LIMIT_MB   disk cap; least-recently-used entries go first
                        (default: 2048)
"""
import hashlib
import logging
import os
import random
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

logger = logging.getLogger(__name__)

_KEY_PREFIX = "v2:"  # bump when the stored layout changes; old entries just expire
_LOCK_PREFIX = "refreshing:"
JITTER = 0.2
_LOCK_SECONDS = 15 * 60  # a crashed refresh frees its key after this


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        logger.warning(f"Ignoring invalid {name}={os.environ.get(name)!r}, using {default}")
        return default


ENABLED = os.environ.get("CACHE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
CACHE_DIR = os.environ.get("CACHE_DIR") or os.path.join(tempfile.gettempdir(), "xtream2m3u-cache")
TTL = _env_int("CACHE_TTL", 3 * 24 * 3600)
REFRESH_AFTER = _env_int("CACHE_REFRESH_AFTER", 3600)
SIZE_LIMIT = _env_int("CACHE_SIZE_LIMIT_MB", 2048) * 1024 * 1024

_cache = None
_cache_pid = None
_init_lock = threading.Lock()

_executor = None
_pending = {}  # key -> Future, refreshes scheduled by this process
_pending_lock = threading.Lock()


def _get_cache():
    """Open the cache lazily, once per process (gunicorn forks workers)."""
    global _cache, _cache_pid
    if _cache is not None and _cache_pid == os.getpid():
        return _cache
    with _init_lock:
        if _cache is None or _cache_pid != os.getpid():
            import diskcache

            os.makedirs(CACHE_DIR, exist_ok=True)
            _cache = diskcache.Cache(CACHE_DIR, size_limit=SIZE_LIMIT, eviction_policy="least-recently-used")
            _cache_pid = os.getpid()
            logger.info(f"Response cache at {CACHE_DIR} (ttl {TTL}s, refresh after {REFRESH_AFTER}s)")
    return _cache


def _key(url, version=None):
    # The URL carries the username and password: store only a hash of it.
    raw = url if version is None else f"{url}#version={version}"
    return _KEY_PREFIX + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cacheable(data):
    return isinstance(data, (list, dict))


def _refresh_delay(refresh_after):
    """Seconds until a newly stored entry should be refreshed.

    refresh_after is a number (jittered by +/-JITTER) or a (min, max) range
    picked from uniformly. None means CACHE_REFRESH_AFTER.
    """
    if refresh_after is None:
        refresh_after = REFRESH_AFTER
    if isinstance(refresh_after, tuple):
        return random.uniform(*refresh_after)
    return refresh_after * random.uniform(1 - JITTER, 1 + JITTER)


def _store(cache, key, data, refresh_after):
    now = time.time()
    try:
        cache.set(key, (now, now + _refresh_delay(refresh_after), data), expire=TTL)
    except Exception as e:  # a full or broken disk must not break requests
        logger.warning(f"Could not write to response cache: {e}")


def _refresh(key, url, fetch, label, refresh_after):
    cache = _get_cache()
    try:
        # Cross-process guard so two workers don't refetch the same thing.
        if not cache.add(_LOCK_PREFIX + key, os.getpid(), expire=_LOCK_SECONDS):
            return
        try:
            start = time.time()
            data = fetch(url)
            if _cacheable(data):
                _store(cache, key, data, refresh_after)
                logger.info(f"🔄 Refreshed cached {label} in {time.time() - start:.1f}s")
            else:
                logger.warning(f"Background refresh of {label} failed; keeping the cached copy")
        finally:
            cache.delete(_LOCK_PREFIX + key)
    except Exception as e:
        logger.warning(f"Background refresh of {label} failed: {e}")
    finally:
        with _pending_lock:
            _pending.pop(key, None)


def _schedule_refresh(key, url, fetch, label, refresh_after):
    global _executor
    with _pending_lock:
        if key in _pending:
            return
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cache-refresh")
        _pending[key] = _executor.submit(_refresh, key, url, fetch, label, refresh_after)


def cached_fetch(url, fetch, label="response", version=None, refresh_after=None, prefer_fresh=False):
    """Return fetch(url), going through the cache.

    fetch is the real network call; it returns parsed JSON on success and
    anything else (an error tuple, plain text) on failure. See the module
    docstring for version, refresh_after and prefer_fresh.
    """
    if not ENABLED:
        return fetch(url)

    try:
        cache = _get_cache()
        key = _key(url, version)
    except Exception as e:
        logger.warning(f"Response cache unavailable, fetching directly: {e}")
        return fetch(url)

    if prefer_fresh:
        data = fetch(url)
        if _cacheable(data):
            _store(cache, key, data, refresh_after)
            return data
        hit = cache.get(key)
        if hit is not None:
            age = time.time() - hit[0]
            logger.warning(f"Fetching {label} failed; using the cached copy ({age / 3600:.1f}h old)")
            return hit[2]
        return data

    hit = cache.get(key)
    if hit is not None:
        stored_at, refresh_at, data = hit
        now = time.time()
        if now >= refresh_at:
            logger.info(
                f"⚡ Serving cached {label} ({(now - stored_at) / 3600:.1f}h old), refreshing in background"
            )
            _schedule_refresh(key, url, fetch, label, refresh_after)
        else:
            logger.debug(f"⚡ Serving cached {label} ({(now - stored_at) / 60:.0f}min old)")
        return data

    data = fetch(url)
    if _cacheable(data):
        _store(cache, key, data, refresh_after)
    return data


def episode_safety_refresh():
    """Refresh range for versioned episode lists: between 1/3 and 5/6 of the TTL.

    With the default 3-day TTL that is 1 to 2.5 days, so a nightly run
    re-checks a random slice of the series instead of all of them at once, and
    entries are refreshed before they expire.
    """
    return (TTL / 3, TTL * 5 / 6)


def wait_for_refreshes(timeout=None):
    """Block until this process's background refreshes finish.

    cli.py calls this after writing its playlist: a short-lived process would
    otherwise exit and drop the refreshes, leaving the cache to go stale.
    """
    with _pending_lock:
        futures = list(_pending.values())
    if futures:
        logger.info(f"Waiting for {len(futures)} background cache refreshes to finish...")
        wait(futures, timeout=timeout)
