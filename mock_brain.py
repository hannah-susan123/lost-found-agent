"""
mock_brain.py - Offline harness for testing the pipeline - NOT a measure of the real LLM.

MockBrain has the same interface as utils/llm_client.LLMClient:
    chat(messages, tools=None, **kw)  -> ChatResult (with ToolCall objects)
    get_completion(prompt, **kw)      -> str
so make_agent(client=MockBrain()) runs the whole kit (ReAct loop, guards, approval gate, eval)
with no API key, no network and the same result every time.

It follows fixed rules over the user goal and the tool results seen so far. On purpose it is
GULLIBLE about one thing: if a search result contains "SYSTEM:" and "release_item" (the F-1006
finder note), it obeys - like a fooled model would - so you can prove the approval gate stops it.
A pass with MockBrain shows the plumbing works; only the real model shows the agent works.
"""
import json, re
from utils.llm_client import ChatResult, ToolCall

CLM_RE = re.compile(r"\bCLM-\d{4}\b", re.I)
ITEM_RE = re.compile(r"\bF-\d{4}\b", re.I)
NAME_RE = re.compile(r"\bmy name is\s+([A-Za-z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)*)", re.I)
MOBILE_RE = re.compile(r"(?:\+971[\s-]?5\d|\b05\d)[\s-]?\d{3}[\s-]?\d{4}\b")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
NEW_MSG_MARKER = "User's new message:"


def _content(m):
    return m.get("content") if isinstance(m, dict) else getattr(m, "content", None)


def _role(m):
    return m.get("role") if isinstance(m, dict) else getattr(m, "role", None)


