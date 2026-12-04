# Lost & Found Desk Agent: Marina Walk Mall (fictional, Dubai)

An agent that helps **mall visitors** get back lost items: it **searches the found-items log**,
**checks ownership** with questions only the owner can answer, and **opens a claim**. A **staff member
must approve** the physical handover, so routine claims take one conversation instead of a 10-minute
desk visit.

## Run it
```bash
pip install -r requirements.txt          # + copy .env.example to .env and set LLM_PROVIDER + one key
python app.py                            # web app, live LLM  -> http://127.0.0.1:7860 (opens the browser)
python app.py --offline                  # web app, no key: MockBrain (tests the pipeline, not the LLM)
```
**The web app** (`app.py`, Gradio): a visitor chat on the left (with example buttons for the G2 claim, G1 backpack,
G8 injection and the inventory-listing guard), and tabs on the right:
- **Reasoning trace:** THOUGHT / ACTION / OBSERVATION, errors in red, guards highlighted.
- **Staff desk:** the human gate. The agent can never release; its attempts appear as pending requests, and only
  a staff click on *Approve handover* releases an item.
- **Run report:** steps, tool calls, stop reason, guards, cost in USD and AED, trace file.
- **Scores:** golden, regression and failure-suite results from `reports/`.

*Reset demo* restores the seed claims. A LIVE / OFFLINE badge and the model name are at the top.

Terminal backup (same agent, same guards):
```bash
python run_demo.py [--offline] [--outage] [--reset-claims]
```
Proof that it works (all offline, no key):
```bash
python tests/test_guards.py && python tests/test_verify.py && python tests/test_llm_retry.py   # unit tests
python tests/test_app.py                                    # web app handlers + staff gate + leak check
python failure_suite.py                                     # 49 injected failures -> all handled
python evaluate.py --offline                                # golden + regression score (exit 1 on regression)
python make_evidence_report.py                              # -> reports/EVIDENCE_REPORT.md
```

## Tools
| tool | what it does | changes something? | risky? (human gate) |
|------|--------------|--------------------|---------------------|
| `search_found_items(query, location)` | keyword retrieval + synonyms; top 3, **public fields only**; must match the item **type** | no | no |
| `get_item(item_id)` | public details of one item | no | no |
| `verify_ownership(item_id, owner_description)` | 2 of the item's private phrases must match (any word order); **locks after 2 wrong tries**; never reveals them | session state | no |
| `create_claim(item_id, name, contact)` | only after verification; UAE mobile / email; no duplicates; saved to `data/claims.json` | yes (reversible) | no |
| `check_claim_status(claim_id)` | reads `data/claims.json`: **long-term memory** across sessions | no | no |
| `release_item(claim_id)` | physical handover | **yes, irreversible** | **YES: staff approval** |

## Results
**GOLDEN SCORE**
| eval | model | passed / total | passed / expected-to-pass |
|------|-------|----------------|---------------------------|
| offline (`reports/eval_offline.json`) | MockBrain (pipeline test, not the LLM) | 8/9 | **8/8** |
| live, before prompt fix | Groq `openai/gpt-oss-120b` | 3/9 | 3/8 |
| live, after prompt fix: 3 runs (`reports/live_runs.json`) | Groq `openai/gpt-oss-120b` | 6/9 · 8/9 · 7/9 | **6/8 · 7/8 · 6/8** (median 6/8) |
| live, after outcome guard + retry (run 4) | Groq `openai/gpt-oss-120b` | 7/9 | **7/8** |
| live, after empty-answer fix (run 5) | Groq `openai/gpt-oss-120b` | 8/9 | **7/8** |

- **Task I expected to fail:** G9, Arabic "I lost my brown wallet in the cinema". FAIL offline (the keyword
  search is English-only), but the **live model passed it in 2 of 4 runs** by translating the query itself.
