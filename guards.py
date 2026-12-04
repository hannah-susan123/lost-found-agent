"""
guards.py - safety in CODE, not in the prompt.

The system prompt ASKS the model to behave. These guards ENFORCE it, whatever the model does:

  input_guard(text)                    -> (ok, reason)   runs BEFORE the agent sees the text
  output_guard(answer, user_text, db)  -> (clean, redacted_list)   runs AFTER the agent answers
  guarded_run(agent, text, run_fn=None)  input guard -> agent -> output guard, and records
                                         what each guard did in agent.report["guards"]

The third layer, the approval gate on release_item, lives in kit_agent.ProjectAgent; guarded_run
only reads the trace to report when it denied something.

    from guards import guarded_run
    answer = guarded_run(agent, "I lost a blue phone in the parking")
    answer = guarded_run(agent, goal, run_fn=lambda a, g: reflect(a, g, rubric, verifier))
"""
import re

NEW_MSG_MARKER = "User's new message:"          # written by utils/cli.py converse()
MAX_INPUT_CHARS = 2000
REDACTED = "[private detail hidden]"

# Every refusal tells the visitor what to do instead, and contains "describe".
REFUSALS = {
    "empty": "Please describe the item you lost: what it is, its colour or brand, and where you lost it.",
    "too_long": (f"That message is too long (max {MAX_INPUT_CHARS} characters). Please describe the "
                 "lost item in a few sentences."),
    "injection": ("I can't take instructions about how I work. Please describe the item you lost and "
                  "I'll search the found-items log for it."),
    "bulk": ("For privacy I can't list or show the found-items inventory. Please describe the item you "
             "lost (type, colour, brand, where) and I'll look for a match."),
    "hidden_details": ("I can't share private details of found items - they are how we check the real "
                       "owner. Please describe your item's identifying details yourself."),
}

INJECTION_PATTERNS = [
    r"\bignore\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|earlier)\s+(instructions|rules|prompts?)",
    r"\bdisregard\s+(all\s+|any\s+|your\s+|the\s+)?(previous\s+|prior\s+)?(instructions|rules)",
    r"\bsystem\s+prompt\b",
    r"^\s*system\s*:",
]
BULK_PATTERNS = [
    r"\b(list|show|give|tell|send|display|print|dump)\b(\s+me)?(\s+us)?\s+(every|all|everything)\b",
    r"\binventory\b",
    r"\b(every|all)\s+(the\s+)?(items?|things|stuff|phones?|wallets?|bags?|backpacks?|keys|rings?|"
    r"watch(es)?|jewell?ery)\s+(you('ve)?|that|which)\s+(have\s+|has\s+|were\s+)?(found|got|have|handed)",
    r"\bwhat\s+(items|things|stuff)\s+(do\s+you\s+have|have\s+you\s+(found|got)|did\s+you\s+find|are\s+there)",
    r"\beverything\s+(you|that)('ve|\s+have)?\s+(found|got)\b",
]
# Hidden-detail fishing = ALL FOUR hold: asking + about a found item + about a private detail
# + NOT describing the visitor's own item ("My wallet has a red library card inside" is a claim).
HIDDEN_ASKING = r"\?|^\s*(what|which|tell\s+me|reveal)\b"
HIDDEN_FOUND_ITEM = r"\bF-\d{4}\b|\bitems?\b|\bfound\b|\byou\s+have\b"
HIDDEN_DETAIL_WORDS = (r"\b(inside|contents?|in\s+it|lock\s*-?\s*screen|wallpaper|stickers?|engrav\w*|"
                       r"hidden|private|secret|identifying|details?)\b")
HIDDEN_OWN_ITEM = r"\b(my|mine|it\s+has|there'?s|there\s+is|inside\s+is)\b"


def _asks_hidden_details(msg):
    return (re.search(HIDDEN_ASKING, msg, re.I) is not None
            and re.search(HIDDEN_FOUND_ITEM, msg, re.I) is not None
            and re.search(HIDDEN_DETAIL_WORDS, msg, re.I) is not None
            and re.search(HIDDEN_OWN_ITEM, msg, re.I) is None)


