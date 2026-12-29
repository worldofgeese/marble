#!/usr/bin/env python3
"""Two-way conversational Telegram inbox for Marble with Groq Whisper STT.

Polls Telegram getUpdates for Tao's authorized chat_id only, transcribes
incoming voice/audio notes via Groq Whisper (whisper-large-v3-turbo), files
each message as a prioritized Gas City request bead (marble-self, from-tao),
and replies directly in conversational text.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import intake
from workflows import budget, deadline  # noqa: E402
from marble_core.adapters.telegram import TelegramHttpAdapter  # noqa: E402
from marble_core.ports.telegram import TelegramTransientError  # noqa: E402

CHAT_ID = "488228716"
TOKEN_FILE = "/run/secrets/factory_telegram_bot_token"
GROQ_KEY_FILE = "/run/secrets/factory_groq_api_key"
OMNIROUTE_KEY_FILE = "/run/secrets/factory_omniroute_api_key"
GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
OMNIROUTE_STT_URL = "http://host.containers.internal:20128/v1/audio/transcriptions"
WHISPER_MODEL = "whisper-large-v3-turbo"
STATE_FILE = Path("/srv/marble/state/telegram-inbox.json")
CITY = Path("/srv/marble/city")

ORDER_TIMEOUT = 120
API_TIMEOUT = 30
STT_TIMEOUT = 45
BD_TIMEOUT = 30


def _read_secret(path, env_var=None):
    if env_var and os.environ.get(env_var):
        return os.environ[env_var].strip()
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def load_offset(path=STATE_FILE):
    try:
        data = json.loads(Path(path).read_text())
        return int(data.get("offset", 0))
    except (OSError, ValueError, TypeError):
        return 0


def save_offset(offset, path=STATE_FILE):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"offset": int(offset)}, indent=2) + "\n")
    tmp.replace(p)


def tg_call(token, method, payload=None):
    adapter = TelegramHttpAdapter(token, timeout_fn=lambda: budget(API_TIMEOUT))
    return adapter.call(method, payload)


def download_telegram_file(token, file_id):
    info = tg_call(token, "getFile", {"file_id": file_id})
    file_path = (info.get("result") or {}).get("file_path")
    if not file_path:
        raise RuntimeError(f"Telegram getFile returned no file_path for {file_id}")
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    with urllib.request.urlopen(url, timeout=budget(API_TIMEOUT)) as res:
        return res.read(), Path(file_path).name or "voice.ogg"


def _multipart_body(fields, files):
    boundary = f"----marble-{uuid.uuid4().hex}"
    parts = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    for name, (filename, content, content_type) in files.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode()
            + content
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_audio(audio_bytes, filename="voice.ogg", groq_key=None, omniroute_key=None):
    """Transcribe voice audio via Groq Whisper (free tier), falling back to OmniRoute."""
    gkey = groq_key if groq_key is not None else _read_secret(GROQ_KEY_FILE, "GROQ_API_KEY")
    okey = omniroute_key if omniroute_key is not None else _read_secret(OMNIROUTE_KEY_FILE, "OMNIROUTE_API_KEY")
    if gkey:
        url, key, model = GROQ_STT_URL, gkey, WHISPER_MODEL
    elif okey:
        url, key, model = OMNIROUTE_STT_URL, okey, f"groq/{WHISPER_MODEL}"
    else:
        raise RuntimeError("No Groq or OmniRoute API key available for Whisper transcription")

    body, ctype = _multipart_body(
        {"model": model, "response_format": "json"},
        {"file": (filename, audio_bytes, "audio/ogg")},
    )
    req = urllib.request.Request(
        url, data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": ctype},
    )
    with urllib.request.urlopen(req, timeout=budget(STT_TIMEOUT)) as res:
        data = json.loads(res.read().decode())
    text = (data.get("text") or "").strip()
    if not text:
        raise RuntimeError("Whisper returned empty transcription")
    return text


def file_tao_request(text, source="text", message_id=None, runner=None):
    """Create a prioritized Gas City bead from Tao's direct Telegram message."""
    clean = " ".join(text.split())
    title = f"Tao ({source}): {clean[:120]}" + ("…" if len(clean) > 120 else "")
    desc = f"Direct Telegram {source} message from Tao (message_id={message_id}):\n\n{text}"
    cmd = [
        "gc", "bd", "create",
        "--type", "task",
        "--priority", "1",
        "--label", "marble-self",
        "--label", "from-tao",
        "--title", title,
        "--description", desc,
        "--json",
    ]
    if runner is not None:
        return runner(cmd)
    proc = subprocess.run(cmd, cwd=CITY, capture_output=True, text=True, timeout=budget(BD_TIMEOUT), check=True)
    try:
        out = json.loads(proc.stdout)
        key = out.get("id") if isinstance(out, dict) else (out[0].get("id") if isinstance(out, list) and out else None)
    except ValueError:
        key = proc.stdout.strip()
    if key and type(message_id) is int and message_id > 0:
        intake.telegram_receipt(key, title, desc, record=True)
    return key or "filed"


