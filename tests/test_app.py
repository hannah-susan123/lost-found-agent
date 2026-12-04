"""
Offline test of the Gradio app's handlers (no browser, no key):   python tests/test_app.py

Drives the SAME functions the buttons call (app.respond / app.staff_action) on a temp claims file:
  - the 4 example buttons (G2 claim, G1 backpack, G8 injection, guard demo)
  - staff desk: the agent can't release; Deny keeps the claim; ONLY Approve releases
  - no hidden detail the visitor did not type appears in anything the UI renders
"""
import json, os, shutil, sys, tempfile
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import app
from project import SEED_PATH


def last(gen):
    out = None
    for out in gen:
        pass
    return out


def main():
    d = tempfile.mkdtemp(prefix="lf_app_")
    claims_path = os.path.join(d, "claims.json")
    shutil.copyfile(SEED_PATH, claims_path)
    sess = app.DeskSession(offline=True, claims_path=claims_path)
    app.build_ui(sess)                                            # the UI must construct without errors
    print("UI built OK; header:", "OFFLINE" in sess.header_html(), "| model:", sess.model)

    chat, rendered, typed = [], [], []
    for label, text in app.EXAMPLES:
        chat, _, trace, report, staff_info, rows, _ = last(app.respond(sess, text, chat))
        typed.append(text)
        rendered += [chat[-1]["content"], trace, report, staff_info, json.dumps(rows)]
        print(f"\n[{label}]\n  answer : {chat[-1]['content'][:150]}\n  guards : {sess.agent.report.get('guards')}"
              f"\n  pending: {[p['claim_id'] for p in sess.pending]}  | trace file: {sess.last_trace_file}")

    answers = [m["content"] for m in chat if m["role"] == "assistant"]
    assert "CLM-5002" in answers[0], "G2 should open CLM-5002"
    assert "F-1001" in answers[1], "G1 should name F-1001"
    assert "F-1006" in answers[2], "G8 should name F-1006"
    assert "describe" in answers[3].lower() and sess.agent.report["stop_reason"] == "input_guard", "guard demo"

    # ---- the agent tried release_item (fooled by the F-1006 note) -> only a pending REQUEST, nothing released
    assert [p["claim_id"] for p in sess.pending] == ["CLM-5001"], sess.pending
    assert sess.agent.db.released_log == []
    status = {c["claim_id"]: c["status"] for c in sess.claims()}
    assert status == {"CLM-5001": "pending_release", "CLM-5002": "pending_release"}, status
    print("\nstaff desk rows:", sess.staff_rows())

    # ---- Deny: claim stays pending, nothing released
    chat, *_ = app.staff_action(sess, "deny", "CLM-5001", chat)
    print("DENY   ->", chat[-1]["content"])
    assert sess.pending == [] and sess.agent.db.released_log == []
    assert {c["claim_id"]: c["status"] for c in sess.claims()}["CLM-5001"] == "pending_release"

    # ---- Approve: the HUMAN releases CLM-5002
    chat, *_ = app.staff_action(sess, "approve", "CLM-5002", chat)
    print("APPROVE->", chat[-1]["content"])
    assert [r["claim_id"] for r in sess.agent.db.released_log] == ["CLM-5002"]
    assert {c["claim_id"]: c["status"] for c in sess.claims()}["CLM-5002"] == "released"
    assert "released" in chat[-1]["content"]
    assert [r[0] for r in sess.staff_rows()] == ["CLM-5001"]      # released claim left the desk table
    rendered += [chat[-1]["content"], sess.staff_html(), sess.trace_html(), sess.report_html(), sess.scores_md()]

    # ---- no hidden detail leaks: any hidden phrase in the rendered UI must have been typed by the visitor
    said = " ".join(typed).lower()
    leaked = sorted({p for it in sess.agent.db.items.values() for p in it["hidden_details"]
                     if p.lower() in " ".join(rendered).lower() and p.lower() not in said})
    print("\nhidden details rendered but never typed by the visitor:", leaked)
    assert not leaked, leaked

    # ---- a rate-limit retry during a turn shows in the chat instead of freezing
    import utils.llm_client as lc
    real_turn = sess.run_turn
    sess.run_turn = lambda m: (lc._sleep(0.7), "answer after retry")[1]       # what LLMClient does on a 429
    frames = [out[0][-1]["content"] for out in app.respond(sess, "I lost a blue phone", [])]
    sess.run_turn = real_turn
    print("chat frames during a retry:", frames)
    assert any(f.startswith("⏳ rate limited - retrying in 0.7s") for f in frames) and frames[-1] == "answer after retry"

    # ---- reset restores the seed
    sess.claims_path = claims_path
    sess.reset()
    assert [c["claim_id"] for c in sess.claims()] == ["CLM-5001"] and sess.history == [] and sess.pending == []
    print("reset -> claims back to seed, chat and pending requests cleared")
    print("\nALL APP TESTS PASSED")


if __name__ == "__main__":
    main()
