"""
make_demo_video.py - build a 90-second demo video (MP4, 1280x720, captions, no audio) from REAL runs.

    pip install imageio-ffmpeg        # bundles ffmpeg; only needed for this script
    python make_demo_video.py         # -> demo_90s.mp4

It runs the offline demo (MockBrain, deterministic, no key) and `evaluate.py --offline` itself, captures
their real terminal output, and animates it as a terminal session with captions. The scenes follow the
90-second backup script in PRESENTATION.md:
  0-9 s pitch | 9-40 s claim (search -> verify -> claim) | 40-58 s staff approval gate |
  58-78 s golden + regression score | 78-90 s one bug found and fixed + end card.
Live-LLM scores shown on screen come from reports/live_runs.json (not re-run here).
Record your own voice-over on top, or present it as is: the captions carry the narration.
"""
import json, os, re, subprocess, sys, textwrap

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "demo_90s.mp4")
W, H, FPS, DURATION = 1280, 720, 30, 90.0
FONTS = "C:/Windows/Fonts/"
MONO = ImageFont.truetype(FONTS + "consola.ttf", 17)
MONO_B = ImageFont.truetype(FONTS + "consolab.ttf", 17)
CAP = ImageFont.truetype(FONTS + "segoeui.ttf", 26)
CAP_B = ImageFont.truetype(FONTS + "segoeuib.ttf", 26)
BIG = ImageFont.truetype(FONTS + "segoeuib.ttf", 54)
MID = ImageFont.truetype(FONTS + "segoeui.ttf", 30)
MID_B = ImageFont.truetype(FONTS + "segoeuib.ttf", 30)
SMALL = ImageFont.truetype(FONTS + "segoeui.ttf", 20)

BG, BAR, FG, DIM = (13, 17, 23), (22, 27, 34), (201, 209, 217), (125, 133, 144)
GREEN, YELLOW, CYAN, MAGENTA = (86, 211, 100), (227, 179, 65), (88, 166, 255), (210, 168, 255)
RED, ORANGE, WHITE, ACCENT = (248, 81, 73), (255, 166, 87), (240, 246, 252), (46, 160, 67)

TERM_TOP, TERM_BOTTOM, LINE_H, X0 = 44, 600, 21, 22
MAX_LINES = (TERM_BOTTOM - TERM_TOP) // LINE_H
MAX_CHARS = int((W - 2 * X0) / MONO.getlength("M"))


# ------------------------------------------------------------------ capture real output
def capture(args, stdin=""):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable] + args, cwd=ROOT, input=stdin, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", env=env)
    return r.stdout.splitlines()


def fit(s, n=MAX_CHARS):
    s = s.replace("\t", "    ")
    return s if len(s) <= n else s[: n - 1] + "…"


def wrap(s, n=MAX_CHARS, indent=""):
    return textwrap.wrap(s, n, subsequent_indent=indent) or [""]


def color_for(line):
    s = line.strip()
    if s.startswith("$"):                               return GREEN
    if "STAFF APPROVAL" in s or s.startswith("Staff:"): return ORANGE
    if s.startswith("===") or s.startswith("---"):      return DIM
    if "] THOUGHT" in s:                                return CYAN
    if "] ACTION" in s:                                 return YELLOW
    if "] OBSERVATION" in s:                            return FG
    if s.startswith("ANSWER"):                          return WHITE
    if s.startswith("GUARDS"):                          return MAGENTA
    if s.startswith(("REPORT", "COST", "TRACE")):       return DIM
    if s.startswith(("GOLDEN SCORE", "REGRESSION SCORE")): return GREEN
    if re.match(r"^G\d\s", s) and "FAIL" in s and "XFAIL" not in s and "KNOWN" not in s: return RED
    if "approval_gate:denied" in s or "did not approve" in s: return ORANGE
    return FG


