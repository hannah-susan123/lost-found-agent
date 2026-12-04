"""
Offline checks for verify_ownership (no API key):   python tests/test_verify.py

failure_suite() follows the course pattern (Week 2 07_milestone_agent.failure_suite): every check
prints what the tool returned, and none may crash. The asserts make it a regression test too.
Uses a temporary claims file, so data/claims.json is never touched.
"""
import os, sys, tempfile
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from project import LostFoundDB, phrase_matches, tokenize


def _db():
    return LostFoundDB(claims_path=os.path.join(tempfile.mkdtemp(), "claims.json"))


def check(label, got, ok):
    print(f"  {'OK  ' if ok else 'FAIL'} {label:58} -> {got}")
    assert ok, label


def failure_suite():
    print("--- verify_ownership failure suite (no tool may crash) ---")

    # phrase matching on its own
    t = tokenize("a beach photo on the lock screen")
    check("words in a different order match ('beach lock screen')", phrase_matches("beach lock screen", t),
          phrase_matches("beach lock screen", t) is True)
    t = tokenize("there is a screen protector")
    check("only 1 of 3 words ('screen') -> no match", phrase_matches("beach lock screen", t),
          phrase_matches("beach lock screen", t) is False)
    t = tokenize("a lock screen photo")
    check("2 of 3 words ('lock screen', no 'beach') -> no match", phrase_matches("beach lock screen", t),
          phrase_matches("beach lock screen", t) is False)
    t = tokenize("SCREEN: Beach! (lock)")
    check("case and punctuation ignored", phrase_matches("beach lock screen", t),
          phrase_matches("beach lock screen", t) is True)
    check("stopword-only phrase never matches", phrase_matches("the a of", tokenize("the a of")),
          phrase_matches("the a of", tokenize("the a of")) is False)

    # the tool: the G2 wording now verifies
    db = _db()
    out = db.verify_ownership("F-1002", "It has a cat sticker on the case and a beach photo on the lock screen.")
    check("G2 wording (2 of 3 phrases, reordered) -> verified", out, out.startswith("verified"))

    # threshold still 2
    db = _db()
    out = db.verify_ownership("F-1002", "There is a cat sticker on the back.")
    check("1 of 3 phrases -> not verified (attempt 1)", out,
          out.startswith("not verified") and "attempt 1 of 2" in out)

    # wrong description fails and still locks after 2 tries
    db = _db()
    out1 = db.verify_ownership("F-1004", "a blue credit card and a photo of a cat")
    check("wrong description -> not verified (attempt 1)", out1,
          out1.startswith("not verified") and "attempt 1 of 2" in out1)
    out2 = db.verify_ownership("F-1004", "a red bus ticket and a gym towel")
    check("wrong again -> LOCKED", out2, "LOCKED" in out2 and "F-1004" in db.locked)
    out3 = db.verify_ownership("F-1004", "a red library card and a photo of a dog")
    check("correct details after lock -> still refused", out3,
          out3.startswith("error") and "LOCKED" in out3 and "F-1004" not in db.verified)

    # one wrong word in each phrase -> fails
    db = _db()
    out = db.verify_ownership("F-1004", "a red library ticket and a photo of a cat")
    check("near-miss words ('ticket', 'cat') -> not verified", out, out.startswith("not verified"))

    # bad input still returns an error string
    db = _db()
    for label, args in [("blank description", ("F-1002", "")), ("None description", ("F-1002", None)),
                        ("bad id", ("1002", "cat sticker")), ("too long", ("F-1002", "x " * 400))]:
        out = db.verify_ownership(*args)
        check(label, out, isinstance(out, str) and out.startswith("error"))

    # nothing is revealed
    db = _db()
    out = db.verify_ownership("F-1002", "a pink case")
    check("failure message reveals no hidden detail", out,
          not any(w in out.lower() for w in ("cat", "beach", "cracked")))
    print("--- end suite: ALL PASSED ---\n")


if __name__ == "__main__":
    failure_suite()
