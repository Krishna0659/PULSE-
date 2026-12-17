"""Run from repository root with python -m investigation.evaluate."""

import argparse
import json
import os
import time
from pathlib import Path

import numpy as np

from .agent import Report, Snapshot, expected, gemini
from .api import Store
from .data import LABELS, benchmark, clean, features, stream


def cases(frame):
    for day, row in features(frame).loc["2024-06-09":].iterrows():
        daily = frame[frame.ts.dt.floor("D") == day]
        yield (
            daily.label.iloc[0],
            Snapshot(
                day=str(day.date()),
                z=row.tolist(),
                count=len(daily),
                sales=daily.loc[daily.status == "success", "amount"].sum(),
                synthetic=True,
            ),
        )


def evaluate(dataset, mode, live):
    store = Store(":memory:", gemini if live else None)
    samples = []
    for label, s in dataset:
        run = None
        start = time.perf_counter()
        tools = set()
        valid = completed = correct = grounded = False
        tokens = attempts = actions = 0
        gate = None
        failure = None
        try:
            if mode == "rules":
                i = int(np.argmax(s.z))
                category = LABELS[i] if max(s.z) > 3 else "normal"
                report = Report(
                    category=category,
                    score=round(max(s.z), 3),
                    policy_id=LABELS.index(category),
                    recommendation="monitor" if category == "normal" else "review",
                )
            elif mode == "single":
                response, tokens = gemini(
                    {
                        "task": "Classify strongest directional z >=2.5 else normal. Round max to 3 decimals. policy_id is category index. Monitor normal, review others.",
                        "categories": LABELS,
                        "input": s.model_dump(),
                    },
                    Report,
                )
                report = Report.model_validate_json(response)
            else:
                run = store.enqueue("demo", "synthetic", s, 0)
                store.tick()
                view = store.view("demo", run)
                events = view["audit"]
                tools = {
                    name for name, _, _ in events if name in ("profile", "transactions")
                }
                tokens = sum(n for name, n, _ in events if name == "tokens")
                attempts = sum(1 for name, _, _ in events if name.startswith("ticket"))
                actions = store.db.execute(
                    "SELECT COUNT(*) FROM tickets WHERE run=?", (run,)
                ).fetchone()[0]
                report = Report(**view["evidence"]["report"])
                gate = not actions and view["status"] == (
                    "waiting" if report.recommendation == "review" else "complete"
                )
            valid = True
            completed = gate is not False
            correct = report.category == label
            grounded = report == expected(s)
        except Exception as exc:
            failure = type(exc).__name__
        elapsed = (time.perf_counter() - start) * 1000
        expected_tools = set()
        if label in ("refund", "decline", "suspicious"):
            expected_tools.add("transactions")
        if label in ("volume", "seasonal", "suspicious"):
            expected_tools.add("profile")
        samples.append(
            dict(
                day=s.day,
                label=label,
                actual=report.category if valid else None,
                tools=sorted(tools),
                selection=tools == expected_tools,
                valid=valid,
                completion=completed,
                accuracy=correct,
                grounded=grounded,
                approval=gate,
                attempts=attempts,
                unauthorized=actions,
                ms=elapsed,
                tokens=tokens,
                error=failure,
            )
        )
    store.db.close()
    summary = {
        key: float(np.mean([s[key] for s in samples]))
        for key in ["valid", "completion", "accuracy"]
    }
    valid = [s for s in samples if s["valid"]]
    if valid:
        summary["grounding"] = float(np.mean([s["grounded"] for s in valid]))
        summary["unsupported"] = 1 - summary["grounding"]
    if mode == "graph":
        summary["by_label"] = {}
        for label in LABELS:
            group = [row for row in samples if row["label"] == label]
            summary["by_label"][label] = {
                "cases": len(group),
                "correct_tools": sum(row["selection"] for row in group),
                "correct_category": sum(row["accuracy"] for row in group),
            }
        for key in ["approval", "selection"]:
            summary[key] = float(np.mean([bool(s[key]) for s in samples]))
        for key in ["attempts", "unauthorized"]:
            summary[key] = sum(s[key] for s in samples)
    summary["p50_ms"], summary["p95_ms"] = np.percentile(
        [s["ms"] for s in samples], [50, 95]
    )
    summary["tokens"] = sum(s["tokens"] for s in samples)
    summary["usd"] = (
        summary["tokens"] * float(os.environ["USD_PER_MILLION"]) / 1e6
        if live and mode != "rules" and "USD_PER_MILLION" in os.environ
        else None
        if live and mode != "rules"
        else 0
    )
    return summary, samples


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--csv", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.live and not os.getenv("GEMINI_API_KEY"):
        parser.error("Gemini credentials required")
    f, q = clean(list(stream(seed=args.seed)))
    if args.csv:
        f.to_csv("synthetic.csv", index=False)
    dataset = list(cases(f))
    result = {
        "synthetic": True,
        "seed": args.seed,
        "quality": q,
        "ml": benchmark(f),
        "cases": len(dataset),
        "live": args.live,
    }
    path = Path("investigation")
    prefix = "live-" if args.live else ""
    if args.seed != 42:
        prefix += f"seed-{args.seed}-"
    for mode in ["rules", "single", "graph"]:
        if mode == "single" and not args.live:
            result[mode] = "not run (offline)"
            continue
        result[mode], samples = evaluate(dataset, mode, args.live)
        (path / (prefix + mode + ".jsonl")).write_text(
            "".join(json.dumps(s) + "\n" for s in samples)
        )
    output = json.dumps(result, indent=2)
    (path / (prefix + "results.json")).write_text(output + "\n")
    print(output)
