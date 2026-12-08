"""LLM 适配器 —— vLLM（prod 形态，内网部署，NFR-8 / SEC-4）。

对应关系：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``LLM`` | ``FakeLLM`` | ``VLLMClient`` |

**SEC-4 铁律：生成模型必须部署在内网，禁止公网明文出网。**
本适配器据此做了两处硬约束：

1. **只允许 http/https + 内网地址** —— 构造时校验 ``base_url``，
   显式拒绝 ``http://`` 指向非内网主机（localhost / 私有网段 / 内网域名）。
   把这条放在**适配器**而不是文档里，是因为文档不会拦人。
2. **不静默降级** —— 请求失败即抛 :class:`VLLMError`，绝不用空串/占位文本
   冒充一次成功生成。**空答案是最危险的失败模式**：下游会把"没有依据"
   当成"答案很短"继续往下走，出口网关查不出问题，错误就此固化。

**用量上报**：vLLM 兼容 OpenAI 的 ``usage`` 字段；上报 token 数才能让
NFR-7 成本围栏真实生效（否则成本恒为 0，围栏永不触发）。
"""

from __future__ import annotations

import ipaddress
import json
import socket
from typing import Any
from urllib.parse import urlparse

from vnokh.services.costing import TokenUsage


class VLLMError(RuntimeError):
    """vLLM 调用失败。"""


