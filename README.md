# Cipher

**Cipher** is a software-engineering agent: plan → code → verify → optional ship, with a human-facing synthesizer and optional **phone supervision**.

It runs on [OpenHands](https://github.com/OpenHands/OpenHands). It is **not** a Flask-only or web-only agent — CLI, libraries, pipelines, C, data/ML scripts, and web apps when you ask.

Primary path today: **Cipher Solo** (one agent does the full loop). Multi-agent (ATLAS / FORGE / SAGE) remains available via `--crew`.

---

## Quick start (Windows)

```powershell
# Once: venv + keys
# C:\oh\.venv  → OpenHands + deps
# C:\oh\.env   → LLM_API_KEY, LLM_BASE_URL, LLM_MODEL

# Once: put `cipher` on PATH
powershell -ExecutionPolicy Bypass -File C:\oh\Cipher\install_cipher_path.ps1
# Open a NEW terminal

cd C:\oh\myproject
cipher "Build a tiny Python CLI that counts words. pytest + --help."
```

Interactive session (multi-turn memory in one Conversation):

```powershell
cd C:\oh\myproject
cipher
cipher> explain how the package is laid out
cipher> add a --json flag; keep tests green
cipher> exit
```

Phone supervision (missions from the Android app into the **current folder**):

```powershell
cd C:\oh\myproject
cipher -Phone
```

---

## What a mission does

```
USER REQUEST
    │
    ▼
SYNTHESIZER     brief; yes/no on risky steps (0 LLM)
    │
    ▼
INTENT          consult vs implement (LLM + heuristic fallback)
    │
    ▼
SOLO            plan → edit → verify → fix  (OpenHands tools)
    │
    ▼
GATES           shape-aware checks (0 LLM) — skip on pure consult / docs-only
    │
    ▼
SHIP            optional git commit / push / gh (your yes)
    │
    ▼
MISSION REPORT  honest COMPLETE / fail (not “agent said done”)
```

**COMPLETE** means gates allowed success (or consult/ship-only path completed cleanly) — not that the model printed “done.”

---

## Layout (`C:\oh\Cipher`)

| File | Role |
|------|------|
| `pipeline_solo.py` | Solo runner (default) |
| `pipeline.py` | Multi-agent crew path |
| `roles.py` | Solo + ATLAS/FORGE/SAGE skills, LLM factory |
| `synthesizer.py` | Brief, permissions, phase outcomes (0 LLM) |
| `phone_link.py` | Phone mission queue / notify |
| `server_ctl.py` | Local server start/stop (e.g. Vite) |
| `cipher.ps1` / `cipher.cmd` | CLI entry |
| `install_cipher_path.ps1` | PATH install |
| `AGENT_CONTRACT.md` | Contract template for agents |
| `ACCEPTANCE_GATES.md` | Gate philosophy (historical multi-agent) |
| `llm_smoke.py` | API connectivity check |
| `GROQ_WHISPER_SETUP.md` | Phone STT notes |

Workspace meta (per project):

- `AGENTS.md` — durable project notes + recent agent changes  
- `.cipher/last_solo.log` — full agent log  
- `.cipher/last_mission.md` — newest change bullet  

---

## Requirements

- Python 3.12+ recommended  
- OpenHands SDK in a venv (e.g. `C:\oh\.venv`)  
- LLM via OpenRouter (or compatible): keys in `C:\oh\.env`  
- Windows: PowerShell; agent is instructed for PowerShell (no bash heredocs / `ls -la`)  
- Optional: `gh` auth for ship; Groq key for phone STT/TTS  

Example `.env`:

```env
LLM_API_KEY=...
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_MODEL=openrouter/...
OPENHANDS_SUPPRESS_BANNER=1
# optional intent model if main model is agentic-only on OpenRouter
# CIPHER_INTENT_MODEL=openrouter/...
```

Smoke the LLM:

```powershell
C:\oh\.venv\Scripts\python.exe C:\oh\Cipher\llm_smoke.py
```

---

## Usage

```powershell
cipher "your request"                 # Solo, workspace = cwd
cipher -w C:\oh\other "..."           # explicit workspace
cipher -f PROMPT.txt                  # request from file
cipher -Phone                         # phone link + interactive
cipher --crew "..."                   # multi-agent pipeline
```

### Env knobs

| Variable | Effect |
|----------|--------|
| `CIPHER_AUTO_YES=1` | Never prompt (CI) |
| `CIPHER_ASK_ALWAYS=1` | Prompt before missions |
| `CIPHER_NO_SYNTH=1` | Legacy silent mode |
| `CIPHER_NO_SHIP=1` | Skip commit/push phase |
| `CIPHER_VERBOSE=1` | Full agent logs in terminal |
| `CIPHER_MODE=consult\|implement` | Force mode |
| `CIPHER_NO_INTENT_LLM=1` | Heuristic intent only |
| `CIPHER_FULL_GATES=1` | Always run full pytest suite |

---

## Design principles

1. **Domain-agnostic** — shape from the user request; no default Flask/Django.  
2. **Tests are the contract** — do not weaken tests to go green.  
3. **Minimal diff** — change only what the goal needs.  
4. **Synthesizer owns the human** — agents work; the reporter summarizes and asks yes/no.  
5. **Software reliability** — no silent `except: pass` on core paths; reuse existing modules across phases; entrypoint must run the path you named; outputs must depend on inputs; “files exist” is not done.  
6. **Windows-first terminal contract** — PowerShell idioms in the Solo skill.  

---

## Phone supervision (optional)

1. Run `cipher -Phone` in the project folder on the laptop.  
2. Relay (e.g. Render) + Android app send text/voice missions into that workspace.  
3. Approvals (ship, risky ops) can surface on the phone.  
4. STT/TTS: see `GROQ_WHISPER_SETUP.md`.  

Phone is **remote supervision** of the same Solo agent — not a second product.

---

## Multi-agent (crew)

```powershell
cipher --crew "..." 
# or: python pipeline.py "..." --workspace ...
```

| Agent | Role |
|-------|------|
| ATLAS | Plan only → `PLAN.md` |
| FORGE | Implement |
| SAGE | Verify → `BROKEN FILE` / `CAUSE` |

Gates still block false COMPLETE. Prefer **Solo** for day-to-day; crew for explicit multi-role experiments.

---

## What Cipher is good at

- Greenfield CLIs/packages, refactors, bug hunts, PR risk review  
- Foreign-repo navigation with minimal drive-by edits  
- Interactive multi-turn in one folder  
- Optional ship to GitHub when `gh` is configured  

## What still needs human judgment

- Scientific/ML **correctness** (invariants, data leakage, feature alignment)  
- Production cloud deploy beyond git + Actions scaffolding  
- Specs that only score “file exists” without system-level checks  

---

## License / status

Personal / product prototype built on OpenHands. Freeze and evolve deliberately; treat acceptance gates and reliability rules as part of the product, not optional fluff.

For the older multi-agent-only writeup, see `README_CIPHER.md`.
