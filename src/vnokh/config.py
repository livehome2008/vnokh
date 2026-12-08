"""配置加载（NFR-8 双态架构：同一代码库，仅切 config/*.yaml）。

环境变量覆盖用 ``${VAR}`` 占位符语法；缺失必填变量时启动即失败（fail-fast，
生产环境不允许静默降级）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_ENV_PATTERN = re.compile(
    r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:-|:\?|-|\?)(?P<arg>[^}]*))?\}"
)
_MISSING = object()

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"


class ConfigError(RuntimeError):
    """配置错误（缺必填变量、文件不存在等）。"""


def _expand(value: Any) -> Any:
    """展开 ``${VAR}`` 占位符。

    支持四种语义：
    - ``${VAR}``            → 缺失则报错
    - ``${VAR:-default}``   → 缺失时用默认值（空字符串也视为缺失）
    - ``${VAR-default}``    → 仅未设置时用默认值
    - ``${VAR:?message}``   → 缺失时报错并带上自定义消息
    - ``${VAR-message}``    → 未设置时报错并带上自定义消息
    """
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            name = match.group("name")
            op = match.group("op")
            arg = match.group("arg")
            env = os.environ.get(name, _MISSING)
            present = env is not _MISSING
            if op in (":-", ":"):
                if present and env != "":
                    return env
                if op == ":":
                    return arg
                return arg
            if op in (":?", "?"):
                if present and env != "":
                    return env
                raise ConfigError(arg or f"缺少必填环境变量：{name}")
            if present:
                return env
            if op == "-":
                return arg
            raise ConfigError(f"缺少必填环境变量：{name}")

        return _ENV_PATTERN.sub(repl, value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


@dataclass(frozen=True)
class AppConfig:
    """已展开的配置。"""

    profile: str
    raw: dict[str, Any]

    def get(self, path: str, default: Any = None) -> Any:
        """按 ``a.b.c`` 路径读取。"""
        node: Any = self.raw
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def require(self, path: str) -> Any:
        sentinel = object()
        value = self.get(path, sentinel)
        if value is sentinel:
            raise ConfigError(f"配置缺少必需项：{path}")
        return value


def load_config(profile: str = "local", config_dir: Path | None = None) -> AppConfig:
    """加载指定 profile 的配置文件。"""
    directory = config_dir or CONFIG_DIR
    path = directory / f"{profile}.yaml"
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig(profile=profile, raw=_expand(data))


def load_profile_from_env(default: str = "local") -> AppConfig:
    """从 ``VNOKH_PROFILE`` 环境变量加载。"""
    return load_config(os.environ.get("VNOKH_PROFILE", default))
