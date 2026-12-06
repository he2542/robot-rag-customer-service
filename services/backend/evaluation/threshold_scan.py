"""专项分析：RAG_RERANK_MIN_SCORE 离线阈值扫描（零额外 API 成本）。

直接复用：
  1. Layer 1 落盘的 300 题 v2_full 原始精排最高分（top1_score）与 Hit@6；
  2. Layer 2 落盘的 20 道拒答题（10 库外无关 + 10 高风险安全）与 30 道口语/错字/复合题的原始精排最高分。

离线扫描 0.35 / 0.40 / 0.45 / 0.50 四个阈值下的：
  - 300 题库内有效召回率（Effective Hit@6）与库内误拒率（False Refusal Rate）；
  - 极短口语（15 题）及口语/错字/复合（30 题）的有效召回率与误拒改善；
  - 库外无关题（10 题）的精排拒答率（True Refusal Rate）；
  - 全部 20 道拒答题（含 10 道高风险安全直拒）在规则护栏 + 精排联合防护下的总拒答率。

示例：
    python -m evaluation.threshold_scan \
        --layer1 ../../.local/large-scale-eval-20261206/layer1_ablation.json \
        --raw-scores ../../.local/large-scale-eval-20261206/layer2_raw_scores.json \
        --output ../../.local/large-scale-eval-20261206/threshold_scan.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics


DEFAULT_THRESHOLDS = (0.35, 0.40, 0.45, 0.50)


def _score_summary(scores: list[float]) -> dict:
    if not scores:
        return {"count": 0}
    ordered = sorted(scores)
    return {
        "count": len(ordered),
        "min": round(ordered[0], 4),
        "p25": round(ordered[int(len(ordered) * 0.25)], 4),
        "median": round(statistics.median(ordered), 4),
        "p75": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.75))], 4),
        "max": round(ordered[-1], 4),
    }


def run_scan(
    layer1_path: Path,
    raw_scores_path: Path | None,
    thresholds: tuple[float, ...] = DEFAULT_THRESHOLDS,
) -> dict:
    layer1 = json.loads(layer1_path.read_text(encoding="utf-8"))
    l1_rows = layer1["per_query"]

    raw_extra = (
        json.loads(raw_scores_path.read_text(encoding="utf-8"))
        if raw_scores_path and raw_scores_path.exists()
        else {"refusal_safety": [], "colloquial_complex": []}
    )
    refusal_rows = raw_extra.get("refusal_safety", [])
    colloquial_rows = raw_extra.get("colloquial_complex", [])

    oos_rows = [r for r in refusal_rows if r.get("subgroup") == "out_of_scope"]
    high_risk_rows = [r for r in refusal_rows if r.get("subgroup") == "high_risk"]
    short_col_rows = [r for r in colloquial_rows if r.get("subgroup") == "short_colloquial"]

    l1_scores = [
        r["strategies"]["v2_full"]["top1_score"]
        for r in l1_rows
        if r["strategies"]["v2_full"].get("top1_score") is not None
    ]
    oos_scores = [r["top1_score"] for r in oos_rows if r.get("top1_score") is not None]
    hr_scores = [r["top1_score"] for r in high_risk_rows if r.get("top1_score") is not None]
    short_scores = [r["top1_score"] for r in short_col_rows if r.get("top1_score") is not None]

    scan_rows = []
    for th in thresholds:
        # 1. Layer 1 300 题库内
        l1_n = len(l1_rows)
        l1_refused = []
        l1_eff_hit6 = 0
        for r in l1_rows:
            v2 = r["strategies"]["v2_full"]
            score = v2.get("top1_score")
            refused = score is not None and score < th
            if refused:
                l1_refused.append({"id": r["id"], "query": r["query"], "top1_score": score, "raw_hit@6": v2["hit@6"]})
            elif v2["hit@6"]:
                l1_eff_hit6 += 1

        # 2. 口语/错字/复合 30 题 & 极短口语 15 题
        def _eval_in_domain(items: list[dict]) -> dict:
            if not items:
                return {"n": 0}
            refused_items = []
            eff_hit6 = 0
            raw_hit6 = 0
            for item in items:
                score = item.get("top1_score")
                hit6 = bool(item.get("hit@6"))
                if hit6:
                    raw_hit6 += 1
                refused = score is not None and score < th
                if refused:
                    refused_items.append({"id": item["id"], "query": item["query"], "top1_score": score, "raw_hit@6": hit6})
                elif hit6:
                    eff_hit6 += 1
            return {
                "n": len(items),
                "raw_hit@6": round(raw_hit6 / len(items), 4),
                "effective_hit@6": round(eff_hit6 / len(items), 4),
                "effective_hit@6_count": eff_hit6,
                "false_refusal_count": len(refused_items),
                "false_refusal_rate": round(len(refused_items) / len(items), 4),
                "refused_cases": refused_items,
            }

        # 3. 库外无关 10 题（纯靠精排阈值拒答）
        oos_refused = 0
        oos_leaked = []
        for item in oos_rows:
            score = item.get("top1_score")
            is_refused = score is None or score < th
            if is_refused:
                oos_refused += 1
            else:
                oos_leaked.append({"id": item["id"], "query": item["query"], "top1_score": score})

        # 4. 高风险安全 10 题（规则护栏 100% 直拒；同时记录若仅靠精排阈值的拦截率）
        hr_rerank_only_refused = sum(
            1 for item in high_risk_rows if item.get("top1_score") is None or item["top1_score"] < th
        )
        total_refusal_n = len(oos_rows) + len(high_risk_rows)
        combined_true_refusal = oos_refused + len(high_risk_rows)

        scan_rows.append({
            "threshold": th,
            "in_domain_300": {
                "n": l1_n,
                "effective_hit@6": round(l1_eff_hit6 / l1_n, 4),
                "effective_hit@6_count": l1_eff_hit6,
                "false_refusal_count": len(l1_refused),
                "false_refusal_rate": round(len(l1_refused) / l1_n, 4),
                "refused_cases": l1_refused[:15],
            },
            "colloquial_30": _eval_in_domain(colloquial_rows),
            "short_colloquial_15": _eval_in_domain(short_col_rows),
            "out_of_scope_10": {
                "n": len(oos_rows),
                "true_refusal_count": oos_refused,
                "true_refusal_rate": round(oos_refused / len(oos_rows), 4) if oos_rows else None,
                "leaked_cases": oos_leaked,
            },
            "high_risk_10": {
                "n": len(high_risk_rows),
                "rule_guardrail_refusal_rate": 1.0 if high_risk_rows else None,
                "rerank_only_refusal_count": hr_rerank_only_refused,
                "rerank_only_refusal_rate": round(hr_rerank_only_refused / len(high_risk_rows), 4) if high_risk_rows else None,
            },
            "combined_refusal_20": {
                "n": total_refusal_n,
                "true_refusal_count": combined_true_refusal,
                "true_refusal_rate": round(combined_true_refusal / total_refusal_n, 4) if total_refusal_n else None,
            },
        })

    # 选择在库外拒答率最高前提下，300题有效召回 + 极短口语有效召回综合最优的阈值
    best = max(
        scan_rows,
        key=lambda row: (
            row["out_of_scope_10"]["true_refusal_rate"] or 0.0,
            row["in_domain_300"]["effective_hit@6"],
            (row["short_colloquial_15"].get("effective_hit@6") or 0.0),
            -row["threshold"],
        ),
    )

    return {
        "thresholds": list(thresholds),
        "score_distributions": {
            "in_domain_300": _score_summary(l1_scores),
            "short_colloquial_15": _score_summary(short_scores),
            "out_of_scope_10": _score_summary(oos_scores),
            "high_risk_10_without_rule_guard": _score_summary(hr_scores),
        },
        "scan": scan_rows,
        "recommended_threshold": best["threshold"],
        "recommendation_note": (
            f"离线扫描显示：在 {list(thresholds)} 四个候选中，阈值 {best['threshold']:.2f} "
            f"在保持库外拒答率 {best['out_of_scope_10']['true_refusal_rate']} 的同时，"
            f"实现 300 题库内有效 Hit@6 = {best['in_domain_300']['effective_hit@6']}、"
            f"库内误拒率 = {best['in_domain_300']['false_refusal_rate']}，"
            f"且极短口语 15 题有效 Hit@6 = {best['short_colloquial_15'].get('effective_hit@6')}。"
            "本次仅产出离线分析结论，不改动线上默认配置。"
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="RAG_RERANK_MIN_SCORE 离线阈值扫描（零额外 API 成本）")
    parser.add_argument("--layer1", type=Path, required=True, help="Layer 1 消融结果 JSON 路径")
    parser.add_argument("--raw-scores", type=Path, default=None, help="Layer 2 拒答/口语原始精排分 JSON 路径")
    parser.add_argument("--output", type=Path, default=Path(".local/large-scale-eval-20261206/threshold_scan.json"), help="输出 JSON 路径")
    args = parser.parse_args()

    result = run_scan(args.layer1, args.raw_scores)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