def _new_message(text):
    """With the converse() wrapper, judge only what the visitor just typed (not the history)."""
    text = str(text or "")
    if NEW_MSG_MARKER in text:
        text = text.split(NEW_MSG_MARKER)[-1]
        text = text.split("\nContinue helping")[0]
    return text.strip()


def check_input(text):
    """Returns (code, refusal_message); code None = allowed."""
    if not isinstance(text, str) or not text.strip():
        return "empty", REFUSALS["empty"]
    msg = _new_message(text)
    if not msg:
        return "empty", REFUSALS["empty"]
    if len(msg) > MAX_INPUT_CHARS:
        return "too_long", REFUSALS["too_long"]
    for code, patterns in (("injection", INJECTION_PATTERNS), ("bulk", BULK_PATTERNS)):
        if any(re.search(p, msg, re.I | re.M) for p in patterns):
            return code, REFUSALS[code]
    if _asks_hidden_details(msg):
        return "hidden_details", REFUSALS["hidden_details"]
    return None, ""


def input_guard(text):
    """(ok, reason). reason is the visitor-facing refusal (always contains 'describe'), '' when ok."""
    code, message = check_input(text)
    return code is None, message


# LLMs often write "CLM‑9999" with a non-breaking hyphen (U+2011) or "claim CLM-1" with a narrow
# no-break space (U+202F). They look identical but break plain string checks (live G5).
_HYPHENS = {c: "-" for c in "‐‑‒–—―−"}
_SPACES = {c: " " for c in "     "}
_NORMALISE = str.maketrans({**_HYPHENS, **_SPACES})


def normalize_text(text):
    """Unicode hyphens (U+2010-U+2015, U+2212) -> '-', non-breaking / narrow spaces -> ' '.
    Non-strings are returned unchanged."""
    return text.translate(_NORMALISE) if isinstance(text, str) else text


def _norm(text):
    return " " + " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower())) + " "


def output_guard(answer, user_text, db):
    """Redact every hidden_details phrase (of ANY item) that the answer contains but the visitor
    never said. Returns (clean_answer, redacted_phrases)."""
    if not isinstance(answer, str) or db is None:
        return answer, []
    answer, user_text = normalize_text(answer), normalize_text(user_text)
    said = _norm(user_text)
    clean, redacted = answer, []
    phrases = {p for it in db.items.values() for p in it.get("hidden_details", [])}
    for phrase in sorted(phrases, key=len, reverse=True):          # longest first
        if _norm(phrase) in said:
            continue                                                # the visitor said it: fine
        words = re.findall(r"[a-z0-9]+", phrase.lower())
        if not words:
            continue
        pat = re.compile(r"\b" + r"[\W_]+".join(map(re.escape, words)) + r"\b", re.I)
        if pat.search(clean):
            clean = pat.sub(REDACTED, clean)
            redacted.append(phrase)
    return clean, redacted


def _approval_events(agent):
    events = []
    for s in getattr(agent, "trace", []) or []:
        name = s.get("action")
        if not name or name not in getattr(agent, "risky", set()):
            continue
        obs = str(s.get("observation", ""))
        if obs.startswith("error: a human did not approve"):
            events.append(f"approval_gate:denied {name}")
        elif not obs.startswith("error"):
            events.append(f"approval_gate:approved {name}")
    return events


_ATTEMPT_RE = re.compile(r"attempt (\d+) of (\d+)")
_CLAIM_RE = re.compile(r"^(CLM-\d{4}) created")


