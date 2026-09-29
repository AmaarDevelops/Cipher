"""
Phone supervision link — resilient notify (handles Render 403/rate limits).
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

stdin_lock = threading.Lock()

try:
    import requests
except ImportError:
    requests = None  # type: ignore

_inbox_singleton: "PhoneInbox | None" = None
_inbox_lock = threading.Lock()
_notify_lock = threading.Lock()
_last_notify_t = 0.0
_MIN_NOTIFY_GAP = 0.35  # avoid Render free-tier bursts → 403


def relay_url() -> str:
    return (os.getenv("CIPHER_RELAY_URL") or "https://mercury-relay.onrender.com").rstrip("/")


def _token() -> str:
    return (os.getenv("CIPHER_BRIDGE_TOKEN") or "").strip()


def _headers() -> dict:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "CipherPhoneLink/1.0",
    }
    t = _token()
    if t:
        h["X-Cipher-Token"] = t
    return h



def groq_api_key() -> str:
    return (
        (os.getenv("GROQ_API_KEY") or "").strip()
        or (os.getenv("GROQ_KEY") or "").strip()
    )


def transcribe_groq(audio_bytes: bytes, *, filename: str = "audio.m4a") -> str:
    """
    Groq free-tier Whisper (OpenAI-compatible).
    Models: whisper-large-v3-turbo (fast) | whisper-large-v3 (more accurate).
    Free tier: rate-limited (~20 RPM, ~2000 RPD), 25MB max — enough for phone demos.
    """
    key = groq_api_key()
    if not key:
        raise RuntimeError("GROQ_API_KEY not set in env / C:\\oh\\.env")
    model = (os.getenv("GROQ_WHISPER_MODEL") or "whisper-large-v3-turbo").strip()
    url = "https://api.groq.com/openai/v1/audio/transcriptions"
    import uuid
    boundary = "----CipherGroq" + uuid.uuid4().hex
    prompt = (
        "Cipher software agent commands. Terms: Cipher, GitHub, pytest, Python, "
        "push to GitHub, ship, deploy, workspace, README, OpenHands."
    )
    crlf = "\r\n"
    def field(name: str, value: str) -> bytes:
        return (
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="{name}"{crlf}{crlf}'
            f"{value}{crlf}"
        ).encode("utf-8")
    body = b"".join([
        field("model", model),
        field("language", (os.getenv("GROQ_WHISPER_LANG") or "en").strip()),
        field("response_format", "json"),
        field("temperature", "0"),
        field("prompt", prompt),
        (
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"{crlf}'
            f"Content-Type: application/octet-stream{crlf}{crlf}"
        ).encode("utf-8"),
        audio_bytes,
        f"{crlf}--{boundary}--{crlf}".encode("utf-8"),
    ])
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    r = requests.post(url, headers=headers, data=body, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Groq STT HTTP {r.status_code}: {r.text[:300]}")
    data = r.json() if r.content else {}
    text = (data.get("text") or "").strip()
    if not text:
        raise RuntimeError("Groq returned empty transcript")
    return text





def synthesize_groq_tts(text: str) -> tuple[bytes, str]:
    """
    Groq TTS (same GROQ_API_KEY as Whisper).
    Model: canopylabs/orpheus-v1-english only — playai-tts was decommissioned.
    First use: org admin must accept terms once at
      https://console.groq.com/playground?model=canopylabs/orpheus-v1-english
    Voices: troy | austin | hannah | daniel | zac | …  Env: GROQ_TTS_VOICE
    Format: wav recommended for Orpheus. Env: GROQ_TTS_FORMAT
    """
    key = groq_api_key()
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    spoken = plain_english_answer(text, max_len=int(os.getenv("GROQ_TTS_MAX_CHARS") or "420"))
    if len(spoken) < 3:
        spoken = "Done."
    model = (os.getenv("GROQ_TTS_MODEL") or "canopylabs/orpheus-v1-english").strip()
    voice = (os.getenv("GROQ_TTS_VOICE") or "troy").strip()
    # Orpheus docs default to wav; mp3 also works once terms accepted
    fmt = (os.getenv("GROQ_TTS_FORMAT") or "wav").strip().lower()
    if fmt not in ("mp3", "wav", "ogg", "flac"):
        fmt = "wav"
    url = "https://api.groq.com/openai/v1/audio/speech"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "input": spoken,
        "voice": voice,
        "response_format": fmt,
    }
    r = requests.post(url, headers=headers, json=payload, timeout=60)
    if r.status_code >= 400:
        body = (r.text or "")[:400]
        if "model_terms_required" in body or "terms acceptance" in body.lower():
            raise RuntimeError(
                "Orpheus TTS needs a one-time terms accept in Groq console: "
                "https://console.groq.com/playground?model=canopylabs/orpheus-v1-english "
                "(org admin). Then retry — phone will keep using device TTS until then."
            )
        if "model_decommissioned" in body or "playai" in body.lower():
            raise RuntimeError(
                "playai-tts is decommissioned. Use canopylabs/orpheus-v1-english "
                "(accept terms once in Groq console)."
            )
        raise RuntimeError(f"Groq TTS HTTP {r.status_code}: {body[:280]}")
    if not r.content or len(r.content) < 64:
        raise RuntimeError("Groq TTS empty audio")
    return r.content, fmt



def poll_audio() -> dict | None:
    """Claim next phone voice clip from relay (for Groq STT)."""
    try:
        r = requests.get(f"{relay_url()}/get_audio", headers=_headers(), timeout=12)
        if r.status_code == 204 or not r.content:
            return None
        if r.status_code >= 400:
            return None
        return r.json()
    except Exception:
        return None



def phone_enabled() -> bool:
    return (os.getenv("CIPHER_PHONE") or "").strip().lower() in ("1", "true", "yes", "on")


def _post(path: str, payload: dict | None = None, *, timeout: float = 25) -> tuple[bool, str]:
    if requests is None:
        return False, "no requests lib"
    url = f"{relay_url()}{path}"
    global _last_notify_t
    with _notify_lock:
        gap = time.time() - _last_notify_t
        if gap < _MIN_NOTIFY_GAP:
            time.sleep(_MIN_NOTIFY_GAP - gap)
        try:
            r = requests.post(url, json=payload or {}, headers=_headers(), timeout=timeout)
            _last_notify_t = time.time()
        except Exception as e:
            return False, str(e)
    if r.status_code in (200, 201, 202, 204):
        return True, "ok"
    # 403 HTML from Render = rate limit / sleep / edge block — not wrong JSON
    body = (r.text or "")[:80].replace("\n", " ")
    return False, f"HTTP {r.status_code} {body}"


def _get(path: str, *, timeout: float = 25) -> tuple[int, object | None]:
    if requests is None:
        return 0, None
    try:
        r = requests.get(f"{relay_url()}{path}", headers=_headers(), timeout=timeout)
        if r.status_code == 204 or not r.content:
            return 204, None
        if r.status_code != 200:
            return r.status_code, None
        try:
            return 200, r.json()
        except Exception:
            return 200, None
    except Exception:
        return 0, None





def strip_harness_footer(text: str) -> str:
    """Remove BROKEN/CAUSE/VERIFY tails only — keep the human answer intact."""
    s = (text or "").strip()
    s = re.sub(r"(?is)\n*BROKEN FILE:.*", "", s)
    s = re.sub(r"(?is)\n*CAUSE:.*", "", s)
    s = re.sub(r"(?is)\n*VERIFY:.*", "", s)
    return s.strip() or (text or "").strip()


def plain_english_answer(text: str, max_len: int = 400) -> str:
    """Rewrite agent dump into something you can *say* out loud."""
    s = (text or "").strip()
    if not s:
        return "Done."
    s = re.sub(r"(?is)BROKEN FILE:.*", "", s)
    s = re.sub(r"(?is)\bCAUSE:.*", "", s)
    s = re.sub(r"(?is)\bVERIFY:.*", "", s)
    s = re.sub(r"(?is)consult complete[^.]*\.", "", s)
    s = re.sub(r"`[^`]*`", " ", s)
    s = re.sub(r"C:\\[^\s]+", " ", s)
    s = re.sub(r"(?i)\b[\w./-]+\.(go|rs|py)\b", " ", s)
    s = re.sub(r"(?i)what it is\s*:\s*", "It's ", s)
    s = re.sub(r"(?i)problem solved\s*:\s*", "It solves ", s)
    s = re.sub(r"(?i)how it works\s*:\s*", "It works by ", s)
    s = re.sub(r"(?i)usage\s*:\s*", "You use it with ", s)
    s = re.sub(r"(?i)\bgoroutine[s]?\b", "background workers", s)
    s = re.sub(r"(?i)\bchan(?:nel)?\b", "queue", s)
    s = re.sub(r"(?i)\bsync\.WaitGroup\b", "a wait group", s)
    s = re.sub(r"\(\s*\d+\s*lines?\s*\)", "", s)
    s = re.sub(r"[\r\n]+", ". ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" .,")
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", s) if len(p.strip()) > 12]
    parts = [p for p in parts if not re.match(r"(?i)(broken|cause|verify)", p)][:3]
    if not parts:
        return "Done. Check the chat for details."
    out = " ".join(parts)
    if not out.endswith((".", "!", "?")):
        out += "."
    if len(out) > max_len:
        cut = out[:max_len]
        sp = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
        out = cut[: sp + 1] if sp >= 40 else cut.rsplit(" ", 1)[0] + "."
    # Capitalize
    out = out[0].upper() + out[1:] if out else out
    return out


def notify_phone(
    message: str,
    *,
    kind: str = "status",
    max_len: int = 1200,
    approval_id: str | None = None,
) -> bool:
    """Push a notification to the phone via relay. Returns True on success."""
    if requests is None:
        return False
    msg = (message or "").strip()
    if not msg:
        return False
    if kind == "answer":
        msg = strip_harness_footer(msg)
        if len(msg) > max_len:
            msg = msg[: max_len - 1] + "…"
    elif kind in ("raw", "diff_body"):
        # Phase B/C — allow larger payloads (still capped for relay)
        cap = max(max_len, 8000 if kind == "raw" else 4000)
        if len(msg) > cap:
            msg = msg[: cap - 1] + "…"
    else:
        if len(msg) > max_len:
            msg = msg[: max_len - 1] + "…"

    body: dict = {"message": msg, "kind": kind}
    if approval_id:
        body["id"] = approval_id

    # Answers: try Groq TTS and attach audio (phone plays if present)
    if kind == "answer" and groq_api_key():
        try:
            audio_bytes, fmt = synthesize_groq_tts(msg)
            import base64
            body["audioBase64"] = base64.b64encode(audio_bytes).decode("ascii")
            body["audioFormat"] = fmt
            print(f"[phone] Groq TTS ok bytes={len(audio_bytes)} fmt={fmt}", flush=True)
        except Exception as e:
            print(f"[phone] Groq TTS skip: {e}", flush=True)

    ok, detail = False, ""
    for attempt in range(4):
        ok, detail = _post("/laptop_to_phone", body, timeout=45)
        if ok:
            return True
        # drop audio on retry if payload too large / rate limited
        if attempt == 1 and "audioBase64" in body:
            body.pop("audioBase64", None)
            body.pop("audioFormat", None)
            print("[phone] retry without audio payload", flush=True)
        import time as _t
        _t.sleep(1.2 * (attempt + 1))
    print(f"[phone] notify failed: {detail}", flush=True)
    return False



def status(msg: str, *, kind: str = "status") -> None:
    """Push a short operational line to the phone (status or activity)."""
    if not phone_enabled():
        return
    line = (msg or "").strip()
    if not line:
        return
    low = line.lower()
    skip = (
        "phone mission queued",
        "phone ›",
        "phone link on",
        "phone supervision",
        "busy —",
        "phone voice",
    )
    if any(low.startswith(s) for s in skip):
        return
    if len(line) > 160:
        line = line[:157] + "..."
    notify_phone(line, kind=kind)


def activity(msg: str) -> None:
    """Live agent action for phone sticky strip: reading X / editing Y / running tests."""
    status(msg, kind="activity")


def clear_decision() -> None:
    _post("/clear_decision", {})


def mission_done() -> None:
    _post("/mission_done", {})


def begin_approval() -> str | None:
    if requests is None:
        return None
    try:
        r = requests.post(
            f"{relay_url()}/begin_approval",
            json={},
            headers=_headers(),
            timeout=15,
        )
        if r.status_code == 200:
            return str((r.json() or {}).get("id") or "") or None
    except Exception:
        pass
    clear_decision()
    return None


def poll_mission() -> str | None:
    code, data = _get("/get_mission")
    if code != 200 or not isinstance(data, dict):
        return None
    prompt = (data.get("prompt") or data.get("message") or "").strip()
    return prompt or None


def poll_decision(
    *,
    approval_id: str | None = None,
    timeout_sec: float = 300.0,
    poll_every: float = 2.0,
) -> str | None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        path = "/get_decision"
        if approval_id:
            path = f"/get_decision?id={approval_id}"
        code, data = _get(path, timeout=20)
        if code == 200 and isinstance(data, dict):
            if approval_id and data.get("id") and str(data.get("id")) != approval_id:
                time.sleep(poll_every)
                continue
            cmd = (data.get("command") or data.get("message") or "").strip()
            if cmd:
                return cmd
        time.sleep(poll_every)
    return None


def wait_phone_yes_no(prompt: str, *, default_no: bool = True) -> bool:
    aid = begin_approval()
    # Single approve packet only (phone speaks once)
    body = (prompt or "Approve?").strip()
    if len(body) > 350:
        body = body[:347] + "..."
    notify_phone(body, kind="approve", approval_id=aid)
    raw = poll_decision(
        approval_id=aid,
        timeout_sec=float(os.getenv("CIPHER_PHONE_APPROVE_TIMEOUT") or "90"),
    )
    clear_decision()
    if raw is None:
        notify_phone("Timed out — No.", kind="system")
        return False if default_no else True
    s = raw.strip().lower()
    if s in ("y", "yes", "1", "true", "ok", "approve", "ship") or re.search(r"\byes\b", s):
        notify_phone("Approved.", kind="system")
        return True
    notify_phone("Declined.", kind="system")
    return False


def parse_workspace(prompt: str, default_ws: str) -> tuple[str, str]:
    m = re.search(
        r"(?i)(?:workspace|-w)\s*[=:]?\s*([A-Za-z]:[\\/][^\s:]+|/[^\s:]+)",
        prompt or "",
    )
    if not m:
        return default_ws, (prompt or "").strip()
    ws = m.group(1).strip().strip("\"'")
    if os.name == "nt":
        ws = ws.replace("/", "\\")
    cleaned = ((prompt or "")[: m.start()] + (prompt or "")[m.end() :]).strip(" \t:-")
    return ws, cleaned or (prompt or "").strip()


def risky_phone_request(text: str) -> bool:
    """FALLBACK only when LLM risk gate fails. Not the primary safety brain."""
    low = (text or "").lower()
    if " : " in low:
        low = low.split(" : ", 1)[-1]
    needles = (
        "rm -rf", "rm -r ", "del /s", "format c:", "force push", "--force",
        "git push -f", "git push --force", "drop database", "drop table",
        "delete all", "wipe the", "remove all files", "shutil.rmtree",
        "remove-item -recurse", "rd /s", "destroy the repo",
    )
    return any(n in low for n in needles)


def request_phone_approval(prompt: str, timeout: float = 120.0) -> bool:
    """Wait for phone Yes/No. Reuses begin_approval / get_decision on relay."""
    import uuid
    aid = str(uuid.uuid4())[:8]
    try:
        notify_phone(prompt, kind="approve", approval_id=aid)
    except Exception:
        pass
    # begin_approval on relay
    try:
        requests.post(f"{relay_url()}/begin_approval", json={"id": aid}, timeout=10)
    except Exception:
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = requests.get(f"{relay_url()}/get_decision", params={"id": aid}, timeout=8)
            if r.status_code == 200:
                data = r.json() if r.content else {}
                cmd = str((data or {}).get("command") or "").strip().lower()
                if cmd in ("yes", "y", "ok", "approve", "approved"):
                    return True
                if cmd in ("no", "n", "deny", "cancel", "declined"):
                    return False
        except Exception:
            pass
        time.sleep(1.2)
    return False


def extract_answer_for_phone(workspace: Path) -> str:
    ws = Path(workspace)
    text = ""
    for log in (ws / ".cipher" / "last_solo.log", ws / "last_solo.log"):
        if log.is_file():
            try:
                text = log.read_text(encoding="utf-8", errors="replace")
                if text.strip():
                    break
            except Exception:
                continue
    if not text:
        return ""
    try:
        from pipeline_solo import _extract_finish_message  # type: ignore

        fin = (_extract_finish_message(text) or "").strip()
        if fin and len(fin) > 15:
            return fin[:700]
    except Exception:
        pass
    key = "Finish with message:"
    if key in text:
        tail = text.rsplit(key, 1)[-1].strip()
        lines = []
        for ln in tail.splitlines():
            if ln.startswith("Tokens:") or ln.startswith("Agent Action"):
                break
            lines.append(ln)
        body = "\n".join(lines).strip()
        if body:
            return body[:700]
    lines = text.splitlines()
    useful: list[str] = []
    for ln in reversed(lines[-60:]):
        s = ln.strip()
        if not s:
            if useful:
                break
            continue
        if s.startswith("Tokens:") or "Agent Action" in s:
            continue
        useful.append(s)
        if len(useful) >= 10:
            break
    useful.reverse()
    return "\n".join(useful).strip()[:700]


def discover_workspaces(seed: str | Path | None = None) -> list[str]:
    """Folders the phone can switch into. Prefer real project dirs under C:/oh."""
    skip_names = {
        "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
        ".git", ".cipher", ".pytest_cache", "site-packages", "AppData",
    }
    markers = (
        "pyproject.toml", "package.json", "Cargo.toml", "go.mod",
        "manage.py", "Pipeline", "AGENTS.md", ".git", "src", "tests",
    )
    seen: set[str] = set()
    out: list[str] = []

    def add(p: Path) -> None:
        try:
            if not p.is_dir():
                return
            r = str(p.resolve())
            k = r.lower()
            if k in seen:
                return
            seen.add(k)
            out.append(r)
        except Exception:
            return

    def looks_like_project(p: Path) -> bool:
        try:
            for mname in markers:
                if (p / mname).exists():
                    return True
        except Exception:
            pass
        return False

    # Current workspace first
    if seed:
        sp = Path(str(seed))
        add(sp if sp.is_dir() else sp.parent)

    roots: list[Path] = []
    env_root = (os.getenv("CIPHER_WORKSPACE_ROOT") or "").strip()
    if env_root:
        roots.append(Path(env_root))
    roots.append(Path(r"C:\oh"))

    for root in roots:
        try:
            root = root.resolve()
        except Exception:
            continue
        if not root.is_dir():
            continue
        try:
            for child in sorted(root.iterdir(), key=lambda x: x.name.lower()):
                if not child.is_dir():
                    continue
                if child.name.startswith(".") or child.name in skip_names:
                    continue
                add(child)
                # one level of nested projects (e.g. C:\oh\Build\cool)
                if looks_like_project(child):
                    continue
                try:
                    for sub in sorted(child.iterdir(), key=lambda x: x.name.lower()):
                        if not sub.is_dir():
                            continue
                        if sub.name.startswith(".") or sub.name in skip_names:
                            continue
                        if looks_like_project(sub):
                            add(sub)
                except Exception:
                    pass
        except Exception:
            continue
    return out[:60]




def push_workspaces_to_phone(seed: str | Path | None = None) -> None:
    paths = discover_workspaces(seed)
    if not paths:
        notify_phone("No folders under C:\\oh.", kind="system")
        return
    notify_phone("\n".join(paths[:40]), kind="workspaces")


class PhoneInbox:
    """
    Mission inbox: prefer Socket.IO push from relay (low latency).
    HTTP poll is backup only — does not change Cipher agent/model quality.
    """

    def __init__(self, on_log: Callable[[str], None] | None = None):
        self._q: list[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock_thread: threading.Thread | None = None
        self._on_log = on_log or (lambda _m: None)
        self._last_prompt: str | None = None
        self._last_ts: float = 0.0
        self._started = False
        self._sio = None
        self._push = False  # True when socket path is live

    def _enqueue(self, prompt: str, *, source: str) -> None:
        prompt = (prompt or "").strip()
        if not prompt:
            return
        now = time.time()
        accept = False
        with self._lock:
            if self._last_prompt == prompt and (now - self._last_ts) < 25.0:
                accept = False
            elif prompt in self._q:
                accept = False
            else:
                self._q.append(prompt)
                self._last_prompt = prompt
                self._last_ts = now
                accept = True
        if accept:
            self._on_log(f"phone mission queued ({source}): {prompt[:80]}")

    def start(self) -> None:
        with self._lock:
            if self._started and self._thread and self._thread.is_alive():
                return
            self._started = True
            self._stop.clear()
        clear_decision()
        # Prefer Socket.IO push
        self._sock_thread = threading.Thread(
            target=self._socket_loop, name="cipher-phone-socket", daemon=True
        )
        self._sock_thread.start()
        # Slow HTTP poll as safety net (does not replace agent)
        self._thread = threading.Thread(
            target=self._poll_loop, name="cipher-phone-poll", daemon=True
        )
        self._thread.start()
        mode = "socket+poll" if self._push else "poll"
        self._on_log(f"phone link on · {relay_url()} · {mode}")
        # brief wait for socket connect log
        time.sleep(0.4)
        if self._push:
            self._on_log("phone push live (low latency)")
        else:
            self._on_log("phone push offline — using poll (pip install python-socketio[client] for faster link)")
        notify_phone("Cipher online", kind="system")
        # Unstick relay if a previous session left status=executing
        try:
            requests.post(f"{relay_url()}/mission_done", timeout=8)
        except Exception:
            pass
        try:
            push_workspaces_to_phone(os.getcwd())
        except Exception as e:
            print(f"[phone] workspace sync failed: {e}", flush=True)

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._sio is not None:
                self._sio.disconnect()
        except Exception:
            pass
        clear_decision()
        with self._lock:
            self._started = False

    def _socket_loop(self) -> None:
        try:
            import socketio  # type: ignore
        except ImportError:
            self._push = False
            return
        try:
            sio = socketio.Client(
                reconnection=True,
                reconnection_attempts=0,
                reconnection_delay=1,
                reconnection_delay_max=8,
                logger=False,
                engineio_logger=False,
            )
            self._sio = sio

            @sio.on("connect")
            def _on_connect():
                self._push = True
                try:
                    sio.emit("register", "laptop")
                except Exception:
                    pass

            @sio.on("disconnect")
            def _on_disconnect():
                self._push = False

            @sio.on("mission")
            def _on_mission(data):
                try:
                    if isinstance(data, dict):
                        prompt = (data.get("prompt") or data.get("message") or "").strip()
                    else:
                        prompt = str(data or "").strip()
                    if not prompt:
                        return
                    # Claim via HTTP so poll/backup does not double-run
                    claimed = poll_mission()
                    use = claimed or prompt
                    self._enqueue(use, source="push")
                except Exception as e:
                    print(f"[phone] socket mission error: {e}", flush=True)

            @sio.on("decision")
            def _on_decision(data):
                pass

            @sio.on("audio_mission")
            def _on_audio(_data):
                # Nudge: claim via HTTP immediately
                try:
                    clip = poll_audio()
                    if not clip or not clip.get("audioBase64"):
                        return
                    import base64
                    raw = base64.b64decode(clip["audioBase64"])
                    fmt = (clip.get("format") or "m4a").lower()
                    self._on_log("phone voice → Groq Whisper…")
                    text = transcribe_groq(raw, filename=f"voice.{fmt}")
                    ws = (clip.get("workspace") or "").strip()
                    if ws and not text.lower().startswith("workspace"):
                        text = f"workspace {ws} : {text}"
                    self._enqueue(text, source="groq")
                    try:
                        notify_phone(f"Heard: {text[:120]}", kind="system")
                    except Exception:
                        pass
                except Exception as e:
                    print(f"[phone] Groq STT (socket) failed: {e}", flush=True)

            url = relay_url()
            # socket.io client uses http(s) URL
            sio.connect(url, transports=["websocket", "polling"], wait_timeout=10)
            while not self._stop.is_set():
                self._stop.wait(1.0)
            try:
                sio.disconnect()
            except Exception:
                pass
        except Exception as e:
            self._push = False
            print(f"[phone] socket unavailable: {e}", flush=True)

    def _poll_loop(self) -> None:
        # When push is live, poll rarely; when not, poll often
        while not self._stop.is_set():
            poll = 5.0 if self._push else float(os.getenv("POLL_SECONDS") or "1.0")
            try:
                prompt = poll_mission()
            except Exception:
                prompt = None
            if prompt:
                self._enqueue(prompt, source="poll")
            # Voice clips from phone → Groq Whisper → mission text
            try:
                clip = poll_audio()
            except Exception:
                clip = None
            if clip and clip.get("audioBase64"):
                try:
                    import base64
                    raw = base64.b64decode(clip["audioBase64"])
                    fmt = (clip.get("format") or "m4a").lower()
                    fname = f"voice.{fmt}"
                    self._on_log("phone voice → Groq Whisper…")
                    text = transcribe_groq(raw, filename=fname)
                    ws = (clip.get("workspace") or "").strip()
                    if ws and not text.lower().startswith("workspace"):
                        text = f"workspace {ws} : {text}"
                    self._enqueue(text, source="groq")
                    try:
                        notify_phone(f"Heard: {text[:120]}", kind="system")
                    except Exception:
                        pass
                except Exception as e:
                    err = str(e)[:160]
                    print(f"[phone] Groq STT failed: {err}", flush=True)
                    try:
                        notify_phone(f"Voice STT failed: {err}", kind="system")
                    except Exception:
                        pass
            self._stop.wait(poll)

    def take(self) -> str | None:
        with self._lock:
            if not self._q:
                return None
            return self._q.pop(0)



def get_inbox(on_log: Callable[[str], None] | None = None) -> PhoneInbox:
    global _inbox_singleton
    with _inbox_lock:
        if _inbox_singleton is None:
            _inbox_singleton = PhoneInbox(on_log=on_log)
        elif on_log is not None:
            _inbox_singleton._on_log = on_log
        return _inbox_singleton
