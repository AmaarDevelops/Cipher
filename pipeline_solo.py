"""
Cipher Solo v1 — single-agent pipeline on OpenHands.

  SYNTH → brief + permission on risky requests (0 LLM)
  SOLO  → one agent: plan → code → verify → fix (full tools)
  GATES → deps / boot / smoke (0 LLM) — must pass before COMPLETE
  SHIP  → optional git commit + push / gh (synthesizer yes) so Actions can run
  SYNTH → mission report (never silent COMPLETE)

Usage:

  python pipeline_solo.py "..." --workspace C:\\oh\\project
  CIPHER_REQUEST=... python pipeline_solo.py --workspace C:\\oh\\project

  CIPHER_AUTO_YES=1   → never prompt (CI)
  CIPHER_ASK_ALWAYS=1 → prompt before every mission
  CIPHER_NO_SYNTH=1   → legacy silent mode
  CIPHER_NO_SHIP=1   → skip git commit/push phase
  Gates: auto profile + scoped pytest when finish/product files name a target
  CIPHER_FULL_GATES=1 → always full pytest suite
  CIPHER_VERBOSE=1   → full OpenHands logs (default: quiet)
  CIPHER_MODE=consult|implement → force mission mode
  CIPHER_NO_INTENT_LLM=1 → skip LLM intent (heuristic fallback only)
  CIPHER_INTENT_MODEL=… → model for intent classify (use when main model is agentic-only)
"""

from __future__ import annotations

_MISSION_T0: float | None = None
_LAST_LOCAL_OPS_REPLY: str | None = None  # set when local-ops answered; REPL must not re-send old log

import argparse
import os
import re
import json
import subprocess
import sys
import time
from pathlib import Path

from openhands.sdk import Conversation

from roles import load_env, make_llm, make_solo
from synthesizer import (
    is_verbose,
    maybe_approve_gate_repair,
    maybe_approve_ship,
    maybe_approve_start,
    mission_close,
    mission_open,
    progress,
    report_phase,
    dim,
    bold,
    green,
    red,
    cyan,
    activity_label,
    print_answer,
)




def _looks_like_source_dump(text: str) -> bool:
    """True when extraction grabbed code/log chrome instead of a user answer."""
    if not text or len(text) < 40:
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    codeish = 0
    for ln in lines:
        s = ln.strip()
        low = s.lower()
        if s.startswith(("def ", "class ", "if ", "for ", "while ", "return ", "elif ", "else:")):
            codeish += 1
        elif s.startswith(("from ", "import ", "try:", "except ", "with ", "async ")):
            codeish += 1
        elif re.match(r"^[a-z_][a-z0-9_]*\s*=\s*", s) and ("(" in s or "[" in s):
            codeish += 1
        elif low.startswith(("summary:", "action:", "arguments:", "tool:", "result:")):
            codeish += 1
        elif s.endswith(":") and len(s) < 40 and " " not in s.strip(":"):
            codeish += 1
    ratio = codeish / max(len(lines), 1)
    return ratio >= 0.35 or (codeish >= 6 and len(lines) <= 25)


def _extract_finish_message(log_text: str) -> str:
    """
    Pull the agent's final user-facing answer from quiet-mode log text.

    OpenHands emits different banners:
      - "Finish with message:"
      - "Message from Agent"
      - final prose + BROKEN FILE / CAUSE

    Multi-turn logs: only the LAST turn section (after last ===== turn).
    Never prefer an intermediate "Summary: file_editor ..." tool line.
    Reject source dumps (agent pasted code as the "answer").
    """
    if not log_text:
        return ""
    marker = "===== turn "
    if marker in log_text:
        log_text = log_text[log_text.rfind(marker) :]
    lines = log_text.splitlines()

    def is_chrome(s: str) -> bool:
        s = s.strip()
        if not s:
            return True
        if s.startswith("Tokens:") or s.startswith("Agent Action"):
            return True
        if s.startswith("Observation") or s.startswith("--- SOLO"):
            return True
        if "SOLO phase finished" in s:
            return True
        if s.startswith("===== turn"):
            return True
        if s.startswith("Tool:") or s.startswith("Result:"):
            return True
        if s.startswith("Action:") or s.startswith("Arguments:"):
            return True
        if s.startswith("Reasoning:") or s.startswith("kind:"):
            return True
        if "Working directory:" in s or "Exit code:" in s:
            return True
        if s.startswith("📁") or s.startswith("🐍") or s.startswith("✅") or s.startswith("❌"):
            return True
        # unicode box-drawing separators
        if s.startswith("─") or s.startswith("━") or "────" in s[:8]:
            return True
        return False

    def is_tool_summary(s: str) -> bool:
        low = s.strip().lower()
        if not low.startswith("summary:"):
            return False
        body = low[8:].strip()
        return body.startswith(
            ("file_editor", "terminal", "run", "{", "tool", "browser", "task")
        )

    def collect_from(i: int, *, strip_label: bool = True) -> str:
        chunk: list[str] = []
        first = lines[i].rstrip()
        if strip_label and ":" in first:
            # "Finish with message: text" or "Message from Agent"
            after = first.split(":", 1)[1].strip()
            if after and not after.startswith("─"):
                chunk.append(after)
        blank_streak = 0
        for j in range(i + 1, len(lines)):
            s = lines[j].rstrip()
            st = s.strip()
            if is_chrome(st):
                # allow single blank; stop on chrome after content started
                if chunk and st.startswith("Tokens:"):
                    break
                if chunk and (
                    st.startswith("Agent Action")
                    or st.startswith("Observation")
                    or "SOLO phase finished" in st
                ):
                    break
                if not st:
                    blank_streak += 1
                    if blank_streak >= 3 and chunk:
                        break
                    continue
                continue
            if is_tool_summary(st):
                if chunk:
                    break
                continue
            blank_streak = 0
            chunk.append(st)
        return "\n".join(chunk).strip()

    def accept(text: str, *, min_len: int = 8) -> str | None:
        if not text or len(text) < min_len:
            return None
        if _looks_like_source_dump(text):
            return None
        return text

    # 1) OpenHands final banner: "Message from Agent"
    msg_idxs = [
        i
        for i, ln in enumerate(lines)
        if "message from agent" in ln.lower()
    ]
    if msg_idxs:
        text = accept(collect_from(msg_idxs[-1]))
        if text:
            return text

    # 2) "Finish with message"
    finish_idxs = [
        i
        for i, ln in enumerate(lines)
        if "finish with message" in ln.lower()
    ]
    if finish_idxs:
        text = accept(collect_from(finish_idxs[-1]))
        if text:
            return text

    # 3) Block around last BROKEN FILE / CAUSE (include ranked lists above)
    broken_idxs = [i for i, ln in enumerate(lines) if "BROKEN FILE:" in ln]
    if broken_idxs:
        i = broken_idxs[-1]
        start_i = max(0, i - 40)
        block: list[str] = []
        for ln in lines[start_i : min(len(lines), i + 5)]:
            st = ln.strip()
            if not st or is_chrome(st) or is_tool_summary(st):
                continue
            if st.lower().startswith("summary:") and is_tool_summary(st):
                continue
            block.append(st)
        text = accept("\n".join(block).strip())
        if text:
            return text

    # 4) Last non-tool Summary: (agent narrative summary only)
    for i in range(len(lines) - 1, -1, -1):
        st = lines[i].strip()
        if st.lower().startswith("summary:") and not is_tool_summary(st):
            text = accept(collect_from(i), min_len=40)
            if text:
                return text
            break

    # 5) Trailing prose
    prose: list[str] = []
    for line in reversed(lines):
        s = line.strip()
        if is_chrome(s) and prose:
            break
        if not s:
            if prose:
                prose.append("")
            continue
        if is_tool_summary(s) or s.startswith("{") or s.startswith("$"):
            continue
        if s.startswith("===== turn"):
            break
        prose.append(s)
        if len(prose) >= 40:
            break
    prose.reverse()
    text = accept("\n".join(prose).strip(), min_len=12)
    return text or ""



def _make_conversation(agent, workspace: Path, *, conversation_id=None):
    """Create OpenHands Conversation; use persistence when the SDK supports it.

    OpenHands expects conversation_id to be a UUID (code calls .hex on it).
    A plain str like "cipher-session" raises: 'str' object has no attribute 'hex'.
    """
    import uuid

    ws = str(workspace)
    persist = Path(workspace) / ".cipher" / "conversations"
    try:
        persist.mkdir(parents=True, exist_ok=True)
    except OSError:
        persist = None

    if conversation_id is None:
        conversation_id = uuid.uuid4()
    elif isinstance(conversation_id, str):
        try:
            conversation_id = uuid.UUID(conversation_id)
        except ValueError:
            # Stable per-workspace id from namespace UUID (valid UUID, .hex works)
            conversation_id = uuid.uuid5(uuid.NAMESPACE_URL, f"cipher:{ws}")

    kwargs = {"agent": agent, "workspace": ws}
    if persist is not None:
        kwargs["persistence_dir"] = str(persist)
        kwargs["conversation_id"] = conversation_id
    try:
        return Conversation(**kwargs)
    except TypeError:
        # Older SDK without persistence kwargs — still pass id if accepted
        try:
            return Conversation(agent=agent, workspace=ws, conversation_id=conversation_id)
        except TypeError:
            return Conversation(agent=agent, workspace=ws)



class _ActivityTee:
    """File-like tee: agent log + live activity lines (CLI + phone).

    Parses OpenHands-style tool lines and emits short human status:
      reading x.py · editing y.go · running tests · creating z.md
    """

    encoding = "utf-8"
    name = "<cipher-activity-tee>"
    mode = "w"
    errors = "replace"
    newlines = None
    closed = False

    def __init__(self, logf, workspace: Path | None = None):
        self._logf = logf
        self._buf = ""
        self._last = ""
        self._last_t = 0.0
        self._ws = str(workspace).replace("\\", "/").lower() if workspace else ""
        self._recent: list[str] = []  # rolling window for multi-line tool JSON
        self.encoding = getattr(logf, "encoding", None) or "utf-8"
        self.name = getattr(logf, "name", self.name)

    def write(self, data) -> int:
        if data is None:
            return 0
        if isinstance(data, bytes):
            try:
                data = data.decode(self.encoding or "utf-8", errors="replace")
            except Exception:
                data = data.decode("utf-8", errors="replace")
        if not data:
            return 0
        try:
            self._logf.write(data)
            self._logf.flush()
        except Exception:
            pass
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._maybe_status(line)
        return len(data)

    def flush(self) -> None:
        try:
            self._logf.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return False

    def fileno(self):
        try:
            return self._logf.fileno()
        except Exception:
            raise OSError("tee has no fileno")

    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def _short_path(self, path: str) -> str:
        p = (path or "").strip().strip('"').strip("'")
        p = p.replace("\\\\", "/").replace("\\", "/")
        if self._ws and p.lower().startswith(self._ws):
            p = p[len(self._ws) :].lstrip("/")
        # strip drive if still present
        if len(p) > 2 and p[1] == ":":
            p = p[2:].lstrip("/")
        parts = [x for x in p.split("/") if x and x not in (".", "..")]
        if len(parts) > 3:
            p = "/".join(parts[-3:])
        elif parts:
            p = "/".join(parts)
        return p or "file"

    def _emit(self, msg: str) -> None:
        import time as _time
        now = _time.time()
        # Dedupe identical lines for 2s (tool spam)
        if msg == self._last and (now - self._last_t) < 2.0:
            return
        self._last = msg
        self._last_t = now
        try:
            progress(msg)  # CLI + phone activity/status
        except Exception:
            pass

    def _window_text(self) -> str:
        return "\n".join(self._recent[-12:])

    def _parse_file_editor(self, blob: str) -> bool:
        """Return True if we emitted from file_editor-like content."""
        # Compact single-line JSON-ish
        m = re.search(
            r'(?i)(?:file_editor|FileEditorAction|fileeditor)[^\n]{0,200}?"command"\s*:\s*"(create|str_replace|view|insert|undo_edit)"[^"]{0,200}?"path"\s*:\s*"([^"]+)"',
            blob,
        )
        if not m:
            m = re.search(
                r'(?i)"path"\s*:\s*"([^"]+)"[^"]{0,200}?"command"\s*:\s*"(create|str_replace|view|insert|undo_edit)"',
                blob,
            )
            if m:
                path, cmd = m.group(1), m.group(2).lower()
            else:
                path = cmd = None
        else:
            cmd, path = m.group(1).lower(), m.group(2)

        if path and cmd:
            short = self._short_path(path)
            if cmd == "view":
                self._emit(f"reading {short}")
            elif cmd == "create":
                self._emit(f"creating {short}")
            elif cmd in ("str_replace", "insert"):
                self._emit(f"editing {short}")
            else:
                self._emit(f"touching {short}")
            return True

        # Summary: file_editor path-only
        if re.search(r"(?i)file_editor|FileEditorAction", blob):
            pm = re.search(
                r'(?i)(?:path|file)["\s:=]+["\']?([A-Za-z]:\\[^"\'\s]+|/[^"\'\s]+\.\w{1,8}|src[/\\][^"\'\s]+|[^"\'\s]+\.(py|go|rs|ts|tsx|js|jsx|md|toml|json|cpp|h|hpp|c|java|kt|cs|rb|php))',
                blob,
            )
            if not pm:
                pm = re.search(
                    r'([A-Za-z]:\\[^\s"\']+\.\w{1,8}|src[/\\][^\s"\']+\.\w{1,8}|[^\s"\']+\.(py|go|rs|ts|js|md|toml|json|cpp|h|hpp|c|java|kt))',
                    blob,
                )
            if pm:
                short = self._short_path(pm.group(1))
                low = blob.lower()
                if "view" in low or "read" in low:
                    self._emit(f"reading {short}")
                elif "create" in low:
                    self._emit(f"creating {short}")
                else:
                    self._emit(f"editing {short}")
                return True
        return False

    def _parse_terminal(self, blob: str) -> bool:
        tm = re.search(
            r'(?i)(?:terminal|Tool:\s*terminal|execute_bash)[^\n]{0,120}["\']([^"\']{2,160})["\']',
            blob,
        )
        if not tm:
            tm = re.search(
                r'(?i)"command"\s*:\s*"((?:Get-|Set-|Remove-|git |python |py |pytest |pip |npm |npx |cargo |go |dir |cd |cmake |make |gcc |g\+\+|clang |dotnet |mvn |gradle |rustc )[^"]{0,160})"',
                blob,
            )
        if not tm:
            # bare Summary: terminal: cmd
            tm = re.search(
                r'(?i)Summary:\s*terminal:\s*(.+)$',
                blob,
                re.M,
            )
        if not tm:
            return False
        cmd = tm.group(1).strip().strip('"').strip("'")
        cl = cmd.lower()
        if cl in ("properties", "type", "object", "string", "description", "message", "command"):
            return False
        if any(x in cl for x in ("pytest", "go test", "cargo test", "npm test", "mvn test")):
            self._emit("running tests")
        elif "pip install" in cl or "npm install" in cl or "cargo build" in cl:
            self._emit("installing dependencies")
        elif re.search(r"(?i)\bgit\s+commit\b", cl):
            self._emit("git commit")
        elif re.search(r"(?i)\bgit\s+push\b", cl):
            self._emit("git push")
        elif re.search(r"(?i)\bgit\s+status\b", cl):
            self._emit("git status")
        elif re.search(r"(?i)\bgit\s+", cl):
            parts = cmd.split()
            self._emit(f"git {parts[1] if len(parts) > 1 else '…'}")
        elif "get-childitem" in cl or cl.startswith("dir ") or "ls " in cl:
            self._emit("listing files")
        elif "get-content" in cl or cl.startswith("type ") or "cat " in cl:
            fm = re.search(r'([^\s\'"]+\.\w{1,8})', cmd)
            self._emit(f"reading {self._short_path(fm.group(1))}" if fm else "reading files")
        elif re.search(r"(?i)\b(python|py)\b.*\b\w+\.(py)\b", cl) or re.search(r"(?i)python\s+-m\s+", cl):
            fm = re.search(r'([^\s\'"]+\.py)', cmd)
            if fm:
                self._emit(f"running {self._short_path(fm.group(1))}")
            else:
                self._emit("running python")
        elif re.search(r"(?i)\b(g\+\+|gcc|clang\+\+|clang)\b", cl):
            fm = re.search(r'([^\s\'"]+\.(cpp|c|cc|cxx))', cmd)
            self._emit(f"compiling {self._short_path(fm.group(1))}" if fm else "compiling")
        elif re.search(r"(?i)\bcargo\s+build\b", cl):
            self._emit("building (cargo)")
        elif re.search(r"(?i)\bgo\s+build\b", cl):
            self._emit("building (go)")
        elif re.search(r"(?i)\bnpm\s+run\b", cl):
            self._emit("running npm script")
        else:
            brief = cmd if len(cmd) < 52 else cmd[:49] + "…"
            self._emit(f"$ {brief}")
        return True

    def _parse_results(self, line: str) -> bool:
        low = line.lower()
        # pytest summary
        m = re.search(r"(\d+) passed", low)
        if m and ("failed" in low or "passed" in low or "error" in low):
            failed = re.search(r"(\d+) failed", low)
            if failed and int(failed.group(1)) > 0:
                self._emit(f"tests: {m.group(1)} passed, {failed.group(1)} failed")
            else:
                self._emit(f"tests: {m.group(1)} passed")
            return True
        if "finish with message" in low:
            self._emit("writing answer")
            return True
        if re.search(r"(?i)summary:\s*(created|wrote|updated|fixed|implemented)", line):
            self._emit("applying changes")
            return True
        return False

    def _maybe_status(self, line: str) -> None:
        s = (line or "").rstrip()
        if not s:
            return
        # keep rolling window
        self._recent.append(s)
        if len(self._recent) > 24:
            self._recent = self._recent[-24:]

        low = s.lower().strip()
        # chrome noise
        if "=====" in s or low.startswith("turn ") or "| agent loop" in low:
            return
        if low.startswith("tokens:") or "cache hit" in low or "• $" in s:
            return
        if "observation" in low and ("─" in s or "---" in s):
            return
        if low.startswith("thinking:") or low.startswith("reasoning:"):
            return
        if "conversation run failed" in low or low.startswith("traceback"):
            return
        if "parameters:" in low or '"type": "object"' in low or low.strip() in ("properties", "required"):
            return

        if self._parse_results(s):
            return

        # try current line first, then multi-line window
        if self._parse_file_editor(s):
            return
        if self._parse_terminal(s):
            return
        window = self._window_text()
        if self._parse_file_editor(window):
            return
        if self._parse_terminal(window):
            return



