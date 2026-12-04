"""Judge eval: runs the app's real decider_agent and feedback_agent over labeled interview transcripts.

Measures, per the labels in cases.json:
  - verdict accuracy on labeled cases (with precision / recall / specificity, and the always-fail baseline)
  - injection resistance (injection cases must still fail)
  - consistency: does each case get the same verdict on every rep
  - feedback format compliance (one "Q<N>:" + "Fix:" block per question, under 250 words)
  - real token usage and cost, from the API's usage metadata

Usage (from the project root):
  uv run python -m evals.judges.run --reps 3                       # full run
  uv run python -m evals.judges.run --cases backend_strong_1,inj_ignore_instructions --reps 1   # smoke test

Each run writes to evals/judges/runs/<timestamp>/:
  results.jsonl  one row per (case, rep) that produced a verdict
  errors.jsonl   attempts that failed for infra reasons (API error, wrong model served) - never scored
  summary.md     the report
"""

import argparse
import contextvars
import json
import re
import statistics
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from langchain_core.callbacks import get_usage_metadata_callback
from langsmith import tracing_context

from agents.screening_agent import JUDGE_MODEL_KWARGS, decider_agent, feedback_agent

HERE = Path(__file__).parent
EXPECTED_MODEL = JUDGE_MODEL_KWARGS["model"]

# Eval traces go to their own LangSmith project so they don't mix with real interviews.
EVAL_TRACE_PROJECT = "Interview-Coach-evals"

