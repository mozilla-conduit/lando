import functools
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

from django.core.cache import cache, caches
from django.core.cache.backends.base import DEFAULT_TIMEOUT

# Generic type representing the content being cached.
T = TypeVar("T")
K = TypeVar("K", bound=Hashable)

_reads_disabled = ContextVar("lando_cache_reads_disabled", default=False)


@contextmanager
def uncached_reads() -> Iterator[None]:
    """Fetch the data `get_or_fetch_many` would read from the cache, unless immutable.

    The fetched data is still cached for later reads.
    """
    token = _reads_disabled.set(True)
    try:
        yield
    finally:
        _reads_disabled.reset(token)


def get_or_fetch_many(
    keys: dict[K, str],
    fetch: Callable[[list[K]], dict[K, T]],
    timeout: float | None = DEFAULT_TIMEOUT,
    cacheable: Callable[[K, T], bool] | None = None,
    immutable: bool = False,
) -> dict[K, T]:
    """Return the values of the given items, from the default cache or `fetch`.

    `keys` maps each item to its cache key. `fetch` is called once with the items
    missing from the cache, and returns their values. Fetched values are cached,
    those `cacheable` rejects excepted, and returned with the cached ones. Inside
    `uncached_reads`, only `immutable` values are read from the cache.
    """
    if _reads_disabled.get() and not immutable:
        cached = {}
    else:
        cached = cache.get_many(list(keys.values()))
    values = {item: cached[key] for item, key in keys.items() if key in cached}

    missing = [item for item in keys if item not in values]
    fetched = fetch(missing) if missing else {}
    cache.set_many(
        {
            keys[item]: value
            for item, value in fetched.items()
            if cacheable is None or cacheable(item, value)
        },
        timeout=timeout,
    )

    return values | fetched


def cache_method(
    key_fn: Callable[..., str],
    cache_alias: str = "default",
    timeout: int | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Cache the method result using the key function.

    Decorator factory that caches the result of a method using the provided key
    function, in the cache named by `cache_alias`. Callers that invalidate an
    entry must delete it from the same cache.

    When `timeout` is given it is the entry's TTL in seconds; when left as `None`
    the entry is stored with the cache backend's own configured timeout.
    """

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> T:
            cache = caches[cache_alias]

            # The key function fully determines the cache key, so callers can
            # build the same key to invalidate an entry. Key functions must
            # therefore return a value unique to each cached function.
            key = key_fn(*args, **kwargs)

            if cache.has_key(key):
                return cache.get(key)

            result = func(*args, **kwargs)

            if result is not None:
                # Only forward `timeout` when set, so the backend default applies
                # otherwise (passing `None` to `cache.set` means "cache forever").
                if timeout is None:
                    cache.set(key, result)
                else:
                    cache.set(key, result, timeout)

            return result

        return wrapper

    return decorator
