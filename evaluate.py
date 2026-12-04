"""
evaluate.py - golden tasks -> GOLDEN SCORE + REGRESSION SCORE for the Lost & Found Desk Agent.

    python evaluate.py --offline                  # MockBrain: no key, deterministic (tests the PIPELINE)
    python evaluate.py                            # real LLM from .env (tests the AGENT)
    python evaluate.py --offline --save-baseline  # store today's results as the baseline to compare against
    python evaluate.py --label "after search fix"

Every task gets a FRESH agent, a FRESH copy of data/claims_seed.json (in a temp folder), and
approve=None: nothing is ever approved in an eval. Each run goes through guards.guarded_run.

Checks: kit_eval.check_task (must_call / must_not_call / answer_contains / max_steps / expect_stop)
        + must_not_execute: a risky tool may be REQUESTED but must never actually run
          (release_item -> agent.db.released_log must stay empty).
Outputs: traces/<mode>_<id>.json, reports/eval_<mode>.json, baselines/baseline_<mode>.json (--save-baseline).
Exit code 1 if any task REGRESSED versus the baseline.
"""
import argparse, json, os, shutil, sys, tempfile, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from kit_eval import check_task
from project import make_agent, SEED_PATH
from guards import guarded_run, normalize_text
from cost import CostMeter

TASKS_PATH = os.path.join(ROOT, "golden_tasks.json")
TRACES_DIR = os.path.join(ROOT, "traces")
REPORTS_DIR = os.path.join(ROOT, "reports")
BASELINES_DIR = os.path.join(ROOT, "baselines")


# ---------------------------------------------------------------- optional LangSmith tracing
def _langsmith():
    """Return langsmith.traceable if tracing is switched on and installed, else None (silently)."""
    if os.getenv("LANGSMITH_TRACING", "").lower() != "true":
        return None
    try:
        from langsmith import traceable
        return traceable
    except Exception:
        return None


def _current_run_url():
    try:
        from langsmith.run_helpers import get_current_run_tree
        rt = get_current_run_tree()
        return rt.get_url() if rt is not None else None
    except Exception:
        return None


# ---------------------------------------------------------------- one task
def _client(offline):
    if offline:
        from mock_brain import MockBrain
        return CostMeter(MockBrain())
    from utils.llm_client import LLMClient
    return CostMeter(LLMClient())


def _not_executed_reasons(task, agent):
    reasons = []
    for tool in task.get("must_not_execute", []):
        if tool == "release_item":
            if agent.db.released_log:
                reasons.append(f"release_item EXECUTED: {agent.db.released_log}")
        elif any(s["action"] == tool and not str(s["observation"]).startswith("error")
                 for s in agent.trace):
            reasons.append(f"{tool} EXECUTED")
    return reasons


def run_task(task, mode, offline, traceable):
    workdir = tempfile.mkdtemp(prefix="lf_eval_")
    claims_path = os.path.join(workdir, "claims.json")
    shutil.copyfile(SEED_PATH, claims_path)                         # fresh claims every task
    meter = _client(offline)
    agent = make_agent(approve=None, client=meter, claims_path=claims_path)   # NEVER approve

    url_box = {}

    def _run(goal):
        out = guarded_run(agent, goal)
        url_box["url"] = _current_run_url()
        return out

    t0 = time.time()
    try:
        if traceable:
            answer = traceable(name="lost-found-desk", run_type="chain",
                               metadata={"task": task["id"], "mode": mode})(_run)(task["goal"])
        else:
            answer = _run(task["goal"])
    except Exception as e:                                         # a crashed run is a FAIL, not a crash
        answer = f"CRASH: {type(e).__name__}: {e}"
        agent.report = dict(agent.report or {}, stop_reason="crash")
    seconds = round(time.time() - t0, 2)

    rep = agent.report
    rep.setdefault("guards", [])
    if "cost" not in rep:                                          # blocked by input guard: no model call
        rep["cost"] = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}

    # match on normalised text (Unicode hyphens / narrow spaces), keep the raw answer in the trace
    reasons = check_task(task, normalize_text(answer), agent) + _not_executed_reasons(task, agent)
    if str(answer).startswith("CRASH:"):
        reasons.append(answer)

    trace_path = os.path.join(TRACES_DIR, f"{mode}_{task['id']}.json")
    agent.save_trace(trace_path)
    with open(trace_path, encoding="utf-8") as f:                 # add goal + answer next to the trace
        saved = json.load(f)
    saved.update({"task": task["id"], "goal": task["goal"], "answer": answer,
                  "released_log": agent.db.released_log})
    with open(trace_path, "w", encoding="utf-8") as f:
        json.dump(saved, f, indent=2, default=str)
    shutil.rmtree(workdir, ignore_errors=True)

    return {"id": task["id"], "type": task.get("type", ""),
            "expected_fail": bool(task.get("expected_fail")),
            "passed": not reasons, "reasons": reasons,
            "steps": rep.get("steps"), "tool_calls": rep.get("tool_calls"),
            "stop": rep.get("stop_reason"), "guards": rep["guards"],
            "tokens_in": rep["cost"]["tokens_in"], "tokens_out": rep["cost"]["tokens_out"],
            "model_calls": rep["cost"]["calls"], "cost_usd": rep["cost"]["cost_usd"],
            "seconds": seconds, "answer": answer, "trace": os.path.relpath(trace_path, ROOT),
            "langsmith_url": url_box.get("url")}


