#!/usr/bin/env python3
"""prof-outreach: a local-first cold-outreach agent for emailing professors.

Everything runs on your machine: SQLite for state, a small local model through
Ollama for the writing, plain smtplib/imaplib for mail. No cloud APIs, no OAuth,
no vendor SDKs beyond `ollama` and `icalendar`.

Pipeline:
    import  -> rows land as Pending
    draft   -> one model call per Pending row, validated, stored as Drafted
    send    -> manual, rate limited, records a Message-ID for threading
    poll    -> reads inbound mail, matches it to a contact, classifies intent
    (Positive replies get a calendar invite and become Scheduled)

`run` is the cron entry point and deliberately means draft + poll only. Nothing
in this file sends mail unless you type `send`.
"""

from __future__ import annotations

import argparse
import csv
import email
import email.utils
import imaplib
import json
import os
import random
import re
import smtplib
import sqlite3
import ssl
import sys
import textwrap
import time
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_NAME = "prof-outreach"
DEFAULT_DB = "professors.db"

STATUSES = ("Pending", "Drafted", "Sent", "Replied", "Scheduled", "Closed")
INTENTS = ("Positive", "Soft No", "Hard No", "OOO", "Question", "Unknown")

OPT_OUT_LINE = (
    "If now is not a good time, no reply is needed and I will not follow up."
)

DEFAULTS = {
    "DB_PATH": DEFAULT_DB,
    # --- model -------------------------------------------------------------
    "OLLAMA_MODEL": "qwen2.5:3b",
    "OLLAMA_KEEP_ALIVE": "0s",
    "OLLAMA_TEMPERATURE": "0",
    "OLLAMA_NUM_CTX": "2048",
    "OLLAMA_TIMEOUT_SECONDS": "180",
    # --- identity ----------------------------------------------------------
    "SENDER_NAME": "",
    "SENDER_EMAIL": "",
    "SENDER_BIO": "",
    "SENDER_SIGNATURE": "",
    # --- smtp --------------------------------------------------------------
    "SMTP_HOST": "smtp.gmail.com",
    "SMTP_PORT": "587",
    "SMTP_USER": "",
    "SMTP_PASSWORD": "",
    # --- imap --------------------------------------------------------------
    "IMAP_HOST": "imap.gmail.com",
    "IMAP_PORT": "993",
    "IMAP_USER": "",
    "IMAP_PASSWORD": "",
    "IMAP_FOLDER": "INBOX",
    "IMAP_LOOKBACK_DAYS": "14",
    # --- pacing ------------------------------------------------------------
    "MAX_SENDS_PER_RUN": "12",
    "SEND_DELAY_SECONDS": "45",
    "SEND_JITTER_SECONDS": "20",
    "DRY_RUN": "0",
    # --- meetings ----------------------------------------------------------
    "MEETING_HOURS": "10,11,13,14,15",
    "MEETING_LEAD_DAYS": "3",
    "MEETING_DURATION_MINUTES": "15",
    "MEETING_TIMEZONE": "UTC",
    "MEETING_LOCATION": "Video call, link to follow",
}


# --------------------------------------------------------------------------
# env
# --------------------------------------------------------------------------

def load_dotenv(path: str = ".env") -> None:
    """Ten lines of dotenv. Real values in the process env always win."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            os.environ.setdefault(key, val.replace("\\n", "\n"))


def env(key: str, default: str | None = None) -> str:
    if default is None:
        default = DEFAULTS.get(key, "")
    return os.environ.get(key, default)


def env_int(key: str, default: int | None = None) -> int:
    raw = env(key, None if default is None else str(default))
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return int(DEFAULTS.get(key, default or 0))


def env_bool(key: str) -> bool:
    return env(key).strip().lower() in ("1", "true", "yes", "on")


def env_hours() -> list[int]:
    hours = []
    for chunk in env("MEETING_HOURS").split(","):
        chunk = chunk.strip()
        if chunk.isdigit() and 0 <= int(chunk) <= 23:
            hours.append(int(chunk))
    return sorted(set(hours)) or [10, 11, 13, 14, 15]


def meeting_tz() -> ZoneInfo:
    name = env("MEETING_TIMEZONE").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        log(f"unknown MEETING_TIMEZONE {name!r}, falling back to UTC")
        return ZoneInfo("UTC")


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


# --------------------------------------------------------------------------
# database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS professors (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    email          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    research_topic TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'Pending',
    draft_subject  TEXT,
    draft_body     TEXT,
    message_id     TEXT,
    sent_at        TEXT,
    replied_at     TEXT,
    last_intent    TEXT,
    last_reply     TEXT,
    meeting_at     TEXT,
    notes          TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS seen_messages (
    message_id TEXT PRIMARY KEY,
    seen_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_professors_status     ON professors(status);
CREATE INDEX IF NOT EXISTS idx_professors_message_id ON professors(message_id);
"""