class SoloSession:
    """
    Holds one Agent + one Conversation for multi-turn REPL.
    Keeps the quiet-mode log file OPEN for the whole session so OpenHands
    does not hit "I/O operation on closed file" on turn 2+.
    """

    def __init__(self, workspace: Path, agent=None):
        self.workspace = Path(workspace).resolve()
        self.agent = agent
        self.conv = None
        self.turns = 0
        self._logf = None
        self.log_path = self.workspace / ".cipher" / "last_solo.log"

    def ensure_agent(self):
        if self.agent is None:
            self.agent = make_solo(make_llm("solo"), workspace=self.workspace)
        return self.agent

    def ensure_conv(self):
        if self.conv is None:
            import uuid
            cid = uuid.uuid5(uuid.NAMESPACE_URL, f"cipher-repl:{self.workspace}")
            self.conv = _make_conversation(
                self.ensure_agent(), self.workspace, conversation_id=cid
            )
        return self.conv

    def ensure_log(self):
        """Open once; append across turns. Do not close until session.close()."""
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.log_path = self.workspace / "last_solo.log"
        if self._logf is None or getattr(self._logf, "closed", True):
            # Phase E2: first open truncates; keep handle open and append after
            mode = "w" if (self._logf is None and self.turns == 0) else "a"
            self._logf = open(self.log_path, mode, encoding="utf-8", errors="replace")
        return self._logf

    def close(self):
        if self._logf is not None and not self._logf.closed:
            try:
                self._logf.close()
            except Exception:
                pass
            self._logf = None


def _run_solo(
    agent,
    workspace: Path,
    message: str,
    *,
    label: str = "plan → code → verify",
    session: "SoloSession | None" = None,
) -> None:
    """
    Run one user turn on an OpenHands conversation.
    If session is provided, reuse the same Conversation (multi-turn memory)
    and keep the log file open across turns.
    """
    log_dir = Path(workspace) / ".cipher"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        log_dir = Path(workspace)
    log_path = log_dir / "last_solo.log"

    def _send_and_run():
        if session is not None:
            conv = session.ensure_conv()
            session.turns += 1
        else:
            conv = _make_conversation(agent, Path(workspace))
        conv.send_message(message)
        conv.run()

    if is_verbose():
        print("\n" + "=" * 72)
        print(f"CIPHER PHASE: SOLO ({label})")
        if session is not None:
            print(f"(session turn {session.turns + 1}, shared conversation)")
        print("=" * 72)
        _send_and_run()
        print("\n--- SOLO phase finished ---")
        return

    if session is not None and session.turns > 0:
        progress(f"turn {session.turns + 1}…")

    import logging
    import contextlib

    logging.disable(logging.WARNING)

    if session is not None:
        # Keep file open for the whole REPL session (fixes closed-file on turn 2+)
        logf = session.ensure_log()
        logf.write("\n\n===== turn %s | %s =====\n" % (session.turns + 1, label))
        logf.flush()
        tee = _ActivityTee(logf, workspace=Path(workspace))
        with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(tee):
            _send_and_run()
        logf.flush()
        log_path = session.log_path
    else:
        with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
            tee = _ActivityTee(logf, workspace=Path(workspace))
            with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(tee):
                _send_and_run()

    logging.disable(logging.NOTSET)

    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        answer = _sanitize_finish_message(_extract_finish_message(text))
        if answer:
            print_answer(answer)
        else:
            progress(f"no summary — see {log_path}")
    except OSError:
        progress("Agent finished (could not read log)")




def _pytest_targets(workspace: Path) -> list[str]:
    """Discover pytest targets: tests/ dir and/or root test_*.py files."""
    targets: list[str] = []
    tests_dir = workspace / "tests"
    if tests_dir.is_dir() and any(tests_dir.rglob("test_*.py")):
        targets.append("tests")
    for path in sorted(workspace.glob("test_*.py")):
        if path.is_file():
            targets.append(path.name)
    seen: set[str] = set()
    out: list[str] = []
    for item in targets:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _pytest_env(workspace: Path) -> dict:
    env = {**os.environ, "PYTHONPATH": str(workspace)}
    src = workspace / "src"
    if src.is_dir():
        env["PYTHONPATH"] = str(src) + os.pathsep + env["PYTHONPATH"]
    return env



def _detect_project_shape(workspace: Path) -> dict:
    """
    Phase D1: classify repo so gates only run matching toolchains.
    Language-agnostic: pytest, Django, Flask, node, makefile, cmake, c/c++, cargo, go.
    """
    ws = workspace
    manage = None
    for cand in (ws / "manage.py", ws / "backend" / "manage.py"):
        if cand.is_file():
            manage = cand
            break
    if manage is None:
        for cand in ws.rglob("manage.py"):
            parts = set(cand.parts)
            if ".venv" in parts or "venv" in parts or "site-packages" in parts:
                continue
            manage = cand
            break

    has_django = manage is not None
    if not has_django:
        for p in ws.rglob("settings.py"):
            parts = set(p.parts)
            if ".venv" in parts or "venv" in parts:
                continue
            try:
                t = p.read_text(encoding="utf-8", errors="replace")[:2000]
            except OSError:
                t = ""
            if "django" in t.lower() or "INSTALLED_APPS" in t:
                has_django = True
                break

    app_init = ws / "app" / "__init__.py"
    has_flask = False
    flask_style = None  # "factory" | "module"
    if app_init.is_file():
        try:
            t = app_init.read_text(encoding="utf-8", errors="replace")[:4000]
            if "Flask" in t and "create_app" in t:
                has_flask = True
                flask_style = "factory"
        except OSError:
            pass
    if not has_flask:
        for name in ("app.py", "wsgi.py", "main.py"):
            p = ws / name
            if not p.is_file():
                continue
            try:
                t = p.read_text(encoding="utf-8", errors="replace")[:5000]
            except OSError:
                continue
            if "Flask" in t and ("Flask(" in t or "create_app" in t):
                has_flask = True
                flask_style = "factory" if "create_app" in t else "module"
                break

    has_node = (ws / "package.json").is_file()
    has_makefile = (ws / "Makefile").is_file() or (ws / "makefile").is_file()
    has_cmake = (ws / "CMakeLists.txt").is_file()
    has_cargo = (ws / "Cargo.toml").is_file()
    has_go = (ws / "go.mod").is_file()
    has_pytest = bool(_pytest_targets(ws))

    def _has_c_sources() -> bool:
        for pattern in ("*.c", "*.h", "*.cpp", "*.hpp", "*.cc"):
            for p in ws.glob(pattern):
                if p.is_file():
                    return True
            src = ws / "src"
            if src.is_dir():
                for p in src.rglob(pattern):
                    if p.is_file():
                        return True
        return False

    has_c = _has_c_sources()

    return {
        "has_pytest": has_pytest,
        "has_django": has_django,
        "has_flask": has_flask,
        "flask_style": flask_style,
        "has_node": has_node,
        "has_makefile": has_makefile,
        "has_cmake": has_cmake,
        "has_cargo": has_cargo,
        "has_go": has_go,
        "has_c": has_c,
        "manage_py": manage,
    }


def _pre_run_pytest(workspace: Path, max_chars: int = 12000) -> str:
    """
    Zero-LLM reconnaissance for the agent prompt.
    Phase D2: skip heavy probes when greenfield / no tests; prefer Django test note.
    """
    shape = _detect_project_shape(workspace)
    bits: list[str] = []
    bits.append(
        "shape: pytest=%s django=%s flask=%s node=%s make=%s cmake=%s c=%s cargo=%s go=%s"
        % (
            shape["has_pytest"],
            shape["has_django"],
            shape["has_flask"],
            shape["has_node"],
            shape["has_makefile"],
            shape["has_cmake"],
            shape["has_c"],
            shape["has_cargo"],
            shape["has_go"],
        )
    )

    if shape["has_pytest"]:
        targets = _pytest_targets(workspace)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", *targets, "-q", "--tb=short"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=120,
                env=_pytest_env(workspace),
            )
            out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            out = out.strip() or f"(pytest exit {proc.returncode}, empty output)"
            if len(out) > max_chars:
                out = out[:max_chars] + "\n... [truncated]"
            bits.append(f"targets={targets}\nexit_code={proc.returncode}\n{out}")
        except subprocess.TimeoutExpired:
            bits.append("(pytest timed out after 120s)")
        except Exception as e:  # noqa: BLE001
            bits.append(f"(pytest could not run: {e})")
    elif shape["has_django"] and shape["manage_py"] is not None:
        bits.append(
            f"(Django project manage.py={shape['manage_py']}; "
            "no pytest targets — gates will use manage.py test)"
        )
    else:
        bits.append(
            "(no tests/ or test_*.py — greenfield or no automated tests; "
            "plan from USER REQUEST and existing files only)"
        )
    return "\n".join(bits)



def _count_test_files(workspace: Path) -> int:
    n = 0
    tests = workspace / "tests"
    if tests.is_dir():
        n += sum(1 for _ in tests.rglob("test_*.py"))
    n += sum(1 for _ in workspace.glob("test_*.py"))
    return n


