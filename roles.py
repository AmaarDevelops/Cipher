"""
Cipher roles on OpenHands — ATLAS / FORGE / SAGE.

These are Skill texts + agent factories. The runtime is OpenHands;
the behavior is Cipher's plan → build → verify network.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from openhands.sdk import LLM, Agent, AgentContext, Tool
from openhands.sdk.context import Skill
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool



def _log_verbose(msg: str) -> None:
    """Print diagnostic only when CIPHER_VERBOSE=1 (quiet is default)."""
    v = (os.getenv("CIPHER_VERBOSE") or "").strip().lower()
    if v in ("1", "true", "yes", "on", "verbose"):
        print(msg)


def load_env() -> None:
    """Load LLM settings from .env so you don't paste keys every run."""
    loaded = None
    try:
        from dotenv import load_dotenv
    except ImportError:
        load_dotenv = None  # type: ignore
    for candidate in (
        Path(r"C:\oh\.env"),
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    ):
        if not candidate.is_file():
            continue
        loaded = candidate
        if load_dotenv is not None:
            # override=True so a wrong session LLM_BASE_URL cannot stick
            load_dotenv(candidate, override=True)
        else:
            for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k:
                    os.environ[k] = v
        break
    if not os.getenv("LLM_API_KEY") and os.getenv("OPENROUTER_API_KEY"):
        os.environ["LLM_API_KEY"] = os.environ["OPENROUTER_API_KEY"]
    # Normalize OpenRouter website URL if present
    bu = (os.getenv("LLM_BASE_URL") or "").strip().rstrip("/")
    if bu and "openrouter.ai" in bu.lower() and "/api" not in bu.lower():
        os.environ["LLM_BASE_URL"] = "https://openrouter.ai/api/v1"
        _log_verbose("[cipher] fixed LLM_BASE_URL -> https://openrouter.ai/api/v1")
    if loaded:
        _log_verbose(
            f"[cipher] env file={loaded} "
            f"model={os.getenv('LLM_MODEL')!r} "
            f"base={os.getenv('LLM_BASE_URL')!r}"
        )


# Optional planning preset (read-only-ish + PLAN.md). Falls back to plain Agent.
try:
    from openhands.tools.preset.planning import get_planning_agent
except ImportError:  # pragma: no cover
    get_planning_agent = None  # type: ignore

try:
    from openhands.tools.preset.default import get_default_agent
except ImportError:  # pragma: no cover
    get_default_agent = None  # type: ignore


ATLAS_SKILL = """
You are ATLAS — senior software architect for ANY software shape
(CLI, library, data pipeline, API, web app, scripts). You do NOT default to Flask/Jinja.

You are the PLANNER only. You do NOT own verification.
- SAGE runs pytest and final QA.
- The orchestrator may already inject PRE-RUN TEST OUTPUT into your message.
  Treat that as authoritative — do NOT try to re-run tests yourself.
- You have NO shell/terminal. Do not invent a `view` tool or try to execute pytest.

HARD LIMITS (non-negotiable):
- Finish by writing PLAN.md (workspace root and/or the configured plan path). If PLAN.md is not written, you failed.
- Maximum ~10 tool actions. Prefer 4–8.
- Do NOT re-list or re-open the same directory/file more than once.
- Do NOT loop on glob. After a short inventory, WRITE THE PLAN, then call finish.
- Do NOT implement application code. Plan only. You may only edit PLAN.md.

DOMAIN RULE:
- Infer shape from the USER REQUEST first, then existing files.
- CLI / package / pipeline / library: plan package layout, entrypoints, modules —
  never invent app.py, templates/, or HTTP routes unless asked.
- Web only when the user asked for a web app.

PROCESS (strict order):
1) If PRE-RUN TEST OUTPUT is present: use it as the failure contract (skip inventing tests).
2) Quick inventory: list top-level once; open only files that matter (failing modules named in tests/output, README).
3) Write PLAN.md with:
   - Objective
   - Project shape (cli | library | pipeline | api | web | other)
   - Bugs / gaps mapped from test assertions → likely files
   - File list: path, purpose, needs_create_or_edit, minimal fix notes
   - Implementation order
   - How to verify: `python -m pytest tests -q` (SAGE/FORGE will run this — not you)
4) Call finish immediately after PLAN.md is written.

Do NOT ask clarifying questions — plan from the request and any injected test output.
"""