def db_connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or env("DB_PATH"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def db_init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def touch(conn: sqlite3.Connection, prof_id: int, **fields) -> None:
    """Update columns on one contact and bump updated_at."""
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE professors SET {cols}, updated_at = datetime('now') WHERE id = ?",
        (*fields.values(), prof_id),
    )
    conn.commit()


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------

THINK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.IGNORECASE | re.DOTALL)
OPEN_THINK_RE = re.compile(r"<think\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
PLACEHOLDER_RE = re.compile(r"\[[^\]\n]{1,60}\]|\{\{[^}\n]{1,60}\}\}|<[A-Za-z][^>\n]{0,60}>")


def strip_think(text: str) -> str:
    """qwen3 emits <think> blocks even at temperature 0. Remove them."""
    text = THINK_RE.sub("", text or "")
    text = OPEN_THINK_RE.sub("", text)          # unterminated block (truncated output)
    return text.strip()


def has_placeholder(text: str) -> bool:
    """True if the model left a fill-in-the-blank token behind."""
    return bool(PLACEHOLDER_RE.search(text or ""))


def word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", (text or "").strip()) if w])


def extract_json(text: str) -> dict:
    """Best effort JSON object out of a small model's output.

    Tries a straight parse, then the first balanced {...} span. Returns {} when
    there is nothing usable, so callers can treat it as a validation failure.
    """
    text = strip_think(text)
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except (json.JSONDecodeError, ValueError):
        pass
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except (json.JSONDecodeError, ValueError):
                        break
        start = text.find("{", start + 1)
    return {}


def last_name(full_name: str) -> str:
    """'Dr. Ada Byron Lovelace, PhD' -> 'Lovelace'."""
    cleaned = re.sub(r"\b(dr|prof|professor|mr|mrs|ms|mx)\.?\s+", "", full_name or "",
                     flags=re.IGNORECASE)
    cleaned = re.split(r",", cleaned)[0]
    parts = [p for p in re.split(r"\s+", cleaned.strip()) if p]
    return parts[-1] if parts else (full_name or "").strip()


QUOTE_MARKERS = (
    re.compile(r"^\s*On\b.{0,300}?\bwrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*Original Message", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*Forwarded message", re.IGNORECASE),
    re.compile(r"^\s*From:\s*.*@", re.IGNORECASE),
    re.compile(r"^\s*Sent from my\b", re.IGNORECASE),
    re.compile(r"^\s*Get Outlook for\b", re.IGNORECASE),
    re.compile(r"^\s*_{5,}\s*$"),
)


def strip_quoted(body: str) -> str:
    """Drop quoted history so the classifier only sees what the human typed.

    Small models are very easily confused by a quoted copy of our own pitch,
    which reads far more Positive than the two-word decline above it.
    """
    kept: list[str] = []
    for raw in (body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if any(marker.match(line) for marker in QUOTE_MARKERS):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    # a long "On <date>, <name> wrote:" wrapped onto two lines leaves the opener
    # behind once the "wrote:" half is cut
    while kept and kept[-1].rstrip().endswith(",") and re.match(r"^\s*On\b.{0,300}$", kept[-1]):
        kept.pop()
        while kept and not kept[-1].strip():
            kept.pop()
    return "\n".join(kept).strip()


# --------------------------------------------------------------------------
# ollama
# --------------------------------------------------------------------------

def ollama_chat(system: str, user: str) -> str:
    """One JSON-mode chat call. Imported lazily so the module loads without it."""
    import ollama  # noqa: PLC0415 - keeps `import outreach` usable offline

    client = ollama.Client(timeout=env_int("OLLAMA_TIMEOUT_SECONDS"))
    resp = client.chat(
        model=env("OLLAMA_MODEL"),
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        format="json",
        keep_alive=env("OLLAMA_KEEP_ALIVE"),
        options={
            "temperature": float(env("OLLAMA_TEMPERATURE") or 0),
            "num_ctx": env_int("OLLAMA_NUM_CTX"),
        },
    )
    return (resp.get("message") or {}).get("content", "") or ""


# --------------------------------------------------------------------------
# phase 1: drafting
# --------------------------------------------------------------------------

DRAFT_SYSTEM = """You write the body paragraph of a short cold email from a \
student or researcher to a professor.

Return ONLY a JSON object with exactly two string keys:
{{"subject": "...", "body": "..."}}

Rules for "body":
- Reference the professor's research topic specifically in the first two sentences.
- Use ONLY facts from the SENDER FACTS below. Invent nothing else: no papers, no \
courses, no dates, no institutions, no shared acquaintances that are not listed.
- Between 45 and 90 words.
- End with one concrete ask for a 15-minute call.
- Plain sentences. No em dashes. No exclamation marks. No flattery, no words like \
"groundbreaking", "fascinating", "honored", "admire", "brilliant".
- Do NOT write a greeting, a sign-off, a signature, or a name. Those are added \
afterwards by the program. Start directly with the first sentence of the paragraph.
- Never use square brackets, angle brackets, or curly braces. Never write a \
placeholder such as [Your Name]. If you do not know a fact, leave it out.

Rules for "subject":
- Six words or fewer, no colon-heavy jargon, no exclamation marks, mention the topic.

SENDER FACTS:
{bio}
"""

DRAFT_USER = """Professor name: {name}
Research topic: {topic}

Write the JSON object now."""


def build_draft_prompt(name: str, topic: str, bio: str) -> tuple[str, str]:
    return DRAFT_SYSTEM.format(bio=bio.strip() or "(none provided)"), \
        DRAFT_USER.format(name=name, topic=topic or "their research")


def validate_draft(subject: str, body: str) -> tuple[bool, str]:
    """Gate every draft. Returns (ok, reason)."""
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not subject:
        return False, "empty subject"
    if not body:
        return False, "empty body"
    words = word_count(body)
    if words < 35:
        return False, f"body too short ({words} words, minimum 35)"
    if words > 100:
        return False, f"body too long ({words} words, maximum 100)"
    if has_placeholder(body) or has_placeholder(subject):
        return False, "contains a bracket placeholder"
    if "—" in body or "—" in subject:
        return False, "contains an em dash"
    if "!" in body or "!" in subject:
        return False, "contains an exclamation mark"
    if re.search(r"^\s*(dear|hi|hello|greetings)\b", body, re.IGNORECASE):
        return False, "model wrote its own greeting"
    if re.search(r"\b(best regards|kind regards|sincerely|best,|warm regards)\b",
                 body, re.IGNORECASE):
        return False, "model wrote its own sign-off"
    return True, ""


def signature_block() -> str:
    name = env("SENDER_NAME").strip() or "(set SENDER_NAME)"
    extra = env("SENDER_SIGNATURE").strip()
    lines = ["Best,", name]
    if extra:
        lines.extend(extra.split("\n"))
    return "\n".join(lines)


def assemble_email(prof_name: str, paragraph: str) -> str:
    """Greeting, opt-out and signature are template text, never model output."""
    return "\n\n".join([
        f"Dear Professor {last_name(prof_name)},",
        paragraph.strip(),
        OPT_OUT_LINE,
        signature_block(),
    ])


def draft_one(name: str, topic: str) -> tuple[str | None, str | None, str]:
    """Return (subject, assembled_body, reason). Retries once on a bad draft."""
    system, user = build_draft_prompt(name, topic, env("SENDER_BIO"))
    reason = "no attempt"
    for attempt in (1, 2):
        try:
            raw = ollama_chat(system, user)
        except Exception as exc:  # noqa: BLE001 - ollama down, timeout, bad model
            reason = f"model call failed: {exc}"
            log(f"  attempt {attempt}: {reason}")
            continue
        obj = extract_json(raw)
        subject = strip_think(str(obj.get("subject", ""))).strip()
        paragraph = strip_think(str(obj.get("body", ""))).strip()
        ok, reason = validate_draft(subject, paragraph)
        if ok:
            return subject, assemble_email(name, paragraph), ""
        log(f"  attempt {attempt} rejected: {reason}")
    return None, None, reason


def cmd_draft(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    rows = conn.execute(
        "SELECT id, name, email, research_topic FROM professors "
        "WHERE status = 'Pending' ORDER BY id LIMIT ?",
        (args.limit,),
    ).fetchall()
    if not rows:
        log("draft: nothing Pending")
        return 0
    if not env("SENDER_BIO").strip():
        log("draft: SENDER_BIO is empty, the model has no facts to work from")

    drafted = failed = 0
    for row in rows:
        log(f"draft: {row['name']} <{row['email']}>")
        subject, body, reason = draft_one(row["name"], row["research_topic"])
        if not subject:
            # Leave the row Pending. A broken draft is never worth sending.
            failed += 1
            touch(conn, row["id"], notes=f"draft failed: {reason}")
            log(f"  left Pending: {reason}")
            continue
        touch(conn, row["id"], draft_subject=subject, draft_body=body,
              status="Drafted", notes=None)
        drafted += 1
        log(f"  drafted: {subject}")
    log(f"draft: {drafted} drafted, {failed} left Pending")
    return 0


# --------------------------------------------------------------------------
# phase 2: sending
# --------------------------------------------------------------------------

def smtp_connect() -> smtplib.SMTP | smtplib.SMTP_SSL:
    host, port = env("SMTP_HOST"), env_int("SMTP_PORT")
    ctx = ssl.create_default_context()
    if port == 465:
        server: smtplib.SMTP | smtplib.SMTP_SSL = smtplib.SMTP_SSL(host, port, context=ctx, timeout=60)
    else:
        server = smtplib.SMTP(host, port, timeout=60)
        server.ehlo()
        server.starttls(context=ctx)
        server.ehlo()
    server.login(env("SMTP_USER") or env("SENDER_EMAIL"), env("SMTP_PASSWORD"))
    return server


def from_header() -> str:
    name, addr = env("SENDER_NAME").strip(), sender_address()
    return email.utils.formataddr((name, addr)) if name else addr


def sender_address() -> str:
    return (env("SENDER_EMAIL") or env("SMTP_USER")).strip()


def build_plain_message(to_name: str, to_addr: str, subject: str, body: str,
                        message_id: str) -> MIMEText:
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = from_header()
    msg["To"] = email.utils.formataddr((to_name, to_addr)) if to_name else to_addr
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = message_id
    return msg


def print_preview(msg, to_addr: str) -> None:
    """Human readable DRY_RUN dump: headers, decoded text, one line per part."""
    print("-" * 72)
    print(f"DRY_RUN, not sending to {to_addr}")
    for header in ("From", "To", "Subject", "Message-ID", "In-Reply-To"):
        if msg.get(header):
            print(f"{header}: {msg[header]}")
    print(f"structure: {mime_tree(msg)}")
    print()
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True) or b""
        if part.get_content_type() == "text/plain":
            print(payload.decode(part.get_content_charset() or "utf-8", "replace"))
        else:
            name = part.get_filename() or part.get_param("name") or ""
            print(f"[{part.get_content_type()}{' ' + name if name else ''}, "
                  f"{len(payload)} bytes]")
    print("-" * 72)


def mime_tree(msg) -> str:
    if not msg.is_multipart():
        return msg.get_content_type()
    kids = ", ".join(mime_tree(p) for p in msg.get_payload())
    return f"{msg.get_content_type()}({kids})"


def deliver(msg, to_addr: str, server=None) -> None:
    """Send one message, or print it when DRY_RUN is set."""
    if env_bool("DRY_RUN"):
        print_preview(msg, to_addr)
        return
    owned = server is None
    server = server or smtp_connect()
    try:
        server.sendmail(sender_address(), [to_addr], msg.as_string())
    finally:
        if owned:
            server.quit()


def cmd_send(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    cap = args.limit if args.limit is not None else env_int("MAX_SENDS_PER_RUN")
    query = "SELECT * FROM professors WHERE status = 'Drafted'"
    params: list = []
    if args.id:
        query += " AND id = ?"
        params.append(args.id)
    query += " ORDER BY id LIMIT ?"
    params.append(cap)
    rows = conn.execute(query, params).fetchall()
    if not rows:
        log("send: nothing Drafted")
        return 0

    dry = env_bool("DRY_RUN")
    if not dry and not (env("SMTP_PASSWORD") and sender_address()):
        log("send: SMTP_PASSWORD or SENDER_EMAIL missing, refusing to send")
        return 1
    log(f"send: {len(rows)} message(s), cap {cap}{', DRY_RUN' if dry else ''}")

    server = None if dry else smtp_connect()
    delay, jitter = env_int("SEND_DELAY_SECONDS"), env_int("SEND_JITTER_SECONDS")
    sent = 0
    try:
        for i, row in enumerate(rows):
            mid = email.utils.make_msgid(domain=sender_address().split("@")[-1] or None)
            msg = build_plain_message(row["name"], row["email"], row["draft_subject"],
                                      row["draft_body"], mid)
            try:
                deliver(msg, row["email"], server)
            except Exception as exc:  # noqa: BLE001 - one bad address must not stop the run
                log(f"send: FAILED {row['email']}: {exc}")
                touch(conn, row["id"], notes=f"send failed: {exc}")
                continue
            if not dry:
                touch(conn, row["id"], status="Sent", message_id=mid,
                      sent_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            sent += 1
            log(f"send: {'would send' if dry else 'sent'} to {row['email']}")
            if i < len(rows) - 1 and not dry:
                pause = delay + random.uniform(0, max(0, jitter))
                log(f"send: sleeping {pause:.0f}s")
                time.sleep(pause)
    finally:
        if server:
            server.quit()
    log(f"send: {sent} message(s) {'previewed' if dry else 'sent'}")
    return 0


# --------------------------------------------------------------------------
# phase 3: inbound
# --------------------------------------------------------------------------

CLASSIFY_SYSTEM = """You label a professor's reply to a cold email that asked \
for a 15 minute call.

Return ONLY a JSON object: {"intent": "<label>"}

Pick exactly one label:
- "Positive": agrees to talk, offers or asks for a time, says yes.
- "Soft No": declines for now, too busy, says to ask again later, redirects to \
someone else.
- "Hard No": declines outright, not interested, asks not to be contacted.
- "OOO": an automatic out-of-office, vacation, or auto-reply.
- "Question": asks the sender something before deciding.
- "Unknown": anything else, or the text is unclear.

Output nothing but the JSON object."""


def classify_reply(text: str) -> str:
    """Model first, substring scan second, Unknown last."""
    text = (text or "").strip()
    if not text:
        return "Unknown"
    try:
        raw = ollama_chat(CLASSIFY_SYSTEM, f"Reply text:\n\n{text[:4000]}")
        label = str(extract_json(raw).get("intent", "")).strip()
        for known in INTENTS:
            if label.lower() == known.lower():
                return known
        log(f"  classifier returned {label!r}, falling back to keyword scan")
    except Exception as exc:  # noqa: BLE001 - ollama down or timing out
        log(f"  classifier failed ({exc}), falling back to keyword scan")
    return keyword_intent(text)


def keyword_intent(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("out of office", "out of the office", "auto-reply",
                              "autoreply", "automatic reply", "on leave",
                              "on sabbatical", "away until", "on vacation")):
        return "OOO"
    if any(k in low for k in ("do not contact", "don't contact", "not interested",
                              "unsubscribe", "remove me", "stop emailing",
                              "no thank you", "no thanks")):
        return "Hard No"
    if any(k in low for k in ("happy to", "glad to", "let's set", "lets set",
                              "let's talk", "lets talk", "would be glad",
                              "sounds good", "works for me", "i am free",
                              "i'm free", "send an invite", "send me an invite",
                              "schedule a call", "set up a call", "yes, ")):
        return "Positive"
    if any(k in low for k in ("too busy", "not at this time", "cannot commit",
                              "can't commit", "maybe later", "check back",
                              "next semester", "next term", "unfortunately i",
                              "not able to", "unable to")):
        return "Soft No"
    if "?" in low:
        return "Question"
    return "Unknown"


def header_value(msg, name: str) -> str:
    raw = msg.get(name)
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw))).strip()
    except (UnicodeDecodeError, LookupError, ValueError):
        return str(raw).strip()


def plain_text_part(msg) -> str:
    """Prefer text/plain; fall back to a crude de-tag of text/html."""
    plain, html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if "attachment" in str(part.get("Content-Disposition") or "").lower():
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain" and not plain:
                plain = decode_payload(part)
            elif ctype == "text/html" and not html:
                html = decode_payload(part)
    elif msg.get_content_type() == "text/html":
        html = decode_payload(msg)
    else:
        plain = decode_payload(msg)
    return plain or (detag(html) if html else "")


def detag(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</p\s*>|</div\s*>|</tr\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<")
                .replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'"))
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def decode_payload(part) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return str(part.get_payload() or "")
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def reference_ids(msg) -> list[str]:
    """Message-IDs this mail is a reply to, most specific first."""
    ids: list[str] = []
    for field in ("In-Reply-To", "References"):
        for mid in re.findall(r"<[^<>\s]+>", msg.get(field) or ""):
            if mid not in ids:
                ids.append(mid)
    return ids


def match_contact(conn: sqlite3.Connection, msg) -> sqlite3.Row | None:
    """Thread headers first, sender address second."""
    for mid in reference_ids(msg):
        row = conn.execute("SELECT * FROM professors WHERE message_id = ?",
                           (mid,)).fetchone()
        if row:
            return row
    _, addr = email.utils.parseaddr(msg.get("From") or "")
    if addr:
        return conn.execute(
            "SELECT * FROM professors WHERE email = ? COLLATE NOCASE "
            "ORDER BY (status = 'Sent') DESC, id LIMIT 1", (addr,)).fetchone()
    return None


def imap_connect() -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(env("IMAP_HOST"), env_int("IMAP_PORT"),
                             ssl_context=ssl.create_default_context())
    conn.login(env("IMAP_USER") or sender_address(), env("IMAP_PASSWORD"))
    return conn


def cmd_poll(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    if not env("IMAP_PASSWORD"):
        log("poll: IMAP_PASSWORD missing, skipping")
        return 1

    since = (date.today() - timedelta(days=env_int("IMAP_LOOKBACK_DAYS"))).strftime("%d-%b-%Y")
    box = imap_connect()
    handled = 0
    try:
        box.select(env("IMAP_FOLDER"), readonly=True)
        typ, data = box.uid("SEARCH", None, "SINCE", since)
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        log(f"poll: {len(uids)} message(s) since {since}")
        for uid in uids:
            # BODY.PEEK[] so polling never marks the mailbox read.
            typ, fetched = box.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK" or not fetched or not isinstance(fetched[0], tuple):
                continue
            msg = email.message_from_bytes(fetched[0][1])
            mid = (msg.get("Message-ID") or "").strip()
            if not mid:
                mid = f"<no-id-{uid.decode()}@{env('IMAP_HOST')}>"
            if conn.execute("SELECT 1 FROM seen_messages WHERE message_id = ?",
                            (mid,)).fetchone():
                continue
            if handle_inbound(conn, msg):
                handled += 1
            # Recorded whether or not it matched, so re-polling is a no-op.
            conn.execute("INSERT OR IGNORE INTO seen_messages(message_id) VALUES (?)",
                         (mid,))
            conn.commit()
    finally:
        try:
            box.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    log(f"poll: {handled} reply(ies) handled")
    return 0


def handle_inbound(conn: sqlite3.Connection, msg) -> bool:
    row = match_contact(conn, msg)
    if not row:
        return False
    if row["status"] in ("Pending", "Drafted"):
        return False  # not a reply to anything we sent

    body = strip_quoted(plain_text_part(msg))
    intent = classify_reply(body)
    log(f"poll: {row['email']} -> {intent}")

    fields = {
        "last_intent": intent,
        "last_reply": body[:4000],
        "replied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if row["status"] != "Scheduled":
        fields["status"] = "Closed" if intent == "Hard No" else "Replied"
    touch(conn, row["id"], **fields)

    # Only Positive triggers an action. Everything else just records the reply.
    if intent == "Positive" and row["status"] != "Scheduled":
        try:
            schedule_meeting(conn, row["id"], msg)
        except Exception as exc:  # noqa: BLE001 - never lose the reply over an invite
            log(f"poll: invite failed for {row['email']}: {exc}")
            touch(conn, row["id"], notes=f"invite failed: {exc}")
    return True


# --------------------------------------------------------------------------
# phase 4: invites
# --------------------------------------------------------------------------

def taken_slots(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT meeting_at FROM professors WHERE meeting_at IS NOT NULL").fetchall()
    return {r["meeting_at"] for r in rows if r["meeting_at"]}


def next_free_slot(taken: set[str], now: datetime | None = None) -> datetime:
    """First weekday MEETING_HOURS slot at least MEETING_LEAD_DAYS out.

    Returns an aware UTC datetime. `taken` holds UTC ISO strings, so two
    contacts can never be handed the same time.
    """
    tz = meeting_tz()
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    hours = env_hours()
    day = (now + timedelta(days=max(0, env_int("MEETING_LEAD_DAYS")))).date()
    for offset in range(0, 180):
        candidate_day = day + timedelta(days=offset)
        if candidate_day.weekday() >= 5:          # Sat/Sun
            continue
        for hour in hours:
            local = datetime(candidate_day.year, candidate_day.month,
                             candidate_day.day, hour, 0, tzinfo=tz)
            if local <= now:
                continue
            utc = local.astimezone(timezone.utc)
            if slot_key(utc) in taken:
                continue
            return utc
    raise RuntimeError("no free meeting slot in the next 180 days")


def slot_key(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def build_ics(prof_name: str, prof_email: str, start_utc: datetime,
              minutes: int | None = None, uid: str | None = None) -> bytes:
    """METHOD:REQUEST VEVENT with UTC stamps.

    DTSTART is emitted as a UTC instant on purpose. A TZID= parameter without a
    matching VTIMEZONE block is invalid iCalendar and Outlook will reject it.
    """
    from icalendar import Calendar, Event, vCalAddress, vText  # noqa: PLC0415

    minutes = minutes or env_int("MEETING_DURATION_MINUTES")
    start = start_utc.astimezone(timezone.utc).replace(microsecond=0)
    end = start + timedelta(minutes=minutes)
    me, my_name = sender_address(), env("SENDER_NAME").strip()

    cal = Calendar()
    cal.add("prodid", f"-//{APP_NAME}//EN")
    cal.add("version", "2.0")
    cal.add("method", "REQUEST")
    cal.add("calscale", "GREGORIAN")

    ev = Event()
    ev.add("uid", uid or email.utils.make_msgid(domain=(me.split("@")[-1] or None)).strip("<>"))
    ev.add("dtstamp", datetime.now(timezone.utc).replace(microsecond=0))
    ev.add("dtstart", start)
    ev.add("dtend", end)
    ev.add("summary", f"{my_name or me} and {prof_name}: 15 minute call".strip())
    ev.add("description", vText(
        f"A short call between {my_name or me} and {prof_name}.\n"
        f"Reply to this invite to accept, decline, or propose another time."))
    ev.add("location", vText(env("MEETING_LOCATION")))
    ev.add("sequence", 0)
    ev.add("status", "CONFIRMED")
    ev.add("transp", "OPAQUE")

    organizer = vCalAddress(f"MAILTO:{me}")
    if my_name:
        organizer.params["cn"] = vText(my_name)
    organizer.params["role"] = vText("CHAIR")
    ev.add("organizer", organizer)

    for addr, cn, role in ((me, my_name or me, "CHAIR"),
                           (prof_email, prof_name, "REQ-PARTICIPANT")):
        att = vCalAddress(f"MAILTO:{addr}")
        att.params["cn"] = vText(cn)
        att.params["role"] = vText(role)
        att.params["rsvp"] = vText("TRUE")
        att.params["partstat"] = vText("NEEDS-ACTION")
        att.params["cutype"] = vText("INDIVIDUAL")
        ev.add("attendee", att, encode=0)

    cal.add_component(ev)
    return cal.to_ical()


def build_invite_message(prof_name: str, prof_email: str, subject: str, text: str,
                         ics: bytes, message_id: str,
                         in_reply_to: str | None = None) -> MIMEMultipart:
    """multipart/mixed > multipart/alternative > (text/plain + text/calendar),
    plus the same bytes again as an invite.ics attachment.

    The inline text/calendar part inside the alternative is what makes Gmail and
    Outlook draw accept/decline buttons; the attachment is the fallback for
    everything else.
    """
    outer = MIMEMultipart("mixed")
    outer["From"] = from_header()
    outer["To"] = email.utils.formataddr((prof_name, prof_email)) if prof_name else prof_email
    outer["Subject"] = subject
    outer["Date"] = email.utils.formatdate(localtime=True)
    outer["Message-ID"] = message_id
    if in_reply_to:
        outer["In-Reply-To"] = in_reply_to
        outer["References"] = in_reply_to

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text, "plain", "utf-8"))

    cal_part = MIMEText(ics.decode("utf-8"), "calendar", "utf-8")
    cal_part.set_param("method", "REQUEST")
    cal_part.set_param("name", "invite.ics")
    cal_part.add_header("Content-Disposition", "inline", filename="invite.ics")
    alt.attach(cal_part)
    outer.attach(alt)

    attachment = MIMEApplication(ics, _subtype="ics", name="invite.ics")
    attachment.add_header("Content-Disposition", "attachment", filename="invite.ics")
    outer.attach(attachment)
    return outer


def invite_text(prof_name: str, start_utc: datetime) -> str:
    tz = meeting_tz()
    local = start_utc.astimezone(tz)
    when = local.strftime("%A %d %B %Y at %H:%M")
    zone = env("MEETING_TIMEZONE").strip() or "UTC"
    return "\n\n".join([
        f"Dear Professor {last_name(prof_name)},",
        f"Thank you for the reply. I have put a {env_int('MEETING_DURATION_MINUTES')} "
        f"minute hold on {when} {zone} and attached an invite. "
        f"If that time does not work, decline the invite with a time that suits you "
        f"and I will move it.",
        signature_block(),
    ])


def schedule_meeting(conn: sqlite3.Connection, prof_id: int, inbound_msg=None) -> datetime:
    row = conn.execute("SELECT * FROM professors WHERE id = ?", (prof_id,)).fetchone()
    start = next_free_slot(taken_slots(conn))
    # Claim the slot before sending so a crash cannot double-book it.
    touch(conn, prof_id, meeting_at=slot_key(start))

    ics = build_ics(row["name"], row["email"], start)
    mid = email.utils.make_msgid(domain=sender_address().split("@")[-1] or None)
    in_reply_to = (inbound_msg.get("Message-ID") if inbound_msg else None) or row["message_id"]
    subject = row["draft_subject"] or "15 minute call"
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    msg = build_invite_message(row["name"], row["email"], subject,
                               invite_text(row["name"], start), ics, mid,
                               in_reply_to)
    deliver(msg, row["email"])
    if not env_bool("DRY_RUN"):
        touch(conn, prof_id, status="Scheduled")
    log(f"invite: {row['email']} at {slot_key(start)}")
    return start


# --------------------------------------------------------------------------
# commands: init / import / review / skip / run / stats
# --------------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    log(f"init: {env('DB_PATH')} ready (journal_mode={mode})")
    missing = [k for k in ("SENDER_NAME", "SENDER_EMAIL", "SENDER_BIO") if not env(k).strip()]
    if missing:
        log(f"init: still unset in .env: {', '.join(missing)}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    added = skipped = 0
    with open(args.csv_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        fields = {(f or "").strip().lower() for f in (reader.fieldnames or [])}
        for required in ("name", "email"):
            if required not in fields:
                log(f"import: CSV needs a '{required}' column, found {sorted(fields)}")
                return 1
        for raw in reader:
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            name, addr = row.get("name", ""), row.get("email", "")
            topic = row.get("research_topic") or row.get("topic") or ""
            if not name or "@" not in addr:
                skipped += 1
                continue
            try:
                conn.execute(
                    "INSERT INTO professors(name, email, research_topic, status) "
                    "VALUES (?, ?, ?, 'Pending')", (name, addr, topic))
                added += 1
            except sqlite3.IntegrityError:
                skipped += 1  # duplicate email, case insensitive
    conn.commit()
    log(f"import: {added} added, {skipped} skipped")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    query = "SELECT * FROM professors WHERE status = 'Drafted'"
    params: list = []
    if args.id:
        query = "SELECT * FROM professors WHERE id = ?"
        params = [args.id]
    rows = conn.execute(query + " ORDER BY id", params).fetchall()
    if not rows:
        print("Nothing to review. Run `draft` first.")
        return 0
    for row in rows:
        print("=" * 72)
        print(f"[{row['id']}] {row['name']} <{row['email']}>  ({row['status']})")
        print(f"topic:   {row['research_topic']}")
        print(f"subject: {row['draft_subject']}")
        print("-" * 72)
        print(row["draft_body"] or "")
        if row["notes"]:
            print(f"\nnotes: {row['notes']}")
    print("=" * 72)
    print(f"{len(rows)} draft(s). `send` to send, `skip <id>` to drop one.")
    return 0


def cmd_skip(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    where, param = ("id = ?", args.who) if str(args.who).isdigit() else \
        ("email = ? COLLATE NOCASE", args.who)
    row = conn.execute(f"SELECT * FROM professors WHERE {where}", (param,)).fetchone()
    if not row:
        log(f"skip: no contact matching {args.who!r}")
        return 1
    touch(conn, row["id"], status="Closed",
          notes=args.reason or row["notes"] or "skipped manually")
    log(f"skip: {row['name']} <{row['email']}> is now Closed")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Cron entry point. Draft and poll. Never sends."""
    log("run: draft + poll (sending is manual and is not part of run)")
    rc = cmd_draft(args)
    try:
        rc |= cmd_poll(args)
    except Exception as exc:  # noqa: BLE001 - a flaky mailbox must not kill the cron job
        log(f"run: poll failed: {exc}")
        rc = 1
    return rc


def cmd_stats(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    total = conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0]
    if not total:
        print("No contacts yet. Try `import professors.example.csv`.")
        return 0
    counts = {s: 0 for s in STATUSES}
    for row in conn.execute("SELECT status, COUNT(*) c FROM professors GROUP BY status"):
        counts[row["status"]] = row["c"]
    sent = conn.execute(
        "SELECT COUNT(*) FROM professors WHERE sent_at IS NOT NULL").fetchone()[0]
    replied = conn.execute(
        "SELECT COUNT(*) FROM professors WHERE replied_at IS NOT NULL").fetchone()[0]

    print(f"{'contacts':<12} {total}")
    for status in STATUSES:
        print(f"  {status:<10} {counts[status]}")
    rate = (replied / sent * 100) if sent else 0.0
    print(f"{'sent':<12} {sent}")
    print(f"{'replied':<12} {replied} ({rate:.0f}% of sent)")

    intents = conn.execute(
        "SELECT last_intent i, COUNT(*) c FROM professors "
        "WHERE last_intent IS NOT NULL GROUP BY i ORDER BY c DESC").fetchall()
    if intents:
        print("intents")
        for row in intents:
            print(f"  {row['i']:<10} {row['c']}")
    upcoming = conn.execute(
        "SELECT name, email, meeting_at FROM professors "
        "WHERE meeting_at IS NOT NULL ORDER BY meeting_at").fetchall()
    if upcoming:
        tz = meeting_tz()
        print("meetings")
        for row in upcoming:
            local = datetime.fromisoformat(row["meeting_at"]).astimezone(tz)
            print(f"  {local:%Y-%m-%d %H:%M}  {row['name']} <{row['email']}>")
    return 0


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="outreach",
        description=textwrap.dedent("""\
            Local-first cold outreach to professors.
            draft and poll are safe to automate; send is always manual."""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--env-file", default=".env", help="path to .env (default: .env)")
    parser.add_argument("--db", help="override DB_PATH")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database").set_defaults(func=cmd_init)

    p_import = sub.add_parser("import", help="load contacts from a CSV")
    p_import.add_argument("csv_path", help="CSV with name,email,research_topic")
    p_import.set_defaults(func=cmd_import)

    p_draft = sub.add_parser("draft", help="write drafts for Pending contacts")
    p_draft.add_argument("--limit", type=int, default=50, help="max rows (default: 50)")
    p_draft.set_defaults(func=cmd_draft)

    p_review = sub.add_parser("review", help="print drafts for a human read")
    p_review.add_argument("--id", type=int, help="show one contact by id")
    p_review.set_defaults(func=cmd_review)

    p_send = sub.add_parser("send", help="send Drafted mail (manual, rate limited)")
    p_send.add_argument("--limit", type=int, default=None, help="override MAX_SENDS_PER_RUN")
    p_send.add_argument("--id", type=int, help="send one contact by id")
    p_send.set_defaults(func=cmd_send)

    p_skip = sub.add_parser("skip", help="close a contact without sending")
    p_skip.add_argument("who", help="contact id or email address")
    p_skip.add_argument("--reason", help="note to store")
    p_skip.set_defaults(func=cmd_skip)

    p_poll = sub.add_parser("poll", help="read inbound mail and classify replies")
    p_poll.set_defaults(func=cmd_poll)

    p_run = sub.add_parser("run", help="cron entry point: draft + poll, never send")
    p_run.add_argument("--limit", type=int, default=50, help="max drafts (default: 50)")
    p_run.set_defaults(func=cmd_run)

    sub.add_parser("stats", help="pipeline summary").set_defaults(func=cmd_stats)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv(args.env_file)
    if args.db:
        os.environ["DB_PATH"] = args.db
    try:
        return args.func(args) or 0
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    except FileNotFoundError as exc:
        log(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
