#!/usr/bin/env python3
"""Stop hook: narrates Claude's final assistant message via ElevenLabs TTS."""
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
LOG_FILE = SCRIPT_DIR / "narrator.log"
FLAG_FILE = Path.home() / ".claude" / "narrator_enabled"
STATE_DIR = Path("/tmp/narrator_state")


def log(msg: str) -> None:
    try:
        with LOG_FILE.open("a") as f:
            f.write(msg.rstrip() + "\n")
    except Exception:
        pass


def load_env() -> dict[str, str]:
    env = {
        "ELEVENLABS_API_KEY": os.environ.get("ELEVENLABS_API_KEY", ""),
        "ELEVENLABS_VOICE_ID": os.environ.get("ELEVENLABS_VOICE_ID", ""),
    }
    env_path = SCRIPT_DIR / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in env and not env[k]:
                env[k] = v
    return env


def clean_text(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_>#]+", "", text)
    text = re.sub(r"\n{2,}", ". ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _is_real_user_prompt(obj: dict) -> bool:
    """True if obj is a genuine user prompt (not a tool_result user entry)."""
    if obj.get("type") != "user":
        return False
    msg = obj.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                t = part.get("type")
                if t == "tool_result":
                    return False
                if t == "text" and (part.get("text") or "").strip():
                    return True
    return False


def _scan_reply_to_last_user(p: Path) -> tuple[str, str]:
    """Return (uuid, text) of the last assistant-text entry that appears AFTER the
    most recent real user prompt. Empty if nothing suitable yet."""
    lines = p.read_text().splitlines()
    parsed: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            parsed.append({})
            continue
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            parsed.append({})

    last_user_idx = -1
    for i in range(len(parsed) - 1, -1, -1):
        if _is_real_user_prompt(parsed[i]):
            last_user_idx = i
            break
    if last_user_idx < 0:
        return "", ""

    final_uuid, final_text = "", ""
    for i in range(last_user_idx + 1, len(parsed)):
        obj = parsed[i]
        if obj.get("type") != "assistant":
            continue
        msg = obj.get("message") or {}
        content = msg.get("content") or []
        texts = []
        if isinstance(content, str) and content.strip():
            texts.append(content.strip())
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    t = (part.get("text") or "").strip()
                    if t:
                        texts.append(t)
        if texts:
            final_uuid = obj.get("uuid", "")
            final_text = "\n".join(texts)
    return final_uuid, final_text


def find_new_assistant_text(transcript_path: str, prev_uuid: str) -> tuple[str, str]:
    """Poll until the reply to the latest user prompt is stable (no new text entry
    appears for a few consecutive scans) and its uuid differs from prev_uuid.
    Ensures we narrate the *final* text in a turn, not an intermediate one."""
    import time
    p = Path(transcript_path) if transcript_path else None
    if not p or not p.exists():
        return "", ""

    MAX_WAIT = 8.0
    POLL_INTERVAL = 0.25
    STABLE_SCANS = 4  # ~1.0s of stability

    start = time.time()
    last_uuid, last_text = "", ""
    stable = 0
    scans = 0
    while time.time() - start < MAX_WAIT:
        uuid, text = _scan_reply_to_last_user(p)
        scans += 1
        if uuid == last_uuid and text == last_text:
            stable += 1
        else:
            last_uuid, last_text = uuid, text
            stable = 1
        if stable >= STABLE_SCANS and last_uuid and last_uuid != prev_uuid:
            log(f"stable reply after {scans} scans / {time.time()-start:.2f}s")
            return last_uuid, last_text
        time.sleep(POLL_INTERVAL)

    log(f"timeout after {scans} scans (last_uuid={last_uuid!r}, prev_uuid={prev_uuid!r})")
    if last_uuid and last_uuid != prev_uuid:
        return last_uuid, last_text
    return "", ""


HUMANIZE_PROMPT = (
    "You overhear an AI assistant's response. Now tell your coworker what it said, "
    "as if they asked 'hey, what did it say?' while grabbing coffee. "
    "One sentence. Maybe two if it really matters. That's it. "
    "NEVER parrot the original. NEVER list things. NEVER be thorough. "
    "Just the gist, the way a human actually talks. "
    "Say acronyms as a person would speak them. "
    "Skip file paths, code, hashes, technical noise. "
    "Plain text, no formatting. Match the language of the original. "
    "Output ONLY your spoken summary."
)

HUMANIZE_LOCK = Path("/tmp/narrator_humanizing.lock")


def humanize(text: str) -> str:
    HUMANIZE_LOCK.touch()
    try:
        result = subprocess.run(
            [
                "claude", "-p", text,
                "--model", "sonnet",
                "--system-prompt", HUMANIZE_PROMPT,
                "--tools", "",
                "--disable-slash-commands",
            ],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        log(f"claude -p rc={result.returncode} stderr={result.stderr[:200]}")
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        log(f"claude -p failed: {e}")
    finally:
        HUMANIZE_LOCK.unlink(missing_ok=True)
    return text


def tts(text: str, api_key: str, voice_id: str) -> bytes:
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    payload = json.dumps({
        "text": text,
        "model_id": "eleven_multilingual_v2",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
            "style": 0.0,
            "use_speaker_boost": True,
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def main() -> None:
    import datetime
    log(f"--- invoked {datetime.datetime.now().isoformat()} ---")

    if HUMANIZE_LOCK.exists():
        log("humanize lock active, skip (anti-recursion)")
        sys.exit(0)

    if not FLAG_FILE.exists():
        log("flag missing, skip")
        sys.exit(0)

    try:
        data = json.load(sys.stdin)
    except Exception as e:
        log(f"stdin parse error: {e}")
        sys.exit(0)

    if data.get("stop_hook_active"):
        log("stop_hook_active, skip")
        sys.exit(0)

    env = load_env()
    api_key = env["ELEVENLABS_API_KEY"]
    voice_id = env["ELEVENLABS_VOICE_ID"]
    if not api_key or not voice_id:
        log("missing ELEVENLABS_API_KEY or ELEVENLABS_VOICE_ID")
        sys.exit(0)

    transcript_path = data.get("transcript_path", "")
    session_id = data.get("session_id", "") or "default"
    log(f"session: {session_id}")
    log(f"transcript: {transcript_path}")

    STATE_DIR.mkdir(exist_ok=True)
    state_file = STATE_DIR / f"{session_id}.last"
    prev_uuid = ""
    if state_file.exists():
        try:
            prev_uuid = state_file.read_text().strip()
        except Exception:
            prev_uuid = ""
    log(f"prev_uuid: {prev_uuid!r}")

    uuid, raw = find_new_assistant_text(transcript_path, prev_uuid)
    log(f"new uuid: {uuid!r}")
    log(f"raw chars: {len(raw)}")
    cleaned = clean_text(raw)
    log(f"cleaned chars: {len(cleaned)}")
    if not cleaned or not uuid:
        log("nothing new to narrate, skip")
        sys.exit(0)

    try:
        humanized = humanize(cleaned)
        log(f"humanized chars: {len(humanized)}")
        log(f"humanized: {humanized[:200]}")
        cleaned = humanized
    except Exception as e:
        log(f"humanize error (using raw): {e}")

    try:
        audio = tts(cleaned, api_key, voice_id)
    except Exception as e:
        log(f"TTS error: {e}")
        sys.exit(0)
    log(f"audio bytes: {len(audio)}")

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False, dir="/tmp") as f:
        f.write(audio)
        mp3 = f.name
    log(f"mp3: {mp3}")

    try:
        subprocess.Popen(
            ["/usr/bin/afplay", mp3],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        log("afplay launched")
    except Exception as e:
        log(f"afplay launch error: {e}")
        return

    try:
        state_file.write_text(uuid)
    except Exception as e:
        log(f"state write error: {e}")


if __name__ == "__main__":
    main()
