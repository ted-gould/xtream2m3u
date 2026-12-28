"""Shared, disk-backed cache for Xtream API responses.

Why disk and not a dict in memory: the server runs several gunicorn workers
that are recycled every few hundred requests (see the Dockerfile), so a
per-process dict would be split between workers and thrown away constantly.
diskcache is an SQLite-backed store that every worker (and cli.py) shares, and
it keeps the large catalog lists out of the workers' RAM.

Policy, "stale-while-revalidate":
  * A miss fetches from the provider and stores the result.
  * A hit younger than CACHE_REFRESH_AFTER is served as is.
  * An older hit is served immediately, and a background thread refetches it,
    so the next request gets the newer data without waiting for it.
  * An entry nobody asks for expires CACHE_TTL after its last successful fetch.
Only successful JSON responses (lists/dicts) are stored; errors never are.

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
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

logger = logging.getLogger(__name__)

_LOCK_PREFIX = "refreshing:"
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


def _key(url):
    # The URL carries the username and password: store only a hash of it.
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _cacheable(data):
    return isinstance(data, (list, dict))


def _store(cache, key, data):
    try:
        cache.set(key, (time.time(), data), expire=TTL)
    except Exception as e:  # a full or broken disk must not break requests
        logger.warning(f"Could not write to response cache: {e}")


def _refresh(key, url, fetch, label):
    cache = _get_cache()
    try:
        # Cross-process guard so two workers don't refetch the same thing.
        if not cache.add(_LOCK_PREFIX + key, os.getpid(), expire=_LOCK_SECONDS):
            return
        try:
            start = time.time()
            data = fetch(url)
            if _cacheable(data):
                _store(cache, key, data)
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


def _schedule_refresh(key, url, fetch, label):
    global _executor
    with _pending_lock:
        if key in _pending:
            return
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cache-refresh")
        _pending[key] = _executor.submit(_refresh, key, url, fetch, label)


def cached_fetch(url, fetch, label="response"):
    """Return fetch(url), going through the cache.

    fetch is the real network call; it returns parsed JSON on success and
    anything else (an error tuple, plain text) on failure.
    """
    if not ENABLED:
        return fetch(url)

    try:
        cache = _get_cache()
        key = _key(url)
        hit = cache.get(key)
    except Exception as e:
        logger.warning(f"Response cache unavailable, fetching directly: {e}")
        return fetch(url)

    if hit is not None:
        stored_at, data = hit
        age = time.time() - stored_at
        if age >= REFRESH_AFTER:
            logger.info(f"⚡ Serving cached {label} ({age / 3600:.1f}h old), refreshing in background")
            _schedule_refresh(key, url, fetch, label)
        else:
            logger.debug(f"⚡ Serving cached {label} ({age / 60:.0f}min old)")
        return data

    data = fetch(url)
    if _cacheable(data):
        _store(cache, key, data)
    return data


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