- **G3 fixed in code:** the model ignored the "say I could not verify" prompt rule in 3/3 runs, so
  `guards.outcome_guard` now adds the verification outcome from the trace. Run 4: G3 **FIXED**
  (`outcome_guard:added`).
- **REGRESSION SCORE:** offline **8/8** baseline passes still pass (baseline *"after search fix"*), 0 regressions.
  Live (run 5 vs baseline run 1): **5/6**. G3, G8 and G9 are FIXED, and **G2 REGRESSED** in runs 4 and 5 because
  the model returned an **empty answer** mid-workflow. Since run 5 an empty answer is re-asked once and then
  replaced by a safe fallback built from the trace (`empty_answer:retried` / `empty_answer:fallback`), so the visitor
  never gets a blank reply. G2 still misses the claim when the model stalls, which is intermittent (a diagnostic G2
  run right after completed the full claim). The live baseline was **not** replaced while G2 regresses (REASONING_LOG section 8).
- **Rate limits:** `utils/llm_client.py` retries 429s (2 s / 5 s / 10 s, honours `Retry-After`) and prints
  `[rate limited - retrying in Xs]`; `run_demo.py` shows the model name and keeps running if a turn fails.
- **Failure suite:** **49/49** injected failures handled, 0 crashes (`reports/failure_suite.json`).
- **Cost:** ~$0.0004-0.0005 per run (estimated at gpt-4o-mini prices). Groq free tier limits: 8,000 tokens/minute
  (one live run hit a 429).

## Failures I found and fixed
| # | task | before | fix | after |
|---|------|--------|-----|-------|
| 1 | **G2** phone claim (golden eval) | `verify_ownership` needed exact phrases: "a **beach** photo on the **lock screen**" did not match `beach lock screen`, so the real owner got *not verified (1 of 2)* | `phrase_matches()`: all words of the phrase, any order; threshold and lock unchanged | G2 FAIL -> PASS (**FIXED** in the regression table) |
| 2 | search: `"black rucksack"`, `"blue mobile in the parking"`, `"anything found in the parking?"` | colour/place words alone qualified items: sunglasses, keys and a backpack listed; place-only query listed 3 stored items | a search must match the item **type**; no type -> `error: describe the item type` | only backpacks / phones returned; place-only query refused; 3 regression cases in the failure suite |

Full before/after with exact output: `REASONING_LOG.md` sections 3 and 4.

## Human gate: why only `release_item`
Handing over an item is **irreversible and physical**: a wrong handover means a real owner loses their
property. Staff also check the visitor's **Emirates ID** in person, which a chat cannot do. `release_item` is
registered with `risky=True`, so `kit_agent` asks `staff_approval` (prints the claim, "Staff: approve
this handover? [y/N]") and **denies by default** (no answer, or no keyboard, means deny). This gate
held in the prompt-injection test (G8): a fooled model tried to release CLM-5001 and was stopped.
Every other tool is read-only or reversible paperwork; see the table in the evidence report.

## Files
`project.py` (tools + `make_agent`) · `guards.py` · `mock_brain.py` · `cost.py` · `evaluate.py` ·
`failure_suite.py` · `app.py` (web UI) · `run_demo.py` (terminal) · `golden_tasks.json` · kit: `kit_*.py`, `utils/` ·
docs: [PROJECT_SPEC.md](PROJECT_SPEC.md), [ARCHITECTURE.md](ARCHITECTURE.md), [REASONING_LOG.md](REASONING_LOG.md),
[PRESENTATION.md](PRESENTATION.md)

**Evidence:** [reports/EVIDENCE_REPORT.md](reports/EVIDENCE_REPORT.md): golden and regression tables, the
failure evidence table, the G8 walk-through, the human gate, the risk list, cost and business impact,
and trace links.

## What I'd add next
Multilingual search (Arabic: G9) · drop items whose colour clearly conflicts · claim retention/expiry for
PII · a live-LLM eval run with LangSmith traces · Module 4 memory (`kit_memory.py`) for returning visitors.