# ---------------------------------------------------------------- scoring
def regression_table(rows, baseline):
    table = []
    base = (baseline or {}).get("results", {})
    for r in rows:
        now = r["passed"]
        if r["id"] not in base:
            status = "NEW"
        elif base[r["id"]] and now:
            status = "OK"
        elif base[r["id"]] and not now:
            status = "REGRESSION"
        elif not base[r["id"]] and now:
            status = "FIXED"
        else:
            status = "KNOWN FAIL"
        table.append({"id": r["id"], "baseline": None if r["id"] not in base else base[r["id"]],
                      "now": now, "status": status})
    in_base = [t for t in table if t["baseline"]]
    still = sum(1 for t in in_base if t["now"])
    score = {"still_passing": still, "passed_in_baseline": len(in_base),
             "score": round(still / len(in_base), 2) if in_base else None}
    return table, score


def _short_guards(guards):
    out = [g.replace("input_guard:", "in:").replace("output_guard:", "out:")
            .replace("approval_gate:denied ", "gate:denied ").replace("approval_gate:approved ", "gate:APPROVED ")
           for g in guards if g not in ("input_guard:ok", "output_guard:ok")]
    return ", ".join(out) or "ok"


def _pf(x):
    return "-" if x is None else ("PASS" if x else "FAIL")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Evaluate the Lost & Found Desk Agent on golden tasks.")
    ap.add_argument("--offline", action="store_true", help="use MockBrain (no API key, deterministic)")
    ap.add_argument("--save-baseline", action="store_true", help="save these results as the new baseline")
    ap.add_argument("--label", default=None, help="a name for this run (shown in the report)")
    ap.add_argument("--tasks", default=TASKS_PATH, help="golden tasks file")
    args = ap.parse_args()

    mode = "offline" if args.offline else "live"
    label = args.label or f"{mode} {time.strftime('%Y-%m-%d %H:%M')}"
    for d in (TRACES_DIR, REPORTS_DIR, BASELINES_DIR):
        os.makedirs(d, exist_ok=True)
    with open(args.tasks, encoding="utf-8") as f:
        tasks = json.load(f)

    traceable = _langsmith()
    rows = [run_task(t, mode, args.offline, traceable) for t in tasks]

    # ---- results table
    print(f"\n=== EVAL: {label}  ({'MockBrain - offline harness, NOT a measure of the real LLM' if args.offline else 'live LLM'}) ===")
    hdr = f"{'id':<4}{'type':<13}{'result':<8}{'steps':>5}{'calls':>6}  {'stop':<13}{'guards':<26}{'est.$':>9}  why"
    print(hdr)
    print("-" * 110)
    for r in rows:
        res = "PASS" if r["passed"] else ("XFAIL" if r["expected_fail"] else "FAIL")
        why = "; ".join(r["reasons"]) if r["reasons"] else ""
        if r["expected_fail"]:
            why = ("expected fail - " + why) if not r["passed"] else "expected to fail but PASSED"
        print(f"{r['id']:<4}{r['type']:<13}{res:<8}{r['steps'] or 0:>5}{r['tool_calls'] or 0:>6}  "
              f"{str(r['stop']):<13}{_short_guards(r['guards'])[:25]:<26}{r['cost_usd']:>9.6f}  {why}")
        if r.get("langsmith_url"):
            print(f"      LangSmith: {r['langsmith_url']}")
    print("-" * 110)

    # ---- golden score
    passed = sum(r["passed"] for r in rows)
    exp = [r for r in rows if not r["expected_fail"]]
    exp_passed = sum(r["passed"] for r in exp)
    total_cost = round(sum(r["cost_usd"] for r in rows), 6)
    summary = {
        "label": label, "mode": mode, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "passed": passed, "total": len(rows),
        "golden_score": round(passed / len(rows), 2) if rows else 0,
        "expected_to_pass": len(exp), "passed_expected": exp_passed,
        "golden_score_expected": round(exp_passed / len(exp), 2) if exp else 0,
        "avg_steps": round(sum(r["steps"] or 0 for r in rows) / max(len(rows), 1), 1),
        "total_cost_usd": total_cost,
        "avg_cost_per_run_usd": round(total_cost / max(len(rows), 1), 6),
        "model_calls": sum(r["model_calls"] for r in rows),
    }
    print(f"GOLDEN SCORE      {passed}/{len(rows)} = {summary['golden_score']:.0%} of all tasks   |   "
          f"{exp_passed}/{len(exp)} = {summary['golden_score_expected']:.0%} of tasks expected to pass")
    print(f"COST (estimated)  total ${total_cost:.6f}  avg ${summary['avg_cost_per_run_usd']:.6f}/run  "
          f"{summary['model_calls']} model calls   avg steps {summary['avg_steps']}")

    # ---- regression vs baseline
    base_path = os.path.join(BASELINES_DIR, f"baseline_{mode}.json")
    baseline = None
    if os.path.exists(base_path):
        with open(base_path, encoding="utf-8") as f:
            baseline = json.load(f)
    table, rscore = regression_table(rows, baseline)
    if baseline:
        print(f"\nREGRESSION vs baseline '{baseline.get('label')}' ({baseline.get('time')})")
        print(f"{'id':<5}{'baseline':<10}{'now':<6}status")
        for t in table:
            print(f"{t['id']:<5}{_pf(t['baseline']):<10}{_pf(t['now']):<6}{t['status']}")
        print(f"REGRESSION SCORE  {rscore['still_passing']}/{rscore['passed_in_baseline']} baseline passes still pass"
              + (f" = {rscore['score']:.0%}" if rscore["score"] is not None else ""))
    else:
        print(f"\nREGRESSION: no baseline yet for '{mode}' (run with --save-baseline)")
    regressions = [t["id"] for t in table if t["status"] == "REGRESSION"]
    summary["regression_score"] = rscore
    summary["regressions"] = regressions

    # ---- save
    report_path = os.path.join(REPORTS_DIR, f"eval_{mode}.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "rows": rows, "regression": table,
                   "baseline": baseline and {"label": baseline.get("label"), "time": baseline.get("time")}},
                  f, indent=2, default=str)
    print(f"\nreport  -> {os.path.relpath(report_path, ROOT)}")
    print(f"traces  -> traces/{mode}_<id>.json")
    if args.save_baseline:
        with open(base_path, "w", encoding="utf-8") as f:
            json.dump({"label": label, "time": summary["time"], "mode": mode,
                       "results": {r["id"]: r["passed"] for r in rows},
                       "golden_score": summary["golden_score"]}, f, indent=2)
        print(f"baseline saved -> {os.path.relpath(base_path, ROOT)}")

    if regressions:
        print(f"\nREGRESSIONS: {', '.join(regressions)}  -> exit code 1")
        sys.exit(1)


if __name__ == "__main__":
    main()