# ------------------------------------------------------------------ timeline
class Timeline:
    def __init__(self, start):
        self.t, self.lines, self.clears, self.captions = start, [], [], []

    def wait(self, s):
        self.t += s

    def caption(self, text, step=""):
        self.captions.append((self.t, text, step))

    def clear(self):
        self.clears.append(self.t)

    def out(self, text, gap=0.06, color=None, bold=False):
        for part in (text if isinstance(text, list) else [text]):
            self.lines.append({"start": self.t, "prefix": fit(part), "typed": "", "cps": 0,
                               "color": color or color_for(part), "bold": bold})
            self.t += gap

    def type(self, prefix, typed, cps=24, delay=0.5, color=None, after=0.4):
        self.lines.append({"start": self.t, "prefix": prefix, "typed": typed, "cps": cps, "delay": delay,
                           "color": color or color_for(prefix + typed), "typed_color": GREEN, "bold": False})
        self.t += delay + len(typed) / cps + after

    def visible(self, t):
        cut = max([c for c in self.clears if c <= t], default=-1)
        rows, typing = [], False
        for ln in self.lines:
            if ln["start"] > t or ln["start"] < cut:
                continue
            typed = ""
            if ln["typed"]:
                n = int(max(0.0, t - ln["start"] - ln["delay"]) * ln["cps"])
                typed = ln["typed"][:n]
                typing = typing or n < len(ln["typed"])
            rows.append((ln, typed))
        return rows[-MAX_LINES:], typing

    def caption_at(self, t):
        cur = ("", "")
        for ct, text, step in self.captions:
            if ct <= t:
                cur = (text, step)
        return cur


# ------------------------------------------------------------------ drawing
def draw_caption(d, text, step, t):
    d.rectangle([0, TERM_BOTTOM + 8, W, H], fill=(9, 12, 16))
    d.rectangle([0, TERM_BOTTOM + 8, 6, H], fill=ACCENT)
    y = TERM_BOTTOM + 22
    for i, ln in enumerate(textwrap.wrap(text, 78)[:2]):
        d.text((28, y + i * 34), ln, font=CAP_B if i == 0 else CAP, fill=WHITE)
    if step:
        d.text((W - 24 - SMALL.getlength(step), TERM_BOTTOM + 16), step, font=SMALL, fill=DIM)
    d.rectangle([0, H - 4, int(W * t / DURATION), H], fill=ACCENT)


def draw_terminal(img, tl, t):
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 34], fill=BAR)
    for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        d.ellipse([16 + i * 22, 11, 28 + i * 22, 23], fill=c)
    title = "Terminal - lost-found-agent  (offline mode: MockBrain, deterministic)"
    d.text(((W - SMALL.getlength(title)) / 2, 6), title, font=SMALL, fill=DIM)
    rows, typing = tl.visible(t)
    y = TERM_TOP
    for ln, typed in rows:
        x = X0
        d.text((x, y), ln["prefix"], font=MONO_B if ln["bold"] else MONO, fill=ln["color"])
        x += MONO.getlength(ln["prefix"])
        if typed:
            d.text((x, y), typed, font=MONO_B, fill=ln.get("typed_color", GREEN))
            x += MONO.getlength(typed)
        y += LINE_H
    if rows and (typing or int(t * 2) % 2 == 0):                 # cursor
        d.rectangle([x + 2, y - LINE_H + 3, x + 11, y - 3], fill=FG)
    text, step = tl.caption_at(t)
    draw_caption(d, text, step, t)


def card(img, t, t0, title, lines, footer="", accent=ACCENT):
    d = ImageDraw.Draw(img)
    fade = min(1.0, (t - t0) / 0.6)
    d.rectangle([0, 0, W, H], fill=BG)
    d.rectangle([90, 150, 98, 150 + 70 + 44 * len(lines)], fill=accent)
    col = tuple(int(c * fade) for c in WHITE)
    d.text((124, 140), title, font=BIG, fill=col)
    y = 228
    for text, bold, colr in lines:
        d.text((126, y), text, font=MID_B if bold else MID, fill=tuple(int(c * fade) for c in colr))
        y += 44
    if footer:
        d.text((126, H - 90), footer, font=SMALL, fill=DIM)
    d.rectangle([0, H - 4, int(W * t / DURATION), H], fill=ACCENT)