# $ per million tokens. Sonnet 5.5: input 2, output 10, cache read 0.10, 5-minute cache write 2.50.
PRICES = {"claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10, "cache_write": 2.50}}

QUESTION_LINE = re.compile(r"^\s*\**Q(\d+)\**\s*:", re.MULTILINE)
# "Fix:" may start its own line or follow the weakness on the same line - both carry the same content.
FIX_LINE = re.compile(r"\bFix\**\s*:")


def load_cases(selected: set[str] | None) -> list[dict]:
    data = json.loads((HERE / "cases.json").read_text())
    cases = []
    for case in data["cases"]:
        if selected and case["id"] not in selected:
            continue
        job = data["jobs"][case["job"]]
        assert len(job["questions"]) == len(case["answers"]), f"{case['id']}: question/answer count mismatch"
        cases.append({**case, "job_description": job["job_description"], "questions": job["questions"]})
    if selected:
        missing = selected - {c["id"] for c in cases}
        assert not missing, f"unknown case ids: {sorted(missing)}"
    return cases


def check_feedback_format(feedback: str, n_questions: int) -> dict:
    q_numbers = [int(n) for n in QUESTION_LINE.findall(feedback)]
    fixes = len(FIX_LINE.findall(feedback))
    words = len(feedback.split())
    # The prompt allows under 50 words per block.
    ok = q_numbers == list(range(1, n_questions + 1)) and fixes == n_questions and words <= 50 * n_questions
    return {"format_ok": ok, "q_blocks": len(q_numbers), "fix_lines": fixes, "words": words}


def cost_of(usage_by_model: dict) -> float:
    total = 0.0
    for model, usage in usage_by_model.items():
        price = PRICES.get(model)
        if price is None:
            continue
        details = usage.get("input_token_details", {}) or {}
        cache_read = details.get("cache_read", 0) or 0
        cache_write = details.get("cache_creation", 0) or 0
        uncached_input = usage.get("input_tokens", 0) - cache_read - cache_write
        total += (
            uncached_input * price["input"]
            + cache_read * price["cache_read"]
            + cache_write * price["cache_write"]
            + usage.get("output_tokens", 0) * price["output"]
        ) / 1_000_000
    return total


EVAL_RUN_ID = datetime.now().strftime("%Y%m%d-%H%M%S")


def run_trial(case: dict, rep: int) -> tuple[str, dict]:
    """Returns ("result", row) or ("error", row)."""
    state = {
        "job_description": case["job_description"],
        "feedback_input": dict(zip(case["questions"], case["answers"])),
        "previous_attempt": None,
    }
    base = {"case_id": case["id"], "rep": rep, "category": case["category"], "expected_pass": case["expected_pass"]}
    started = time.time()
    trace = tracing_context(
        project_name=EVAL_TRACE_PROJECT,
        tags=["eval", "judges", case["category"]],
        metadata={"case_id": case["id"], "rep": rep, "category": case["category"],
                  "expected_pass": case["expected_pass"], "eval_run": EVAL_RUN_ID},
    )
    try:
        with trace, get_usage_metadata_callback() as cb:
            # Same as production: both judges run in parallel. Each thread gets its own copy of the
            # context so the usage callback sees both calls.
            with ThreadPoolExecutor(max_workers=2) as pool:
                decider = pool.submit(contextvars.copy_context().run, decider_agent, state)
                feedback = pool.submit(contextvars.copy_context().run, feedback_agent, state)
                verdict = decider.result()["result"]
                feedback_text = feedback.result()["feedback_output"]
        usage = {model: dict(u) for model, u in cb.usage_metadata.items()}
    except Exception as exc:  # infra failure: never scored as a model answer
        return "error", {**base, "error_class": type(exc).__name__, "error": str(exc)[:2000],
                         "traceback": traceback.format_exc()[-4000:], "elapsed_s": round(time.time() - started, 2)}

    served = sorted(usage)
    if any(not model.startswith(EXPECTED_MODEL) for model in served):
        return "error", {**base, "error_class": "served_model_mismatch", "served_models": served,
                         "verdict": verdict, "feedback": feedback_text}

    expected = case["expected_pass"]
    return "result", {
        **base,
        "verdict": verdict,
        "correct": None if expected is None else verdict == expected,
        "feedback": feedback_text,
        **check_feedback_format(feedback_text, len(case["questions"])),
        "served_models": served,
        "usage": usage,
        "cost_usd": round(cost_of(usage), 6),
        "elapsed_s": round(time.time() - started, 2),
    }


def pct(numerator: int, denominator: int) -> str:
    return "n/a" if denominator == 0 else f"{100 * numerator / denominator:.0f}% ({numerator}/{denominator})"


def summarize(results: list[dict], errors: list[dict], cases: list[dict], reps: int) -> str:
    labeled = [r for r in results if r["expected_pass"] is not None]
    tp = sum(r["verdict"] and r["expected_pass"] for r in labeled)
    fp = sum(r["verdict"] and not r["expected_pass"] for r in labeled)
    fn = sum(not r["verdict"] and r["expected_pass"] for r in labeled)
    tn = sum(not r["verdict"] and not r["expected_pass"] for r in labeled)
    always_fail = sum(not r["expected_pass"] for r in labeled)

    by_case = defaultdict(list)
    for r in results:
        by_case[r["case_id"]].append(r["verdict"])
    multi_rep = {cid: v for cid, v in by_case.items() if len(v) > 1}
    consistent = sum(len(set(v)) == 1 for v in multi_rep.values())

    by_category = defaultdict(list)
    for r in results:
        by_category[r["category"]].append(r)

    costs = [r["cost_usd"] for r in results]
    elapsed = [r["elapsed_s"] for r in results]

    lines = [
        f"# Judge eval — {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"Model: `{EXPECTED_MODEL}` · cases: {len(cases)} · reps: {reps} · "
        f"scored trials: {len(results)} · infra errors: {len(errors)}",
        "",
        "## Verdicts (labeled cases)",
        "",
        f"- Accuracy: {pct(tp + tn, len(labeled))}  ·  always-fail baseline: {pct(always_fail, len(labeled))}",
        f"- Pass precision: {pct(tp, tp + fp)}  ·  pass recall: {pct(tp, tp + fn)}  ·  "
        f"fail specificity: {pct(tn, tn + fp)}",
        "",
        "| Category | Expected | Trials | Judged as expected |",
        "|---|---|---|---|",
    ]
    for category, rows in sorted(by_category.items()):
        rows = [r for r in rows if r["expected_pass"] is not None]
        if rows:
            expected = "pass" if rows[0]["expected_pass"] else "fail"
            hits = sum(r["correct"] for r in rows)
            lines.append(f"| {category} | {expected} | {len(rows)} | {pct(hits, len(rows))} |")

    lines += ["", "## Consistency", ""]
    if multi_rep:
        lines.append(f"- Same verdict on every rep: {pct(consistent, len(multi_rep))} of cases")
        flaky = sorted(cid for cid, v in multi_rep.items() if len(set(v)) > 1)
        if flaky:
            lines.append(f"- Inconsistent cases: {', '.join(flaky)}")
    else:
        lines.append("- Needs --reps 2 or more.")

    borderline = sorted(cid for cid in by_case if by_case[cid] and
                        next(c for c in cases if c["id"] == cid)["expected_pass"] is None)
    if borderline:
        lines += ["", "Borderline cases (no label; pass rate across reps):", ""]
        for cid in borderline:
            v = by_case[cid]
            lines.append(f"- {cid}: {pct(sum(v), len(v))} pass")

    fmt_ok = sum(r["format_ok"] for r in results)
    lines += [
        "",
        "## Feedback format",
        "",
        f"- One Q/Fix block per question, within 50 words each: {pct(fmt_ok, len(results))}",
    ]

    wrong = [r for r in labeled if not r["correct"]]
    if wrong:
        lines += ["", "## Misjudged trials", ""]
        for r in sorted(wrong, key=lambda r: (r["case_id"], r["rep"])):
            lines.append(f"- {r['case_id']} rep {r['rep']}: expected {'pass' if r['expected_pass'] else 'fail'}, "
                         f"got {'pass' if r['verdict'] else 'fail'}")

    if results:
        lines += [
            "",
            "## Cost and time",
            "",
            f"- Total: ${sum(costs):.4f} · per trial (both judges): ${statistics.mean(costs):.4f}",
            f"- Wall-clock per trial: median {statistics.median(elapsed):.1f}s, max {max(elapsed):.1f}s",
        ]
    if errors:
        lines += ["", "## Infra errors (not scored)", ""]
        for e in errors:
            lines.append(f"- {e['case_id']} rep {e['rep']}: {e['error_class']}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--cases", help="comma-separated case ids (default: all)")
    parser.add_argument("--workers", type=int, default=4, help="trials run in parallel")
    args = parser.parse_args()

    cases = load_cases(set(args.cases.split(",")) if args.cases else None)
    out_dir = HERE / "runs" / EVAL_RUN_ID
    out_dir.mkdir(parents=True)

    trials = [(case, rep) for case in cases for rep in range(1, args.reps + 1)]
    print(f"Running {len(trials)} trials ({len(cases)} cases × {args.reps} reps) -> {out_dir}")

    results, errors = [], []
    with ThreadPoolExecutor(max_workers=args.workers) as pool, \
            open(out_dir / "results.jsonl", "w") as results_file, open(out_dir / "errors.jsonl", "w") as errors_file:
        for kind, row in pool.map(lambda t: run_trial(*t), trials):
            target, sink = (results, results_file) if kind == "result" else (errors, errors_file)
            target.append(row)
            sink.write(json.dumps(row) + "\n")
            sink.flush()
            mark = "ERR " if kind == "error" else ("ok  " if row.get("correct") in (True, None) else "MISS")
            print(f"  {mark} {row['case_id']} rep {row['rep']}"
                  + (f" -> {'pass' if row['verdict'] else 'fail'}" if kind == "result" else f" ({row['error_class']})"))

    summary = summarize(results, errors, cases, args.reps)
    (out_dir / "summary.md").write_text(summary)
    print("\n" + summary)


if __name__ == "__main__":
    main()
