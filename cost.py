"""
cost.py - CostMeter: wrap ANY client (LLMClient or MockBrain) to estimate tokens and dollars.

    from cost import CostMeter
    meter = CostMeter(LLMClient())
    agent = make_agent(client=meter)
    meter.start_run("G1"); agent.run(goal); print(meter.end_run())
    print(meter.summary())

Tokens are ESTIMATED as characters / 4 (good enough to compare variants, not an invoice):
    in  = messages + tool schemas (chat), or prompt + system message (get_completion)
    out = reply text + tool-call arguments
Price: gpt-4o-mini by default ($0.15 per 1M input, $0.60 per 1M output). Override with env
PRICE_IN_PER_M / PRICE_OUT_PER_M. guarded_run() calls start_run/end_run automatically and puts the
run's numbers in agent.report["cost"].
"""
import json, os

DEFAULT_PRICE_IN_PER_M = 0.15
DEFAULT_PRICE_OUT_PER_M = 0.60


def estimate_tokens(text):
    text = str(text or "")
    return (len(text) + 3) // 4 if text else 0


def _message_text(m):
    """A message may be a dict or an SDK object (the real client's raw_message)."""
    if isinstance(m, dict):
        return json.dumps(m, default=str)
    parts = [str(getattr(m, "content", "") or "")]
    for tc in getattr(m, "tool_calls", None) or []:
        fn = getattr(tc, "function", None)
        if fn is not None:
            parts.append(f"{fn.name} {fn.arguments}")
    return " ".join(parts)


def _price(env, default):
    try:
        return float(os.getenv(env, default))
    except ValueError:
        return default


class CostMeter:
    def __init__(self, client, price_in_per_m=None, price_out_per_m=None):
        self.client = client
        self.price_in = price_in_per_m if price_in_per_m is not None else _price("PRICE_IN_PER_M", DEFAULT_PRICE_IN_PER_M)
        self.price_out = price_out_per_m if price_out_per_m is not None else _price("PRICE_OUT_PER_M", DEFAULT_PRICE_OUT_PER_M)
        self.total = self._blank("total")
        self.runs = []
        self.current = None

    @staticmethod
    def _blank(label):
        return {"label": label, "calls": 0, "tokens_in": 0, "tokens_out": 0}

    # ---------------- runs ----------------
    def start_run(self, label="run"):
        self.current = self._blank(label)
        self.runs.append(self.current)
        return self.current

    def end_run(self):
        """Close the current run and return its numbers (with cost_usd)."""
        run = self.current or self._blank("empty")
        self.current = None
        return self._with_cost(run)

    def _record(self, tin, tout):
        if self.current is None:
            self.start_run("default")
        for bucket in (self.current, self.total):
            bucket["calls"] += 1
            bucket["tokens_in"] += tin
            bucket["tokens_out"] += tout

    # ---------------- money ----------------
    def cost_usd(self, bucket=None):
        b = bucket or self.total
        return round(b["tokens_in"] / 1e6 * self.price_in + b["tokens_out"] / 1e6 * self.price_out, 6)

    def _with_cost(self, bucket):
        return dict(bucket, cost_usd=self.cost_usd(bucket))

    def summary(self):
        return {"price_in_per_m": self.price_in, "price_out_per_m": self.price_out,
                "total": self._with_cost(self.total),
                "runs": [self._with_cost(r) for r in self.runs]}

    # ---------------- pass-through client interface ----------------
    def chat(self, messages, tools=None, **kw):
        tin = sum(estimate_tokens(_message_text(m)) for m in messages)
        tin += estimate_tokens(json.dumps(tools)) if tools else 0
        result = self.client.chat(messages, tools=tools, **kw)
        tout = estimate_tokens(getattr(result, "text", "") or "")
        tout += sum(estimate_tokens(json.dumps(tc.arguments, default=str))
                    for tc in getattr(result, "tool_calls", []) or [])
        self._record(tin, tout)
        return result

    def get_completion(self, prompt, *args, **kw):
        tin = estimate_tokens(prompt) + estimate_tokens(kw.get("system_message"))
        text = self.client.get_completion(prompt, *args, **kw)
        self._record(tin, estimate_tokens(text))
        return text

    def __getattr__(self, name):                       # provider, model helpers, etc.
        if name == "client":                           # not set yet (copy/pickle) - avoid recursion
            raise AttributeError(name)
        return getattr(self.client, name)