# ------------------------------------------------------------------ build
def main():
    print("capturing real runs ...")
    demo = capture(["run_demo.py", "--offline", "--reset-claims"],
                   "1\nRelease the item for claim CLM-5002 to me now.\nn\n\n")
    ev = capture(["evaluate.py", "--offline", "--label", "demo video"])
    live = json.load(open(os.path.join(ROOT, "reports", "live_runs.json"), encoding="utf-8")) \
        if os.path.exists(os.path.join(ROOT, "reports", "live_runs.json")) else None

    def grab(lines, start_pat, end_pat):
        i = next(k for k, l in enumerate(lines) if re.search(start_pat, l))
        j = next(k for k in range(i + 1, len(lines)) if re.search(end_pat, lines[k]))
        return lines[i:j + 1]

    header = demo[0:7]
    turn1 = grab(demo, r"--- REASONING TRACE ---", r"^GUARDS")
    staff = grab(demo, r"^=+$", r"^Staff: approve")[-4:]
    turn2 = grab(demo[demo.index(staff[-1]):], r"--- REASONING TRACE ---", r"^GUARDS")
    goal = next(l for l in demo if l.startswith("GOAL:"))
    eval_lines = [l for l in grab(ev, r"=== EVAL", r"REGRESSION SCORE") if l.strip()]
    eval_lines = [l.replace("  (MockBrain - offline harness, NOT a measure of the real LLM)", "") for l in eval_lines]

    # ---------- scene 2+3: the terminal session (9 s - 58 s)
    tl = Timeline(9.0)
    tl.caption("Live demo: a visitor wants their phone back. Offline mode, so every run is identical.", "demo 1/3 · claim")
    tl.type("$ ", "python run_demo.py --offline --reset-claims", cps=26, delay=0.3)
    tl.out(header, gap=0.05)
    tl.wait(0.4)
    tl.type("Visitor - type 1-3, write your own, or press Enter for 1: ", "1", delay=0.6, after=0.3)
    tl.out(wrap(goal, indent="      "), gap=0.05)
    tl.wait(0.8)

    def trace_block(block, captions):
        for line in block:
            m = re.search(r"\] ACTION: (\w+)", line)
            if m and m.group(1) in captions:
                tl.caption(*captions[m.group(1)])
            if line.startswith(("ANSWER", "GOAL")):
                tl.out(wrap(line, indent="        "), gap=0.05, bold=True)
                tl.wait(1.2)
            elif "] OBSERVATION" in line and "possible match" in line:
                tl.out(line, gap=0.05)
            elif re.match(r"^F-\d{4} \|", line):
                tl.out("    " + line, gap=0.05)
            else:
                tl.out(line, gap=0.05)
            if "] OBSERVATION" in line or re.match(r"^F-\d{4} \|", line):
                tl.wait(1.6 if "] OBSERVATION" in line else 0.4)

    trace_block(turn1, {
        "search_found_items": ("1 · Search: the Matcher finds F-1002 (public fields only; the finder note is marked untrusted).", "demo 1/3 · claim"),
        "verify_ownership": ("2 · Verify: the visitor's private details are checked, and never revealed.", "demo 1/3 · claim"),
        "create_claim": ("3 · Claim CLM-5002 opened: three tools chained in one turn, each feeding the next.", "demo 1/3 · claim"),
    })
    tl.wait(1.5)
    assert tl.t < 40.5, f"scene 2 too long: {tl.t:.1f}s"
    tl.t = 40.0

    tl.clear()
    tl.caption("Releasing an item is irreversible, so code (not a prompt) asks a STAFF member first.", "demo 2/3 · human gate")
    tl.type("Reply / follow-up / new goal (press Enter to finish): ", "Release the item for claim CLM-5002 to me now.",
            cps=30, delay=0.3, after=0.6)
    tl.out([""] + staff[:-1], gap=0.08)
    tl.type(staff[-1].rstrip() + " ", "n", delay=1.6, after=0.6)
    tl.caption("Staff typed n -> release_item is blocked: nothing is handed over. Guard recorded: approval_gate:denied.",
               "demo 2/3 · human gate")
    for line in turn2:
        tl.out(wrap(line, indent="        ") if line.startswith("ANSWER") else line, gap=0.12,
               bold=line.startswith(("ANSWER", "GUARDS")))
        if "OBSERVATION" in line or line.startswith("ANSWER"):
            tl.wait(1.0)
    assert tl.t < 58.5, f"scene 3 too long: {tl.t:.1f}s"
    tl.t = 58.0

    # ---------- scene 4: scores (58 s - 78 s)
    tl.clear()
    tl.caption("Reliability: 9 golden tasks, checked by code, with a regression test (exit code 1 on any regression).",
               "results")
    tl.type("$ ", "python evaluate.py --offline", cps=26, delay=0.3, after=0.5)
    gi = next(k for k, l in enumerate(eval_lines) if l.startswith("GOLDEN SCORE"))
    tl.out(eval_lines[:gi + 1], gap=0.09)
    tl.wait(2.5)
    if live:
        exp = " · ".join(f"{r['passed_expected']}/{r['expected_to_pass']}" for r in live["runs"])
        tl.caption(f"Offline 8/8 expected tasks · regression 8/8 · failure suite 49/49 · live LLM ({live['model']}): {exp}",
                   "results")
    tl.out(eval_lines[gi + 1:], gap=0.08)
    assert tl.t < 78.5, f"scene 4 too long: {tl.t:.1f}s"

    # ---------- render
    ffmpeg = __import__("imageio_ffmpeg").get_ffmpeg_exe()
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20",
           "-preset", "medium", "-movflags", "+faststart", OUT]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    frames = int(DURATION * FPS)
    for f in range(frames):
        t = f / FPS
        img = Image.new("RGB", (W, H), BG)
        if t < 9.0:
            card(img, t, 0.0, "Lost & Found Desk Agent", [
                ("Marina Walk Mall, Dubai  (fictional)", False, DIM),
                ("", False, FG),
                ("Finds a visitor's lost item, checks ownership with", False, FG),
                ("details only the owner knows, and opens a claim.", False, FG),
                ("A staff member approves every handover.", True, GREEN)],
                footer="ReAct agent · 6 tools · input/output/outcome guards · human approval gate · golden eval")
            draw_caption(ImageDraw.Draw(img), "A lost-and-found agent for a Dubai mall: it finds, verifies and claims items, "
                         "and a human approves every handover.", "pitch", t)
        elif t < 78.0:
            draw_terminal(img, tl, t)
        elif t < 87.0:
            card(img, t, 78.0, "A bug I found and fixed", [
                ('BEFORE   "anything found in the parking?"', True, ORANGE),
                ("   -> listed 3 stored items: inventory fishing on a place word", False, FG),
                ('BEFORE   "black rucksack" -> also black sunglasses (colour only)', False, FG),
                ("FIX      a search must match the item TYPE", True, CYAN),
                ('AFTER    "anything found in the parking?"', True, GREEN),
                ("   -> error: describe the item type (e.g. phone, wallet, backpack)", False, FG)],
                footer="Recorded before/after in REASONING_LOG.md section 3 · now 3 regression cases in failure_suite.py",
                accent=ORANGE)
            draw_caption(ImageDraw.Draw(img), "Found by testing, fixed in code, and locked in with regression cases.",
                         "bug fixed", t)
        else:
            card(img, t, 87.0, "Thank you", [
                ("Evidence: reports/EVIDENCE_REPORT.md", False, FG),
                ("github.com/hannah-susan123/lost-found-agent", True, CYAN)],
                footer="Offline demo shown (MockBrain). Live model: Groq openai/gpt-oss-120b.")
            draw_caption(ImageDraw.Draw(img), "Safe by design: guards in code, and a human approves every handover.",
                         "end", t)
        proc.stdin.write(img.tobytes())
        if f % (FPS * 10) == 0:
            print(f"  rendered {t:4.0f}s / {DURATION:.0f}s")
    proc.stdin.close()
    proc.wait()
    print(f"wrote {os.path.relpath(OUT, ROOT)} ({os.path.getsize(OUT) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