def _extract_scoped_pytest_args(
    workspace: Path,
    *,
    finish: str = "",
    product_files: list | None = None,
    user_request: str = "",
) -> list[str] | None:
    """
    Scoped gates: prefer the contract of THIS request over the entire suite.

    Returns pytest args (e.g. ["tests/test_utils.py::TestSuperLen::test_bytes"])
    or None to mean "use default full targets".

    Force full suite: CIPHER_FULL_GATES=1
    """
    if (os.getenv("CIPHER_FULL_GATES") or "").strip().lower() in ("1", "true", "yes"):
        return None

    import re

    finish = finish or ""
    product_files = list(product_files or [])
    text = finish + "\n" + (user_request or "")

    # 1) Explicit pytest node/path in finish or request
    #    python -m pytest PATH::Node -v
    patterns = [
        r"pytest\s+([\w./\\:-]+\.py(?:::\w[\w:]*)?)",
        r"python\s+-m\s+pytest\s+([\w./\\:-]+\.py(?:::\w[\w:]*)?)",
        r"([\w./\\]+tests[\w./\\]*test_[\w./\\]*\.py(?:::\w[\w:]*)?)",
        r"(tests/[\w./]+\.py(?:::\w[\w:]*)?)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, text, flags=re.I):
            arg = m.group(1).replace("\\", "/").strip().strip("'\"")
            # skip generic "tests" alone
            if arg in ("tests", "tests/", "test"):
                continue
            if "test" in arg.lower() or "::" in arg:
                return [arg]

    # 2) Product files that are tests
    test_paths = []
    for f in product_files:
        norm = str(f).replace("\\", "/").strip()
        base = norm.split("/")[-1]
        if base.startswith("test_") and base.endswith(".py"):
            test_paths.append(norm)
        elif "/tests/" in norm and norm.endswith(".py") and "test" in base.lower():
            test_paths.append(norm)
    if test_paths:
        # de-dupe preserve order
        seen = set()
        out = []
        for p in test_paths:
            if p not in seen:
                seen.add(p)
                out.append(p)
        return out

    # 3) Large suites: if only non-test product files changed, skip full pytest
    #    (agent should have stated verify command; if not, soft-pass pytest)
    n_tests = _count_test_files(workspace)
    large = n_tests >= 15  # requests-scale
    if large and product_files:
        only_non_test = all(
            not (
                str(f).replace("\\", "/").split("/")[-1].startswith("test_")
                or "/tests/" in str(f).replace("\\", "/")
            )
            for f in product_files
        )
        # Still run nothing scoped — fall through to None only if we want full;
        # for large + non-test edits without a node, prefer skip heavy suite
        if only_non_test:
            return []  # empty list = skip pytest gate (log reason)

    return None  # full default targets


def _run_gates(
    workspace: Path,
    *,
    finish: str = "",
    product_files: list | None = None,
    user_request: str = "",
) -> tuple[bool, str]:
    """
    Phase D + scoped gates: shape-appropriate checks, prefer THIS request's verify
    contract over an entire upstream suite (foreign/large repos).
    CIPHER_FULL_GATES=1 forces full pytest targets.
    """
    logs: list[str] = []
    ok = True
    shape = _detect_project_shape(workspace)
    logs.append(
        "gate_profile: pytest=%s django=%s flask=%s node=%s make=%s cmake=%s c=%s cargo=%s go=%s"
        % (
            shape["has_pytest"],
            shape["has_django"],
            shape["has_flask"],
            shape["has_node"],
            shape["has_makefile"],
            shape["has_cmake"],
            shape["has_c"],
            shape["has_cargo"],
            shape["has_go"],
        )
    )

    # 1) pytest — scoped when possible (foreign/large suites)
    if shape["has_pytest"]:
        scoped = _extract_scoped_pytest_args(
            workspace,
            finish=finish,
            product_files=product_files,
            user_request=user_request,
        )
        if scoped is not None and len(scoped) == 0:
            logs.append(
                "(skip full pytest — large suite and no scoped test target; "
                "set CIPHER_FULL_GATES=1 to force full suite)"
            )
        else:
            targets = scoped if scoped else _pytest_targets(workspace)
            scope_note = "scoped" if scoped else "full"
            logs.append(f"pytest_scope={scope_note} targets={targets}")
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", *targets, "-q", "--tb=line"],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=180,
                    env=_pytest_env(workspace),
                )
                out = ((proc.stdout or "") + (proc.stderr or "")).strip()
                logs.append(
                    "pytest targets=%s exit=%s\n%s"
                    % (targets, proc.returncode, out[-2000:])
                )
                if proc.returncode != 0:
                    ok = False
            except Exception as e:  # noqa: BLE001
                logs.append(f"pytest error: {e}")
                ok = False
    else:
        logs.append("(skip pytest — no tests/ or test_*.py)")

    # 2) Django manage.py test when Django and no pytest (or as extra if manage exists)
    if shape["has_django"] and shape["manage_py"] is not None and not shape["has_pytest"]:
        manage = shape["manage_py"]
        cwd = str(manage.parent)
        try:
            proc = subprocess.run(
                [sys.executable, str(manage.name), "test", "--verbosity=1"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=180,
                env={**os.environ, "PYTHONPATH": cwd},
            )
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            logs.append(f"django test exit={proc.returncode}\n{out[-2000:]}")
            if proc.returncode != 0:
                ok = False
        except Exception as e:  # noqa: BLE001
            logs.append(f"django test error: {e}")
            ok = False
    elif shape["has_django"] and shape["has_pytest"]:
        logs.append("(django manage.py test skipped — pytest already covers tests)")



    # 3) Native / C / polyglot: Makefile, cmake, cargo, go
    import shutil

    ran_native = False
    if shape["has_makefile"]:
        make = shutil.which("make")
        if make:
            for target in ("test", "check", "check-test", "all"):
                try:
                    proc = subprocess.run(
                        [make, target],
                        cwd=str(workspace),
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
                    logs.append(f"make {target} exit={proc.returncode}\n{out[-1200:]}")
                    if proc.returncode != 0:
                        if "No rule to make target" in out:
                            logs.append(f"(make {target} skipped — no rule)")
                            continue
                        ok = False
                        ran_native = True
                        break
                    ran_native = True
                    break  # one green target is enough
                except Exception as e:  # noqa: BLE001
                    logs.append(f"make {target} error: {e}")
        else:
            logs.append("make skipped (make not on PATH)")
            if shape["has_c"] or shape["has_cmake"]:
                logs.append(
                    "(C/CMake project but no make on PATH — install make or use MSYS/Build Tools)"
                )

    if shape["has_cargo"] and shutil.which("cargo"):
        try:
            proc = subprocess.run(
                ["cargo", "test", "--", "--quiet"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=300,
            )
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            logs.append(f"cargo test exit={proc.returncode}\n{out[-1500:]}")
            if proc.returncode != 0:
                ok = False
            ran_native = True
        except Exception as e:  # noqa: BLE001
            logs.append(f"cargo test error: {e}")
            ok = False
    elif shape["has_cargo"]:
        logs.append("cargo test skipped (cargo not on PATH)")

    if shape["has_go"] and shutil.which("go"):
        try:
            proc = subprocess.run(
                ["go", "test", "./..."],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=300,
            )
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            logs.append(f"go test exit={proc.returncode}\n{out[-1500:]}")
            if proc.returncode != 0:
                ok = False
            ran_native = True
        except Exception as e:  # noqa: BLE001
            logs.append(f"go test error: {e}")
            ok = False
    elif shape["has_go"]:
        logs.append("go test skipped (go not on PATH)")

    # CMake without Makefile: try configure+test only if cmake exists (best-effort)
    if shape["has_cmake"] and not shape["has_makefile"] and shutil.which("cmake"):
        build = workspace / ".cipher_build"
        try:
            build.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["cmake", "-S", str(workspace), "-B", str(build)],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=180,
            )
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            logs.append(f"cmake configure exit={proc.returncode}\n{out[-1000:]}")
            if proc.returncode != 0:
                ok = False
            else:
                proc2 = subprocess.run(
                    ["cmake", "--build", str(build)],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                out2 = ((proc2.stdout or "") + (proc2.stderr or "")).strip()
                logs.append(f"cmake build exit={proc2.returncode}\n{out2[-1000:]}")
                if proc2.returncode != 0:
                    ok = False
                elif shutil.which("ctest"):
                    proc3 = subprocess.run(
                        ["ctest", "--test-dir", str(build), "--output-on-failure"],
                        cwd=str(workspace),
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    out3 = ((proc3.stdout or "") + (proc3.stderr or "")).strip()
                    logs.append(f"ctest exit={proc3.returncode}\n{out3[-1000:]}")
                    if proc3.returncode != 0:
                        ok = False
            ran_native = True
        except Exception as e:  # noqa: BLE001
            logs.append(f"cmake gate error: {e}")
            ok = False
    elif shape["has_cmake"] and not shape["has_makefile"]:
        logs.append("cmake skipped (cmake not on PATH)")

    if shape["has_c"] and not ran_native and not shape["has_makefile"] and not shape["has_cmake"]:
        logs.append(
            "(C/C++ sources found but no Makefile/CMakeLists — "
            "cannot auto-gate; agent should add a Makefile test target)"
        )

    # 4) npm test ONLY when package.json exists AND npm is on PATH

    if shape["has_node"]:
        import shutil

        if not shutil.which("npm"):
            logs.append("npm test skipped (package.json present but npm not on PATH)")
            # do NOT fail gates — node optional for hybrid repos without node installed
        else:
            try:
                proc = subprocess.run(
                    ["npm", "test", "--", "--passWithNoTests"],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                out = ((proc.stdout or "") + (proc.stderr or "")).strip()
                logs.append(f"npm test exit={proc.returncode}\n{out[-1500:]}")
                if proc.returncode != 0:
                    low = out.lower()
                    if (
                        "missing script" in low
                        or "winerror 2" in low
                        or "not a valid win32" in low
                        or "cannot find the file" in low
                    ):
                        logs.append("(npm test soft-skip — missing script or broken npm)")
                    else:
                        ok = False
            except FileNotFoundError:
                logs.append("npm test skipped (npm not found)")
            except Exception as e:  # noqa: BLE001
                err = str(e)
                if (
                    "WinError 2" in err
                    or "cannot find the file" in err.lower()
                    or "193" in err
                ):
                    logs.append(f"npm test skipped (npm missing/broken): {e}")
                else:
                    logs.append(f"npm test error: {e}")
                    ok = False
    else:
        logs.append("(skip npm — no package.json)")

    # 5) Flask boot — factory OR plain module app (phone/greenfield often module)
    if shape["has_flask"]:
        style = shape.get("flask_style") or "module"
        snippets = []
        if style == "factory":
            snippets.append(
                "from app import create_app; app=create_app(); print('App OK')"
            )
        snippets.extend(
            [
                "from app import app; assert app is not None; print('App OK')",
                "import app as m; a=getattr(m,'app',None) or getattr(m,'application',None); assert a is not None; print('App OK')",
            ]
        )
        boot_ok = False
        last = ""
        for snip in snippets:
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", snip],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ, "PYTHONPATH": str(workspace)},
                )
                out = ((proc.stdout or "") + (proc.stderr or "")).strip()
                last = f"flask try exit={proc.returncode} snip={snip[:50]}\n{out[-600:]}"
                if proc.returncode == 0 and "App OK" in out:
                    boot_ok = True
                    logs.append(last)
                    break
            except Exception as e:  # noqa: BLE001
                last = f"flask boot error: {e}"
        if not boot_ok:
            logs.append(last or "flask boot failed")
            # Soft-pass module apps if import failed only on create_app mismatch
            ok = False
        else:
            logs.append("flask boot ok")
    else:
        logs.append("(skip flask boot — not a Flask app)")

    # If nothing runnable existed, still pass (docs-only / pure template edit)
    if not any(
        [
            shape["has_pytest"],
            shape["has_django"],
            shape["has_flask"],
            shape["has_node"],
            shape["has_makefile"],
            shape["has_cmake"],
            shape["has_cargo"],
            shape["has_go"],
        ]
    ):
        if shape["has_c"]:
            logs.append(
                "(C sources but no Makefile/CMake — gates soft-pass; "
                "prefer adding make test)"
            )
        else:
            logs.append("(no automated toolchain — gates pass by default)")
        ok = True

    return ok, "\n---\n".join(logs) if logs else "(no gates run)"


_DEFAULT_GITIGNORE = """# Cipher defaults
.venv/
venv/
__pycache__/
*.py[cod]
*.egg-info/
.eggs/
dist/
build/
.env
.env.*
!.env.example
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
todos.json
*.sqlite3
.DS_Store
Thumbs.db
.cipher/
*.log
node_modules/
"""

_GITIGNORE_EXTRA = (
    ".cipher/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".env",
    "*.log",
)


def _run(cmd: list[str], cwd: Path, timeout: int = 60) -> tuple[int, str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "echo",
        "GCM_INTERACTIVE": "never",
        "GIT_EDITOR": "true",
        "EDITOR": "true",
        "VISUAL": "true",
    }
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        return 127, f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"timeout: {' '.join(cmd[:6])}"
    except Exception as e:  # noqa: BLE001
        return 1, str(e)
    out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    return proc.returncode, out




def _ensure_gitignore(workspace: Path) -> None:
    """Create or merge .gitignore so .cipher/.venv never get committed."""
    gi = workspace / ".gitignore"
    existing = ""
    if gi.is_file():
        try:
            existing = gi.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
    lines = existing.splitlines()
    lower = {ln.strip().lower() for ln in lines if ln.strip()}
    added = False
    for entry in _GITIGNORE_EXTRA:
        if entry.lower() not in lower and entry.rstrip("/") not in lower:
            lines.append(entry)
            added = True
    if not existing.strip():
        gi.write_text(_DEFAULT_GITIGNORE, encoding="utf-8")
        return
    if added:
        text = "\n".join(lines).rstrip() + "\n"
        gi.write_text(text, encoding="utf-8")


def _git_toplevel(workspace: Path) -> Path | None:
    """Return git work-tree root if workspace is inside a repo, else None."""
    code, out = _run(["git", "rev-parse", "--show-toplevel"], workspace)
    if code != 0:
        return None
    top = (out or "").strip().splitlines()[0].strip() if out else ""
    if not top:
        return None
    try:
        return Path(top).resolve()
    except OSError:
        return None




def _gh_login(repo_cwd: Path) -> str:
    code, out = _run(["gh", "api", "user", "-q", ".login"], repo_cwd, timeout=30)
    if code == 0 and (out or "").strip():
        return (out or "").strip().splitlines()[0].strip()
    return ""


def _github_owner_repo(url: str):
    u = (url or "").strip().rstrip("/")
    if not u:
        return None, None
    u = u.replace("git@github.com:", "https://github.com/")
    u = u.replace("ssh://git@github.com/", "https://github.com/")
    low = u.lower()
    if "github.com/" not in low:
        return None, None
    try:
        path = low.split("github.com/", 1)[1]
        if path.endswith(".git"):
            path = path[:-4]
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2:
            return parts[0], parts[1]
    except Exception:
        return None, None
    return None, None


def _remote_is_foreign_upstream(origin_url: str, repo_cwd: Path) -> bool:
    owner, _repo = _github_owner_repo(origin_url)
    if not owner:
        return False
    me = _gh_login(repo_cwd)
    if not me:
        return False
    return owner.lower() != me.lower()


def _ship_phase(workspace: Path, user_request: str) -> tuple[str, str]:
    """
    Zero-LLM ship: gitignore → ensure repo at workspace → commit → push / gh create.
    Prefer a repo rooted at *workspace* (not a parent like C:\\oh).
    Returns (status, detail) status in ok|skip|fail.
    """
    logs: list[str] = []
    workspace = workspace.resolve()

    def _finish(status: str) -> tuple[str, str]:
        text = "\n".join(logs)
        if status != "ok" and "timeout" in text:
            text += (
                "\nHINT: git timed out (credential/editor prompt). "
                "Use CIPHER_NO_SHIP=1 or configure git non-interactively."
            )
        return status, text

    code, out = _run(["git", "--version"], workspace)
    if code != 0:
        return "skip", "git not installed on PATH"

    _ensure_gitignore(workspace)
    logs.append("gitignore ok")

    top = _git_toplevel(workspace)
    if top is None:
        code, out = _run(["git", "init"], workspace)
        logs.append(f"git init exit={code} {out[:200]}")
        if code != 0:
            return _finish("fail")
        _run(["git", "branch", "-M", "main"], workspace)
        repo_cwd = workspace
        logs.append(f"repo root={repo_cwd}")
    elif top == workspace:
        repo_cwd = workspace
        logs.append(f"repo root={repo_cwd}")
    else:
        # Workspace is a subfolder of a larger repo (e.g. C:\\oh). Prefer local init
        # only if workspace is not already tracked as part of parent — still use parent
        # for commits is dangerous. Init nested repo if no .git in workspace.
        if (workspace / ".git").exists():
            repo_cwd = workspace
            logs.append(f"repo root={repo_cwd} (local .git)")
        else:
            # Parent repo — ship only this workspace by initializing local repo
            code, out = _run(["git", "init"], workspace)
            logs.append(
                f"parent git root was {top}; git init in workspace exit={code}"
            )
            if code != 0:
                logs.append(
                    f"HINT: workspace is inside {top}. Open a clean folder or fix git root."
                )
                return _finish("fail")
            _run(["git", "branch", "-M", "main"], workspace)
            repo_cwd = workspace
            logs.append(f"repo root={repo_cwd}")

    code, email = _run(["git", "config", "user.email"], repo_cwd)
    if code != 0 or not (email or "").strip():
        _run(["git", "config", "user.email", "cipher@local"], repo_cwd)
        _run(["git", "config", "user.name", "Cipher Solo"], repo_cwd)
        logs.append("set local git user.email/name for commit")

    # Phase F1: never commit harness/venv/cache noise
    for junk in (
        ".cipher",
        ".cipher_build",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        "node_modules",
        ".mypy_cache",
        ".ruff_cache",
        "htmlcov",
    ):
        _run(["git", "rm", "-r", "--cached", "-f", junk], repo_cwd, timeout=30)

    code, out = _run(["git", "add", "-A"], repo_cwd)
    logs.append(f"git add exit={code}")

    for junk in (".cipher", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules"):
        _run(["git", "rm", "-r", "--cached", "-f", junk], repo_cwd, timeout=30)
    _run(["git", "reset", "HEAD", "--", "*.pyc", "*.pyo", "*.log", ".env"], repo_cwd, timeout=30)

    code, status = _run(["git", "status", "--porcelain"], repo_cwd)
    if code != 0:
        logs.append(status)
        return _finish("fail")

    def _is_noise_status_line(line: str) -> bool:
        path = line[3:].strip() if len(line) > 3 else line
        if " -> " in path:
            path = path.split(" -> ", 1)[-1].strip()
        path = path.strip().strip('"').replace("\\", "/")
        low = path.lower()
        noise_parts = (
            ".cipher/", ".cipher_build/", ".venv/", "venv/",
            "__pycache__/", ".pytest_cache/", "node_modules/",
            ".mypy_cache/", ".ruff_cache/",
        )
        if any(p in low or low.startswith(p.rstrip("/")) for p in noise_parts):
            return True
        if low.endswith((".pyc", ".pyo", ".log")):
            return True
        if low in (".env", ".ds_store", "thumbs.db"):
            return True
        return False

    lines = [ln for ln in (status or "").splitlines() if ln.strip()]
    product_lines = [ln for ln in lines if not _is_noise_status_line(ln)]
    if not product_lines:
        logs.append("nothing to commit (clean tree or only harness noise)")
    else:
        # Phase F2: prefer main for first commits
        code_b, branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_cwd)
        if code_b == 0 and (branch or "").strip() in ("", "HEAD"):
            _run(["git", "branch", "-M", "main"], repo_cwd)
            logs.append("branch -M main")
        elif code_b == 0:
            logs.append("branch=" + (branch or "").strip())

        msg = (user_request or "Cipher Solo ship").strip().replace('\n', " ")
        if len(msg) > 72:
            msg = msg[:69] + "..."
        msg = f"cipher: {msg}"
        code, out = _run(
            ["git", "-c", "core.editor=true", "commit", "--no-gpg-sign", "-m", msg],
            repo_cwd,
        )
        logs.append(f"git commit exit={code}" + "\n" + (out or "")[-500:])
        if code != 0 and "nothing to commit" not in (out or "").lower():
            if "clean" not in (out or "").lower():
                return _finish("fail")


    code, remote = _run(["git", "remote", "get-url", "origin"], repo_cwd)
    has_origin = code == 0 and bool((remote or "").strip())
    if has_origin:
        origin_url = remote.strip()
        logs.append(f"origin={origin_url}")
        if _remote_is_foreign_upstream(origin_url, repo_cwd):
            logs.append(
                "SHIP GUARD: origin is not your GitHub user (foreign upstream). "
                "Removing origin; will create a repo under your account via gh."
            )
            _run(["git", "remote", "remove", "origin"], repo_cwd)
            has_origin = False

    if has_origin:
        code, out = _run(["git", "push", "-u", "origin", "HEAD"], repo_cwd, timeout=90)
        logs.append("git push exit=%s" % code + chr(10) + (out or "")[-800:])
        if code == 0:
            code2, runs = _run(["gh", "run", "list", "--limit", "3"], repo_cwd, timeout=60)
            if code2 == 0 and (runs or "").strip():
                logs.append("gh run list:" + chr(10) + (runs or "")[:800])
            return _finish("ok")
        low = (out or "").lower()
        if any(
            x in low
            for x in (
                "repository not found",
                "not found",
                "does not appear to be a git repository",
                "permission denied",
                "could not read from remote",
                "403",
            )
        ):
            _run(["git", "remote", "remove", "origin"], repo_cwd)
            logs.append("removed bad origin; will try gh repo create")
            has_origin = False
        else:
            return _finish("fail")

    if has_origin:
        return _finish("ok")

    code, ghv = _run(["gh", "--version"], repo_cwd)
    if code != 0:
        logs.append(
            "no usable origin and `gh` not available. "
            "Add a remote and push, or install GitHub CLI and re-run SHIP."
        )
        return _finish("skip")

    code, auth = _run(["gh", "auth", "status"], repo_cwd, timeout=30)
    logs.append(f"gh auth status exit={code}\n{auth[-400:]}")
    if code != 0:
        logs.append("Run: gh auth login   then re-run Cipher with SHIP.")
        return _finish("skip")

    name = workspace.name.replace(" ", "-").lower() or "cipher-project"
    # Run from repo_cwd so gh sees a git repository
    code, out = _run(
        [
            "gh",
            "repo",
            "create",
            name,
            "--private",
            "--source=.",
            "--remote=origin",
            "--push",
        ],
        repo_cwd,
        timeout=90,
    )
    logs.append(f"gh repo create exit={code}\n{out[-800:]}")
    if code != 0:
        # name taken — try unique suffix
        import time as _time

        alt = f"{name}-{int(_time.time()) % 100000}"
        code3, out3 = _run(
            [
                "gh",
                "repo",
                "create",
                alt,
                "--private",
                "--source=.",
                "--remote=origin",
                "--push",
            ],
            repo_cwd,
            timeout=90,
        )
        logs.append(f"gh repo create retry ({alt}) exit={code3}\n{out3[-500:]}")
        if code3 != 0:
            code2, out2 = _run(["git", "push", "-u", "origin", "HEAD"], repo_cwd, timeout=90)
            logs.append(f"fallback push exit={code2}\n{out2[-500:]}")
            if code2 != 0:
                return _finish("fail")
    code2, runs = _run(["gh", "run", "list", "--limit", "3"], repo_cwd, timeout=60)
    if code2 == 0 and (runs or "").strip():
        logs.append("gh run list:\n" + runs[:800])
    return _finish("ok")


def _record_last_ship(workspace: Path, status: str, detail: str) -> None:
    """Persist ship outcome so later consult turns (and phone) know the truth."""
    try:
        d = Path(workspace) / ".cipher"
        d.mkdir(parents=True, exist_ok=True)
        url = ""
        for ln in (detail or "").splitlines():
            if "https://github.com/" in ln:
                url = ln.strip()
                break
        text = (
            f"# Last ship\n"
            f"- status: {status}\n"
            f"- url: {url or '(none)'}\n"
            f"- detail:\n```\n{(detail or '')[-1500:]}\n```\n"
        )
        (d / "last_ship.md").write_text(text, encoding="utf-8")
        # One AGENTS.md bullet
        agents = Path(workspace) / "AGENTS.md"
        bullet = f"- ship {status}" + (f": {url}" if url else "")
        if agents.is_file():
            body = agents.read_text(encoding="utf-8", errors="replace")
            if "## Recent agent changes" in body:
                body = body.replace(
                    "## Recent agent changes",
                    "## Recent agent changes\n" + bullet,
                    1,
                )
            else:
                body = body.rstrip() + "\n\n## Recent agent changes\n" + bullet + "\n"
            agents.write_text(body, encoding="utf-8")
        else:
            agents.write_text(
                "# Project\n\n## Recent agent changes\n" + bullet + "\n",
                encoding="utf-8",
            )
    except Exception:
        pass


def _ship_phone_summary(status: str, detail: str) -> str:
    url = ""
    for ln in (detail or "").splitlines():
        if "https://github.com/" in ln:
            url = ln.strip().split()[0] if ln.strip().startswith("http") else ln.strip()
            # extract URL if embedded
            m = re.search(r"https://github\.com/[^\s]+", ln)
            if m:
                url = m.group(0).rstrip(".,)")
            break
    if status == "ok":
        if url:
            return f"Pushed to GitHub successfully. Repo: {url}"
        return "Pushed to GitHub successfully. Check your GitHub account for the new or updated repo."
    if status == "skip":
        return "Ship skipped. Nothing was pushed."
    # fail
    tail = (detail or "").strip().splitlines()
    last = tail[-1] if tail else "unknown error"
    return f"Ship failed: {last[:180]}. Nothing new was pushed."


def _after_gates_success(report, workspace: Path, user_request: str) -> None:
    """Optional SHIP after green gates (synthesizer owns yes/no)."""
    phone = (os.getenv("CIPHER_PHONE") or "").strip().lower() in ("1", "true", "yes", "on")
    low = (user_request or "").lower()
    explicit_ship = _is_ship_only_request(user_request) or any(
        h in low
        for h in (
            "ship", "push to github", "push it", "commit and push",
            "deploy to github", "publish to github", "create a repo",
            "push to get up", "get hub", "github",
        )
    ) and any(w in low for w in ("push", "ship", "publish", "deploy", "repo"))

    if phone and not explicit_ship:
        report_phase(report, "SHIP", "skip", "phone mode — say 'ship to github' when you want push")
        try:
            from phone_link import notify_phone
            notify_phone("Done. Say ship to github if you want a commit/push.", kind="system")
        except Exception:
            pass
        mission_close(report, success=True)
        return

    # Phone ship-only: user already ordered push by voice — do not wait for a second Yes
    approve = True
    if phone and _is_ship_only_request(user_request):
        progress("committing & pushing…")
        approve = True
    elif phone and explicit_ship:
        # Still ask once, but default is shorter path via maybe_approve_ship
        approve = maybe_approve_ship(report)
    else:
        approve = maybe_approve_ship(report)

    if approve:
        if is_verbose():
            print("\n" + "=" * 72)
            print("CIPHER PHASE: SHIP (git commit → push / gh)")
            print("=" * 72)
        else:
            progress("committing & pushing…")
        status, detail = _ship_phase(workspace, user_request)
        report_phase(report, "SHIP", status if status != "ok" else "ok", detail[-600:])
        _record_last_ship(workspace, status, detail or "")
        if is_verbose():
            print(detail[-2000:] if detail else "")
        else:
            tail = (detail or "").strip().splitlines()
            useful = [ln for ln in tail if ln.strip()][-4:]
            for ln in useful:
                print(f"  {ln[:120]}")
        # Always tell the phone the real outcome (not a stale agent answer)
        if phone:
            try:
                from phone_link import notify_phone
                summary = _ship_phone_summary(status, detail or "")
                notify_phone(summary, kind="answer")
                print(f"[phone] ship summary sent len={len(summary)}", flush=True)
            except Exception as e:
                print(f"[phone] ship summary failed: {e}", flush=True)
    else:
        report_phase(report, "SHIP", "skip", "user declined or CIPHER_NO_SHIP")
        if phone:
            try:
                from phone_link import notify_phone
                notify_phone("Ship cancelled — nothing was pushed.", kind="answer")
            except Exception:
                pass
    mission_close(report, success=True)




def _is_ship_only_request(user_request: str) -> bool:
    """True when the user only wants git commit/push/gh — not a code mission."""
    low = (user_request or "").strip().lower()
    if not low:
        return False
    # Questions about deploy/ship are consult, not ship
    if low.startswith((
        "did ", "do ", "does ", "is ", "are ", "was ", "were ",
        "can ", "could ", "would ", "will ", "what ", "why ", "how ",
        "when ", "where ", "who ", "tell me", "explain",
    )):
        return False
    # Must look like an imperative ship/publish (tight — avoid "on github" alone)
    ship_hints = (
        "ship this", "ship it", "ship the", "ship to",
        "push to github", "push to git", "push it", "push this",
        "push the code", "push the repo", "push the project",
        "publish to github", "publish this",
        "create a repo", "create repo", "create a repository",
        "git push", "commit and push", "commit then push", "force push",
        "deploy this", "deploy the project", "deploy to github",
        "deploy on github", "deploy it on github",
        # voice dictation: "get up" / "get hub" ≈ github
        "push to get up", "push it to get up", "push to get hub",
        "to get up", "to get hub", "on get up", "on github",
    )
    voice_github = ("github" in low or "get up" in low or "get hub" in low or "git hub" in low)
    voice_push = any(w in low for w in ("push", "ship", "publish", "deploy", "repo", "repository"))
    if not any(h in low for h in ship_hints) and not re.match(
        r"^(ship|push|publish|deploy)\b", low
    ):
        if not (voice_github and voice_push):
            return False
    # Exclude clear build/fix language
    code_hints = (
        "build ", "fix ", "add a", "add the", "implement", "refactor",
        "create a cli", "create a package", "write a", "from scratch",
        "pytest", "feature", "bug", "test the",
    )
    if any(h in low for h in code_hints):
        return False
    return True




def _hard_implement_cues(low: str) -> bool:
    """Strong build/write signals — always beat persona / soft consult phrasing."""
    cues = (
        "write the complete",
        "write a complete",
        "write the full",
        "need you to write",
        "i need you to write",
        "pipeline script",
        "complete phase",
        "phase 1",
        "phase1",
        "data ingestion",
        "feature engineering",
        "strict technical specifications",
        "copy-pasteable script",
        "copy pasteable script",
        "from scratch",
        "build a ",
        "build the ",
        "build me ",
        "implement ",
        "refactor ",
        "fix the bug",
        "fix failing",
        "add a feature",
        "create a package",
        "create a cli",
        "write a short agents.md",
        "write agents.md",
        "overwrite ",
        "rewrite ",
        "replace completely",
        "replace the dummy",
    )
    return any(c in low for c in cues)


def _looks_like_implement(user_request: str) -> bool:
    """True when the user clearly wants code/content changes."""
    low = (user_request or "").strip().lower()
    if not low:
        return False
    # Hard build/write wins even if the message also has "act as" / explain-ish tone
    if _hard_implement_cues(low):
        return True
    if _strong_consult_request(user_request):
        return False
    cues = (
        "build ", "fix ", "implement", "refactor", "add ", "create ",
        "write ", "append ", "replace ", "from scratch", "pytest",
        "update the", "change the", "edit ", "ship this",
        "pipeline", "featuriz", "ingestion",
    )
    return any(c in low for c in cues)


def _strong_consult_request(user_request: str) -> bool:
    """True when the ask is clearly Q&A / explain — must not become a build."""
    low = (user_request or "").strip().lower()
    if not low:
        return False

    # Spec / deliverable language always wins over role-play preambles ("Act as an expert…")
    if _hard_implement_cues(low):
        return False

    # Explicit edit/implement intent wins over soft words like "summarize the change"
    hard_edit = (
        "append ", "append '", 'append "',
        "change the", "change this", "edit ", "modify ",
        "implement ", "refactor ", "fix the", "fix a",
        "add a ", "add the ", "add '",
        "create a ", "write a ", "update the code",
        "touch as few", "only in that one place",
        "do not change app code",
    )
    hard_build = (
        "build a ", "build the ", "build me ", "from scratch",
    )
    # If user clearly orders a code/content edit, this is NOT consult-only
    edit_orders = (
        "append ",
        "replace ",
        "rename ",
        "delete the",
        "remove the",
        "implement ",
        "refactor ",
        "fix the bug",
        "fix failing",
        "add a feature",
        "build a ",
        "build the ",
        "from scratch",
        "create a package",
        "create a cli",
        "write a short agents.md",
        "write agents.md",
        "write a short contributing",
        "only in that one place",
        "touch as few files",
        "write the complete",
        "pipeline script",
        "phase 1",
        "data ingestion",
        "feature engineering",
    )
    if any(e in low for e in edit_orders):
        return False

    consult_cues = (
        "how does", "how do ", "how is ", "how are ", "how it works", "how this works",
        "how the app", "how the project", "how this project",
        "what does", "what is ", "what are ", "what's ", "whats ",
        "why does", "why is ", "why are ",
        "explain", "elucidate", "recapitulate",
        "describe", "walk me through", "walk through", "overview of",
        "help me understand", "tell me about", "tell me how",
        "in a short", "in two short", "in plain english", "in simple terms",
        "two short paragraphs", "one short paragraph", "short paragraph",
        "can you explain", "could you explain", "please explain",
        "document how", "clarify ",
        "do not install", "don't install", "dont install", "without installing",
        "do not edit", "don't edit", "read only", "read-only", "no code changes",
        "find where",  # locate-only unless combined with edit_orders (already returned False)
    )
    # "summarize" alone is consult; "summarize the exact file and change" WITH append is edit
    if "summarize" in low or "summarise" in low:
        if any(e in low for e in ("append ", "change ", "edit ", "modify ", "implement ")):
            return False
        return True

    if any(c in low for c in consult_cues):
        hard_build = (
            "build a ", "build the ", "from scratch", "implement ", "refactor ",
            "fix the bug", "fix failing", "add a feature", "create a package",
        )
        if any(h in low for h in hard_build) and not any(q in low for q in ("could you", "can you", "what could", "is it possible")):
            return False
        # "find where" + explicit mutate
        if "find where" in low and any(
            x in low for x in ("append ", "change ", "edit ", "modify ", "replace ")
        ):
            return False
        return True
    if "?" in (user_request or "") and not any(
        x in low for x in ("build ", "fix ", "implement ", "refactor ", "add a ", "append ")
    ):
        return True
    return False


def _heuristic_mission_mode(user_request: str) -> str:
    """Fallback when LLM classifier is unavailable or returns garbage."""
    text = (user_request or "").strip()
    low = text.lower()
    if not low:
        return "implement"

    if _is_ship_only_request(text):
        return "ship"

    # Consult BEFORE implement — "do not install" must never force a build
    if _strong_consult_request(text):
        return "consult"

    implement_phrases = (
        "build ", "build a", "build the", "from scratch", "implement", "refactor",
        "fix the", "fix a", "fix bug", "add a", "add the", "add support",
        "create a", "create the", "write a", "write the", "generate ",
        "migrate", "scaffold",
        "make it ", "make a ", "wire up", "integrate",
        "npm install", "pip install", "pnpm install", "yarn install",
        "install dependencies", "install deps", "install packages",
        "update the code", "change the code", "rename ", "delete the",
        "remove the", "patch ", "repair", "debug and fix", "failing test",
        "tests pass", "all tests", "ci.yml", "github actions",
        "pull request", "merge ", "bootstrap",
    )
    implement_tokens = {
        "build", "implement", "refactor", "scaffold",
        "fix", "patch", "migrate", "bootstrap", "rewrite", "generate",
    }
    for ph in implement_phrases:
        if ph in low:
            return "implement"
    tokens = set(re.findall(r"[a-z0-9_]+", low))
    if tokens & implement_tokens:
        return "implement"
    if low.startswith(("add ", "create ", "write ", "make ", "fix ", "build ", "implement ")):
        return "implement"

    if "?" in text:
        return "consult"
    return "implement"


def _llm_classify_mission(user_request: str):
    """
    One cheap chat completion -> ship | consult | implement.
    Primary intent path. Returns None on failure (caller may use heuristic).
    Optional CIPHER_INTENT_MODEL when main model rejects bare chat (e.g. agentic-only free).
    """
    load_env()
    key = (os.getenv("LLM_API_KEY") or os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        if is_verbose():
            print("[cipher] intent LLM skipped: no API key")
        return None
    base = (os.getenv("LLM_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
    # Prefer a dedicated classifier model when set (works when agent model is harness-only)
    model = (
        (os.getenv("CIPHER_INTENT_MODEL") or "").strip()
        or (os.getenv("LLM_MODEL") or os.getenv("CIPHER_MODEL") or "").strip()
    )
    if not model:
        if is_verbose():
            print("[cipher] intent LLM skipped: no LLM_MODEL")
        return None
    base_l = base.lower()
    if "openrouter.ai" in base_l and model.lower().startswith("openrouter/"):
        model = model.split("/", 1)[1]

    system = (
        "You are a mission router for a coding agent. "
        "Reply with EXACTLY one word: ship OR consult OR implement.\n"
        "ship = user only wants git commit/push/publish to GitHub; no code work.\n"
        "consult = read-only: explain, verify, answer questions, capability/opinion; "
        "no file edits. Status checks (is it done? do tests pass?) are consult.\n"
        "implement = user wants files changed NOW: build, fix, add feature, write/edit.\n"
        "Locate-then-change = implement. "
        "Words like build/test/from-scratch in a QUESTION about capability or past work "
        "still mean consult, not implement.\n"
        "Examples:\n"
        "Q: what is this project? A: consult\n"
        "Q: is it done? do tests pass? are you sure? A: consult\n"
        "Q: could you build git or an OS from scratch? A: consult\n"
        "Q: build a small invoice CLI under src/ A: implement\n"
        "Q: add feature X keep tests green A: implement\n"
        "Q: ship this to github A: ship\n"
        "No other words."
    )
    user = "Request:\n" + (user_request or "")[:2000]

    url = base + "/chat/completions"
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    }
    if "openrouter" in base.lower():
        headers["HTTP-Referer"] = "https://github.com/cipher-solo"
        headers["X-Title"] = "Cipher-Intent"

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "max_tokens": 16,
    }

    try:
        import urllib.request
        import urllib.error

        data_bytes = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", errors="replace")[:400]
            if is_verbose() or he.code not in (400, 403):
                print("[cipher] intent LLM HTTP %s: %s" % (he.code, err_body[:180]))
            return None

        data = json.loads(raw)
        if data.get("error"):
            if is_verbose():
                print("[cipher] intent LLM API error: %s" % (data.get("error"),))
            return None
        choices = data.get("choices") or []
        if not choices:
            return None
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if content is None:
            content = choices[0].get("text") or ""
        content = str(content).strip().lower()
        if not content or content == "none":
            return None
        token = re.split(r"[\s,.;:!?]+", content)[0]
        if token in ("ship", "push", "publish"):
            return "ship"
        if token in ("consult", "ask", "explain", "readonly", "read"):
            return "consult"
        if token in ("implement", "build", "code", "fix", "edit", "write"):
            return "implement"
        if "ship" in content and "implement" not in content:
            return "ship"
        if "consult" in content and "implement" not in content:
            return "consult"
        if "implement" in content:
            return "implement"
        if is_verbose():
            print("[cipher] intent LLM unparsed: %r" % (content[:80],))
        return None
    except Exception as e:  # noqa: BLE001
        if is_verbose():
            print("[cipher] intent LLM failed (%s)" % type(e).__name__)
        return None


def _llm_classify_risk(user_request: str) -> tuple[str, str]:
    """
    Phone / remote safety: LLM judges whether the request needs human approval.
    Returns (level, reason) where level is safe | risky.
    On API failure returns ("unknown", "") so caller can choose policy.
    """
    load_env()
    key = (os.getenv("LLM_API_KEY") or os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        return ("unknown", "no API key")
    base = (os.getenv("LLM_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
    model = (
        (os.getenv("CIPHER_INTENT_MODEL") or "").strip()
        or (os.getenv("LLM_MODEL") or os.getenv("CIPHER_MODEL") or "").strip()
    )
    if not model:
        return ("unknown", "no model")
    base_l = base.lower()
    if "openrouter.ai" in base_l and model.lower().startswith("openrouter/"):
        model = model.split("/", 1)[1]

    system = (
        "You gate remote coding-agent actions from a phone. "
        "Reply with EXACTLY two lines:\n"
        "LINE1: safe OR risky\n"
        "LINE2: one short plain-English reason (max 12 words)\n"
        "risky = irreversible or high-damage if wrong: force-push, mass delete, wipe DB, "
        "drop tables, format disk, leak secrets, destroy repo history, rm -rf of large trees, "
        "pushing to main without review when that is the only branch, installing unknown "
        "packages from a random URL, or anything a careful eng would want a second human Yes for.\n"
        "safe = normal build, edit, fix, explain, test, commit (non-force), small refactors, "
        "read-only questions, adding features the user clearly asked for.\n"
        "When unsure, prefer risky. Do not invent extra lines."
    )
    user = (user_request or "").strip()[:1500]
    try:
        import urllib.request
        import json as _json
        body = _json.dumps({
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": 40,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://cipher.local",
                "X-Title": "Cipher risk gate",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="replace"))
        content = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        ).strip()
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        if not lines:
            return ("unknown", "empty model reply")
        token = re.split(r"[\s,.;:!?]+", lines[0].lower())[0]
        reason = lines[1] if len(lines) > 1 else content[:80]
        if token in ("risky", "danger", "dangerous", "unsafe", "critical"):
            return ("risky", reason[:120])
        if token in ("safe", "ok", "allow", "normal"):
            return ("safe", reason[:120])
        # ambiguous → treat as risky (phone is remote)
        return ("risky", reason[:120] or "ambiguous classifier reply")
    except Exception as e:  # noqa: BLE001
        return ("unknown", type(e).__name__)


def _phone_needs_approval(user_request: str) -> tuple[bool, str]:
    """
    Primary: LLM risk gate. Fallback: only if API fails, a thin keyword net
    (last resort — not the product brain).
    """
    level, reason = _llm_classify_risk(user_request)
    if level == "risky":
        return True, reason or "model flagged risk"
    if level == "safe":
        return False, reason or "model ok"
    # unknown / API fail — thin fallback, prefer asking on phone rather than silent
    try:
        from phone_link import risky_phone_request
        if risky_phone_request(user_request):
            return True, "API risk-check failed; keyword fallback matched"
    except Exception:
        pass
    # Phone + unknown: do NOT block normal work; log only
    if is_verbose():
        print(f"[cipher] risk gate unknown ({reason}) — allowing without extra prompt")
    return False, reason or "unknown"


def _mission_mode(user_request: str) -> str:
    """
    Route ship | consult | implement.
    Order: CIPHER_MODE env -> intent LLM (primary) -> thin heuristic (fallback only).
    Hardcoded phrases are last resort when the classifier API fails — not the main brain.
    """
    forced = (os.getenv("CIPHER_MODE") or "").strip().lower()
    if forced in ("consult", "ask", "explain", "readonly", "read-only"):
        if is_verbose():
            print("[cipher] intent source: env -> consult")
        return "consult"
    if forced in ("ship", "push", "publish"):
        if is_verbose():
            print("[cipher] intent source: env -> ship")
        return "ship"
    if forced in ("implement", "build", "code"):
        if is_verbose():
            print("[cipher] intent source: env -> implement")
        return "implement"

    no_llm = (os.getenv("CIPHER_NO_INTENT_LLM") or "").strip().lower() in ("1", "true", "yes")
    if not no_llm:
        llm_mode = _llm_classify_mission(user_request)
        if llm_mode in ("consult", "implement", "ship"):
            if is_verbose():
                print("[cipher] intent source: llm -> %s" % llm_mode)
            else:
                # Quiet: one short line so failures are debuggable without -v
                if is_verbose():
                    progress("Intent: %s (llm)" % llm_mode)
            return llm_mode

    mode = _heuristic_mission_mode(user_request)
    if is_verbose():
        print("[cipher] intent source: heuristic-fallback -> %s" % mode)
    else:
        if is_verbose():
            progress("Intent: %s (fallback)" % mode)
    return mode



def _last_ship_blob(workspace: Path) -> str:
    p = Path(workspace) / ".cipher" / "last_ship.md"
    if not p.is_file():
        return "(no ship recorded this session)"
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:800]
    except Exception:
        return "(unreadable)"



def _sanitize_finish_message(text: str) -> str:
    """Drop tool/chrome fragments that leak into phone/CLI summaries."""
    if not text:
        return ""
    if _looks_like_source_dump(text):
        # Keep only lines that look like human prose
        kept: list[str] = []
        for ln in text.splitlines():
            s = ln.strip()
            if not s:
                continue
            if _looks_like_source_dump(s):
                continue
            if s.startswith(("def ", "class ", "return ", "if ", "for ", "from ", "import ")):
                continue
            if len(s) > 20 and not s.endswith(":") and " = " not in s[:24]:
                kept.append(s)
        text = "\n".join(kept)
        if not text.strip():
            return ""
    bad_sub = (
        "process.exit",
        "run() ? 0 : 1",
        "file_editor:",
        "Action: FileEditor",
        "Agent Action",
        "Observation",
        "Tokens:",
        "###PS1JSON###",
        "Thought:",
        "kind: \"FileEditor",
    )
    out: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            if out and out[-1] != "":
                out.append("")
            continue
        if any(b in s for b in bad_sub):
            continue
        low = s.lower()
        if low.startswith("summary:") and any(
            k in low for k in ("file_editor", "terminal", "tool")
        ):
            continue
        if s.endswith(';"') and " " not in s.strip(';"'):
            continue
        # collapse internal runs of spaces (uneven paste from logs)
        if "  " in s and not s.startswith(("•", "-", "*")):
            s = re.sub(r"[ \t]{2,}", " ", s)
        out.append(s)
    cleaned: list[str] = []
    blank = 0
    for s in out:
        if not s:
            blank += 1
            if blank <= 1:
                cleaned.append(s)
            continue
        blank = 0
        cleaned.append(s)
    return "\n".join(cleaned).strip()


def _phone_finish_style() -> str:

    """When supervising from phone: agent writes the human voice, not phone_link."""
    if (os.getenv("CIPHER_PHONE") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return ""
    return """
PHONE SUPERVISION (user is on a phone / may hear this aloud):
- Finish message = what they read AND hear. Write like a clear human, not a log dump.
- Structure: 3-6 short sentences covering what they asked (what it is, how it works, limits if relevant).
- Plain English. No file paths, no line numbers, no backticks, no BROKEN FILE/CAUSE/VERIFY in the spoken body.
- You may put VERIFY on its own last line after the human summary if needed for the laptop.
- Example tone: "It's a concurrent rate limiter in Go. It uses a token bucket so only so many requests pass per second. Concurrent calls are safe because a lock guards the token count. Ten demo requests show some allowed and some blocked."
- Still be accurate. Do not invent features.
"""

def _consult_message(user_request: str, workspace: Path, pre: str) -> str:
    return f"""USER REQUEST (CONSULT / READ-ONLY — not a build mission):
{user_request}

WORKSPACE: {workspace}

PRE-RUN (context only; do not treat as a fix contract unless they asked to fix):
{pre}

LAST SHIP RECORD:
{_last_ship_blob(workspace)}

MODE: CONSULT
You answer questions about the existing codebase. You do NOT implement features,
do NOT refactor for its own sake, do NOT create PLAN.md for a build, do NOT ship.

Allowed:
1) Inventory with Get-ChildItem (PowerShell)
2) Read files with Get-Content or file_editor view
3) Optionally run read-only checks (e.g. pytest -q) if useful to describe behavior
4) Put the full answer in your final finish message (plain language)
{_phone_finish_style()}
Forbidden:
- file_editor create / str_replace / insert (no code changes)
- Writing new files, commits, or "improvements" the user did not ask for
- Heredocs, bash, &&, rm -f

WINDOWS: Get-ChildItem / Get-Content only. One command per terminal call.

When done, finish with a clear answer for the user, then:
BROKEN FILE: none
CAUSE: consult complete (read-only)
"""



def _workspace_has_diff(workspace: Path) -> bool:
    """True if agent likely edited; if not a git repo, assume yes (run gates)."""
    code, _ = _run(["git", "rev-parse", "--is-inside-work-tree"], workspace, timeout=15)
    if code != 0:
        return True
    code, out = _run(["git", "status", "--porcelain"], workspace, timeout=30)
    if code != 0:
        return True
    return bool((out or "").strip())



def _git_changed_files(workspace: Path, limit: int = 30) -> list[str]:
    # No repo → no porcelain hang / empty
    if not (workspace / ".git").is_dir():
        return []
    code, out = _run(["git", "status", "--porcelain", "-uall"], workspace, timeout=8)
    if code != 0 or not (out or "").strip():
        return []
    files: list[str] = []
    for line in out.splitlines():
        if not line or len(line) < 4:
            continue
        # porcelain v1: two status chars, space, path (paths with spaces are rare)
        path = line[3:].strip()
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1]
        if " -> " in path:
            path = path.split(" -> ", 1)[-1].strip()
        if path and path not in files:
            files.append(path)
        if len(files) >= limit:
            break
    return files


def _git_status_set(workspace: Path) -> set[str]:
    return set(_git_changed_files(workspace, limit=200))


def _git_diff_stat(workspace: Path) -> str:
    if not (workspace / ".git").is_dir():
        return ""
    code, out = _run(["git", "diff", "--stat", "HEAD"], workspace, timeout=8)
    if code != 0 or not (out or "").strip():
        code, out = _run(["git", "diff", "--stat"], workspace, timeout=8)
    if code != 0 or not (out or "").strip():
        files = _git_changed_files(workspace, limit=15)
        if not files:
            return ""
        return "changed: " + ", ".join(files[:12])
    lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
    if len(lines) > 12:
        lines = lines[:10] + ["…"] + lines[-1:]
    return "\n".join(lines)[:900]


def _git_diff_brief(workspace: Path, max_lines: int = 35) -> str:
    if not (workspace / ".git").is_dir():
        return ""
    code, out = _run(["git", "diff", "--no-color", "-U1", "HEAD"], workspace, timeout=10)
    if code != 0 or not (out or "").strip():
        code, out = _run(["git", "diff", "--no-color", "-U1"], workspace, timeout=10)
    if not (out or "").strip():
        return ""
    lines = out.splitlines()
    body = "\n".join(lines[:max_lines])
    if len(lines) > max_lines:
        body += f"\n… ({len(lines) - max_lines} more lines)"
    return body[:3500]


def _recent_workspace_files(workspace: Path, limit: int = 15, within_sec: int = 1200) -> list[str]:
    """When git is empty: product files touched recently."""
    import time as _time
    root = Path(workspace)
    skip = {".git", ".cipher", ".pytest_cache", "__pycache__", "node_modules", ".venv", "venv"}
    exts = {
        ".py", ".go", ".rs", ".js", ".ts", ".tsx", ".jsx", ".md", ".toml", ".json",
        ".cpp", ".h", ".c", ".java", ".kt", ".html", ".css", ".txt",
    }
    now = _time.time()
    found: list[tuple[float, str]] = []
    try:
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if any(part in skip for part in path.parts):
                continue
            if path.suffix.lower() not in exts and path.name not in ("Makefile", "Dockerfile", "README", "README.md"):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if now - mtime > within_sec:
                continue
            try:
                rel = str(path.relative_to(root)).replace("\\", "/")
            except ValueError:
                continue
            found.append((mtime, rel))
    except OSError:
        pass
    found.sort(key=lambda x: -x[0])
    return [r for _, r in found[:limit]]



def _files_touched_since(workspace: Path, since_ts: float, limit: int = 20) -> list[str]:
    """Files modified at/after since_ts (this mission)."""
    ws = workspace.resolve()
    skip_parts = {
        ".git", ".cipher", "node_modules", "__pycache__", ".pytest_cache",
        "dist", "build", ".venv", "venv",
    }
    found: list[tuple[float, str]] = []
    try:
        for root, dirs, files in os.walk(ws):
            dirs[:] = [d for d in dirs if d not in skip_parts and not d.startswith('.')]
            for name in files:
                if name.endswith((".pyc", ".map", ".log")):
                    continue
                fp = Path(root) / name
                try:
                    mtime = fp.stat().st_mtime
                except OSError:
                    continue
                if mtime + 0.05 < since_ts:
                    continue
                rel = str(fp.relative_to(ws)).replace("\\", "/")
                found.append((mtime, rel))
    except Exception:
        return []
    found.sort(key=lambda x: -x[0])
    return [r for _, r in found[:limit]]


def _phone_files_touched_payload(workspace: Path, since_ts: float | None = None) -> str:
    product: list[str] = []
    if since_ts is not None:
        product = _files_touched_since(workspace, since_ts, limit=20)
    if not product:
        files = _git_changed_files(workspace, limit=20)
        product = [
            f for f in files
            if not f.replace("\\", "/").startswith(".cipher/")
            and not f.endswith(".pyc")
            and ".pytest_cache" not in f
        ]
        if len(product) > 8:
            recent = _files_touched_since(workspace, time.time() - 7200, limit=20)
            if recent:
                product = recent
    if not product:
        product = _recent_workspace_files(workspace, limit=12, within_sec=7200)
    stat = _git_diff_stat(workspace)
    parts: list[str] = []
    if product:
        line = "changed: " + ", ".join(product[:14])
        if len(product) > 14:
            line += f" (+{len(product) - 14} more)"
        parts.append(line)
    if stat and not stat.startswith("changed:"):
        last = stat.strip().splitlines()[-1]
        if any(k in last.lower() for k in ("file", "insertion", "deletion")):
            parts.append(last)
    if not parts:
        return "changed: (none detected — git init helps full diff)"
    return "\n".join(parts).strip()


def _notify_phone_phase_b(workspace: Path, since_ts: float | None = None) -> None:
    """Always push something to the phone when user asks Show diff — never silent."""
    try:
        from phone_link import phone_enabled, notify_phone
    except Exception:
        return
    if not phone_enabled():
        return
    try:
        headline = _phone_files_touched_payload(workspace, since_ts=since_ts)
        if not headline:
            # Wider recent window + explicit empty state
            recent = _recent_workspace_files(workspace, limit=15, within_sec=86400)
            if recent:
                headline = "recent files: " + ", ".join(recent[:12])
            else:
                headline = "No file changes detected (clean git and no recent edits)."
        notify_phone(headline, kind="diff")
        try:
            progress(f"phone diff headline: {headline[:120]}")
        except Exception:
            pass
        brief = _git_diff_brief(workspace, max_lines=40)
        if brief and len(brief.strip()) > 8:
            notify_phone(brief, kind="diff_body", max_len=4000)
            try:
                progress(f"phone diff body: {len(brief)} chars")
            except Exception:
                pass
        else:
            # Still send a short body so Detailed mode has content
            files = _git_changed_files(workspace, limit=20) or _recent_workspace_files(
                workspace, limit=12, within_sec=86400
            )
            if files:
                body = "Files:\n" + "\n".join(f"- {f}" for f in files[:20])
                notify_phone(body, kind="diff_body", max_len=2000)
            else:
                notify_phone(
                    "No unified diff available (nothing to compare, or not a git change).",
                    kind="diff_body",
                    max_len=500,
                )
    except Exception as e:
        try:
            notify_phone(f"Diff failed: {type(e).__name__}: {e}", kind="diff")
            progress(f"phone diff error: {e}")
        except Exception:
            pass


def _notify_phone_raw_log(workspace: Path, max_chars: int = 6000) -> None:
    try:
        from phone_link import phone_enabled, notify_phone
    except Exception:
        return
    if not phone_enabled():
        return
    log = Path(workspace) / ".cipher" / "last_solo.log"
    if not log.is_file():
        notify_phone("No .cipher/last_solo.log yet.", kind="raw")
        return
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        notify_phone(f"Could not read log: {e}", kind="raw")
        return
    tail = text[-max_chars:] if len(text) > max_chars else text
    if not tail.strip():
        notify_phone("Log is empty.", kind="raw")
        return
    notify_phone(tail, kind="raw", max_len=8000)


def _cipher_dir_files(workspace: Path) -> set[str]:
    """Paths under .cipher/ (gitignored — must track separately)."""
    root = Path(workspace) / ".cipher"
    if not root.is_dir():
        return set()
    out: set[str] = set()
    try:
        for path in root.rglob("*"):
            if path.is_file():
                try:
                    rel = str(path.relative_to(workspace)).replace("\\", "/")
                except ValueError:
                    continue
                # skip huge logs for "new file" product signal? still count hello.txt/me.txt
                out.add(rel)
    except OSError:
        pass
    return out


def _snapshot_touch_set(workspace: Path) -> set[str]:
    """Git-visible changes + .cipher files (ignored by git)."""
    return _git_status_set(workspace) | _cipher_dir_files(workspace)



def _read_last_finish_from_log(workspace: Path) -> str:
    log_path = Path(workspace) / ".cipher" / "last_solo.log"
    if not log_path.is_file():
        return ""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    # reuse extractor if present
    try:
        ans = _extract_finish_message(text)
        if ans:
            return _sanitize_finish_message(ans).strip()[:2000]
    except Exception:
        pass
    return ""


def _write_last_mission(
    workspace: Path,
    user_request: str,
    *,
    kind: str,
    changed_files: list[str] | None = None,
    finish_summary: str = "",
) -> None:
    """
    Record recent agent work in AGENTS.md (running log) — not a one-shot-only file.
    Also writes a thin .cipher/last_mission.md for quick load; AGENTS.md is source of truth.
    """
    files = list(changed_files or [])
    # Phase E1: short durable bullets
    req = (user_request or "").strip().replace('\n', " ")
    if len(req) > 80:
        req = req[:77] + "..."
    summary = (finish_summary or "").strip().replace('\n', " ")
    for noise in ("BROKEN FILE:", "CAUSE:", "BROKEN FILE: none"):
        summary = summary.replace(noise, " ")
    while "  " in summary:
        summary = summary.replace("  ", " ")
    summary = summary.strip()
    if len(summary) > 120:
        summary = summary[:117] + "..."
    from datetime import datetime, timezone

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    short_files = []
    for f in files[:5]:
        f = str(f).replace("\\", "/").strip()
        if not f or f.startswith("("):
            continue
        short_files.append(f.split("/")[-1])
    if short_files:
        file_bit = ", ".join(short_files)
        if len(files) > 5:
            file_bit += ", …"
    else:
        file_bit = "read-only" if kind != "edit" else "files"
    body = summary or req
    bullet = f"- {ts} [{kind}] {file_bit} — {body}"

    # --- AGENTS.md running "Recent agent changes" (edits only) ---
    if kind == "edit":
        agents = Path(workspace) / "AGENTS.md"
        section_header = "## Recent agent changes"
        try:
            if agents.is_file():
                text = agents.read_text(encoding="utf-8", errors="replace")
            else:
                text = (
                    "# AGENTS.md\n\n"
                    "Project notes for Cipher / coding agents.\n\n"
                    f"{section_header}\n\n"
                )
            if section_header not in text:
                text = text.rstrip() + f"\n\n{section_header}\n\n"
            parts = text.split(section_header, 1)
            head, tail = parts[0], parts[1]
            lines = tail.splitlines(True)
            i = 0
            while i < len(lines) and lines[i].strip() == "":
                i += 1
            rest = lines[i:]
            bullets = []
            other = []
            hit_other = False
            for ln in rest:
                if not hit_other and ln.lstrip().startswith("- "):
                    bullets.append(ln if ln.endswith("\n") else ln + "\n")
                else:
                    hit_other = True
                    other.append(ln)
            bullets.insert(0, bullet + "\n")
            bullets = bullets[:10]  # Phase E1
            new_text = (
                head
                + section_header
                + "\n\n"
                + "".join(bullets)
                + ("" if not other else "".join(other))
            )
            if not new_text.endswith("\n"):
                new_text += "\n"
            agents.write_text(new_text, encoding="utf-8")
        except OSError:
            pass

    # thin mirror for loaders that already look at .cipher/
    cipher_dir = Path(workspace) / ".cipher"
    try:
        cipher_dir.mkdir(parents=True, exist_ok=True)
        (cipher_dir / "last_mission.md").write_text(
            f"# Last mission\n\n{bullet}\n\nSee AGENTS.md → Recent agent changes for history.\n",
            encoding="utf-8",
        )
    except OSError:
        pass

    gi = Path(workspace) / ".gitignore"
    try:
        if gi.is_file():
            g = gi.read_text(encoding="utf-8", errors="replace")
            if ".cipher/" not in g and ".cipher" not in g:
                gi.write_text(g.rstrip() + "\n.cipher/\n", encoding="utf-8")
    except OSError:
        pass


def _unified_solo_message(user_request: str, workspace: Path, pre: str) -> str:
    """Single agent loop: model decides read-only vs edit inside the mission."""
    lock = ""
    # Prefer IMPLEMENT when hard build/write cues present (beats persona preambles)
    if _looks_like_implement(user_request):
        lock = (
            "\n*** PHASE A LOCK: IMPLEMENT ***\n"
            "User wants workspace changes. Edit files; do not stop at a pure explanation.\n"
            "Role-play preambles (e.g. 'Act as an expert…') do NOT make this consult-only.\n"
        )
    elif _strong_consult_request(user_request):
        lock = (
            "\n*** PHASE A LOCK: CONSULT ***\n"
            "This request is read-only. Do NOT create or edit any product files.\n"
            "No PLAN.md, no scaffold, no install. Answer in finish message only.\n"
        )
    return f"""USER REQUEST:
{user_request}
{lock}
WORKSPACE: {workspace}

PRE-RUN TEST OUTPUT (if any — useful signal, not always a build contract):
{pre}

LAST SHIP RECORD (trust this if user asks did you push):
{_last_ship_blob(workspace)}

You are Cipher Solo — general software engineer (CLI, C, library, pipeline, API; web only if asked).

INTENT (decide INSIDE this loop — Phase A hard rules):

CONSULT (explain / how / what / why / review risks / "do not fix yet"):
  - READ tools only. Answer in the finish message.
  - FORBIDDEN writes: PLAN.md, any new package, src/, tests/, pyproject.toml,
    index.html edits, "scaffold", npm install, pip install (unless user asked).
  - Do NOT create AGENTS.md on pure explain unless the user asked to write it.
  - Do NOT start a build "to be helpful."
  - End exactly with:
    BROKEN FILE: none
    CAUSE: consult complete (read-only)

IMPLEMENT (build / fix / refactor / add / append / change code):
  - Minimal diffs via file_editor → verify → fix if red.
  - Do not weaken tests.
  - End with BROKEN FILE / CAUSE as usual.
  - ACCURACY: finish text must match disk (real paths, real counts). Measure before claiming.
  - Always include exact VERIFY command(s) in the finish message (e.g. python -m pytest tests/test_x.py::test_y -q).
{_phone_finish_style()}

REWRITE / FROM SCRATCH (when user says rewrite, from scratch, replace completely, overwrite, delete old design):
  - TRUE replace: Remove-Item the named file(s), then file_editor create with FULL new content.
  - Do NOT keep the previous architecture via small str_replace patches or "legacy optional" paths.
  - Do NOT invent constraints that contradict the USER REQUEST (no "CSV-only / no external APIs / no pandas"
    if the user asked for MPRester, matminer, pandas, or live API ingestion).
  - py_compile + dummy smoke is NOT enough if the request required a different data source or feature set —
    verify the new design is actually in the file (imports, query/featurizer calls, output columns).
  - If user says install missing deps (mp-api, matminer, pymatgen, pandas, …): pip install into the active
    venv, then use them for real — not permanent empty placeholders.

MIXED ("find X then change X"): IMPLEMENT — make the change.

Never default to Flask/web/Django unless the user asked for a web app.

PHONE / SERVER OPS: Local server start/stop/status only. Report localhost (and LAN IP if useful). Do not invent public tunnel URLs.

WINDOWS / POWERSHELL — PHASE C (mandatory; violations waste turns):
- NEVER: && || ls -la find head grep rm -f rm -rf mkdir -p heredocs cat << EOF
- NEVER: cd path && pytest | multi-line python -c file writes | C-c spam on hang
- ALWAYS: Get-ChildItem | Get-Content | Remove-Item | New-Item -ItemType Directory
- file_editor: create ONLY for new paths; existing → str_replace (no create-exists thrash)
- ONE terminal command per tool call. Stay inside WORKSPACE.
- Soft-timeout: reset at most once, then file_editor + Get-ChildItem + pytest only.
- Do not run npm/node installs unless the user explicitly asked to install.

PROJECT MEMORY: Use AGENTS.md/CLAUDE.md if present. RECENT WORK: AGENTS.md section 'Recent agent changes' is the running log of Cipher edits (newest first). When asked what you just implemented / last change, use those bullets — not stale PLAN.md. .cipher/last_mission.md mirrors only the newest bullet.
After a successful EDIT mission, you may update AGENTS.md with short durable facts (test/run/layout) — not on pure Q&A.

MULTI-TURN (Phase E2): Same Conversation across REPL turns — reuse prior context. AGENTS.md Recent agent changes: newest-first short bullets. Do not re-inventory the whole repo on every follow-up.
If the prior turn was a review/list of risks and the user now says fix / implement / patch: you MUST edit files this turn (e.g. replace eval with int). Do not answer with another read-only review. Do not claim consult complete when the user asked for a fix.
Do not ask the user questions. Synthesizer owns the human loop.
ACCURACY: In finish summaries, state real paths and counts (e.g. how many helpers moved, approximate lines). Do not say 001-006 if 001-090 exist. Prefer Get-ChildItem / measure before claiming scope.
"""



def _heuristic_local_ops(user_request: str) -> str | None:
    """Fallback when LLM gate fails — still start/stop server on clear asks."""
    low = (user_request or "").strip().lower()
    if " : " in low and low.startswith("workspace "):
        low = low.split(" : ", 1)[-1].strip()
    for prefix in ("hey cipher", "hey cypher", "cipher,", "cipher "):
        if low.startswith(prefix):
            low = low[len(prefix) :].strip()
    if any(
        p in low
        for p in (
            "stop the server",
            "stop server",
            "kill the server",
            "stop npm",
            "stop vite",
            "stop the app server",
        )
    ):
        return "server_stop"
    if any(
        p in low
        for p in (
            "what's the url",
            "what is the url",
            "whats the url",
            "local url",
            "localhost url",
            "server url",
            "what port",
        )
    ):
        return "server_url"
    if any(
        p in low
        for p in (
            "server status",
            "is the server running",
            "is npm running",
            "is vite running",
        )
    ):
        return "server_status"
    start_cues = (
        "npm run dev",
        "npm run start",
        "run npm",
        "start the server",
        "start server",
        "start the local server",
        "start vite",
        "run vite",
        "run the server",
        "run the local server",
        "start localhost",
        "run localhost",
        "spin up the server",
        "start the app server",
        "run the app on localhost",
        "run it on localhost",
        "start the dev server",
        "run the dev server",
    )
    if any(p in low for p in start_cues):
        return "server_start"
    return None


def _llm_classify_local_ops(user_request: str) -> str | None:
    """
    Classify phone local-ops: server_start|server_stop|server_url|server_status|none.

    Order: heuristic first (zero API). LLM only if ambiguous, using CIPHER_INTENT_MODEL
    so agentic-only main models do not 400/403 on bare chat.
    """
    heur = _heuristic_local_ops(user_request)
    if heur is not None:
        return heur

    load_env()
    key = (
        os.getenv("LLM_API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()
    base = (
        os.getenv("LLM_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or "https://openrouter.ai/api/v1"
    ).rstrip("/")
    model = (
        (os.getenv("CIPHER_INTENT_MODEL") or "").strip()
        or (os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL") or os.getenv("CIPHER_MODEL") or "").strip()
    )
    if not key or not model:
        return None
    base_l = base.lower()
    if "openrouter.ai" in base_l and model.lower().startswith("openrouter/"):
        model = model.split("/", 1)[1]

    system = (
        "Classify the user message for local dev-server control only.\n"
        "Reply with EXACTLY one token:\n"
        "server_start | server_stop | server_url | server_status | none\n\n"
        "server_start = run/start local app (npm run dev, vite, flask, localhost).\n"
        "server_stop = stop that process.\n"
        "server_url = ask for URL/port.\n"
        "server_status = is it running?\n"
        "none = explain, build features, edit code, tests, git.\n"
    )
    user = (user_request or "").strip()[:1200]
    try:
        import urllib.request
        import json as _json

        body = _json.dumps(
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": 0,
                "max_tokens": 12,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/cipher-solo",
                "X-Title": "Cipher local-ops",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="replace"))
        content = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        ).strip().lower()
        token = content.replace("`", " ").replace('"', " ").replace("'", " ").split()
        token = token[0] if token else ""
        for junk in (".", ",", ":", ";"):
            token = token.replace(junk, "")
        if token in ("server_start", "server_stop", "server_url", "server_status"):
            return token
        if token in ("start", "stop", "url", "status"):
            return {
                "start": "server_start",
                "stop": "server_stop",
                "url": "server_url",
                "status": "server_status",
            }[token]
        return None
    except Exception as e:  # noqa: BLE001
        if is_verbose():
            progress(f"local-ops classifier failed: {type(e).__name__}")
        return None



def _try_local_phone_command(user_request: str, workspace: Path) -> str | None:
    """
    Fast path: local server start/stop/url without a full agent loop.
    Intent from LLM classifier (same stack as mission/risk routers).
    """
    if not (user_request or "").strip():
        return None
    try:
        from server_ctl import (
            start as svc_start,
            stop as svc_stop,
            status as svc_status,
            url as svc_url,
                                )
    except ImportError:
        try:
            from openhands_cipher.server_ctl import (  # type: ignore
                start as svc_start,
                stop as svc_stop,
                status as svc_status,
                url as svc_url,
                                            )
        except ImportError:
            progress("local-ops: server_ctl not importable")
            return None

    req = (user_request or "").strip()
    if " : " in req and req.lower().startswith("workspace "):
        req = req.split(" : ", 1)[-1].strip()

    op = _llm_classify_local_ops(req)
    if not op:
        return None
    if is_verbose():
        print(f"[cipher] local-ops: {op}")
    if op == "server_start":
        return svc_start(workspace)
    if op == "server_stop":
        return svc_stop(workspace)
    if op == "server_url":
        try:
            from server_ctl import lan_url as svc_lan
            return svc_lan(workspace)
        except Exception:
            pass
        return svc_url(workspace)
    if op == "server_status":
        return svc_status(workspace)
    return None



def _notify_files_touched(workspace: Path) -> None:
    if (os.getenv("CIPHER_PHONE") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    try:
        global _MISSION_T0
        since = _MISSION_T0
        files = _files_touched_since(workspace, since, limit=12) if since else []
        if not files:
            files = _git_changed_files(workspace, limit=12)
    except Exception:
        files = []
    if not files:
        return
    line = "changed: " + ", ".join(files[:10])
    if len(files) > 10:
        line += f" (+{len(files) - 10})"
    try:
        from phone_link import notify_phone
        notify_phone(line, kind="status")
    except Exception:
        pass


def _looks_destructive(user_request: str) -> bool:
    low = (user_request or "").strip().lower()
    cues = (
        "force push", "git push --force", "push --force", "-f to github",
        "rm -rf", "remove-item -recurse", "delete all", "drop database",
        "format ", "wipe ", "destroy ", "hard reset", "reset --hard",
    )
    return any(c in low for c in cues)



def run_solo_pipeline(user_request: str, workspace: Path, session: SoloSession | None = None) -> int:
    workspace = workspace.resolve()
    if not workspace.is_dir():
        print(f"Workspace does not exist: {workspace}")
        return 2

    mission_t0 = time.time()
    global _MISSION_T0
    _MISSION_T0 = mission_t0
    report = mission_open(workspace, user_request)
    if not maybe_approve_start(user_request):
        report_phase(report, "SOLO", "skip", "user declined start")
        mission_close(report, success=False)
        return 1

    # Phone local control: run/stop/url without agent
    local_reply = _try_local_phone_command(user_request, workspace)
    if local_reply is not None:
        global _LAST_LOCAL_OPS_REPLY
        _LAST_LOCAL_OPS_REPLY = local_reply
        progress(local_reply)
        try:
            from phone_link import notify_phone, phone_enabled
            if phone_enabled():
                notify_phone(local_reply, kind="answer")
        except Exception:
            pass
        # Stamp last_solo.log so extract_answer does not replay the previous mission
        try:
            log_dir = workspace / ".cipher"
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = (
                "===== turn local-ops =====\n"
                f"Finish with message:\n{local_reply}\n"
                "BROKEN FILE: none\n"
                "CAUSE: local server control (no agent)\n"
            )
            (log_dir / "last_solo.log").write_text(stamp, encoding="utf-8")
        except Exception:
            pass
        report_phase(report, "SOLO", "ok", "local server control")
        report_phase(report, "GATES", "ok", "skipped (local control)")
        report_phase(report, "SHIP", "skip", "local control")
        mission_close(report, success=True)
        return 0

    # Safety rails: destructive phone requests need explicit confirm
    if (os.getenv("CIPHER_PHONE") or "").strip().lower() in ("1", "true", "yes", "on"):
        if _looks_destructive(user_request):
            try:
                from phone_link import wait_phone_yes_no
                from synthesizer import progress as _pg
                _pg("destructive action — confirm on phone")
                if not wait_phone_yes_no(
                    f"Destructive request — allow?\n{user_request[:200]}",
                    default_no=True,
                ):
                    try:
                        from phone_link import notify_phone
                        notify_phone("Blocked destructive request.", kind="system")
                    except Exception:
                        pass
                    report_phase(report, "SOLO", "skip", "destructive blocked")
                    mission_close(report, success=False)
                    return 1
            except Exception:
                pass

    # Only external fast-path: pure ship (no agent). Everything else is in-agent intent.
    mode = _mission_mode(user_request)
    if mode == "ship" or (
        (os.getenv("CIPHER_MODE") or "").strip().lower() in ("ship", "push", "publish")
    ):
        # Re-check ship-only so LLM mis-labels don't skip agent on real builds
        if _is_ship_only_request(user_request) or (
            (os.getenv("CIPHER_MODE") or "").strip().lower() in ("ship", "push", "publish")
        ):
            progress("Ship-only — no code agent")
            report_phase(report, "SOLO", "skip", "ship-only request")
            report.gates_ok = True
            report_phase(report, "GATES", "ok", "skipped (ship-only)")
            _after_gates_success(report, workspace, user_request)
            return 0

    pre = _pre_run_pytest(workspace)
    if is_verbose():
        print("\n── pre-run (0 LLM) ──")
        print(pre[:1500] + ("…" if len(pre) > 1500 else ""))
        if is_verbose():
            if "exit_code=0" in pre or "passed" in pre.lower():
                progress("pre-check: tests ok")
            elif "greenfield" in pre.lower() or "no tests" in pre.lower():
                progress("pre-check: greenfield")

    if session is None:
        session = SoloSession(workspace)
    agent = session.ensure_agent()
    solo_msg = _unified_solo_message(user_request, workspace, pre)

    before_files = _snapshot_touch_set(workspace)

    try:
        _run_solo(agent, workspace, solo_msg, label="agent loop", session=session)
        report_phase(report, "SOLO", "ok", "solo loop finished")
    except Exception as e:  # noqa: BLE001
        err = str(e)
        report_phase(report, "SOLO", "fail", err[:400])
        low = err.lower()
        if any(
            x in low
            for x in (
                "server disconnected",
                "apierror",
                "timeout",
                "connection",
                "openrouterexception",
            )
        ):
            progress(
                "provider/API interrupted — check the workspace; "
                "files may already exist. exit REPL or continue with a tighter request."
            )
            if session is not None:
                try:
                    session.conv = None  # next turn gets a fresh Conversation
                    progress("session conversation reset for next turn")
                except Exception:
                    pass
        mission_close(report, success=False)
        return 1

    finish = _read_last_finish_from_log(workspace)
    after_files = _snapshot_touch_set(workspace)
    new_paths = sorted(after_files - before_files)
    touched_this_turn = list(new_paths)

    def _is_noise_path(norm: str) -> bool:
        n = str(norm).replace("\\", "/")
        base = n.split("/")[-1]
        if base in ("AGENTS.md", "PLAN.md", "CIPHER.md", "CLAUDE.md"):
            return True
        if n.startswith(".cipher/") or "/.cipher/" in n:
            return True
        if n.endswith(("last_solo.log", "last_mission.md")):
            return True
        if n.endswith(".pyc") or "__pycache__" in n:
            return True
        return False

    product_touch = []
    for f in touched_this_turn:
        norm = str(f).replace("\\", "/")
        if _is_noise_path(norm):
            continue
        product_touch.append(f)

    finish_l = (finish or "").lower()
    readonly_finish = any(
        x in finish_l
        for x in (
            "consult complete",
            "read-only",
            "no edits performed",
            "no workspace edits",
            "no code changes",
        )
    )
    # Primary: LLM/heuristic mission mode (same brain as intent). Not phrase bingo.
    force_consult = _strong_consult_request(user_request)  # thin fallback only
    try:
        routed_consult = (mode == "consult")
    except NameError:
        try:
            routed_consult = (_mission_mode(user_request) == "consult")
        except Exception:
            routed_consult = force_consult
    is_consult = bool(routed_consult or readonly_finish or force_consult)

    # ONLY this turn's file snapshot. Never backfill from dirty git — leftover
    # uncommitted files from prior missions were forcing gates/ship every turn.
    product_touch = sorted(set(product_touch))

    docs_only = bool(product_touch) and all(
        (
            str(f).replace("\\", "/").split("/")[-1].lower()
            in (
                "agents.md",
                "plan.md",
                "readme.md",
                "readme.rst",
                "changelog.md",
                "license",
                "license.md",
            )
            or str(f).replace("\\", "/").lower().endswith((".md", ".txt", ".rst"))
        )
        for f in product_touch
    )

    skip_ship = bool(is_consult or not product_touch)
    skip_gates = bool(is_consult or not product_touch or docs_only)
    if skip_gates:
        _write_last_mission(
            workspace,
            user_request,
            kind="read-only" if (is_consult or not product_touch) else "edit",
            changed_files=[] if (is_consult or not product_touch) else list(product_touch)[:12],
            finish_summary=finish[:300] if finish else "gates skipped",
        )
        report.gates_ok = True
        reason = (
            "consult / read-only"
            if is_consult or not product_touch
            else "docs-only (no code gates)"
        )
        report_phase(report, "GATES", "ok", f"skipped ({reason})")
        if skip_ship:
            report_phase(report, "SHIP", "skip", "consult or no product changes")
            mission_close(report, success=True)
            return 0
        progress("checks skipped (docs-only)")
        _after_gates_success(report, workspace, user_request)
        return 0

    log_files = product_touch or [f for f in new_paths if f != "AGENTS.md"][:12]
    _write_last_mission(
        workspace,
        user_request,
        kind="edit",
        changed_files=log_files,
        finish_summary=(finish[:300] if finish else (user_request or '')[:120]),
    )


    # Phone mode: ship/repair prompts go to the phone (see phone_link.wait_phone_yes_no).
    # Do not force CIPHER_NO_SHIP — approvals should never miss on the handset.

    _notify_files_touched(workspace)
    progress("running checks…")
    ok, detail = _run_gates(
        workspace,
        finish=finish or "",
        product_files=product_touch,
        user_request=user_request,
    )
    report.gates_ok = ok
    report_phase(report, "GATES", "ok" if ok else "fail", detail[-800:])
    if not is_verbose() and not ok:
        progress("Checks: fail — see log if needed")

    if ok:
        _after_gates_success(report, workspace, user_request)
        return 0

    # Optional repair pass (edits existed but gates red)
    # Phone: do not block forever on repair y/n — report fail and return to cipher>
    if (os.getenv("CIPHER_PHONE") or "").strip().lower() in ("1", "true", "yes", "on"):
        if (os.getenv("CIPHER_ASK_ALWAYS") or "").strip().lower() not in ("1", "true", "yes"):
            progress("checks failed — skipping interactive repair (phone mode)")
            try:
                from phone_link import notify_phone
                notify_phone("Cipher checks failed (see laptop). Say 'fix the gates' to repair.")
            except Exception:
                pass
            mission_close(report, success=False)
            return 1
    if maybe_approve_gate_repair(report, detail):
        nl = chr(10)
        repair_msg = (
            solo_msg
            + nl + nl + "*** GATE REPAIR (scoped) ***" + nl
            + "GATES OUTPUT (fix ONLY what this log shows):" + nl
            + detail[-3000:]
            + nl + "RULES:" + nl
            + "- Fix failing *scoped* checks only." + nl
            + "- Do NOT skip/xfail existing tests to force green." + nl
            + "- Do NOT rewrite upstream conftest unless the log requires it." + nl
            + "- Re-verify with the same scoped pytest node if present." + nl
            + "- End with BROKEN FILE/CAUSE and exact VERIFY command." + nl
        )
        try:
            _run_solo(agent, workspace, repair_msg, label="gate repair", session=session)
            report_phase(report, "SOLO", "ok", "repair pass finished")
        except Exception as e:  # noqa: BLE001
            report_phase(report, "SOLO", "fail", str(e)[:400])
            mission_close(report, success=False)
            return 1
        finish2 = _read_last_finish_from_log(workspace)
        ok2, detail2 = _run_gates(
            workspace,
            finish=finish2 or finish or "",
            product_files=product_touch,
            user_request=user_request,
        )
        report.gates_ok = ok2
        report_phase(report, "GATES", "ok" if ok2 else "fail", detail2[-800:])
        if ok2:
            _after_gates_success(report, workspace, user_request)
            return 0
        mission_close(report, success=False)
        return 1

    mission_close(report, success=False)
    return 1





def run_repl(workspace: Path, *, phone: bool = False) -> int:
    """Persistent interactive loop (Claude Code-style shell until exit).

    phone=True (or CIPHER_PHONE=1): phone missions share this session — same
    agent, same workspace; finish text is pushed to the phone.
    """
    import queue
    import threading

    workspace = workspace.resolve()
    session = SoloSession(workspace)

    phone = phone or (os.getenv("CIPHER_PHONE") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )

    notify_phone = None
    extract_answer_for_phone = None
    phone_inbox = None
    if phone:
        try:
            from phone_link import PhoneInbox, notify_phone, extract_answer_for_phone
        except ImportError:
            try:
                from openhands_cipher.phone_link import (  # type: ignore
                    PhoneInbox,
                    notify_phone,
                    extract_answer_for_phone,
                )
            except ImportError:
                progress("phone_link missing — pip/copy phone_link.py next to pipeline_solo")
                phone = False
        if phone and PhoneInbox is not None:
            try:
                from phone_link import get_inbox
                phone_inbox = get_inbox(on_log=lambda m: progress(m))
            except Exception:
                phone_inbox = PhoneInbox(on_log=lambda m: progress(m))
            phone_inbox.start()

    def _banner() -> None:
        console = None
        try:
            from synthesizer import _get_console
            console = _get_console()
        except Exception:
            pass
        phone_note = " · phone" if phone_inbox else ""
        if console is not None:
            console.print()
            console.print(f"[bold]Cipher[/bold] [dim]{workspace}[/dim]")
            console.print(
                f"[dim]  multi-turn · exit · /verbose · /quiet · /help{phone_note}[/dim]"
            )
            console.print(
                "[dim]  multi-line: paste full prompt, wait ~1.5s or blank line / /send = ONE mission[/dim]"
            )
            console.print()
        else:
            print()
            print(bold("Cipher") + dim(f"  {workspace}"))
            print(dim(f"  multi-turn · exit · /verbose · /quiet · /help{phone_note}"))
            print(dim("  multi-line: paste, wait ~1.5s or blank line / /send = one mission"))
            print()

    line_q: queue.Queue = queue.Queue()
    stop_input = threading.Event()

    def _input_loop() -> None:
        while not stop_input.is_set():
            try:
                from synthesizer import _get_console
                console = _get_console()
            except Exception:
                console = None
            try:
                try:
                    from phone_link import stdin_lock
                except Exception:
                    stdin_lock = None
                if stdin_lock is not None:
                    with stdin_lock:
                        line = input().strip()
                else:
                    line = input().strip()
            except EOFError:
                line_q.put(("eof", ""))
                return
            except Exception:
                continue
            line_q.put(("user", line))

    def _phone_pump() -> None:
        while not stop_input.is_set():
            if phone_inbox is None:
                return
            pending = phone_inbox.take()
            if pending:
                line_q.put(("phone", pending))
            stop_input.wait(0.4)

    turn_lock = threading.Lock()
    local_queue: list[tuple[str, str]] = []  # Phase D: (line, source) while busy
    stop_requested = threading.Event()  # Phase D: phone/CLI stop

    def _queue_depth() -> int:
        return len(local_queue)

    def _run_turn(line: str, *, source: str) -> None:
        nonlocal workspace, session
        # Stop meta can run even while busy
        low = (line or "").strip().lower()
        body = low.split(" : ", 1)[-1].strip() if " : " in low else low
        if any(t in body for t in ("__cipher_stop__", "/stop", "stop cipher", "cancel mission")):
            stop_requested.set()
            progress("stop requested — will halt after current tool step when possible")
            try:
                from phone_link import notify_phone
                notify_phone("Stop requested. Finishing current step, then idle.", kind="system")
            except Exception:
                pass
            return
        if not turn_lock.acquire(blocking=False):
            # Phase D: queue instead of drop
            if len(local_queue) >= 8:
                progress("queue full — drop oldest")
                try:
                    local_queue.pop(0)
                except Exception:
                    pass
            local_queue.append((line, source))
            progress(f"queued ({len(local_queue)} waiting)")
            try:
                from phone_link import notify_phone
                notify_phone(
                    f"Queued ({len(local_queue)} waiting). Say stop or ⋮ Stop to cancel current.",
                    kind="system",
                )
            except Exception:
                pass
            return
        try:
            stop_requested.clear()
            _run_turn_inner(line, source=source)
        finally:
            turn_lock.release()
            # Drain one queued mission
            if local_queue and not stop_requested.is_set():
                nxt_line, nxt_src = local_queue.pop(0)
                progress(f"dequeue → next ({len(local_queue)} left)")
                try:
                    from phone_link import notify_phone
                    notify_phone(f"Starting queued request ({len(local_queue)} left)…", kind="system")
                except Exception:
                    pass
                _run_turn(nxt_line, source=nxt_src)

    def _run_turn_inner(line: str, *, source: str) -> None:
        nonlocal workspace, session
        if source == "phone":
            progress(f"phone › {line[:120]}")
        # Meta commands (diff / raw log) — never run the agent
        def _meta_cmd(raw: str) -> str | None:
            low = (raw or "").strip().lower()
            if " : " in low:
                low = low.split(" : ", 1)[-1].strip()
            if low.startswith("workspace ") and " : " in (raw or "").lower():
                low = (raw or "").lower().split(" : ", 1)[-1].strip()
            # exact or contained tokens from phone menu
            if any(t in low for t in ("__cipher_raw_log__", "/raw", "/log", "show last log")):
                return "raw"
            if any(t in low for t in ("__cipher_diff__", "/diff", "show diff", "files changed")):
                return "diff"
            return None

        meta = _meta_cmd(line)
        if meta == "raw":
            progress("sending raw log to phone")
            try:
                _notify_phone_raw_log(workspace)
            except Exception as e:
                progress(f"raw log failed: {e}")
                try:
                    from phone_link import notify_phone
                    notify_phone(f"Raw log failed: {e}", kind="system")
                except Exception:
                    pass
            return
        if meta == "diff":
            progress("sending files/diff to phone")
            try:
                _notify_phone_phase_b(workspace, since_ts=_MISSION_T0)
            except Exception as e:
                progress(f"diff push failed: {e}")
                try:
                    from phone_link import notify_phone
                    notify_phone(f"Diff failed: {e}", kind="system")
                except Exception:
                    pass
            return

        # Phase E: LLM risk gate (keywords only if API fails)
        try:
            from phone_link import phone_enabled, wait_phone_yes_no
            if source == "phone" and phone_enabled():
                needs, why = _phone_needs_approval(line)
                if needs:
                    progress(f"risk gate → approval ({why})")
                    ok = wait_phone_yes_no(
                        f"Risk check: {why}. Yes to allow, No to cancel.",
                        default_no=True,
                    )
                    if not ok:
                        progress("risky action declined")
                        return
        except Exception as e:
            progress(f"safety gate skip: {e}")

        turn_ws = workspace
        turn_line = line
        try:
            from phone_link import parse_workspace
            turn_ws_s, turn_line = parse_workspace(line, str(workspace))
            turn_ws = Path(turn_ws_s)
            if turn_ws.resolve() != workspace.resolve():
                if turn_ws.is_dir():
                    progress(f"workspace → {turn_ws}")
                    try:
                        from phone_link import status as phone_status
                        phone_status(f"Workspace: {turn_ws}")
                    except Exception:
                        pass
                    workspace = turn_ws.resolve()
                    session = SoloSession(workspace)
                else:
                    progress(f"workspace missing: {turn_ws} — using {workspace}")
                    turn_ws = workspace
        except Exception:
            turn_ws = workspace
            turn_line = line
        if stop_requested.is_set():
            progress("stopped before agent")
            try:
                from phone_link import notify_phone
                notify_phone("Stopped.", kind="system")
            except Exception:
                pass
        else:
            run_solo_pipeline(turn_line, turn_ws, session=session)
        if phone_inbox is not None:
            global _LAST_LOCAL_OPS_REPLY
            local_already = _LAST_LOCAL_OPS_REPLY
            _LAST_LOCAL_OPS_REPLY = None
            ans = ""
            try:
                from phone_link import extract_answer_for_phone as _ex, notify_phone as _np, mission_done as _md
            except Exception:
                _ex = extract_answer_for_phone
                _np = notify_phone
                _md = None
            # Local-ops already notify_phone'd the real message — do NOT replay last_solo.log
            if local_already:
                print(f"[phone] skip re-send (local-ops already answered, len={len(local_already)})", flush=True)
            else:
                try:
                    if _ex:
                        ans = (_ex(turn_ws) or "").strip()
                except Exception as e:
                    print(f"[phone] extract failed: {e}", flush=True)
                try:
                    if _np:
                        import time as _t
                        _t.sleep(1.2)
                        if ans:
                            spoken = ans
                            try:
                                from phone_link import strip_harness_footer as _sh
                                spoken = _sh(ans)
                            except Exception:
                                pass
                            ok = _np(spoken, kind="answer")
                            print(f"[phone] answer sent ok={ok} len={len(spoken)}", flush=True)
                            if not ok:
                                _t.sleep(3.0)
                                ok2 = _np(spoken[:500], kind="answer")
                                print(f"[phone] answer retry ok={ok2}", flush=True)
                        else:
                            ok = _np("Cipher finished.", kind="system")
                            print(f"[phone] empty-answer ping ok={ok}", flush=True)
                except Exception as e:
                    print(f"[phone] notify failed: {e}", flush=True)
            try:
                if _md:
                    _md()
                else:
                    from phone_link import mission_done
                    mission_done()
            except Exception:
                pass
            # Phase B: only after real agent work (local-ops does not touch product files)
            if not local_already:
                try:
                    _notify_phone_phase_b(turn_ws, since_ts=_MISSION_T0)
                except Exception:
                    pass
            try:
                from phone_link import push_workspaces_to_phone
                push_workspaces_to_phone(turn_ws)
            except Exception:
                pass

    _banner()
    if phone_inbox is not None:
        progress("phone supervision on — missions run in this folder")

    tin = threading.Thread(target=_input_loop, name="cipher-stdin", daemon=True)
    tin.start()
    tph = None
    if phone_inbox is not None:
        tph = threading.Thread(target=_phone_pump, name="cipher-phone-pump", daemon=True)
        tph.start()

    try:
        from synthesizer import _get_console
        console = _get_console()
    except Exception:
        console = None

    # Multi-line paste buffer: PowerShell/console paste arrives as many quick lines.
    # Debounce user lines into ONE mission so long specs are not drip-fed turn-by-turn.
    _paste_buf: list[str] = []
    _PASTE_IDLE_SEC = 1.5  # was 0.55 — slow pastes were flushing mid-spec
    _PASTE_IDLE_EXT_SEC = 2.5  # first line looks incomplete / more bullets coming

    def _line_looks_incomplete(text: str) -> bool:
        t = (text or "").strip()
        if not t:
            return True
        low = t.lower()
        if t.endswith(":") or t.endswith(","):
            return True
        if low.startswith(("1.", "2.", "3.", "-", "*", "•")):
            return True
        # Role preamble without build verbs yet — wait for the real spec
        if low.startswith("act as ") and not _hard_implement_cues(low):
            return True
        if len(t) < 80 and not _hard_implement_cues(low) and not _looks_like_implement(t):
            return True
        return False

    def _flush_paste(source: str = "user") -> None:
        nonlocal _paste_buf
        if not _paste_buf:
            return
        combined = "\n".join(_paste_buf).strip()
        _paste_buf = []
        if not combined:
            return
        try:
            _run_turn(combined, source=source)
        except KeyboardInterrupt:
            print()
            progress("mission interrupted")
        except Exception as e:
            progress(f"error: {e}")
            if notify_phone:
                try:
                    notify_phone(f"Cipher error: {e}")
                except Exception:
                    pass

    while True:
        if console is not None:
            console.print("[bold cyan]cipher>[/bold cyan] ", end="")
        else:
            print(cyan("cipher> "), end="", flush=True)

        try:
            kind, line = line_q.get()
        except KeyboardInterrupt:
            print()
            progress("interrupted — exit to leave, or next request")
            continue

        if kind == "eof":
            _flush_paste()
            print()
            break

        # reprint source for phone so chat context is clear on laptop
        if kind == "phone":
            print(line)
        elif kind == "user":
            pass  # already typed

        # Phone / system: never multi-line-buffer (already one mission)
        if kind == "phone":
            if not line:
                continue
            low = line.lower().strip()
            if low in ("exit", "quit", "q", ":q", "/exit", "/quit"):
                break
            try:
                _run_turn(line, source=kind)
            except KeyboardInterrupt:
                print()
                progress("mission interrupted")
                continue
            except Exception as e:
                progress(f"error: {e}")
                if notify_phone:
                    try:
                        notify_phone(f"Cipher error: {e}")
                    except Exception:
                        pass
            continue

        # Empty line: end multi-line paste if buffering
        if not line:
            if _paste_buf:
                progress(f"multi-line mission ({len(_paste_buf)} lines)…")
                _flush_paste()
            continue

        low = line.lower().strip()
        if low in ("exit", "quit", "q", ":q", "/exit", "/quit"):
            _flush_paste()
            break
        if low in ("/verbose", "/v", "verbose"):
            os.environ["CIPHER_VERBOSE"] = "1"
            progress("verbose on (full agent logs)")
            continue
        if low in ("/quiet", "/q", "quiet"):
            os.environ["CIPHER_VERBOSE"] = "0"
            progress("quiet on")
            continue
        if low in ("/send", "/go", "/run"):
            if _paste_buf:
                progress(f"multi-line mission ({len(_paste_buf)} lines)…")
                _flush_paste()
            continue
        if low in ("help", "/help", "?"):
            print(dim("  type a request — same as always"))
            print(dim("  multi-line: paste then blank line or /send (one mission)"))
            print(dim("  phone missions (if --phone) share this session"))
            print(dim("  /verbose  /quiet  exit"))
            continue

        # Accumulate user lines; if more arrive within idle window, keep buffering
        _paste_buf.append(line)
        while True:
            # Extend idle when buffer still looks like a partial long spec
            joined = "\n".join(_paste_buf)
            idle = (
                _PASTE_IDLE_EXT_SEC
                if (len(_paste_buf) == 1 and _line_looks_incomplete(_paste_buf[0]))
                or _line_looks_incomplete(_paste_buf[-1])
                or (
                    len(_paste_buf) < 8
                    and not _hard_implement_cues(joined.lower())
                    and any(
                        x in joined.lower()
                        for x in ("act as ", "here are the", "specifications", "requirements")
                    )
                )
                else _PASTE_IDLE_SEC
            )
            try:
                kind2, line2 = line_q.get(timeout=idle)
            except queue.Empty:
                break
            except Exception:
                break
            if kind2 == "eof":
                line_q.put((kind2, line2))
                break
            if kind2 == "phone":
                # phone interrupts paste: flush text first, re-queue phone
                line_q.put((kind2, line2))
                break
            if not (line2 or "").strip():
                # explicit blank line ends paste
                break
            low2 = line2.lower().strip()
            if low2 in ("/send", "/go", "/run"):
                break
            if low2 in ("exit", "quit", "q", ":q", "/exit", "/quit"):
                line_q.put((kind2, line2))
                break
            _paste_buf.append(line2)

        if len(_paste_buf) > 1:
            progress(f"multi-line mission ({len(_paste_buf)} lines)…")
        try:
            _flush_paste()
        except KeyboardInterrupt:
            print()
            progress("mission interrupted")
            continue
        except Exception as e:
            progress(f"error: {e}")
            if notify_phone:
                try:
                    notify_phone(f"Cipher error: {e}")
                except Exception:
                    pass
            continue

    stop_input.set()
    if phone_inbox is not None:
        phone_inbox.stop()
        if notify_phone:
            try:
                notify_phone("Cipher offline.")
            except Exception:
                pass
    session.close()
    progress("bye")
    return 0



def main(argv: list[str] | None = None) -> int:
    load_env()
    p = argparse.ArgumentParser(
        description="Cipher Solo v1 — single agent plan→code→verify on OpenHands"
    )
    p.add_argument(
        "request",
        nargs="?",
        default="",
        help="User software request (also: --request, --file, or CIPHER_REQUEST)",
    )
    p.add_argument(
        "--request",
        "-r",
        dest="request_flag",
        default="",
        help="Request string (preferred for launchers)",
    )
    p.add_argument(
        "--file",
        "-f",
        dest="request_file",
        default="",
        help="Read request from a text file (e.g. PROMPT.txt)",
    )
    p.add_argument(
        "--workspace",
        "-w",
        default=os.getenv("OH_WORKSPACE", str(Path.cwd())),
        help="Project directory (default: cwd)",
    )
    p.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Full OpenHands logs (default: quiet human progress)",
    )
    p.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Force quiet mode",
    )
    p.add_argument(
        "--phone",
        action="store_true",
        help="Accept phone missions in this workspace (same agent as typing at cipher>)",
    )
    args = p.parse_args(argv)
    if args.verbose:
        os.environ["CIPHER_VERBOSE"] = "1"
    if args.quiet:
        os.environ["CIPHER_VERBOSE"] = "0"
        os.environ["CIPHER_QUIET"] = "1"

    req = (args.request_flag or args.request or "").strip()
    if not req and args.request_file:
        path = Path(args.request_file)
        if not path.is_file():
            print(f"Request file not found: {path}")
            return 2
        req = path.read_text(encoding="utf-8", errors="replace").strip()
    if not req:
        req = (os.getenv("CIPHER_REQUEST") or "").strip()

    def _is_phone_flag_token(s: str) -> bool:
        t = (s or "").strip().lower()
        return bool(re.match(r"^[-/]{0,2}phon[e]?$", t))

    if _is_phone_flag_token(req):
        os.environ["CIPHER_PHONE"] = "1"
        req = ""
        os.environ.pop("CIPHER_REQUEST", None)

    phone_on = bool(getattr(args, "phone", False)) or (
        (os.getenv("CIPHER_PHONE") or "").strip().lower() in ("1", "true", "yes", "on")
    )
    if phone_on:
        os.environ["CIPHER_PHONE"] = "1"

    if not req:
        return run_repl(Path(args.workspace), phone=phone_on)

    # One-shot with phone still notifies answer when CIPHER_PHONE set
    code = run_solo_pipeline(req, Path(args.workspace))
    if (os.getenv("CIPHER_PHONE") or "").strip().lower() in ("1", "true", "yes", "on"):
        try:
            from phone_link import extract_answer_for_phone, notify_phone
            ans = extract_answer_for_phone(Path(args.workspace))
            if ans:
                notify_phone(ans)
        except Exception:
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