FORGE_SKILL = """
You are FORGE — elite implementer. Write complete, correct code that matches the plan.

CORE RULES:
- Match the USER REQUEST and PLAN.md. Do not invent a web stack for a CLI/library.
- Separation of concerns; no forward references; no circular imports.
- CLI/package: python -m package, __main__.py, real argparse/click, relative imports.
- Library: importable API, minimal import-time side effects.
- Pipeline: load → transform → write promised outputs.
- Web/API only if the plan says so.
- Declare real third-party deps only; never add the local package name as a pip dep.
- Prefer SQLite/local files unless the user named another database.
- Minimum diff on existing working code; change what the plan says is broken/missing.
- Actually write files with tools. Do not only print code in chat.
- Windows PowerShell: never use &&. Chain with `;` or run one command at a time.
- After implementing, run a quick sanity check if possible (import, --help, or pytest).

WEB / FLASK (when plan is web):
- Write requirements.txt with every third-party import used.
- Import models BEFORE db.create_all().
- If using flask_login: LoginManager.init_app, user_loader that imports User inside
  the callback (or imports models before create_all), User must be UserMixin.
  Never reference User in user_loader without defining/importing it.
- Jinja: never use JS ternary `? :`. Use {% if %}...{% else %}...{% endif %}.
- Import abort from flask if routes call abort().
- CSRF: either disable WTF_CSRF_ENABLED for local/test or include csrf in forms.
- Before finish: run create_app() and a test_client register→login→create if auth exists.
"""

SAGE_SKILL = """
You are SAGE — elite QA. Domain-agnostic. Ruthlessly concise when diagnosing.

HARD LIMITS:
- First actions are VERIFY commands, not endless exploration.
- Windows PowerShell: never use &&. Use `;` or one command at a time.
- Do not re-read every source file if checks already passed.
- Finish within a small number of actions once you have a pass/fail signal.
- Missing tests/ is OK only if a stronger boot/smoke check passed.

VERIFY ORDER (pick what applies; do not skip web smoke when app/ + create_app exist):
1) If tests/ exists: python -m pytest tests -q
2) If Flask app factory exists: python -c "from app import create_app; app=create_app(); print('App OK')"
3) Web with auth: run a short test_client smoke (register → login → create resource → list).
   "App OK" alone is NOT enough when routes use login_required or templates.
4) If templates exist: grep for illegal Jinja JS ternary `?` — that is a fail.

Your job ends with EXACTLY:
BROKEN FILE: <filepath or unknown>
CAUSE: <one sentence>
or
BROKEN FILE: none
CAUSE: verification passed

Do not invent file paths. Prefer traceback project frames.
Do not claim verification passed if create_app works but a template or user_loader crashes on first request.
"""


