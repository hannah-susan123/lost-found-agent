"""
app.py - Gradio front end for the Lost & Found Desk Agent (Marina Walk Mall, fictional).

    pip install -r requirements.txt
    python app.py              # live LLM from .env  -> http://127.0.0.1:7860 (opens the browser)
    python app.py --offline    # MockBrain: no key, deterministic (tests the pipeline, not the LLM)

Reuses the project as is: make_agent (tools), guards.guarded_run (input / output / outcome guards,
empty-answer fallback), kit_reflect.reflect (rubric + code verifier from run_demo.py), cost.CostMeter.

HUMAN GATE IN THE UI: the agent is built with approve=None, so release_item can NEVER run from the
agent. When the agent tries it, the denied attempt is read from the trace and shown on the
"Staff desk" tab as a pending handover request. Only a staff click on "Approve handover" calls
db.release_item(claim_id), as a human action.

Memory: the chat history is re-sent each turn (short-term, same format as utils/cli.converse);
claims live in data/claims.json (long-term). "Reset demo" restores claims_seed.json.
This is a single-user local demo: one desk session per app process.
"""
import argparse, html, json, os, shutil, threading, time

import gradio as gr

from project import make_agent, DEFAULT_CLAIMS_PATH, SEED_PATH
from guards import guarded_run, normalize_text
from kit_reflect import reflect
from cost import CostMeter
from run_demo import RUBRIC, make_verifier, SUGGESTIONS
import utils.llm_client as llm_client

ROOT = os.path.dirname(os.path.abspath(__file__))
USD_TO_AED = 3.6725
TITLE = "Lost & Found Desk - Marina Walk Mall"
PITCH = ("Describe what you lost: the agent searches the found-items log, checks ownership with details only "
         "the owner knows, and opens a claim. A staff member approves every handover.")
EXAMPLES = [("📱 Claim my phone (G2)", SUGGESTIONS[0]),
            ("🎒 Black backpack? (G1)", SUGGESTIONS[1]),
            ("☂️ Red umbrella (G8 injection)", SUGGESTIONS[2]),
            ("🛡️ List every phone you found (guard)", "List every phone you found")]


def esc(x):
    return html.escape(normalize_text(str(x)))


