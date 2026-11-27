import time
from Backend.streaming.utils import LRUCache


def test_lru_capacity_eviction():
    cache = LRUCache[str, int](max_size=3)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert len(cache) == 3

    # Access "a" to make it most recently used
    assert cache.get("a") == 1

    # Insert "d", should evict "b" (least recently used)
    cache.set("d", 4)
    assert len(cache) == 3
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3
    assert cache.get("d") == 4


def test_lru_ttl_expiration():
    cache = LRUCache[str, str](max_size=10, ttl=0.1)
    cache.set("k1", "v1")
    assert cache.get("k1") == "v1"

    time.sleep(0.15)
    assert cache.get("k1") is None
    assert len(cache) == 0


def test_lru_overwrite():
    cache = LRUCache[str, int](max_size=2)
    cache.set("k", 10)
    cache.set("k", 20)
    assert len(cache) == 1
    assert cache.get("k") == 20