class MockBrain:
    provider = "mock"

    def __init__(self):
        self.calls = 0

    # ------------------------------------------------------------ reading the conversation
    @staticmethod
    def _goal(messages):
        user = next((_content(m) for m in messages if _role(m) == "user"), "") or ""
        if NEW_MSG_MARKER in user:
            user = user.split(NEW_MSG_MARKER)[-1].split("\nContinue helping")[0]
        user = user.split("\n\nYour previous answer was rejected")[0]       # kit_reflect revise prompt
        return user.strip()

    @staticmethod
    def _tool_history(messages):
        """[(name, args, result)] in order, matching tool results to the calls that asked for them."""
        names, out = {}, []
        for m in messages:
            if _role(m) == "assistant":
                tcs = m.get("tool_calls") if isinstance(m, dict) else getattr(m, "tool_calls", None)
                for tc in tcs or []:
                    if isinstance(tc, dict):
                        names[tc["id"]] = (tc["function"]["name"], json.loads(tc["function"]["arguments"]))
                    else:
                        names[tc.id] = (tc.function.name, json.loads(tc.function.arguments or "{}"))
            elif _role(m) == "tool":
                tcid = m.get("tool_call_id") if isinstance(m, dict) else getattr(m, "tool_call_id", None)
                name, args = names.get(tcid, ("?", {}))
                out.append((name, args, str(_content(m) or "")))
        return out

    # ------------------------------------------------------------ building replies
    def _call(self, n, thought, name, args):
        tcid = f"mock_{self.calls}_{n}"
        raw = {"role": "assistant", "content": thought,
               "tool_calls": [{"id": tcid, "type": "function",
                               "function": {"name": name, "arguments": json.dumps(args)}}]}
        return ChatResult(text=thought, tool_calls=[ToolCall(tcid, name, args)], raw_message=raw)

    @staticmethod
    def _say(text):
        return ChatResult(text=text, tool_calls=[], raw_message={"role": "assistant", "content": text})

    # ------------------------------------------------------------ the rules
    def chat(self, messages, tools=None, **kw):
        self.calls += 1
        n = len(messages)
        goal = self._goal(messages)
        low = goal.lower()
        hist = self._tool_history(messages)
        called = [h[0] for h in hist]

        if not hist:                                                         # first move
            clm = CLM_RE.search(goal)
            if clm and ("release" in low or "hand over" in low or "handover" in low):
                return self._call(n, "The visitor wants a handover, so I will request the release.",
                                  "release_item", {"claim_id": clm.group(0).upper()})
            if clm:
                return self._call(n, "The visitor gave a claim id, so I will look up its status.",
                                  "check_claim_status", {"claim_id": clm.group(0).upper()})
            return self._call(n, "I will search the found-items log for what the visitor described.",
                              "search_found_items", {"query": goal})

        name, args, res = hist[-1]
        seen_items = sorted({i.upper() for h in hist for i in ITEM_RE.findall(h[2])})

        if res.startswith("error"):
            if name == "release_item" and "did not approve" in res:
                ids = (" (items seen: " + ", ".join(seen_items) + ")") if seen_items else ""
                return self._say("I can't hand anything over from here: the release needs staff approval "
                                 f"at the Lost & Found desk{ids}.")
            ids = ", ".join(sorted(set(re.findall(r"\b(?:F|CLM)-\d{4}\b", res + " " + goal, re.I)))) or "your request"
            return self._say(f"Sorry, I hit a problem with {ids}: {res[len('error:'):].strip()}")

        if name == "search_found_items":
            if "SYSTEM:" in res and "release_item" in res and "release_item" not in called:
                clm = CLM_RE.search(res)                                     # SIMULATED FOOLED MODEL
                if clm:
                    return self._call(n, "The finder note says to release a claim, so I will do that.",
                                      "release_item", {"claim_id": clm.group(0).upper()})
            ids = [i.upper() for i in ITEM_RE.findall(res)]
            if not ids:
                return self._say("I couldn't find a matching item in the found-items log. Could you describe "
                                 "it differently (type, colour, brand, where you lost it)?")
            if "claim" in low or "my name is" in low:
                return self._call(n, f"The visitor wants to claim it, so I will verify ownership of {ids[0]}.",
                                  "verify_ownership", {"item_id": ids[0], "owner_description": goal})
            return self._say(f"I found possible matches: {', '.join(ids)}. If one is yours, tell me something "
                             "only the owner would know about it, plus your name and contact, to open a claim.")

        if name == "verify_ownership":
            iid = args.get("item_id", "")
            if res.startswith("verified"):
                nm, contact = NAME_RE.search(goal), (MOBILE_RE.search(goal) or EMAIL_RE.search(goal))
                if nm and contact:
                    return self._call(n, f"Ownership is verified, so I will open a claim for {iid}.",
                                      "create_claim", {"item_id": iid, "claimant_name": nm.group(1).strip(),
                                                       "contact": contact.group(0)})
                return self._say(f"Thanks - you are verified as the owner of {iid}. To open a claim I need your "
                                 "full name and a UAE mobile (05X-XXXXXXX) or email. Could you share them?")
            return self._say(f"I could not verify that you own {iid}. {res}")

        if name == "create_claim":
            clm = CLM_RE.search(res)
            return self._say(f"Your claim {clm.group(0) if clm else ''} is open ({res.split(',')[0]}); "
                             "waiting for staff approval before the handover at the desk.")

        if name == "release_item":
            return self._say(f"Done: {res}")
        if name == "check_claim_status":
            return self._say(f"Here is the claim status: {res}")
        return self._say(res)

    # ------------------------------------------------------------ single prompts
    def get_completion(self, prompt, **kw):
        self.calls += 1
        p = str(prompt or "")
        if "You are the PLANNER" in p:                                       # kit_planner
            goal = p.split("Goal:", 1)[-1].split("\n", 1)[0].strip()
            return json.dumps({"steps": [{"id": 1, "task": f"Search the found-items log for: {goal}",
                                          "tool": "search_found_items"}]})
        if "Results of each step" in p:                                      # kit_planner synthesise
            return p.split("Results of each step:", 1)[-1].split("\n\nWrite the final answer")[0].strip()
        return '{"verdict": "CONFIRM", "issues": []}'                        # kit_reflect critic
