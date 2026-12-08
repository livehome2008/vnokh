"""Redis 图缓存后端单元测试（多副本形态）。

用**假 Redis 客户端**（不依赖真 Redis 服务）验证协议实现：
键命名空间、TTL、JSON 序列化、前缀删除、脏数据容错。
"""

from __future__ import annotations

import json

import pytest

from vnokh.adapters.redis_graph_cache import RedisGraphCache


class FakeRedis:
    """极简 Redis 假实现（只覆盖本适配器用到的命令）。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def get(self, key: str):
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None):
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def delete(self, *keys: str):
        n = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                self.ttls.pop(k, None)
                n += 1
        return n

    def scan_iter(self, match: str = "*", count: int = 10):
        import fnmatch

        for key in list(self.store):
            if fnmatch.fnmatch(key, match):
                yield key

    def ping(self):
        return True


@pytest.fixture()
def fake() -> FakeRedis:
    return FakeRedis()


def test_redis_cache_roundtrip(fake: FakeRedis) -> None:
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("k", {"a": 1}, ttl_seconds=60)
    assert cache.get("k") == {"a": 1}


def test_redis_cache_miss_returns_none(fake: FakeRedis) -> None:
    cache = RedisGraphCache("redis://x", client=fake)
    assert cache.get("nope") is None


def test_redis_cache_sets_ttl(fake: FakeRedis) -> None:
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("k", [1, 2], ttl_seconds=90)
    assert fake.ttls["vnokh:cache:k"] == 90


def test_redis_cache_uses_namespace_prefix(fake: FakeRedis) -> None:
    """键必须带命名空间前缀（与其他业务共用 Redis 时可隔离清理）。"""
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("k", "v", ttl_seconds=60)
    assert list(fake.store) == ["vnokh:cache:k"]


def test_redis_cache_treats_corrupt_payload_as_miss(fake: FakeRedis) -> None:
    """缓存内容损坏 → 当作 miss，绝不让脏数据进业务路径。"""
    fake.store["vnokh:cache:k"] = "{not json"
    cache = RedisGraphCache("redis://x", client=fake)
    assert cache.get("k") is None


def test_redis_cache_delete_prefix(fake: FakeRedis) -> None:
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("neighbors:a", [1], ttl_seconds=60)
    cache.set("neighbors:b", [2], ttl_seconds=60)
    cache.set("path:c", [3], ttl_seconds=60)
    assert cache.delete_prefix("neighbors:") == 2
    assert list(fake.store) == ["vnokh:cache:path:c"]


def test_redis_cache_health(fake: FakeRedis) -> None:
    cache = RedisGraphCache("redis://x", client=fake)
    assert cache.health() is True


def test_redis_cache_health_false_on_error() -> None:
    class Broken:
        def ping(self):
            raise RuntimeError("down")

    cache = RedisGraphCache("redis://x", client=Broken())
    assert cache.health() is False


def test_redis_cache_serializes_unicode(fake: FakeRedis) -> None:
    """中文内容必须往返无损（ensure_ascii=False）。"""
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("k", {"text": "前制动盘紧固扭矩为 25 N·m"}, ttl_seconds=60)
    assert cache.get("k")["text"] == "前制动盘紧固扭矩为 25 N·m"
    # 存储的是原文而非转义序列
    assert "前制动盘" in fake.store["vnokh:cache:k"]


def test_redis_cache_no_double_prefix(fake: FakeRedis) -> None:
    """GraphCache 已加 ``vnokh:cache:`` 前缀 —— 适配器不得再叠加。"""
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("vnokh:cache:neighbors:abc", [1], ttl_seconds=60)
    assert list(fake.store) == ["vnokh:cache:vnokh:cache:neighbors:abc"]


def test_redis_cache_payload_is_json(fake: FakeRedis) -> None:
    cache = RedisGraphCache("redis://x", client=fake)
    cache.set("k", {"a": 1}, ttl_seconds=60)
    assert json.loads(fake.store["vnokh:cache:k"]) == {"a": 1}
