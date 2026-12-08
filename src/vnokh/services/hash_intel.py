"""SEC-2 闸 1：恶意哈希情报库。

PRD：上传扫描含"哈希比对"。钩子早就在 :class:`PoisonScanner` 里，
但默认空集 —— 生产需要外部威胁情报注入。

本模块提供**可热更新**的哈希集合：配置启动注入 + 运行时 API 增删。
只存 SHA-256 hex，不存原文。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class HashIntelStore:
    """已知恶意文档哈希集合。"""

    _hashes: set[str] = field(default_factory=set)
    _source: str = "runtime"

    def snapshot(self) -> frozenset[str]:
        return frozenset(self._hashes)

    def count(self) -> int:
        return len(self._hashes)

    def add(self, digest: str, *, source: str = "api") -> bool:
        """加入一条哈希。返回是否为新条目。"""
        digest = digest.strip().lower()
        if not _SHA256_RE.match(digest):
            raise ValueError("哈希必须是 64 位 hex 的 SHA-256")
        before = digest in self._hashes
        self._hashes.add(digest)
        self._source = source
        return not before

    def add_text(self, text: str, *, source: str = "api") -> str:
        digest = sha256_text(text)
        self.add(digest, source=source)
        return digest

    def remove(self, digest: str) -> bool:
        digest = digest.strip().lower()
        if digest in self._hashes:
            self._hashes.remove(digest)
            return True
        return False

    def contains(self, digest: str) -> bool:
        return digest.strip().lower() in self._hashes

    def clear(self) -> int:
        n = len(self._hashes)
        self._hashes.clear()
        return n

    def status(self) -> dict[str, object]:
        return {
            "count": len(self._hashes),
            "source": self._source,
            "sample": sorted(self._hashes)[:5],
        }