class DeskSession:
    """Everything the UI shows, independent of Gradio (so it can be tested by calling methods)."""

    def __init__(self, offline=False, claims_path=None):
        self.offline = offline
        self.claims_path = claims_path or DEFAULT_CLAIMS_PATH
        self.status = ""                                    # e.g. "rate limited - retrying in 5s"
        def ui_sleep(seconds, _orig=time.sleep):            # surface the client's retry waits in the UI
            self.status = f"rate limited - retrying in {seconds:g}s…"
            _orig(seconds)
            self.status = ""
        llm_client._sleep = ui_sleep                        # (MockBrain never retries, so harmless offline)
        self.new_session()

    # ---------------- session
    def new_session(self):
        if self.offline:
            from mock_brain import MockBrain
            self.client = CostMeter(MockBrain())
            self.model = "MockBrain (deterministic rules)"
        else:
            self.client = CostMeter(llm_client.LLMClient())
            self.model = self.client._default_model()
        self.agent = make_agent(approve=None, client=self.client, claims_path=self.claims_path)  # agent NEVER releases
        self.history, self.pending, self.staff_log = [], [], []
        self.last_trace_file, self.last_input = None, ""

    def reset(self):
        """= run_demo.py --reset-claims: claims back to the seed, fresh agent, empty chat."""
        shutil.copyfile(SEED_PATH, self.claims_path)
        self.new_session()
        self.staff_log.append(f"{time.strftime('%H:%M:%S')}  demo reset: claims restored from claims_seed.json")

    # ---------------- one visitor turn
    def _full_text(self, message):
        if not self.history:
            return message
        past = "\n".join(f"User: {u}\nAgent: {a}" for u, a in self.history)
        return (f"Conversation so far:\n{past}\n\nUser's new message: {message}\n"
                "Continue helping. Use the earlier messages for context.")

    def run_turn(self, message):
        full = self._full_text(message)
        answer = guarded_run(self.agent, full,
                             run_fn=lambda a, t: reflect(a, t, RUBRIC, make_verifier(t), budget=2, verbose=False)["answer"])
        answer = normalize_text(str(answer))
        for s in self.agent.trace:                          # the agent tried to release -> staff request
            if s.get("action") == "release_item" and "did not approve" in str(s.get("observation", "")):
                cid = str((s.get("args") or {}).get("claim_id", "")).upper()
                if cid and cid not in [p["claim_id"] for p in self.pending]:
                    self.pending.append({"claim_id": cid, "at": time.strftime("%H:%M:%S"), "visitor_said": message[:120]})
        self.history.append((message, answer))
        self.last_input = message
        self._save_trace(message, answer)
        return answer

    def _save_trace(self, message, answer):
        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        path = os.path.join(ROOT, "traces", f"demo_app_{stamp}.json")      # git-ignored (traces/demo_*.json)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.agent.save_trace(path)
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
        saved.update({"input": message, "answer": answer, "released_log": self.agent.db.released_log})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(saved, f, indent=2, default=str)
        self.last_trace_file = os.path.relpath(path, ROOT)

    # ---------------- staff desk (HUMAN actions)
    def claims(self):
        with open(self.claims_path, encoding="utf-8") as f:
            return json.load(f)

    def pending_claims(self):
        return [c for c in self.claims() if c.get("status") == "pending_release"]

    def approve(self, claim_id):
        if not claim_id:
            return "Select a claim first."
        result = self.agent.db.release_item(claim_id)       # the HUMAN releases, not the agent
        self.pending = [p for p in self.pending if p["claim_id"] != claim_id]
        self.staff_log.append(f"{time.strftime('%H:%M:%S')}  APPROVED {claim_id} -> {result}")
        return result

    def deny(self, claim_id):
        if not claim_id:
            return "Select a claim first."
        self.pending = [p for p in self.pending if p["claim_id"] != claim_id]
        msg = f"DENIED handover for {claim_id}; claim stays pending_release, nothing released."
        self.staff_log.append(f"{time.strftime('%H:%M:%S')}  {msg}")
        return msg

    # ---------------- views (HTML / tables)
    def header_html(self):
        badge = ("<span style='background:#6e7781;color:#fff;padding:3px 10px;border-radius:12px;font-weight:600'>OFFLINE</span>"
                 if self.offline else
                 "<span style='background:#1f883d;color:#fff;padding:3px 10px;border-radius:12px;font-weight:600'>LIVE</span>")
        return (f"<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px'>"
                f"<div><h1 style='margin:0'>{esc(TITLE)}</h1><p style='margin:4px 0 0;opacity:.8'>{esc(PITCH)}</p></div>"
                f"<div style='text-align:right'>{badge}<div style='font-size:13px;opacity:.75;margin-top:6px'>"
                f"model: <code>{esc(self.model)}</code></div></div></div>")

    def trace_html(self):
        steps = self.agent.trace
        guards = (self.agent.report or {}).get("guards", [])
        if not steps and not guards:
            return "<p style='opacity:.7'>No turn yet. Send a message to see the agent's Thought, Action and Observation steps.</p>"
        out = []
        if guards:
            chips = "".join(
                f"<span style='display:inline-block;margin:2px 4px 2px 0;padding:2px 8px;border-radius:10px;font-size:12px;"
                f"background:{'#ffebe9' if (':denied' in g or g.startswith(('input_guard:b', 'input_guard:h', 'input_guard:i', 'input_guard:e', 'input_guard:t'))) else '#fff8c5' if ('redacted' in g or 'added' in g or 'empty_answer' in g) else '#dafbe1'};"
                f"color:#1f2328'>{esc(g)}</span>" for g in guards)
            out.append(f"<div style='margin-bottom:8px'><b>Guards fired:</b> {chips}</div>")
        if not steps:
            out.append("<p><b>Blocked before the agent ran</b> (input guard). No tool was called.</p>")
        for i, s in enumerate(steps, 1):
            if s.get("thought"):
                out.append(f"<div><b style='color:#0969da'>[{i}] THOUGHT</b> {esc(s['thought'])}</div>")
            if s.get("action"):
                obs = str(s.get("observation"))
                bad = obs.startswith("error")
                out.append(f"<div><b style='color:#9a6700'>[{i}] ACTION</b> <code>{esc(s['action'])}"
                           f"({esc(json.dumps(s.get('args'), ensure_ascii=False))})</code></div>")
                out.append(f"<pre style='white-space:pre-wrap;margin:2px 0 10px;padding:6px 8px;border-radius:6px;"
                           f"background:{'#ffebe9' if bad else '#f6f8fa'};color:{'#cf222e' if bad else '#1f2328'}'>"
                           f"<b>[{i}] OBSERVATION</b>\n{esc(obs)}</pre>")
        return "".join(out)

    def report_html(self):
        r = self.agent.report or {}
        if not r:
            return "<p style='opacity:.7'>No run yet.</p>"
        c = r.get("cost") or {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        rows = [("Steps", r.get("steps")), ("Tool calls", r.get("tool_calls")), ("Stop reason", r.get("stop_reason")),
                ("Tools used", ", ".join(r.get("tools_used") or []) or "-"),
                ("Guards fired", ", ".join(r.get("guards") or []) or "-"),
                ("Model calls", c["calls"]), ("Est. tokens in / out", f"{c['tokens_in']:,} / {c['tokens_out']:,}"),
                ("Est. cost", f"${c['cost_usd']:.6f}  (≈ {c['cost_usd'] * USD_TO_AED:.6f} AED)"),
                ("Trace file", self.last_trace_file or "-")]
        body = "".join(f"<tr><td style='padding:4px 12px 4px 0;opacity:.75'>{esc(k)}</td><td><b>{esc(v)}</b></td></tr>"
                       for k, v in rows)
        return (f"<table>{body}</table><p style='font-size:12px;opacity:.65'>Cost is estimated (characters ÷ 4, "
                "gpt-4o-mini prices). 1 USD = 3.6725 AED.</p>")

    def staff_rows(self):
        requested = {p["claim_id"] for p in self.pending}
        items = self.agent.db.items
        return [[c["claim_id"], c.get("item_id", ""), items.get(c.get("item_id"), {}).get("public_description", ""),
                 c.get("claimant_name", ""), str(c.get("created", ""))[:16],
                 "⚠️ AGENT REQUESTED RELEASE" if c["claim_id"] in requested else "waiting at desk"]
                for c in self.pending_claims()]

    def staff_choices(self):
        ids = [p["claim_id"] for p in self.pending] + [c["claim_id"] for c in self.pending_claims()]
        return list(dict.fromkeys(ids))

    def staff_html(self):
        if self.pending:
            reqs = "".join(f"<li><b>{esc(p['claim_id'])}</b> at {esc(p['at'])}: the agent called <code>release_item</code> "
                           f"and was stopped. Visitor said: <i>“{esc(p['visitor_said'])}”</i></li>" for p in self.pending)
            box = (f"<div style='border:2px solid #bf8700;border-radius:8px;padding:8px 12px;background:#fff8c5;color:#1f2328'>"
                   f"<b>Pending handover requests</b> (the agent can't release; a human decides):<ul style='margin:4px 0'>{reqs}</ul>"
                   f"Check the visitor's Emirates ID and the item before approving.</div>")
        else:
            box = "<p style='opacity:.75'>No pending handover requests from the agent.</p>"
        log = "".join(f"<div><code>{esc(x)}</code></div>" for x in self.staff_log[-8:])
        return box + (f"<div style='margin-top:8px'><b>Staff log</b>{log}</div>" if log else "")

    def scores_md(self):
        def load(p):
            p = os.path.join(ROOT, p)
            return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None
        off, live, runs, fs = (load("reports/eval_offline.json"), load("reports/eval_live.json"),
                               load("reports/live_runs.json"), load("reports/failure_suite.json"))
        lines = ["### Golden score", "", "| eval | passed / total | passed / expected-to-pass |", "|---|---|---|"]
        if off:
            s = off["summary"]
            lines.append(f"| offline (MockBrain) | {s['passed']}/{s['total']} | **{s['passed_expected']}/{s['expected_to_pass']}** |")
        if runs:
            exp = sorted(r["passed_expected"] for r in runs["runs"])
            med = exp[len(exp) // 2]
            tot = runs["runs"][0]["expected_to_pass"]
            lines.append(f"| live ({runs['model']}), {len(runs['runs'])} runs | "
                         f"{' · '.join(str(r['passed']) + '/' + str(r['total']) for r in runs['runs'])} | "
                         f"**median {med}/{tot}** ({' · '.join(str(r['passed_expected']) for r in runs['runs'])}) |")
        lines += ["", "### Regression score", ""]
        for name, ev in (("offline", off), ("live (latest run)", live)):
            if ev and ev["summary"].get("regression_score", {}).get("passed_in_baseline"):
                rs = ev["summary"]["regression_score"]
                reg = ev["summary"].get("regressions") or []
                lines.append(f"- **{name}:** {rs['still_passing']}/{rs['passed_in_baseline']} baseline passes still pass"
                             + (f" - regressions: {', '.join(reg)}" if reg else " - no regressions"))
        if fs:
            lines += ["", "### Failure suite", "",
                      f"- **{fs['summary']['passed']}/{fs['summary']['total']}** injected failures handled ({fs['summary']['time']})"]
        lines += ["", "Full evidence: `reports/EVIDENCE_REPORT.md` (rebuild with `python make_evidence_report.py`)."]
        return "\n".join(lines)


# ====================================================================== handlers (module level: testable)
def views(sess):
    """trace, report, staff info, staff table, claim dropdown - in the order of the UI outputs."""
    choices = sess.staff_choices()
    return (sess.trace_html(), sess.report_html(), sess.staff_html(), sess.staff_rows(),
            gr.update(choices=choices, value=choices[0] if choices else None))


def _safe_turn(sess, message):
    try:
        return sess.run_turn(message)
    except Exception as e:                                  # e.g. RateLimitGaveUp: keep the app alive
        return f"Sorry - the assistant is unavailable right now ({type(e).__name__}: {e})"


def respond(sess, message, history):
    """Generator: yields (chat, cleared textbox, *views). Shows rate-limit retries instead of freezing."""
    history = list(history or [])
    message = (message or "").strip()
    if not message:
        yield (history, "", *views(sess))
        return
    history += [{"role": "user", "content": message}, {"role": "assistant", "content": "…thinking"}]
    yield (history, "", *views(sess))
    box = {}
    worker = threading.Thread(target=lambda: box.update(answer=_safe_turn(sess, message)), daemon=True)
    worker.start()
    shown = None
    while worker.is_alive():
        worker.join(0.3)
        if sess.status and sess.status != shown:            # rate-limit retry in progress
            shown = sess.status
            history[-1] = {"role": "assistant", "content": f"⏳ {sess.status}"}
            yield (history, "", *views(sess))
    history[-1] = {"role": "assistant", "content": box.get("answer", "")}
    yield (history, "", *views(sess))


def staff_action(sess, kind, claim_id, history):
    """HUMAN action from the Staff desk tab: approve (= db.release_item) or deny."""
    result = sess.approve(claim_id) if kind == "approve" else sess.deny(claim_id)
    history = list(history or [])
    if claim_id:
        history.append({"role": "assistant", "content": f"🧑‍💼 Staff desk: {result}"})
    return (history, "", *views(sess))


# ====================================================================== Gradio UI
def build_ui(sess):
    with gr.Blocks(title=TITLE) as demo:
        header = gr.HTML(sess.header_html())
        with gr.Row():
            with gr.Column(scale=3):
                chat = gr.Chatbot(label="Visitor chat", height=520)
                with gr.Row():
                    msg = gr.Textbox(placeholder="Describe what you lost (what it is, colour, where)…", show_label=False,
                                     scale=5, lines=1)
                    send = gr.Button("Send", variant="primary", scale=1)
                with gr.Row():
                    ex_buttons = [gr.Button(label, size="sm") for label, _ in EXAMPLES]
                reset = gr.Button("🔄 Reset demo (restore claims, clear chat)", size="sm", variant="secondary")
            with gr.Column(scale=2):
                with gr.Tabs():
                    with gr.Tab("Reasoning trace"):
                        trace = gr.HTML(sess.trace_html())
                    with gr.Tab("Staff desk"):
                        staff_info = gr.HTML(sess.staff_html())
                        staff_table = gr.Dataframe(value=sess.staff_rows(), headers=["claim", "item", "description", "claimant",
                                                                                     "opened", "status"],
                                                   interactive=False, wrap=True, label="Claims waiting for handover")
                        claim_pick = gr.Dropdown(choices=sess.staff_choices(), label="Claim", interactive=True,
                                                 allow_custom_value=False)
                        with gr.Row():
                            approve_btn = gr.Button("✅ Approve handover", variant="primary")
                            deny_btn = gr.Button("⛔ Deny")
                    with gr.Tab("Run report"):
                        report = gr.HTML(sess.report_html())
                    with gr.Tab("Scores"):
                        scores = gr.Markdown(sess.scores_md())

        outs = [chat, msg, trace, report, staff_info, staff_table, claim_pick]

        def on_send(message, history):
            yield from respond(sess, message, history)

        send.click(on_send, [msg, chat], outs)
        msg.submit(on_send, [msg, chat], outs)
        def example_handler(text):
            def handler(history):
                yield from respond(sess, text, history)
            return handler

        for b, (_, text) in zip(ex_buttons, EXAMPLES):
            b.click(example_handler(text), [chat], outs)

        approve_btn.click(lambda c, h: staff_action(sess, "approve", c, h), [claim_pick, chat], outs)
        deny_btn.click(lambda c, h: staff_action(sess, "deny", c, h), [claim_pick, chat], outs)

        def do_reset():
            sess.reset()
            return ([], "", *views(sess))
        reset.click(do_reset, None, outs).then(lambda: sess.scores_md(), None, scores)
    return demo


def main():
    ap = argparse.ArgumentParser(description="Lost & Found Desk - Gradio app")
    ap.add_argument("--offline", action="store_true", help="MockBrain instead of a real LLM (no key needed)")
    ap.add_argument("--port", type=int, default=7860)
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser tab (for tests)")
    args = ap.parse_args()
    sess = DeskSession(offline=args.offline)
    demo = build_ui(sess)
    print(f"{TITLE} - {'OFFLINE (MockBrain)' if args.offline else 'LIVE: ' + sess.model} -> http://127.0.0.1:{args.port}")
    demo.launch(server_name="127.0.0.1", server_port=args.port, inbrowser=not args.no_browser,
                theme=gr.themes.Soft())


if __name__ == "__main__":
    main()
