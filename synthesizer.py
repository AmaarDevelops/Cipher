"""
Cipher Synthesizer / Reporter

Owns the human loop. Specialists (ATLAS / FORGE / SAGE) do work;
this module summarizes outcomes, flags risk, and asks permission
before out-of-contract or destructive steps.

Design:
- Zero LLM by default (reliable, free, quota-safe).
- Interactive yes/no via stdin when risk is detected or gates fail.
- Env overrides:
    CIPHER_AUTO_YES=1     → never prompt (CI / non-interactive)
    CIPHER_ASK_ALWAYS=1   → prompt before FORGE even on low risk
    CIPHER_NO_SYNTH=1     → disable synthesizer (legacy silent mode)
    CIPHER_VERBOSE=1      → full OpenHands logs (default: quiet)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# Patterns that mean "stop and ask the user before agents proceed"
_RISKY_REQUEST = re.compile(
    r"\b("
    r"delete\s+all|rm\s+-rf|drop\s+database|drop\s+table|"
    r"force\s+push|git\s+push\s+--force|"
    r"wipe|destroy\s+production|remove\s+all\s+users|"
    r"rewrite\s+everything|replace\s+entire|"
    r"deploy\s+to\s+prod|production\s+deploy|"
    r"disable\s+auth|remove\s+password|hardcode\s+secret"
    r")\b",
    re.IGNORECASE,
)

_OUT_OF_CONTRACT = re.compile(
    r"\b("
    r"add\s+stripe|add\s+twilio|add\s+openai|"
    r"migrate\s+to\s+postgres|switch\s+to\s+react|"
    r"rewrite\s+in\s+rust|microservices"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class PhaseOutcome:
    name: str
    status: str  # ok | fail | skip | repair
    detail: str = ""


@dataclass
class MissionReport:
    workspace: Path
    user_request: str
    phases: list[PhaseOutcome] = field(default_factory=list)
    gates_ok: Optional[bool] = None
    gates_log: str = ""
    final_status: str = "unknown"  # complete | failed | aborted

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.phases.append(PhaseOutcome(name=name, status=status, detail=detail[:500]))


def enabled() -> bool:
    return os.getenv("CIPHER_NO_SYNTH", "").lower() not in ("1", "true", "yes")


def is_verbose() -> bool:
    """True = full OpenHands stream (Claude --verbose style). Default quiet."""
    v = (os.getenv("CIPHER_VERBOSE") or "").strip().lower()
    if v in ("1", "true", "yes", "on", "verbose"):
        return True
    if v in ("0", "false", "no", "off", "quiet"):
        return False
    # CIPHER_QUIET=1 forces quiet even if something else set verbose
    if (os.getenv("CIPHER_QUIET") or "").strip().lower() in ("1", "true", "yes"):
        return False
    return False  # default: quiet (Claude Code style)




def _use_color() -> bool:
    """Color only on interactive TTY; respect NO_COLOR / CIPHER_NO_COLOR."""
    if (os.getenv("NO_COLOR") or "").strip() != "":
        return False
    if (os.getenv("CIPHER_NO_COLOR") or "").strip().lower() in ("1", "true", "yes"):
        return False
    if (os.getenv("CIPHER_COLOR") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        return bool(os.isatty(1))
    except Exception:
        return False


def _use_rich() -> bool:
    """Rich UI when installed, TTY, and not disabled."""
    if not _use_color():
        return False
    if (os.getenv("CIPHER_NO_RICH") or "").strip().lower() in ("1", "true", "yes"):
        return False
    if (os.getenv("CIPHER_RICH") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        import rich  # noqa: F401

        return True
    except ImportError:
        return False


_console = None

# Cipher quiet-UI theme (Rich markup styles)
_CIPHER_THEME = None


def _cipher_theme():
    global _CIPHER_THEME
    if _CIPHER_THEME is not None:
        return _CIPHER_THEME
    try:
        from rich.theme import Theme

        _CIPHER_THEME = Theme(
            {
                "cipher.muted": "dim",
                "cipher.prompt": "bold cyan",
                "cipher.ok": "bold green",
                "cipher.bad": "bold red",
                "cipher.warn": "yellow",
                "cipher.meta": "dim cyan",
                "cipher.label": "dim",
                "cipher.body": "default",
            }
        )
    except Exception:
        _CIPHER_THEME = None
    return _CIPHER_THEME


def _get_console():
    global _console
    if not _use_rich():
        return None
    if _console is None:
        from rich.console import Console

        theme = _cipher_theme()
        _console = Console(
            highlight=False,
            soft_wrap=True,
            theme=theme,
            emoji=False,
        )
    return _console


def _c(code: str, text: str) -> str:
    if not _use_color() or not text:
        return text
    return f"\033[{code}m{text}\033[0m"


def dim(text: str) -> str:
    return _c("2", text)


def bold(text: str) -> str:
    return _c("1", text)


def green(text: str) -> str:
    return _c("32", text)


def red(text: str) -> str:
    return _c("31", text)


def cyan(text: str) -> str:
    return _c("36", text)


def yellow(text: str) -> str:
    return _c("33", text)


_last_progress_msg = ""
_last_progress_t = 0.0

def progress(msg: str) -> None:
    """Quiet status line (+ live stream to phone when CIPHER_PHONE=1)."""
    import time as _time
    global _last_progress_msg, _last_progress_t
    now = _time.time()
    if msg == _last_progress_msg and (now - _last_progress_t) < 2.0:
        return
    _last_progress_msg = msg
    _last_progress_t = now
    console = _get_console()
    if console is not None:
        console.print(f"  [cipher.muted]· {msg}[/cipher.muted]")
    else:
        print(dim(f"  · {msg}"), flush=True)
    # Live phone stream — activity verbs get kind=activity for sticky strip
    try:
        from phone_link import phone_enabled, status as phone_status, activity as phone_activity
        if not phone_enabled():
            return
        low = (msg or "").lower().strip()
        if not low or "=====" in (msg or "") or "agent loop" in low or low.startswith("turn "):
            return
        if "waiting for phone" in low:
            return
        activity_prefixes = (
            "reading ", "editing ", "creating ", "touching ", "listing ",
            "running tests", "running python", "running ", "installing ",
            "writing answer", "compiling", "building ", "git ", "tests:",
            "applying changes", "$ ",
        )
        is_activity = low.startswith(activity_prefixes) or any(
            low.startswith(p) for p in activity_prefixes
        )
        # also match "running foo.py"
        if is_activity:
            phone_activity(msg)
            return
        if any(
            k in low
            for k in (
                "building", "explaining", "working", "testing", "fixing",
                "running checks", "committing", "shipping",
                "workspace →", "agent finished", "busy",
            )
        ):
            phone_status(msg)
    except Exception:
        pass


def activity_label(user_request: str) -> str:
    """Short human label for what Cipher is doing this turn."""
    low = (user_request or "").strip().lower()
    if not low:
        return "working"
    # Questions are never "shipping" even if they mention deploy/push
    if low.startswith(("did ", "do ", "does ", "is ", "are ", "can ", "could ",
                       "what ", "why ", "how ", "when ", "where ", "who ",
                       "tell me", "explain", "describe")):
        if any(k in low for k in ("explain", "how ", "what ", "describe", "tell me")):
            return "explaining"
        return "working"
    rules = [
        (("explain", "what did", "how does", "how do", "what does", "what is",
          "describe", "summarize", "tell me", "in three", "in two short"), "explaining"),
        (("review", "pull request", "security risk", "pr #", "list real risk"), "reviewing"),
        (("refactor", "split", "reorganize"), "refactoring"),
        (("fix", "bug", "broken", "failing", "tests fail"), "fixing"),
        (("comment", "amaar"), "editing"),
        (("build", "from scratch", "implement", "create a"), "building"),
        (("add ", "write ", "append ", "update "), "editing"),
        (("pytest", "run test", "test "), "testing"),
        (("ship this", "ship it", "push to github", "commit and push", "deploy to"), "shipping"),
        (("find", "where", "locate", "search"), "searching"),
    ]
    for keys, label in rules:
        if any(k in low for k in keys):
            return label
    return "working"



def print_answer(text: str) -> None:
    """Readable agent answer: even spacing, wrapped body, optional files + footer."""
    if not (text or "").strip():
        return

    import re as _re
    import textwrap

    WIDTH = 78  # readable column; left pad adds 2 → ~80 total
    raw = text.strip()
    meta: list[tuple[str, str]] = []
    files: list[str] = []

    def _pull(label: str, pattern: str) -> None:
        nonlocal raw
        m = _re.search(pattern, raw, flags=_re.I | _re.M)
        if not m:
            return
        val = (m.group(1) or "").strip()
        if val:
            meta.append((label, val))
        raw = (raw[: m.start()] + raw[m.end() :]).strip()

    for _ in range(4):
        _pull("verify", r"^\s*VERIFY\s*:\s*(.+)$")
        _pull("cause", r"^\s*CAUSE\s*:\s*(.+)$")
        _pull("broken", r"^\s*BROKEN FILE\s*:\s*(.+)$")

    # Trailing one-liners without newline before label
    for label, pat in (
        ("verify", r"(?i)\bVERIFY\s*:\s*(.+)$"),
        ("cause", r"(?i)\bCAUSE\s*:\s*(.+)$"),
        ("broken", r"(?i)\bBROKEN FILE\s*:\s*(.+)$"),
    ):
        m = _re.search(pat, raw)
        if m and label not in {k for k, _ in meta}:
            meta.append((label, m.group(1).strip()))
            raw = (raw[: m.start()] + raw[m.end() :]).strip()

    m_files = _re.search(
        r"(?i)(?:files changed|files touched|changed files|files)\s*:\s*(.+?)(?:\n|$)",
        raw,
    )
    if m_files:
        blob = m_files.group(1).strip()
        for part in _re.split(r"[,;]| and ", blob):
            p = part.strip().strip("`")
            if p and len(p) < 120 and not p.lower().startswith("none"):
                files.append(p)
        raw = (raw[: m_files.start()] + raw[m_files.end() :]).strip()

    seen: set[str] = set()
    meta_u: list[tuple[str, str]] = []
    for k, v in meta:
        if k in seen:
            continue
        seen.add(k)
        meta_u.append((k, v))
    meta = meta_u

    # Normalize lines; collapse 3+ blank → 1
    lines = [ln.rstrip() for ln in raw.splitlines()]
    body_lines: list[str] = []
    blank = 0
    for ln in lines:
        if not ln.strip():
            blank += 1
            if blank <= 1 and body_lines:
                body_lines.append("")
            continue
        blank = 0
        body_lines.append(_re.sub(r"[ \t]{2,}", " ", ln.strip()))

    body = "\n".join(body_lines).strip()

    # Section labels → their own paragraphs
    if body:
        body = _re.sub(
            r"\s+(What I see|What it's missing|Most impactful|"
            r"What:|How built:|How:|Structure:|Usage:|Example:|Why:|"
            r"Files / layout:|Allowed:|Forbidden:)\s*",
            r"\n\n\1 ",
            body,
        )
        body = body.replace(" • ", "\n• ")
        # Numbered list items on their own lines
        body = _re.sub(r"(?:^|\s+)(\d+)\.\s+", r"\n\1. ", body)
        body = body.lstrip("\n")

    # Wall of text (few newlines, long): break into short paragraphs on sentence ends
    if body.count("\n") <= 1 and len(body) > 160:
        parts = _re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", body)
        paras: list[str] = []
        buf = ""
        for sent in parts:
            sent = sent.strip()
            if not sent:
                continue
            if not buf:
                buf = sent
            elif len(buf) + 1 + len(sent) < 220:
                buf = buf + " " + sent
            else:
                paras.append(buf)
                buf = sent
        if buf:
            paras.append(buf)
        body = "\n\n".join(paras)

    wrapped: list[str] = []
    for para in body.split("\n"):
        if not para.strip():
            if wrapped and wrapped[-1] != "":
                wrapped.append("")
            continue
        p = para.strip()
        if p.startswith(("•", "-", "*")):
            wrapped.extend(
                textwrap.wrap(
                    p,
                    width=WIDTH,
                    subsequent_indent="  ",
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                or [p]
            )
        elif _re.match(r"^\d+\.\s", p):
            wrapped.extend(
                textwrap.wrap(
                    p,
                    width=WIDTH,
                    subsequent_indent="   ",
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                or [p]
            )
        else:
            wrapped.extend(
                textwrap.wrap(
                    p,
                    width=WIDTH,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                or [p]
            )
    # Single blank between paragraphs only
    body_out: list[str] = []
    blank = 0
    for ln in wrapped:
        if not ln:
            blank += 1
            if blank <= 1 and body_out:
                body_out.append("")
            continue
        blank = 0
        body_out.append(ln)
    body = "\n".join(body_out).strip()

    def _pad(s: str) -> str:
        return ("  " + s) if s else ""

    console = _get_console()
    if console is not None:
        from rich.padding import Padding
        from rich.text import Text
        from rich.rule import Rule
        from rich.table import Table

        console.print()
        console.print(Rule(style="cipher.muted", characters="─"))
        if body:
            # One blank line above/below body; consistent 2-space indent via Padding
            console.print(Padding(Text(body), (1, 2, 1, 2)))

        if files:
            table = Table(
                show_header=True,
                header_style="cipher.meta",
                box=None,
                padding=(0, 1),
                show_edge=False,
            )
            table.add_column("files", style="cipher.body", no_wrap=False)
            for f in files[:12]:
                table.add_row(f)
            console.print(Padding(table, (0, 2, 1, 2)))

        if meta:
            for k, v in meta:
                if k == "broken" and v.lower() in ("none", "n/a", "-", "n/a."):
                    continue
                if k == "cause" and "consult complete" in v.lower():
                    console.print(
                        Padding(Text.from_markup(f"[cipher.muted]{v}[/cipher.muted]"), (0, 2))
                    )
                    continue
                console.print(
                    Padding(
                        Text.from_markup(
                            f"[cipher.label]{k}:[/cipher.label] [cipher.meta]{v}[/cipher.meta]"
                        ),
                        (0, 2),
                    )
                )
        console.print(Rule(style="cipher.muted", characters="─"))
        console.print()
        return

    print()
    print(dim("  " + ("─" * 40)))
    print()
    if body:
        for ln in body.splitlines():
            print(_pad(ln) if ln else "")
        print()
    if files:
        print(dim("  files"))
        for f in files[:12]:
            print(f"    {f}")
        print()
    if meta:
        for k, v in meta:
            if k == "broken" and v.lower() in ("none", "n/a", "-"):
                continue
            print(dim(f"  {k}: ") + v)
        print()
    print(dim("  " + ("─" * 40)))
    print()


def _auto_yes() -> bool:
    return os.getenv("CIPHER_AUTO_YES", "").lower() in ("1", "true", "yes")


def _ask_always() -> bool:
    return os.getenv("CIPHER_ASK_ALWAYS", "").lower() in ("1", "true", "yes")


def classify_risk(user_request: str) -> list[str]:
    """Return human-readable risk flags for this request (empty = normal)."""
    flags: list[str] = []
    if _RISKY_REQUEST.search(user_request or ""):
        flags.append("Request language looks destructive or irreversible.")
    if _OUT_OF_CONTRACT.search(user_request or ""):
        flags.append("Request may expand scope beyond a minimal in-place fix (new stack/services).")
    return flags


def ask_permission(prompt: str, *, default_no: bool = True) -> bool:
    """Ask the user yes/no. Returns True only on explicit yes."""
    if not enabled():
        return True
    if _auto_yes():
        if is_verbose():
            progress(f"(auto-yes) {prompt}")
        return True
    # Phone owns approvals when supervising remotely
    try:
        from phone_link import phone_enabled, wait_phone_yes_no
        if phone_enabled():
            progress("waiting for phone approval…")
            return wait_phone_yes_no(prompt, default_no=default_no)
    except Exception:
        pass
    if not sys_stdin_interactive():
        if is_verbose():
            progress(f"(non-interactive) {prompt}")
        return True

    suffix = " [y/N] " if default_no else " [Y/n] "
    console = _get_console()
    try:
        def _read_yesno() -> str:
            if console is not None:
                console.print(f"[cipher.prompt]  ?[/cipher.prompt] {prompt}[cipher.muted]{suffix}[/cipher.muted]", end="")
                return input().strip().lower()
            return input(cyan("  ? ") + f"{prompt}{suffix}").strip().lower()

        lock = None
        try:
            import phone_link as _pl
            lock = getattr(_pl, "stdin_lock", None)
        except Exception:
            lock = None
        if lock is not None:
            with lock:
                raw = _read_yesno()
        else:
            raw = _read_yesno()
    except EOFError:
        return not default_no
    if not raw:
        return not default_no
    return raw in ("y", "yes", "1", "true")



def sys_stdin_interactive() -> bool:
    try:
        return bool(os.isatty(0))
    except Exception:
        return False


def mission_open(workspace: Path, user_request: str) -> MissionReport:
    report = MissionReport(workspace=workspace, user_request=user_request)
    if not enabled():
        return report

    req_one = (user_request or "").strip().replace("\n", " ")
    if len(req_one) > 240:
        req_one = req_one[:237] + "..."
    risks = classify_risk(user_request)

    if is_verbose():
        print("\n" + "═" * 72)
        print("CIPHER SYNTHESIZER — mission brief")
        print("═" * 72)
        print(f"Workspace : {workspace}")
        print(f"Request   : {req_one}")
        if risks:
            print("Risk flags:")
            for r in risks:
                print(f"  ⚠  {r}")
        else:
            print("Risk flags: none (normal build/repair)")
        print("Mode: Solo. Synthesizer owns yes/no.")
        print("═" * 72)
    else:
        # Phase B1: > request / status only
        console = _get_console()
        if console is not None:
            console.print()
            console.print(f"[cipher.prompt]  ›[/cipher.prompt] {req_one}")
            for r in risks:
                console.print(f"[yellow]  ! {r}[/yellow]")
            console.print(f"[cipher.muted]  · {activity_label(user_request)}…[/cipher.muted]")
        else:
            print()
            print(bold("  ›") + " " + req_one)
            for r in risks:
                print(yellow("  ! " + r))
            progress(activity_label(user_request) + "…")
    return report


def maybe_approve_start(user_request: str) -> bool:
    """Before agents run: pause if risky or CIPHER_ASK_ALWAYS."""
    if not enabled():
        return True
    risks = classify_risk(user_request)
    if not risks and not _ask_always():
        return True
    if risks:
        print("\nThis request was flagged:")
        for r in risks:
            print(f"  • {r}")
        return ask_permission(
            "Proceed with Cipher on this request?",
            default_no=True,
        )
    return ask_permission("Start Cipher on this request?", default_no=False)


def report_phase(report: MissionReport, name: str, status: str, detail: str = "") -> None:
    report.add(name, status, detail)
    if not enabled():
        return
    icon = {"ok": "✅", "fail": "❌", "skip": "⏭️", "repair": "🔧"}.get(status, "•")
    if is_verbose():
        print(f"\n── synthesizer · phase outcome ──")
        print(f"{icon} {name}: {status.upper()}")
        if detail.strip():
            snippet = detail.strip()
            if len(snippet) > 400:
                snippet = snippet[:400] + "…"
            for line in snippet.splitlines()[:8]:
                print(f"   {line}")
    else:
        # Quiet: only surface failures (Claude doesn't print "Claude: ok")
        if status in ("ok", "skip"):
            return
        label = {
            "SOLO": "Agent",
            "GATES": "Checks",
            "SHIP": "Ship",
            "SOLO_REPAIR": "Repair",
        }.get(name, name)
        short = (detail or "").strip().replace("\n", " ")
        if len(short) > 100:
            short = short[:97] + "…"
        extra = f" — {short}" if short else ""
        print(red(f"  {label.lower()} {status}{extra}"), flush=True)


def maybe_approve_gate_repair(report: MissionReport, gate_log: str) -> bool:
    """Gates failed after FORGE — ask before burning another FORGE repair pass."""
    report.gates_ok = False
    report.gates_log = gate_log
    if not enabled():
        return True
    if is_verbose():
        print("\n── gates failed ──")
        print((gate_log or "")[-1200:])
    else:
        print(red("  checks failed"))
        tail = (gate_log or "").strip().replace("\n", " ")
        if len(tail) > 160:
            tail = tail[:157] + "…"
        if tail:
            print(f"  {tail}")
    return ask_permission("Run one repair pass?", default_no=False)


def maybe_approve_continue_after_fail(report: MissionReport) -> bool:
    """Pipeline about to exit 1 — optional note only (no second repair loop here)."""
    if not enabled():
        return False
    print("\n── synthesizer · mission stopped ──")
    print("Acceptance gates still failing. Cipher will NOT claim COMPLETE.")
    print("Fix the gate output (or re-run with a tighter REPAIR request) when ready.")
    return False



def maybe_approve_ship(report: MissionReport) -> bool:
    """After gates green: ask before git commit / push / gh repo create."""
    if not enabled():
        return False
    if os.getenv("CIPHER_NO_SHIP", "").lower() in ("1", "true", "yes"):
        print("[synthesizer] SHIP skipped (CIPHER_NO_SHIP=1)")
        return False
    if is_verbose():
        print("\n── synthesizer · SHIP phase ──")
        print("Gates passed. Optional: commit + push so GitHub Actions can run.")
    return ask_permission(
        "Commit and push to GitHub?",
        default_no=True,
    )

def mission_close(report: MissionReport, *, success: bool) -> None:
    report.final_status = "complete" if success else "failed"
    if not enabled():
        status = "COMPLETE" if success else "FAILED"
        print(f"\nCIPHER PIPELINE {status}")
        print(f"Workspace: {report.workspace}")
        return

    if not is_verbose():
        if success:
            console = _get_console()
            if console is not None:
                console.print("[cipher.ok]  ✓ done[/cipher.ok]")
            else:
                print(green("  ✓ done"))
        else:
            fails = [p for p in report.phases if p.status == "fail"]
            console = _get_console()
            if console is not None:
                console.print("[cipher.bad]  ✗ failed[/cipher.bad]")
            else:
                print(red("  ✗ failed"))
            for p in fails:
                d = (p.detail or "").replace("\n", " ")[:100]
                print(f"  · {p.name}: {d}")
            print(dim("  · see .cipher/last_solo.log"))
        return

    print("\n" + "═" * 72)
    print("CIPHER MISSION REPORT (synthesizer)")
    print("═" * 72)
    print(f"Workspace : {report.workspace}")
    req_one = (report.user_request or "").strip().replace("\n", " ")
    if len(req_one) > 200:
        req_one = req_one[:197] + "..."
    print(f"Request   : {req_one}")
    print("Phases:")
    if not report.phases:
        print("  (none recorded)")
    for p in report.phases:
        icon = {"ok": "✅", "fail": "❌", "skip": "⏭️", "repair": "🔧"}.get(p.status, "•")
        print(f"  {icon} {p.name}: {p.status}")
    if report.gates_ok is True:
        print("Gates     : PASSED")
    elif report.gates_ok is False:
        print("Gates     : FAILED")
    else:
        print("Gates     : n/a")
    result = "COMPLETE — safe to treat this as a successful mission" if success else "FAILED — do not treat as done"
    print(f"Result    : {'✅' if success else '❌'} {result}")
    print("═" * 72)
    print("Specialists do not own the human loop; synthesizer does.")
    if success:
        print("Next: review the workspace, or send a short REPAIR request if gates failed.")
    else:
        print("Next: fix issues or re-run with a tighter request.")

