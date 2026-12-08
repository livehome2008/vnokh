#!/usr/bin/env python3
"""对当前 GraphRAG 评测沙箱跑 RAGAS（PRD G-3）。

用法::

    VNOKH_PROFILE=local .venv/bin/python scripts/run_ragas.py
    .venv/bin/python scripts/run_ragas.py --suite main --limit 5

    # MiniMax 裁判（OpenAI 兼容）
    MINIMAX_API_KEY=... .venv/bin/python scripts/run_ragas.py
    # 国内站示例：
    # MINIMAX_API_KEY=... VNOKH_RAGAS_BASE_URL=https://api.minimaxi.com/v1 \\
    #   VNOKH_RAGAS_MODEL=MiniMax-M4 .venv/bin/python scripts/run_ragas.py

    OPENAI_API_KEY=sk-... .venv/bin/python scripts/run_ragas.py

报告默认写到 ``artifacts/ragas_report.json``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


async def _main() -> int:
    parser = argparse.ArgumentParser(description="Run RAGAS against VNOKH GraphRAG eval sandbox")
    parser.add_argument("--suite", default="all", help="评测集名或 all")
    parser.add_argument("--limit", type=int, default=None, help="用例上限")
    parser.add_argument(
        "--out",
        default=str(ROOT / "artifacts" / "ragas_report.json"),
        help="报告输出路径",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="跳过 ragas.evaluate，仅用本地忠实度口径",
    )
    args = parser.parse_args()

    from fastapi.testclient import TestClient

    from vnokh.api.app import build_app, register_routes
    from vnokh.services.evaluation import EvalKind, resolve_suite
    from vnokh.services.ragas_eval import run_ragas

    app = build_app()
    register_routes(app)
    with TestClient(app) as client:
        runner = client.app.state.vnokh.eval_runner
        if runner is None:
            print("评测执行器未装配", file=sys.stderr)
            return 2

        kinds = None
        if args.suite and args.suite != "all":
            resolved = resolve_suite(args.suite)
            if resolved is None:
                known = sorted(k.value for k in EvalKind)
                print(f"未知评测集 {args.suite}；可用：{known + ['all']}", file=sys.stderr)
                return 2
            kinds = [resolved]

        report = await run_ragas(
            runner,
            kinds=kinds,
            limit=args.limit,
            use_ragas_lib=not args.local_only,
        )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({
        "ok": report.ok,
        "judge": report.judge,
        "metrics": report.metrics,
        "thresholds": report.thresholds,
        "violations": report.violations,
        "sample_count": report.sample_count,
        "skipped_count": report.skipped_count,
        "note": report.note,
        "out": str(out),
    }, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