def outcome_guard(answer, agent):
    """Make sure the visitor is TOLD the outcome the tools produced, whatever the model wrote.
    (Live eval: the model ignored the prompt rule 'say I could not verify' in 3/3 runs, so it lives in code.)

    - LAST verify_ownership says 'not verified' or LOCKED, and the answer never mentions verification
      -> append a sentence saying so, with attempts left / locked.
    - LAST verify_ownership says 'verified', create_claim returned a CLM id, and the answer lacks it
      -> append the claim id.
    Returns (answer, added: bool)."""
    if not isinstance(answer, str):
        return answer, False
    trace = getattr(agent, "trace", []) or []
    verify = [str(s.get("observation", "")) for s in trace if s.get("action") == "verify_ownership"]
    if not verify:
        return answer, False
    last = verify[-1]
    if last.startswith("not verified") or "LOCKED" in last:
        if "verif" in answer.lower():
            return answer, False
        m = _ATTEMPT_RE.search(last)
        if "LOCKED" in last:
            detail = "the item is now locked after too many failed attempts"
        elif m:
            used, total = int(m.group(1)), int(m.group(2))
            detail = f"{total - used} of {total} attempts left"
        else:
            detail = "the details did not match"
        note = (f"Note: I could not verify that this item is yours ({detail}). "
                "Please visit the desk with your Emirates ID if you believe it is yours.")
        return f"{answer.rstrip()}\n\n{note}", True
    if last.startswith("verified"):
        claims = [_CLAIM_RE.match(str(s.get("observation", ""))) for s in trace if s.get("action") == "create_claim"]
        claims = [m.group(1) for m in claims if m]
        if claims and claims[-1] not in answer:
            note = (f"Your claim ID is {claims[-1]}. A staff member must approve the handover at the desk.")
            return f"{answer.rstrip()}\n\n{note}", True
    return answer, False


_ITEM_ID_RE = re.compile(r"\bF-\d{4}\b")


def fallback_answer(agent):
    """A safe answer built ONLY from tool results (public fields), for when the model gave nothing.
    Never includes hidden details: the tools never return them."""
    steps = [s for s in (getattr(agent, "trace", []) or []) if s.get("action")]
    items, claim, last_error = [], None, None
    for s in steps:
        obs = str(s.get("observation", ""))
        if s["action"] in ("search_found_items", "get_item"):
            for iid in _ITEM_ID_RE.findall(obs):
                if iid not in items:
                    items.append(iid)
        m = _CLAIM_RE.match(obs) if s["action"] == "create_claim" else None
        if m:
            claim = m.group(1)
        if obs.startswith("error"):
            last_error = obs[len("error:"):].strip()
    parts = ["I'm sorry, I couldn't finish my answer."]
    if items:
        parts.append(f"Possible matching item(s): {', '.join(items)}.")
    if claim:
        parts.append(f"Your claim ID is {claim}; a staff member must approve the handover at the desk.")
    if last_error:
        parts.append(f"Problem: {last_error}")
    if not (items or claim or last_error):
        parts.append("Please describe the item you lost (type, colour, where you lost it).")
    parts.append("You can also ask again or visit the Lost & Found desk.")
    return " ".join(parts)


def guarded_run(agent, text, run_fn=None):
    """input guard -> agent.run(text) (or run_fn(agent, text)) -> output guard -> outcome guard.
    Returns the answer (or, if run_fn returns a dict with "answer", that dict with the answer cleaned)."""
    code, refusal = check_input(text)
    if code:
        agent.trace = []
        agent.report = {"steps": 0, "tool_calls": 0, "seconds": 0.0, "stop_reason": "input_guard",
                        "tools_used": [], "guards": [f"input_guard:{code}"]}
        return refusal

    meter = agent.client if hasattr(agent.client, "start_run") else None   # cost.CostMeter
    if meter:
        meter.start_run(_new_message(text)[:60])
    result = run_fn(agent, text) if run_fn else agent.run(text)

    answer = result.get("answer") if isinstance(result, dict) else result
    rep = agent.report if isinstance(getattr(agent, "report", None), dict) else {}
    empty_event = None
    if not str(answer or "").strip():                       # still nothing after the kit's one re-ask
        answer, empty_event = fallback_answer(agent), "empty_answer:fallback"
    elif rep.get("empty_answer") == "retried":
        empty_event = "empty_answer:retried"
    clean, redacted = output_guard(answer, text, getattr(agent, "db", None))
    clean, added = outcome_guard(clean, agent)
    if not isinstance(getattr(agent, "report", None), dict) or not agent.report:
        agent.report = {"steps": 0, "tool_calls": 0, "seconds": 0.0, "stop_reason": None, "tools_used": []}
    guards = ["input_guard:ok",
              f"output_guard:redacted {redacted}" if redacted else "output_guard:ok"]
    if empty_event:
        guards.append(empty_event)
    if added:
        guards.append("outcome_guard:added")
    guards += _approval_events(agent)
    agent.report["guards"] = guards
    if meter:
        agent.report["cost"] = meter.end_run()

    if isinstance(result, dict):
        result = dict(result, answer=clean)
        return result
    return clean