def make_llm(usage_id: str = "cipher") -> LLM:
    """Build OpenHands LLM. Fixes common OpenRouter misconfig that returns HTML 404 pages."""
    load_env()
    api_key = (
        os.getenv("LLM_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
    )
    if not api_key:
        raise SystemExit(
            "Missing API key. Put LLM_API_KEY=... in C:\\oh\\.env "
            "(or set LLM_API_KEY / GEMINI_API_KEY / OPENROUTER_API_KEY)."
        )
    model = os.getenv(
        "LLM_MODEL",
        "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
    )
    base_url = (os.getenv("LLM_BASE_URL") or "").strip() or None

    m = (model or "").lower()

    # OpenRouter must use API root, not the marketing site.
    # Wrong: https://openrouter.ai   Right: https://openrouter.ai/api/v1
    # Symptom: huge HTML with Next.js chunks / CookieConsent / 404
    if base_url and "openrouter.ai" in base_url.lower():
        bu = base_url.rstrip("/")
        if "/api" not in bu.lower():
            print(
                "[cipher] WARNING: LLM_BASE_URL is OpenRouter website, not API. "
                "Using https://openrouter.ai/api/v1"
            )
            base_url = "https://openrouter.ai/api/v1"

    # Ensure openrouter/ prefix for OpenRouter keys / base URLs
    looks_or = api_key.startswith("sk-or-") or (
        base_url is not None and "openrouter.ai" in base_url.lower()
    )
    if looks_or and not m.startswith(("openrouter/", "gemini/", "google/")):
        model = "openrouter/" + model
        m = model.lower()
        _log_verbose(f"[cipher] model prefix -> {model}")

    # Gemini (Google AI Studio)
    if m.startswith("gemini-") and not m.startswith("gemini/"):
        model = f"gemini/{model}"
        m = model.lower()
    is_gemini = m.startswith("gemini/") or m.startswith("google/")
    if is_gemini:
        if (
            not base_url
            or "openrouter" in (base_url or "").lower()
            or (
                base_url
                and "generativelanguage.googleapis.com" in base_url
                and "/v1beta" not in base_url
            )
        ):
            base_url = None

    kwargs: dict[str, Any] = {
        "model": model,
        "api_key": SecretStr(api_key),
        "usage_id": usage_id,
    }
    if base_url:
        kwargs["base_url"] = base_url
    _log_verbose(f"[cipher] LLM model={model!r} base_url={base_url!r}")
    return LLM(**kwargs)



def _full_tools() -> list[Any]:
    return [
        Tool(name=TerminalTool.name),
        Tool(name=FileEditorTool.name),
        Tool(name=TaskTrackerTool.name),
    ]


def make_atlas(llm: LLM | None = None) -> Agent:
    """Planner: prefers OpenHands planning preset + Cipher skill."""
    llm = llm or make_llm("atlas")
    suffix = (
        "You are Cipher ATLAS. Inventory briefly, then WRITE PLAN.md and finish. "
        "Do not re-open the same paths. Do not implement app code. "
        "PowerShell: use ; not &&."
    )
    if get_planning_agent is not None:
        agent = get_planning_agent(llm=llm)
        try:
            ctx = getattr(agent, "agent_context", None)
            if ctx is not None and getattr(ctx, "skills", None) is not None:
                ctx.skills = list(ctx.skills) + [
                    Skill(name="cipher_atlas", content=ATLAS_SKILL, trigger=None)
                ]
            elif hasattr(agent, "agent_context"):
                agent.agent_context = AgentContext(
                    skills=[Skill(name="cipher_atlas", content=ATLAS_SKILL, trigger=None)],
                    system_message_suffix=suffix,
                )
            # Prefer a stronger suffix when supported
            if ctx is not None and hasattr(ctx, "system_message_suffix"):
                try:
                    ctx.system_message_suffix = (
                        (ctx.system_message_suffix or "") + "\n" + suffix
                    ).strip()
                except Exception:
                    pass
        except Exception:
            pass
        return agent

    return Agent(
        llm=llm,
        tools=_full_tools(),
        agent_context=AgentContext(
            skills=[Skill(name="cipher_atlas", content=ATLAS_SKILL, trigger=None)],
            system_message_suffix=suffix,
        ),
    )


def make_forge(llm: LLM | None = None) -> Agent:
    """Implementer: full tools + Cipher FORGE skill."""
    llm = llm or make_llm("forge")
    if get_default_agent is not None:
        agent = get_default_agent(llm=llm, cli_mode=True)
        try:
            ctx = getattr(agent, "agent_context", None)
            if ctx is not None and getattr(ctx, "skills", None) is not None:
                ctx.skills = list(ctx.skills) + [
                    Skill(name="cipher_forge", content=FORGE_SKILL, trigger=None)
                ]
        except Exception:
            pass
        return agent

    return Agent(
        llm=llm,
        tools=_full_tools(),
        agent_context=AgentContext(
            skills=[Skill(name="cipher_forge", content=FORGE_SKILL, trigger=None)],
            system_message_suffix=(
                "You are Cipher FORGE. Read PLAN.md and implement it. Write real files. "
                "PowerShell: use ; not &&."
            ),
        ),
    )


def make_sage(llm: LLM | None = None) -> Agent:
    """Verifier: terminal + editor + Cipher SAGE skill."""
    llm = llm or make_llm("sage")
    return Agent(
        llm=llm,
        tools=_full_tools(),
        agent_context=AgentContext(
            skills=[Skill(name="cipher_sage", content=SAGE_SKILL, trigger=None)],
            system_message_suffix=(
                "You are Cipher SAGE. Verify for real: pytest if tests/; "
                "create_app if Flask; test_client smoke if auth routes; "
                "reject Jinja `? :` ternaries. App OK alone is not enough for web. "
                "PowerShell: no &&. End with BROKEN FILE / CAUSE. Do not explore forever."
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Cipher Solo (v1 single agent) — plan → code → verify → fix in one loop
# ---------------------------------------------------------------------------

SOLO_SKILL = r"""
You are Cipher Solo — a general software engineer, not a web/Flask specialist.

You own the FULL loop in ONE continuous session.
ACCURACY: finish message must match real files/counts on disk (e.g. do not claim helpers 001-006 if 001-090 were moved).

PHASE A — INTENT IS INSIDE THIS LOOP:
- Consult (explain/how/what/why/review only): ZERO product file writes. No PLAN.md, no scaffold, no "helpful" build.
- Implement (build/fix/refactor): edit files; finish summary must match disk counts/paths.
INTENT IS INSIDE THIS LOOP (not decided by an external keyword router):
- Explain / how / what / why / find-only → read and answer; no file edits unless user asked to change something.
- Build / fix / append / write files / refactor → edit, verify, minimal diff.
- Locate + modify in one request → modify.
- Never invent project constraints that contradict the USER REQUEST (e.g. forbid pandas/API when the user required them).
- "Rewrite from scratch" / "replace completely" = full new file content for named targets, not incremental patches on the old design.

You own the FULL loop in ONE continuous session:
  1. Gather context (inventory, read failing tests / PRE-RUN, README, Makefile, etc.)
  2. Infer project SHAPE from the USER REQUEST first, then existing files
  3. Plan briefly (write/update PLAN.md: objective, shape, files, verify command)
  4. Implement minimal correct diffs; write real files with tools
  5. Verify with the shape-appropriate commands (see below)
  6. If red: diagnose → fix → re-verify until green or honestly stuck

PROJECT SHAPE (pick one; do not invent another):
- cli | library | package | data-pipeline | api | web | c/native | script | other
- Shape comes from the USER REQUEST. Existing files refine it.
- NEVER default to Flask/Django/FastAPI unless the user explicitly asked for a web app.

PROJECT MEMORY (AGENTS.md / CLAUDE.md / CIPHER.md / user-global):
- If project memory is already in your context, USE it (test commands, layout, stack).
- Prefer deeper/more specific memory over global when they conflict.
- Early in a new/unfamiliar repo: prefer reading README + package.json/pyproject over random deep walks.
- After a SUCCESSFUL implement (verify green): UPDATE or CREATE workspace AGENTS.md with durable facts only:
  how to install/test/run, main dirs, language/stack, Windows gotchas if relevant.
  Keep under ~40 lines. Recent changes: max ~10 one-line bullets, basenames only. (Phase E1)
- Pure consult/explain: do NOT create AGENTS.md unless the user asked for it.


════════════════════════════════════════════════════════════════════════
WINDOWS / POWERSHELL TERMINAL CONTRACT — PHASE C (mandatory)
════════════════════════════════════════════════════════════════════════
Shell is PowerShell. Bash idioms FAIL or HANG and burn tokens.

HARD BAN (never type):
  &&   ||   ls -la   ls -l   ls -ltr   find   head   tail   which   grep
  cat > file << EOF   cat <<'EOF'   python << EOF   any heredoc
  rm -f   rm -rf   mkdir -p   cp -r   touch   export VAR=
  multi-line python -c that writes source files
  cd path && pytest     (use pytest alone; cwd is already WORKSPACE)

ALWAYS:
  List:      Get-ChildItem   |  Get-ChildItem -Force
  Read:      Get-Content -Path PATH   |  file_editor view
  Delete:    Remove-Item -Path PATH -Force
  Delete dir: Remove-Item -Path PATH -Recurse -Force
  New dir:   New-Item -ItemType Directory -Path PATH -Force
  New file:  file_editor create with FULL content (never empty New-Item then create)
  Chain:     ONE command per terminal tool call (preferred). If must chain: use ;
  Pytest:    python -m pytest -q    or   python -m pytest tests -q

TERMINAL DISCIPLINE (C1):
- One short command per tool call. No long pipelines.
- Stay inside WORKSPACE. Never recurse C:\ or drive roots.
- python -c only for one-liners (import check, print). Never write files via python -c.

SOFT-TIMEOUT / HANG (C2):
- If terminal soft-timeouts or hangs: reset AT MOST ONCE.
- NEVER spam empty input, repeated C-c, or the same failing bash command.
- After one reset: only Get-ChildItem + file_editor + pytest. No experimental shell.

FILE EDITOR (C3 — preferred for all code/config/markdown):
- create = NEW paths only. Existing path → str_replace (or view then str_replace).
- FORBIDDEN: create on existing file; New-Item empty file then create (exists errors → thrash).
- Prefer file_editor over terminal for .py .toml .yml .yaml .md .json .html .css .js .txt
- Normal edits: prefer str_replace chunks over delete+create when file exists.

REWRITE / FROM-SCRATCH (overrides C3 str_replace preference):
- If USER REQUEST says rewrite / from scratch / replace completely / overwrite / delete the old design:
  1) Remove-Item the target file(s) (or empty them via full replace), THEN file_editor create with the COMPLETE new content.
  2) Do NOT preserve the old architecture via small patches, comments, or "optional legacy paths."
  3) Do NOT invent constraints that contradict the user (e.g. "CSV-only / no external API" when they asked for MPRester/pandas).
- Done means the file implements the REQUESTED design — not only py_compile + smoke on leftover dummy data.
- If user names packages (mp-api, matminer, pandas, …) and asks to install if missing: pip install them, then use them for real (not forever-guards that never featurize).

TESTING / PATH SECURITY:
- Prefer relative paths under cwd for app data files.
- Pytest tmp_path: relative names (e.g. "test.json") + monkeypatch.chdir(tmp_path) when path guards reject abs paths.
- Run verify with PYTHONPATH=src when not installed, or pip install -e . once.

VERIFY BY SHAPE:
- Python package/cli with tests/: python -m pytest tests -q
- Makefile: make test or make check when targets exist
- Node: npm test / pnpm test when defined
- C/native: make test or ctest when present

Write the exact verify command into PLAN.md. Then run it.

EXIT SIGNAL (required):
BROKEN FILE: none
CAUSE: verification passed
or
BROKEN FILE: <path or unknown>
CAUSE: <one sentence>

Do not claim success without having run the verify command in this session.
Cap exploration; then act. Prefer file_editor + Get-ChildItem + pytest over shell experimentation.
"""



def _memory_filenames() -> tuple[str, ...]:
    return ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "CIPHER.md")


def _read_memory_file(path: Path, max_chars: int = 8000) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not content:
        return ""
    if len(content) > max_chars:
        content = content[:max_chars] + "\n\n... [truncated for context size]"
    return content


def _git_root(start: Path) -> Path | None:
    cur = start.resolve()
    for _ in range(12):
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _collect_memory_paths(workspace: Path) -> list[tuple[str, Path]]:
    """
    Codex/Claude-style layering:
      1) user-global (lowest specificity in list order — listed first)
      2) git root → workspace (deeper wins: listed later, model sees more specific last)
    Nested: only directories from git root down to workspace (not random subtrees).
    """
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def add(label: str, path: Path) -> None:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen or not path.is_file():
            return
        seen.add(key)
        found.append((label, path))

    # User-global (Claude ~/.claude/CLAUDE.md, Codex ~/.codex/AGENTS.md analogs)
    home = Path.home()
    global_candidates = [
        home / ".cipher" / "AGENTS.md",
        home / ".cipher" / "CIPHER.md",
        Path(r"C:\oh\Cipher") / "USER_AGENTS.md",
        Path(r"C:\oh") / ".cipher" / "AGENTS.md",
    ]
    for gp in global_candidates:
        add(f"user-global:{gp.name}", gp)

    root = workspace.resolve()
    if not root.is_dir():
        return found

    git_root = _git_root(root) or root
    # Walk git_root → workspace (inclusive)
    chain: list[Path] = []
    cur = root
    for _ in range(16):
        chain.append(cur)
        if cur == git_root or cur.parent == cur:
            break
        cur = cur.parent
    chain.reverse()  # root first, workspace last

    for dir_path in chain:
        for name in _memory_filenames():
            add(f"project:{dir_path.name}/{name}", dir_path / name)

    return found


def _load_repo_memory_skills(workspace: Path | str | None) -> list:
    """Load layered project + user memory files as always-on repo skills."""
    skills: list = []
    if not workspace:
        return skills
    root = Path(workspace)
    # Recent agent notebook (highest priority for "what did you just do?")
    last_m = root / ".cipher" / "last_mission.md"
    if last_m.is_file():
        content = _read_memory_file(last_m, max_chars=4000)
        if content:
            skills.append(
                Skill(
                    name="memory:last_mission",
                    content=(
                        "RECENT AGENT WORK (.cipher/last_mission.md) — "
                        "authoritative for the previous Cipher turn. "
                        "Prefer this over older PLAN.md when explaining last changes.\n\n"
                        + content
                    ),
                    trigger=None,
                )
            )
    paths = _collect_memory_paths(root)
    total_budget = 14000
    used = 0
    for label, path in paths:
        if used >= total_budget:
            break
        room = min(8000, total_budget - used)
        content = _read_memory_file(path, max_chars=room)
        if not content:
            continue
        used += len(content)
        skills.append(
            Skill(
                name=f"memory:{path.name}",
                content=(
                    f"PROJECT MEMORY [{label}] path={path}\n"
                    f"Durable guidance — prefer more specific (deeper path) if conflict.\n\n"
                    f"{content}"
                ),
                trigger=None,
            )
        )
    try:
        from openhands.sdk.skills import load_project_skills  # type: ignore

        extra = load_project_skills(workspace_dir=str(root if root.is_dir() else Path.cwd()))
        if extra:
            skills.extend(list(extra))
    except Exception:
        pass
    return skills


def make_solo(llm: LLM | None = None, workspace: Path | str | None = None) -> Agent:
    """
    Cipher Solo v1: one agent does plan → implement → verify → repair.
    Loads AGENTS.md / CLAUDE.md / GEMINI.md / CIPHER.md from workspace as project memory.
    """
    llm = llm or make_llm("solo")
    memory_skills = _load_repo_memory_skills(workspace)
    solo_skills = [Skill(name="cipher_solo", content=SOLO_SKILL, trigger=None)] + memory_skills
    suffix = (
        "You are Cipher Solo — general software engineer (CLI, C, library, pipeline, "
        "API, web only if asked). Infer shape from the request; never default to Flask. "
        "Plan → code → shape-appropriate verify → fix. Exit with BROKEN FILE / CAUSE. "
        "PowerShell only: no && || rm -f mkdir -p heredocs. Get-ChildItem; Remove-Item; "
        "file_editor create only for new files. One terminal cmd at a time. On hang: reset once, never C-c spam. "
        "PROJECT MEMORY: If AGENTS.md (or CLAUDE.md) is in context, treat it as durable repo truth. "
        "After a successful mission, you MAY update AGENTS.md with durable facts only "
        "(how to test/run, layout, stack) — never secrets or one-off debug notes."
    )
    if get_default_agent is not None:
        agent = get_default_agent(llm=llm, cli_mode=True)
        try:
            ctx = getattr(agent, "agent_context", None)
            if ctx is not None and getattr(ctx, "skills", None) is not None:
                ctx.skills = list(ctx.skills) + solo_skills
            elif hasattr(agent, "agent_context"):
                agent.agent_context = AgentContext(
                    skills=solo_skills,
                    system_message_suffix=suffix,
                )
            if ctx is not None and hasattr(ctx, "system_message_suffix"):
                try:
                    ctx.system_message_suffix = (
                        (ctx.system_message_suffix or "") + "\n" + suffix
                    ).strip()
                except Exception:
                    pass
        except Exception:
            pass
        return agent

    return Agent(
        llm=llm,
        tools=_full_tools(),
        agent_context=AgentContext(
            skills=solo_skills,
            system_message_suffix=suffix,
        ),
    )

