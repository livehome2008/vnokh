"""SEC-4 / AUTO-6：出网探针。

PRD：

> 出网探针旁路兜底第三方组件意外上传。
> 生成模型必须部署在内网，禁止公网明文出网。

探针做两件事：
1. 检查一组候选 URL / 主机是否落在**私网 / loopback / 明确白名单**；
2. 对明显公网地址给出 FAIL，供启动自检与运营看板调用。

这不是防火墙 —— 只是应用层旁路兜底，防止配置漂移把流量打到公网。
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse


class EgressVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class EgressFinding:
    target: str
    verdict: EgressVerdict
    detail: str


#: 默认允许的主机名（本地演示 + 常见内网别名）
DEFAULT_ALLOW_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "::1",
        "host.docker.internal",
    }
)


def _is_private_host(host: str, *, allow_hosts: frozenset[str]) -> bool:
    if not host:
        return False
    lowered = host.lower().rstrip(".")
    if lowered in allow_hosts:
        return True
    if lowered.endswith(".local") or lowered.endswith(".internal"):
        return True
    try:
        ip = ipaddress.ip_address(lowered)
        return bool(
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
        )
    except ValueError:
        pass
    # 尝试解析 DNS —— 解析失败按 FAIL（宁可拦）
    try:
        infos = socket.getaddrinfo(lowered, None)
    except OSError:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
        ):
            return False
    return True


class EgressProbe:
    """出网旁路探针。"""

    def __init__(self, *, allow_hosts: frozenset[str] | None = None) -> None:
        self._allow = allow_hosts or DEFAULT_ALLOW_HOSTS

    def check_url(self, url: str) -> EgressFinding:
        if not url or not str(url).strip():
            return EgressFinding(url or "", EgressVerdict.SKIP, "空地址，跳过")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return EgressFinding(
                url, EgressVerdict.FAIL, f"协议 {parsed.scheme!r} 不允许出网"
            )
        host = parsed.hostname or ""
        if _is_private_host(host, allow_hosts=self._allow):
            return EgressFinding(url, EgressVerdict.PASS, f"主机 {host} 判定为内网/白名单")
        return EgressFinding(
            url,
            EgressVerdict.FAIL,
            f"主机 {host} 疑似公网 —— 违反 SEC-4 禁止明文出网",
        )

    def check_many(self, urls: list[str]) -> list[EgressFinding]:
        return [self.check_url(u) for u in urls]

    def summary(self, urls: list[str]) -> dict:
        findings = self.check_many(urls)
        failed = [f for f in findings if f.verdict is EgressVerdict.FAIL]
        return {
            "ok": not failed,
            "checked": len(findings),
            "failed": len(failed),
            "findings": [
                {"target": f.target, "verdict": f.verdict.value, "detail": f.detail}
                for f in findings
            ],
        }
