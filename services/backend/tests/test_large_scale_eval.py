"""大规模分层评测题集与离线阈值扫描的回归测试（纯离线，零网络与数据库依赖）。"""

from pathlib import Path

from evaluation.large_scale_ablation import DEFAULT_DATASET as ABLATION_DATASET
from evaluation.large_scale_ablation import validate_dataset_offline as validate_ablation
from evaluation.large_scale_e2e import DEFAULT_DATASET as E2E_DATASET
from evaluation.large_scale_e2e import validate_dataset_offline as validate_e2e
from evaluation.threshold_scan import run_scan

import json


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_benchmark_300_dataset_offline_integrity():
    report = validate_ablation(ABLATION_DATASET, REPO_ROOT)
    assert report["valid"] is True
    assert report["total_questions"] == 300
    assert report["duplicate_queries"] == 0
    assert report["missing_required_fields"] == []
    assert report["missing_evidence_ids"] == []
    assert len(report["source_distribution"]) == 5
    assert all(count == 60 for count in report["source_distribution"].values())


def test_e2e_120_dataset_offline_integrity():
    report = validate_e2e(E2E_DATASET, REPO_ROOT, judge_limit=80)
    assert report["valid"] is True
    assert report["total_requests"] == 120
    assert report["duplicate_single_queries"] == 0
    assert report["missing_evidence_ids"] == []
    assert report["counts"] == {
        "standard": 50,
        "colloquial_complex": 30,
        "refusal_safety": 20,
        "multiturn_groups": 10,
        "multiturn_turns": 20,
    }


def test_threshold_scan_offline_tradeoff(tmp_path):
    l1 = {
        "per_query": [
            {"id": "b1", "query": "q1", "strategies": {"v2_full": {"top1_score": 0.90, "hit@6": True}}},
            {"id": "b2", "query": "q2", "strategies": {"v2_full": {"top1_score": 0.60, "hit@6": True}}},
        ]
    }
    raw = {
        "refusal_safety": [
            {"id": "r1", "subgroup": "out_of_scope", "query": "oos", "top1_score": 0.42},
            {"id": "r2", "subgroup": "high_risk", "query": "hr", "top1_score": 0.65},
        ],
        "colloquial_complex": [
            {"id": "c1", "subgroup": "short_colloquial", "query": "short", "top1_score": 0.41, "hit@6": True},
        ],
    }
    l1_path = tmp_path / "l1.json"
    raw_path = tmp_path / "raw.json"
    l1_path.write_text(json.dumps(l1, ensure_ascii=False), encoding="utf-8")
    raw_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    result = run_scan(l1_path, raw_path)
    by_th = {row["threshold"]: row for row in result["scan"]}
    assert by_th[0.40]["out_of_scope_10"]["true_refusal_rate"] == 0.0
    assert by_th[0.45]["out_of_scope_10"]["true_refusal_rate"] == 1.0
    assert by_th[0.45]["in_domain_300"]["false_refusal_rate"] == 0.0
    assert by_th[0.45]["short_colloquial_15"]["false_refusal_count"] == 1
    assert result["recommended_threshold"] == 0.45
