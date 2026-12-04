"""
Offline tests for the rate-limit retry in utils/llm_client.py (no network, no key, no real sleeping):
    python tests/test_llm_retry.py
"""
import os, sys, types
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import utils.llm_client as lc


class RateLimitError(Exception):                 # same name/shape as the openai / groq SDK error
    def __init__(self, msg="Error code: 429 - rate_limit_exceeded", retry_after=None):
        super().__init__(msg)
        self.status_code = 429
        self.response = types.SimpleNamespace(headers={"retry-after": str(retry_after)} if retry_after else {})


def fake_client(failures, retry_after=None, other_error=None):
    """An LLMClient whose provider fails `failures` times with 429, then answers."""
    calls = {"n": 0}

    def create(**kw):
        calls["n"] += 1
        if other_error:
            raise other_error
        if calls["n"] <= failures:
            raise RateLimitError(retry_after=retry_after)
        msg = types.SimpleNamespace(content="hello", tool_calls=None)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

    c = object.__new__(lc.LLMClient)              # skip __init__: no SDK, no key
    c.provider = "groq"
    c.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    return c, calls


def run():
    slept = []
    lc._sleep = slept.append                      # record waits instead of sleeping

    c, calls = fake_client(failures=2)
    r = c.chat([{"role": "user", "content": "hi"}])
    print(f"  2x 429 then OK      -> text={r.text!r}, calls={calls['n']}, waits={slept}")
    assert r.text == "hello" and calls["n"] == 3 and slept == [2, 5]

    slept.clear()
    c, calls = fake_client(failures=1, retry_after=7)
    assert c.get_completion("hi") == "hello"
    print(f"  Retry-After: 7      -> waits={slept}  (uses max(schedule, header))")
    assert slept == [7]

    slept.clear()
    c, calls = fake_client(failures=99)
    try:
        c.chat([{"role": "user", "content": "hi"}])
        raise AssertionError("should have given up")
    except lc.RateLimitGaveUp as e:
        print(f"  always 429          -> gave up after waits={slept}: {e}")
        assert slept == [2, 5, 10] and calls["n"] == 4 and "--offline" in str(e)

    slept.clear()
    c, calls = fake_client(failures=99)
    out = c.get_completion("hi")                  # get_completion keeps its contract: prints, returns None
    print(f"  get_completion 429s -> returned {out!r}")
    assert out is None and slept == [2, 5, 10]

    slept.clear()
    c, calls = fake_client(failures=0, other_error=ValueError("bad request"))
    try:
        c.chat([{"role": "user", "content": "hi"}])
        raise AssertionError("non-rate-limit errors must not be retried")
    except ValueError:
        print(f"  other error         -> raised at once, waits={slept}, calls={calls['n']}")
        assert slept == [] and calls["n"] == 1
    lc._sleep = __import__("time").sleep
    print("ALL RETRY TESTS PASSED")


if __name__ == "__main__":
    run()