def _is_private_host(host: str) -> bool:
    """判断主机是否属于内网/本机。

    判定顺序：字面量 IP → 单标签名 → DNS 解析 → 域名后缀启发式。
    DNS 解析失败**不**视为内网（fail-closed —— 解析不了就证明不了它在
    内网，那它就不该被当作内网对待）。
    """
    if not host:
        return False
    lowered = host.lower().rstrip(".")

    # 本机名
    if lowered in {"localhost", "127.0.0.1", "::1"}:
        return True

    # 字面量 IP
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        ip = None
    if ip is not None:
        return ip.is_private or ip.is_loopback or ip.is_link_local

    # 单标签主机名 —— 容器编排里的服务名（K8s Service / Docker Compose）：
    #   ``vllm`` / ``tei`` / ``redis``。
    #   **单标签名在公网 DNS 上不可能解析**（公网 DNS 要求至少一个点），
    #   它只可能通过集群内部 DNS / search domain 解析 —— 所以它必然是内网。
    #   这一条很重要：生产部署里模型服务几乎总是这种短名，
    #   若因"解析失败"就判定为公网，SEC-4 校验会让服务根本起不来。
    if "." not in lowered:
        return True

    # 内网常见后缀（企业内网 DNS 约定）
    if lowered.endswith((".local", ".lan", ".internal", ".intra", ".corp")):
        return True

    # DNS 解析：所有 A/AAAA 记录都落在私有段才算内网
    try:
        infos = socket.getaddrinfo(lowered, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            parsed = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if not (parsed.is_private or parsed.is_loopback or parsed.is_link_local):
            return False
    return True


class VLLMClient:
    """vLLM HTTP 客户端（OpenAI 兼容 ``/v1/chat/completions``）。

    **延迟导入 httpx**：本地形态无该依赖时不应因 import 失败。
    """

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "Qwen3-32B-AWQ",
        served_model_name: str | None = None,
        timeout_ms: int = 20000,
        api_key: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 900,
        require_private_host: bool = True,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._served_model_name = served_model_name or model
        self._timeout = timeout_ms / 1000.0
        self._api_key = api_key
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._last_usage: TokenUsage | None = None
        self._client = None

        if require_private_host:
            self._assert_internal(self._base_url)

    # ---------- 校验 ----------
    @staticmethod
    def _assert_internal(base_url: str) -> None:
        """SEC-4：拒绝指向公网的 base_url。"""
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"}:
            raise VLLMError(
                f"vLLM base_url 的协议 '{parsed.scheme}' 不被允许。"
                "仅支持 http/https（内网部署）。"
            )
        host = parsed.hostname or ""
        if not _is_private_host(host):
            raise VLLMError(
                f"vLLM base_url 指向非内网主机 '{host}'。"
                "违反 SEC-4『生成模型必须部署在内网，禁止公网明文出网』。"
                "如确为内网服务，请使用内网域名或私有网段地址。"
            )

    # ---------- 客户端 ----------
    def _get_client(self):
        if self._client is None:
            import httpx

            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            self._client = httpx.Client(timeout=self._timeout, headers=headers)
        return self._client

    # ---------- LLM 端口 ----------
    @property
    def last_usage(self) -> TokenUsage | None:
        """最近一次调用的 token 用量（NFR-7 成本围栏的数据源）。"""
        return self._last_usage

    def generate(self, prompt: str, *, max_tokens: int = 512) -> str:
        """生成文本。失败抛 :class:`VLLMError`（**不返回占位文本**）。"""
        payload: dict[str, Any] = {
            "model": self._served_model_name,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self._temperature,
            "max_tokens": max_tokens or self._max_tokens,
            "stream": False,
        }
        data = self._post("/v1/chat/completions", payload)
        return self._extract_text(data)

    def structured(self, prompt: str, schema: dict) -> dict:
        """结构化生成（JSON 模式）。

        vLLM 支持 OpenAI 的 ``response_format={"type":"json_object"}``，
        但**不保证**严格符合传入的 schema —— 所以解析失败时抛错，
        而不是返回空 dict（空 dict 会让调用方误以为"抽取结果是空的"，
        实际上是没解析出来）。
        """
        payload: dict[str, Any] = {
            "model": self._served_model_name,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "只输出 JSON 对象，不要输出任何解释文字。"
                        f"JSON 必须符合以下结构：{json.dumps(schema, ensure_ascii=False)}"
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
        data = self._post("/v1/chat/completions", payload)
        text = self._extract_text(data)
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise VLLMError(f"vLLM 返回的内容不是合法 JSON：{exc}") from exc
        if not isinstance(parsed, dict):
            raise VLLMError(f"vLLM 返回的 JSON 不是对象（是 {type(parsed).__name__}）。")
        return parsed

    # ---------- 内部 ----------
    def _post(self, path: str, payload: dict) -> dict:
        import httpx

        url = f"{self._base_url}{path}"
        try:
            response = self._get_client().post(url, json=payload)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            body = exc.response.text[:500] if exc.response is not None else ""
            raise VLLMError(f"vLLM 调用失败（HTTP {exc.response.status_code}）：{body}") from exc
        except httpx.HTTPError as exc:
            raise VLLMError(f"vLLM 调用失败（网络错误）：{exc}") from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise VLLMError("vLLM 返回的响应不是合法 JSON。") from exc
        if not isinstance(data, dict):
            raise VLLMError("vLLM 返回的响应不是 JSON 对象。")

        self._record_usage(data)
        return data

    def _record_usage(self, data: dict) -> None:
        usage = data.get("usage")
        if not isinstance(usage, dict):
            # provider 不报用量 → 成本按 0 计（缺数据不等于超支）
            self._last_usage = TokenUsage()
            return
        self._last_usage = TokenUsage(
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
        )

    def _extract_text(self, data: dict) -> str:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise VLLMError("vLLM 响应缺少 choices 字段。")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise VLLMError("vLLM 响应缺少 message 字段。")
        content = message.get("content")
        if content is None:
            raise VLLMError("vLLM 响应的 message.content 为空。")
        return str(content)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def health(self) -> bool:
        """健康探测：打 ``/health``（不存在则打 ``/v1/models``）。"""
        try:
            response = self._get_client().get(f"{self._base_url}/health")
            if response.status_code < 500:
                return True
            response = self._get_client().get(f"{self._base_url}/v1/models")
            return response.status_code < 500
        except Exception:
            return False


__all__ = ["VLLMClient", "VLLMError"]
