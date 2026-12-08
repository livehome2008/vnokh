"""构型级联目录（第 12 章：级联选择，给可点选项）。

演示态内置星河车系；真实部署由 EPC/DMS 权威源灌入。
前端按 brand → model → year → variant → powertrain → market 逐级收窄。
"""

from __future__ import annotations

from typing import Any

#: 演示构型树
VARIANT_CATALOG: dict[str, Any] = {
    "星河": {
        "X5": {
            "2021": {
                "标准版": {"动力": ["纯电"], "市场": ["CN"]},
                "豪华版": {"动力": ["纯电", "增程"], "市场": ["CN"]},
            },
            "2022": {
                "旗舰版": {"动力": ["纯电"], "市场": ["CN"]},
                "长续航版": {"动力": ["纯电"], "市场": ["CN", "EU"]},
                "标准版": {"动力": ["纯电"], "市场": ["CN"]},
            },
            "2023": {
                "旗舰版": {"动力": ["纯电"], "市场": ["CN"]},
                "高性能版": {"动力": ["纯电"], "市场": ["CN"]},
            },
        },
        "X3": {
            "2022": {
                "标准版": {"动力": ["纯电"], "市场": ["CN"]},
                "豪华版": {"动力": ["纯电"], "市场": ["CN"]},
            },
        },
    },
}


def list_brands() -> list[str]:
    return sorted(VARIANT_CATALOG.keys())


def list_models(brand: str) -> list[str]:
    node = VARIANT_CATALOG.get(brand) or {}
    return sorted(node.keys())


def list_years(brand: str, model: str) -> list[str]:
    node = (VARIANT_CATALOG.get(brand) or {}).get(model) or {}
    return sorted(node.keys(), reverse=True)


def list_variants(brand: str, model: str, year: str) -> list[str]:
    node = ((VARIANT_CATALOG.get(brand) or {}).get(model) or {}).get(str(year)) or {}
    return sorted(node.keys())


def list_powertrains(brand: str, model: str, year: str, variant: str) -> list[str]:
    node = (
        ((VARIANT_CATALOG.get(brand) or {}).get(model) or {}).get(str(year)) or {}
    ).get(variant) or {}
    return list(node.get("动力") or [])


def list_markets(brand: str, model: str, year: str, variant: str) -> list[str]:
    node = (
        ((VARIANT_CATALOG.get(brand) or {}).get(model) or {}).get(str(year)) or {}
    ).get(variant) or {}
    return list(node.get("市场") or [])


def cascade(
    *,
    brand: str | None = None,
    model: str | None = None,
    model_year: str | int | None = None,
    variant: str | None = None,
) -> dict[str, Any]:
    """按已选字段返回下一级可选项。"""
    year = str(model_year) if model_year is not None else None
    if not brand:
        return {"level": "brand", "options": list_brands()}
    if not model:
        return {"level": "model", "options": list_models(brand), "brand": brand}
    if not year:
        return {
            "level": "model_year",
            "options": list_years(brand, model),
            "brand": brand,
            "model": model,
        }
    if not variant:
        return {
            "level": "variant",
            "options": list_variants(brand, model, year),
            "brand": brand,
            "model": model,
            "model_year": year,
        }
    return {
        "level": "powertrain_market",
        "powertrains": list_powertrains(brand, model, year, variant),
        "markets": list_markets(brand, model, year, variant),
        "brand": brand,
        "model": model,
        "model_year": year,
        "variant": variant,
    }
