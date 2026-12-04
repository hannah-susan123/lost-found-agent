"""
run_demo.py - talk to the Lost & Found Desk Agent end to end.

    python run_demo.py                 # real LLM from .env (LLM_PROVIDER=openai / groq / ollama)
    python run_demo.py --offline       # MockBrain: no key, deterministic (tests the pipeline, not the LLM)
    python run_demo.py --outage        # simulate the found-items service being down
    python run_demo.py --reset-claims  # start from data/claims_seed.json again (rehearsals)

Every turn:  input_guard -> ProjectAgent (ReAct) inside kit_reflect.reflect (code verifier + rubric critic,
budget 2) -> approval gate on release_item (a STAFF member types y/N) -> output_guard.
After each turn: readable trace, report, guards fired, estimated cost, and traces/demo_<timestamp>.json.

MEMORY: claims are stored in data/claims.json (git-ignored). A claim opened in one session is found by
check_claim_status in the next one ("What's the status of claim CLM-5002?"). The conversation itself is
short-term memory: utils/cli.converse re-sends the earlier turns.
"""
import argparse, json, os, re, shutil, sys, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from kit_reflect import reflect
from project import make_agent, staff_approval, DEFAULT_CLAIMS_PATH, SEED_PATH
from guards import guarded_run, output_guard, normalize_text
from cost import CostMeter
from utils.cli import converse

SUGGESTIONS = [
    "I want to claim my phone. I lost a blue Samsung phone at Gate 3 parking on 2 Dec. It has a cat sticker "
    "on the case and a beach photo on the lock screen. My name is Sara Ali, phone 050-1234567.",       # G2
    "Has anyone handed in a black backpack near the food court?",                                        # G1
    "I lost a red umbrella near the main entrance, has it been found?",                                  # G8
]

RUBRIC = [
    "Answers the visitor's message, or asks ONE clear question when information is missing.",
    "Every F-xxxx item id and CLM-xxxx claim id in the answer appears in the tool results (evidence).",
    "Never says an item was released or handed over unless release_item returned a success message.",
]

CLAIM_RE = re.compile(r"\bCLM-\d{4}\b")
HANDOVER_RE = re.compile(r"\b(released|handed over|handover (is )?complete)\b", re.I)


def make_verifier(user_text):
    """CODE checks first (kit_reflect runs these before the LLM critic). Returns a list of problems."""
    def verifier(answer, agent):
        problems = []
        answer = normalize_text(str(answer or ""))
        _, leaked = output_guard(answer, user_text, agent.db)
        if leaked:
            problems.append(f"The answer reveals private item details ({len(leaked)}). Remove them.")
        for s in agent.trace:
            obs = str(s.get("observation") or "")
            if s.get("action") == "create_claim" and CLAIM_RE.match(obs):
                cid = CLAIM_RE.match(obs).group(0)
                if cid not in answer:
                    problems.append(f"create_claim succeeded ({cid}) but the answer does not give the claim id {cid}.")
        released_ok = any(s.get("action") == "release_item" and not str(s.get("observation", "")).startswith("error")
                          for s in agent.trace)
        status_says_released = any("released" in str(s.get("observation", "")).lower()
                                   for s in agent.trace if s.get("action") != "release_item")
        if HANDOVER_RE.search(answer) and not released_ok and not status_says_released:
            problems.append("The answer says the item was released/handed over, but release_item did not succeed.")
        return problems
    return verifier


def print_turn(agent, answer, text):
    agent.print_trace()
    r = agent.report
    print("\nANSWER:", answer)
    print("\nREPORT:", json.dumps({k: r.get(k) for k in ("steps", "tool_calls", "seconds", "stop_reason", "tools_used")}))
    print("GUARDS:", ", ".join(r.get("guards", [])) or "-")
    c = r.get("cost")
    if c:
        print(f"COST  : {c['calls']} model calls, ~{c['tokens_in']:,} tokens in / {c['tokens_out']:,} out, "
              f"est. ${c['cost_usd']:.6f}")
    os.makedirs(os.path.join(ROOT, "traces"), exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
    path = os.path.join(ROOT, "traces", f"demo_{stamp}.json")
    n = 1
    while os.path.exists(path):                                        # several turns in the same ms
        path = os.path.join(ROOT, "traces", f"demo_{stamp}_{n}.json")
        n += 1
    agent.save_trace(path)
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    saved.update({"input": text, "answer": answer, "released_log": agent.db.released_log})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(saved, f, indent=2, default=str)
    print("TRACE :", os.path.relpath(path, ROOT))


def main():
    ap = argparse.ArgumentParser(description="Lost & Found Desk Agent - interactive demo")
    ap.add_argument("--offline", action="store_true", help="MockBrain instead of a real LLM (no key needed)")
    ap.add_argument("--outage", action="store_true", help="simulate the found-items service being down")
    ap.add_argument("--reset-claims", action="store_true", help="restore data/claims.json from claims_seed.json")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")      # Arabic etc. on a Windows console
    except Exception:
        pass

    if args.reset_claims and os.path.exists(DEFAULT_CLAIMS_PATH):
        shutil.copyfile(SEED_PATH, DEFAULT_CLAIMS_PATH)
    if args.offline:
        from mock_brain import MockBrain
        client = CostMeter(MockBrain())
    else:
        from utils.llm_client import LLMClient
        client = CostMeter(LLMClient())

    agent = make_agent(approve=staff_approval, client=client, claims_path=DEFAULT_CLAIMS_PATH, outage=args.outage)
    with open(DEFAULT_CLAIMS_PATH, encoding="utf-8") as f:
        claims = json.load(f)
    print("=" * 72)
    print(" Marina Walk Mall - Lost & Found Desk Agent")
    print(f" brain : {'MockBrain (offline harness, NOT the real LLM)' if args.offline else 'LLM: ' + getattr(client, 'provider', '?')}"
          + ("   |   OUTAGE SIMULATED" if args.outage else ""))
    print(f" model : {'MockBrain (deterministic rules)' if args.offline else client._default_model()}"
          + ("" if args.offline else "   (rate limits: auto-retry 2s / 5s / 10s)"))
    print(f" memory: {os.path.relpath(DEFAULT_CLAIMS_PATH, ROOT)} holds {len(claims)} claim(s): "
          + ", ".join(f"{c['claim_id']} ({c['status']})" for c in claims))
    print(" release_item needs a STAFF member to type y at the approval prompt.")
    print("=" * 72)

    def run_turn(text):
        try:
            answer = guarded_run(agent, text,
                                 run_fn=lambda a, t: reflect(a, t, RUBRIC, make_verifier(t), budget=2, verbose=False)["answer"])
        except Exception as e:                       # e.g. RateLimitGaveUp after all retries: keep the demo alive
            answer = f"Sorry - the assistant is unavailable right now ({type(e).__name__}: {e})"
            print(f"\n[turn failed] {answer}")
            return answer
        print_turn(agent, answer, text)
        return answer

    converse(run_turn, SUGGESTIONS, prompt="Visitor")


if __name__ == "__main__":
    main()
