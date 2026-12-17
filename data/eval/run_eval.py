from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import EVAL_DIR, PARSED_DIR
from src.query.pipeline import QueryPipeline
from src.retrieval.retriever import Retriever


def score_ranking(ids: list[str], expected: set[str], k: int) -> dict[str, float]:
    top = ids[:k]
    hits = [1 if doc_id in expected else 0 for doc_id in top]
    first_rank = next(
        (index + 1 for index, value in enumerate(hits) if value),
        None,
    )
    dcg = sum(
        value / math.log2(index + 2)
        for index, value in enumerate(hits)
    )
    ideal_hits = [1] * min(len(expected), k)
    idcg = sum(
        value / math.log2(index + 2)
        for index, value in enumerate(ideal_hits)
    )
    return {
        "hit": float(bool(first_rank)),
        "recall": len(set(top) & expected) / max(len(expected), 1),
        "mrr": 1.0 / first_rank if first_rank else 0.0,
        "ndcg": dcg / idcg if idcg else 0.0,
    }


def _avg(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def main() -> None:
    parser = argparse.ArgumentParser(description="运行健美 RAG 检索评测")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=EVAL_DIR / "questions.jsonl",
        help="评测集 JSONL 路径",
    )
    parser.add_argument("--write-report", action="store_true")
    parser.add_argument("--min-hit", type=float, default=0.0)
    parser.add_argument("--min-mrr", type=float, default=0.0)
    parser.add_argument("--min-intent", type=float, default=0.0)
    args = parser.parse_args()

    questions = [
        json.loads(line)
        for line in args.dataset.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    pipe = QueryPipeline(PARSED_DIR)
    retriever = Retriever(PARSED_DIR)

    hit = 0
    total = 0
    intent_ok = 0
    constraint_ok = 0
    constraint_total = 0
    speaker_ok = 0
    speaker_total = 0

    all_recalls: list[float] = []
    all_mrrs: list[float] = []
    all_ndcgs: list[float] = []

    by_category: dict[str, list[dict]] = defaultdict(list)
    by_intent: dict[str, list[dict]] = defaultdict(list)
    report = []

    for index, question in enumerate(questions, start=1):
        qid = question.get("id", f"q{index:02d}")
        category = question.get("category", question["intent"])
        routed = pipe.process(question["q"])
        intent_match = routed.intent.value == question["intent"]
        intent_ok += int(intent_match)

        docs = retriever.retrieve(routed, top_k=args.top_k)
        got = [doc["id"] for doc in docs]
        expected = set(question.get("expect_any", []))

        if expected:
            total += 1
            metrics = score_ranking(got, expected, args.top_k)
            is_hit = bool(metrics["hit"])
            hit += int(is_hit)
            all_recalls.append(metrics["recall"])
            all_mrrs.append(metrics["mrr"])
            all_ndcgs.append(metrics["ndcg"])
            mark = "PASS" if is_hit else "MISS"
        else:
            metrics = None
            is_hit = None
            mark = "----"

        forbidden_eq = set(question.get("forbidden_equipment", []))
        eq_violations: list[str] = []
        constraint_pass: bool | None = None
        if forbidden_eq:
            constraint_total += 1
            for doc in docs:
                meta = doc.get("meta", {})
                if meta.get("kind") == "action":
                    eq = meta.get("equipment")
                    if eq in forbidden_eq:
                        eq_violations.append(f"{doc['id']}({eq})")
            constraint_pass = not eq_violations
            constraint_ok += int(constraint_pass)

        expected_speakers = set(question.get("expected_speakers", []))
        speaker_pass: bool | None = None
        if expected_speakers:
            speaker_total += 1
            got_speakers = {
                doc.get("payload", {}).get("speaker", "")
                for doc in docs
                if doc.get("meta", {}).get("kind") == "viewpoint"
            }
            speaker_pass = bool(expected_speakers & got_speakers)
            speaker_ok += int(speaker_pass)

        intent_mark = "PASS" if intent_match else "MISS"
        extra = ""
        if constraint_pass is False:
            extra += f" [EQ_VIOLATION: {eq_violations}]"
        if speaker_pass is False:
            extra += f" [SPEAKER_MISS: {sorted(expected_speakers)}]"
        print(
            f"{qid:4} {mark:4} intent={intent_mark:4} "
            f"[{category:17}] {question['q'][:22]:22} -> {got[:3]}{extra}"
        )

        row = {
            "id": qid,
            "category": category,
            "question": question["q"],
            "expected_intent": question["intent"],
            "actual_intent": routed.intent.value,
            "intent_match": intent_match,
            "expected_ids": sorted(expected),
            "retrieved_ids": got,
            "hit": is_hit,
            "recall": round(metrics["recall"], 4) if metrics else None,
            "mrr": round(metrics["mrr"], 4) if metrics else None,
            "ndcg": round(metrics["ndcg"], 4) if metrics else None,
            "constraint_pass": constraint_pass,
            "equipment_violations": eq_violations,
            "speaker_pass": speaker_pass,
        }
        report.append(row)
        by_category[category].append(row)
        by_intent[question["intent"]].append(row)

    def summarize_group(rows: list[dict]) -> dict:
        scored = [r for r in rows if r["hit"] is not None]
        constrained = [r for r in rows if r["constraint_pass"] is not None]
        speaker_rows = [r for r in rows if r["speaker_pass"] is not None]
        out = {
            "count": len(rows),
            "intent_accuracy": _avg([float(r["intent_match"]) for r in rows]),
            "hit": _avg([float(r["hit"]) for r in scored]),
            "recall": _avg([float(r["recall"]) for r in scored]),
            "mrr": _avg([float(r["mrr"]) for r in scored]),
            "ndcg": _avg([float(r["ndcg"]) for r in scored]),
        }
        if constrained:
            out["constraint_pass_rate"] = _avg(
                [float(r["constraint_pass"]) for r in constrained]
            )
        if speaker_rows:
            out["speaker_hit_rate"] = _avg(
                [float(r["speaker_pass"]) for r in speaker_rows]
            )
        return out

    hit_rate = round(hit / total, 4) if total else 0.0
    intent_rate = round(intent_ok / len(questions), 4) if questions else 0.0
    mrr_rate = _avg(all_mrrs)

    summary = {
        "dataset": str(args.dataset.name),
        "top_k": args.top_k,
        "total_questions": len(questions),
        "scored_questions": total,
        f"hit@{args.top_k}": f"{hit}/{total}",
        f"hit@{args.top_k}_rate": hit_rate,
        f"recall@{args.top_k}": _avg(all_recalls),
        f"mrr@{args.top_k}": mrr_rate,
        f"ndcg@{args.top_k}": _avg(all_ndcgs),
        "intent_accuracy": f"{intent_ok}/{len(questions)}",
        "intent_accuracy_rate": intent_rate,
        "constraint_pass": f"{constraint_ok}/{constraint_total}",
        "constraint_pass_rate": (
            round(constraint_ok / constraint_total, 4)
            if constraint_total
            else 1.0
        ),
        "speaker_hit": f"{speaker_ok}/{speaker_total}",
        "speaker_hit_rate": (
            round(speaker_ok / speaker_total, 4)
            if speaker_total
            else 1.0
        ),
        "by_category": {
            cat: summarize_group(rows)
            for cat, rows in sorted(by_category.items())
        },
        "by_intent": {
            intent: summarize_group(rows)
            for intent, rows in sorted(by_intent.items())
        },
        "categories": report,
    }

    print(
        f"\n==== hit@{args.top_k}: {hit}/{total} ({hit_rate:.1%}) | "
        f"Recall: {summary[f'recall@{args.top_k}']:.3f} | "
        f"MRR: {mrr_rate:.3f} | nDCG: {summary[f'ndcg@{args.top_k}']:.3f} | "
        f"意图: {intent_ok}/{len(questions)} ({intent_rate:.1%}) | "
        f"器械约束: {constraint_ok}/{constraint_total} | "
        f"人物观点: {speaker_ok}/{speaker_total} ===="
    )
    print("\n按类别明细:")
    print(f"{'category':20} {'N':>3} {'Intent':>7} {'Hit':>7} {'MRR':>7} {'nDCG':>7}")
    for cat, stats in summary["by_category"].items():
        print(
            f"{cat:20} {stats['count']:3d} "
            f"{stats['intent_accuracy']:7.3f} {stats['hit']:7.3f} "
            f"{stats['mrr']:7.3f} {stats['ndcg']:7.3f}"
        )

    if args.write_report:
        output = EVAL_DIR / "latest_report.json"
        output.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n报告已写入 {output}")

    failed_gates = []
    if args.min_hit and hit_rate < args.min_hit:
        failed_gates.append(f"hit@{args.top_k}={hit_rate:.4f} < {args.min_hit}")
    if args.min_mrr and mrr_rate < args.min_mrr:
        failed_gates.append(f"mrr@{args.top_k}={mrr_rate:.4f} < {args.min_mrr}")
    if args.min_intent and intent_rate < args.min_intent:
        failed_gates.append(
            f"intent_accuracy={intent_rate:.4f} < {args.min_intent}"
        )
    if failed_gates:
        print("质量门禁未通过: " + "; ".join(failed_gates), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