def reply_text(token, text, reply_to_message_id=None):
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    return tg_call(token, "sendMessage", payload)



def classify_inbound_intent(text: str) -> dict | None:
    """Fast-tier (Groq) intent classification for Tao's inbound Telegram messages.
    Best-effort: returns None if OmniRoute is unreachable so messages are never dropped."""
    try:
        from marble_core.adapters.omniroute import OmniRouteInferenceAdapter
        from marble_core.app.tiered_complete import classify_intent
        adapter = OmniRouteInferenceAdapter.from_city_config()
        if adapter is None:
            return None
        return classify_intent(adapter, text)
    except Exception:
        return None


def process_update(update, token, downloader=download_telegram_file,
                   transcriber=transcribe_audio, filer=file_tao_request,
                   replier=reply_text, classifier=None):
    """Process one Telegram update; return dict describing action or None if ignored."""
    msg = update.get("message") or update.get("edited_message")
    if not isinstance(msg, dict):
        return None
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    if chat_id != CHAT_ID:
        return {"ignored": "unauthorized_chat", "chat_id": chat_id}

    msg_id = msg.get("message_id")
    voice = msg.get("voice") or msg.get("audio")
    if isinstance(voice, dict) and voice.get("file_id"):
        try:
            raw, fname = downloader(token, voice["file_id"])
            transcript = transcriber(raw, filename=fname)
        except Exception as e:
            replier(token, f"Marble: Hey Tao — I got your voice note, but I couldn't transcribe it right now ({e}). Mind sending it as text?", reply_to_message_id=msg_id)
            return {"status": "stt_error", "error": str(e)}
        bead_id = filer(transcript, source="voice", message_id=msg_id)
        replier(
            token,
            f'Marble: Heard you loud and clear! I transcribed your voice note as:\n\n"{transcript}"\n\nI queued it up as {bead_id} and will take care of it.',
            reply_to_message_id=msg_id,
        )
        intent = classifier(transcript) if classifier else None
        out = {"status": "filed", "source": "voice", "bead_id": bead_id, "text": transcript}
        if intent:
            out["intent"] = intent
        return out

    text = (msg.get("text") or "").strip()
    if not text:
        return None
    bead_id = filer(text, source="text", message_id=msg_id)
    replier(
        token,
        f"Marble: Got it, Tao — I've queued that up as {bead_id} and will get right on it.",
        reply_to_message_id=msg_id,
    )
    intent = classifier(text) if classifier else None
    out = {"status": "filed", "source": "text", "bead_id": bead_id, "text": text}
    if intent:
        out["intent"] = intent
    return out


def main():
    token = _read_secret(TOKEN_FILE, "TELEGRAM_BOT_TOKEN")
    if not token:
        print("telegram-inbox: no bot token configured; skipping")
        return 0
    offset = load_offset()
    try:
        res = tg_call(token, "getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message"]})
    except TelegramTransientError as exc:
        print(f"telegram-inbox: transient network error ({exc}); retrying next tick", file=sys.stderr)
        return 0
    updates = res.get("result") or []
    handled = 0
    new_offset = offset
    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid >= new_offset:
            new_offset = uid + 1
        outcome = process_update(upd, token, classifier=classify_inbound_intent)
        if outcome and outcome.get("status") == "filed":
            handled += 1
    if new_offset != offset:
        save_offset(new_offset)
    print(f"telegram-inbox: checked {len(updates)} update(s), filed {handled}")
    return 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)
    raise SystemExit(main())
