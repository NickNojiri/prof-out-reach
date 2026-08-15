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
import hashlib
import html
import imaplib
import json
import os
import random
import re
import shutil
import smtplib
import sqlite3
import ssl
import subprocess
import sys
import textwrap
import time
import unicodedata
import zipfile
import zlib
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
# Used instead when follow-ups are switched on. Promising silence and then
# sending a reminder makes the first email a lie, so the promise has to change
# with the behaviour. followup() refuses to write to anyone who got the line
# above, whatever the current setting says.
OPT_OUT_LINE_FOLLOWUP = (
    "If now is not a good time, no reply is needed."
)

# A hard ceiling, not a preference. FOLLOWUP_MAX can lower it, never raise it.
FOLLOWUP_CEILING = 1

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
    # --- documents ---------------------------------------------------------
    "PROFILE_DIR": "profile",
    "INGEST_CHUNK_CHARS": "3000",
    "INGEST_NUM_CTX": "4096",
    "FACTS_PER_DRAFT": "6",
    "RECIPIENT_FACTS_PER_DRAFT": "3",
    "GROUNDING_CHECK": "1",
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
    "REQUIRE_APPROVAL": "1",
    "APPROVAL_LOG": "approvals/approvals.jsonl",
    # --- replies and follow-up ---------------------------------------------
    "FOLLOWUP_ENABLED": "0",
    "FOLLOWUP_MAX": "1",
    "FOLLOWUP_AFTER_DAYS": "9",
    "FOLLOWUP_WINDOW_DAYS": "21",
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

-- Atomic claims distilled from a resume or a paper. 'owner' is 'self' for the
-- sender's own documents, or a contact email for a professor's papers.
CREATE TABLE IF NOT EXISTS facts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    owner      TEXT NOT NULL DEFAULT 'self' COLLATE NOCASE,
    kind       TEXT NOT NULL DEFAULT 'other',
    text       TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT '',
    approved   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(owner, text) ON CONFLICT IGNORE
);

CREATE INDEX IF NOT EXISTS idx_professors_status     ON professors(status);
CREATE INDEX IF NOT EXISTS idx_professors_message_id ON professors(message_id);
CREATE INDEX IF NOT EXISTS idx_facts_owner           ON facts(owner, approved);
"""


def db_connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or env("DB_PATH"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# Added after the first release. ALTER TABLE keeps existing databases working
# rather than asking anyone to rebuild one that holds real reply history.
EXTRA_COLUMNS = {
    "reply_subject":  "TEXT",
    "reply_body":     "TEXT",
    "reply_kind":     "TEXT",
    "followup_count": "INTEGER NOT NULL DEFAULT 0",
    "followup_at":    "TEXT",
    "candidate_id":   "INTEGER",
}


def db_init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    have = {row[1] for row in conn.execute("PRAGMA table_info(professors)")}
    for name, decl in EXTRA_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE professors ADD COLUMN {name} {decl}")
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
# The angle-bracket arm excludes '@' so a literal address like
# <a.smith@dept.edu> is not mistaken for a <Name> placeholder.
PLACEHOLDER_RE = re.compile(r"\[[^\]\n]{1,60}\]|\{\{[^}\n]{1,60}\}\}|<[A-Za-z][^>\n@]{0,60}>")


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

def ollama_chat(system: str, user: str, num_ctx: int | None = None) -> str:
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
            "num_ctx": num_ctx or env_int("OLLAMA_NUM_CTX"),
        },
    )
    return (resp.get("message") or {}).get("content", "") or ""


# --------------------------------------------------------------------------
# phase 0: documents -> facts
#
# A resume plus a few papers is far more text than a 3B model can hold in
# context, so nothing is stuffed into the draft prompt directly. Documents are
# distilled once, offline, into a list of short atomic claims with provenance.
# Drafting then selects the handful of claims relevant to one professor.
# --------------------------------------------------------------------------

DOC_SUFFIXES = (".txt", ".md", ".markdown", ".rst", ".docx", ".pdf")


def read_document(path: str) -> str:
    """Plain text out of a resume or a paper. Stdlib plus optional pdftotext."""
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".docx":
        return docx_to_text(path)
    if suffix == ".pdf":
        return pdf_to_text(path)
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def docx_to_text(path: str) -> str:
    """A .docx is a zip of XML. zipfile is stdlib, so this needs no dependency."""
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml").decode("utf-8", "replace")
    xml = re.sub(r"<w:(?:p|br)\b[^>]*/?>", "\n", xml)
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab\b[^>]*/>", "\t", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml)).strip()


def pdf_to_text(path: str) -> str:
    """pdftotext when poppler is installed, otherwise a stdlib extractor.

    poppler-utils is a system package, not a pip dependency, so using it keeps
    the two-dependency rule. The fallback handles ordinary text PDFs and gives
    up loudly on scanned or exotically encoded ones rather than feeding the
    model line noise.
    """
    text = pdftotext_binary(path)
    if looks_like_text(text):
        return text
    fallback = pdf_to_text_stdlib(path)
    if looks_like_text(fallback):
        if not text:
            log(f"  {os.path.basename(path)}: parsed without poppler, "
                f"install poppler-utils if the facts look wrong")
        return fallback
    log(f"  {os.path.basename(path)}: no readable text. If it is a scan, OCR it; "
        f"otherwise install poppler-utils or save the document as .txt")
    return ""


def pdftotext_binary(path: str) -> str:
    exe = shutil.which("pdftotext")
    if not exe:
        return ""
    try:
        done = subprocess.run([exe, "-layout", "-enc", "UTF-8", path, "-"],
                              capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"  pdftotext failed ({exc}), using the built-in parser")
        return ""
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


PDF_TEXT_OP = re.compile(rb"(?:Td|TD|T\*|ET|Tj|TJ)(?=[\s/\[\]<>()]|$)")


def pdf_to_text_stdlib(path: str) -> str:
    """Inflate the content streams and pull out the text-showing operators.

    Good enough for PDFs produced by LaTeX or Word. It does not resolve font
    encodings, so CID-keyed documents come out as noise; looks_like_text()
    catches that upstream.
    """
    with open(path, "rb") as fh:
        data = fh.read()
    out: list[str] = []
    for match in re.finditer(rb"stream\r?\n", data):
        start = match.end()
        end = data.find(b"endstream", start)
        if end == -1:
            continue
        raw = data[start:end]
        for wbits in (15, -15):
            try:
                out.append(decode_content_stream(zlib.decompress(raw, wbits)))
                break
            except zlib.error:
                continue
    return re.sub(r"\n{3,}", "\n\n", "\n".join(p for p in out if p.strip()))


def decode_content_stream(content: bytes) -> str:
    parts: list[str] = []
    i, size = 0, len(content)
    while i < size:
        char = content[i]
        if char == 0x28:                                   # ( literal string
            raw, i = read_pdf_literal(content, i)
            parts.append(pdf_bytes_to_str(raw))
            continue
        if char == 0x3C and content[i + 1:i + 2] != b"<":  # < hex string
            end = content.find(b">", i)
            if end == -1:
                break
            digits = re.sub(rb"\s", b"", content[i + 1:end])
            parts.append(pdf_hex_to_str(digits))
            i = end + 1
            continue
        op = PDF_TEXT_OP.match(content, i)
        if op:
            parts.append("\n" if op.group() in (b"Td", b"TD", b"T*", b"ET") else " ")
            i = op.end()
            continue
        i += 1
    return re.sub(r"[ \t]{2,}", " ", "".join(parts))


PDF_ESCAPES = {0x6E: b"\n", 0x72: b"\r", 0x74: b"\t", 0x62: b"\b",
               0x66: b"\f", 0x28: b"(", 0x29: b")", 0x5C: b"\\"}


def read_pdf_literal(data: bytes, i: int) -> tuple[bytes, int]:
    """Read a (...) string starting at i. Handles escapes and nested parens."""
    i += 1
    depth = 1
    out = bytearray()
    while i < len(data):
        char = data[i]
        if char == 0x5C:                                   # backslash
            nxt = data[i + 1] if i + 1 < len(data) else 0
            if nxt in PDF_ESCAPES:
                out += PDF_ESCAPES[nxt]
                i += 2
                continue
            octal = re.match(rb"[0-7]{1,3}", data[i + 1:i + 4])
            if octal:
                out.append(int(octal.group(), 8) & 0xFF)
                i += 1 + len(octal.group())
                continue
            i += 2                                          # escaped newline
            continue
        if char == 0x28:
            depth += 1
        elif char == 0x29:
            depth -= 1
            if depth == 0:
                return bytes(out), i + 1
        out.append(char)
        i += 1
    return bytes(out), i


def pdf_bytes_to_str(raw: bytes) -> str:
    if raw[:2] in (b"\xfe\xff", b"\xff\xfe"):
        return raw.decode("utf-16", "replace")
    return raw.decode("latin-1", "replace")


def pdf_hex_to_str(digits: bytes) -> str:
    if len(digits) % 2:
        digits += b"0"
    try:
        raw = bytes.fromhex(digits.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return ""
    return pdf_bytes_to_str(raw)


COMMON_WORDS = ("the", "and", "of", "to", "in", "for", "with", "we", "is", "on")


def looks_like_text(text: str) -> bool:
    """Reject extractor output that is really font noise."""
    if not text or len(text) < 60:
        return False
    letters = sum(ch.isalpha() for ch in text)
    if letters / len(text) < 0.45:
        return False
    low = text.lower()
    return sum(1 for w in COMMON_WORDS if f" {w} " in low) >= 3


def chunk_text(text: str, size: int | None = None) -> list[str]:
    """Split on blank lines and pack into chunks that fit the ingest context."""
    size = size or env_int("INGEST_CHUNK_CHARS")
    chunks: list[str] = []
    current = ""
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if len(block) > size:                     # a single huge paragraph
            for start in range(0, len(block), size):
                chunks.append(block[start:start + size])
            continue
        if len(current) + len(block) + 2 > size:
            if current:
                chunks.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        chunks.append(current)
    return chunks


DISTILL_SYSTEM = """You extract atomic facts about a person from an excerpt of \
their document.

Return ONLY a JSON object: {{"facts": ["...", "..."]}}

Each fact must be:
- One sentence, 25 words or fewer, written in the third person about the person.
- Stated or directly implied by the excerpt. Copy names, titles, dates, venues \
and numbers exactly as written. Invent nothing.
- Self-contained. Someone who has not read the excerpt must understand it. Never \
write "this paper", "the above", "the role" or "they" without saying who or what.
- Concrete: degrees, employers, roles, dates, publications, methods, tools, \
measured results. Skip objectives, summaries, hobbies, references, page numbers, \
postal addresses and phone numbers.
- Free of praise words.

Return at most 8 facts. If the excerpt contains no usable fact, return \
{{"facts": []}}.

{hint}"""

DISTILL_HINTS = {
    "resume": "This excerpt is from a resume or CV. Prefer facts of the form: "
              "holds <degree> from <institution>, <year>; worked as <role> at "
              "<employer> from <dates>; built <thing> using <tools>.",
    "paper": "This excerpt is from a research paper the person wrote. Prefer "
             "facts of the form: authored a paper titled <title>; the work "
             "introduces <method>; the method achieves <result> on <benchmark>. "
             "Attribute the work to the person, not to 'the authors'.",
    "other": "Prefer verifiable facts over description.",
}


def distill_facts(chunk: str, kind: str) -> list[str]:
    """One model call per chunk. Returns a list of short claims."""
    system = DISTILL_SYSTEM.format(hint=DISTILL_HINTS.get(kind, DISTILL_HINTS["other"]))
    raw = ollama_chat(system, f"Excerpt:\n\n{chunk}", num_ctx=env_int("INGEST_NUM_CTX"))
    items = extract_json(raw).get("facts", [])
    if not isinstance(items, list):
        return []
    facts = []
    for item in items:
        text = strip_think(str(item)).strip().strip("-• ")
        if 3 <= word_count(text) <= 40 and not has_placeholder(text):
            facts.append(re.sub(r"\s+", " ", text))
    return facts


def guess_kind(path: str) -> str:
    low = path.lower()
    if re.search(r"resume|\bcv\b", low):
        return "resume"
    if re.search(r"paper|publication|preprint|arxiv|thesis", low):
        return "paper"
    return "other"


def find_documents(root: str) -> list[str]:
    if os.path.isfile(root):
        return [root]
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in sorted(filenames):
            if name.startswith(".") or name.startswith("~$"):
                continue
            if os.path.splitext(name)[1].lower() in DOC_SUFFIXES:
                found.append(os.path.join(dirpath, name))
    return found


def cmd_ingest(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    root = args.path or env("PROFILE_DIR")
    if not os.path.exists(root):
        log(f"ingest: {root} does not exist. Put your resume and papers there, "
            f"or pass a path.")
        return 1
    owner = (args.owner or "self").strip().lower()
    if owner != "self" and not conn.execute(
            "SELECT 1 FROM professors WHERE email = ? COLLATE NOCASE", (owner,)).fetchone():
        log(f"ingest: no contact with email {owner}, import them first")
        return 1

    docs = find_documents(root)
    if not docs:
        log(f"ingest: no {', '.join(DOC_SUFFIXES)} files under {root}")
        return 1
    if args.replace:
        conn.execute("DELETE FROM facts WHERE owner = ?", (owner,))
        conn.commit()

    total = 0
    for path in docs:
        kind = args.kind or guess_kind(path)
        rel = os.path.relpath(path, root if os.path.isdir(root) else os.path.dirname(root))
        log(f"ingest: {rel} ({kind})")
        try:
            text = read_document(path)
        except (OSError, zipfile.BadZipFile, KeyError) as exc:
            log(f"  unreadable: {exc}")
            continue
        if not text.strip():
            continue
        chunks = chunk_text(text)
        kept = 0
        for index, chunk in enumerate(chunks, 1):
            try:
                facts = distill_facts(chunk, kind)
            except Exception as exc:  # noqa: BLE001 - ollama down or timing out
                log(f"  chunk {index}/{len(chunks)}: model call failed: {exc}")
                continue
            for fact in facts:
                cur = conn.execute(
                    "INSERT INTO facts(owner, kind, text, source, approved) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (owner, kind, fact, f"{rel}#{index}", 1 if args.yes else 0))
                kept += cur.rowcount          # 0 when the UNIQUE clause ignored it
        conn.commit()
        total += kept
        log(f"  {kept} new fact(s) from {len(chunks)} chunk(s)")

    pending = conn.execute(
        "SELECT COUNT(*) FROM facts WHERE owner = ? AND approved = 0", (owner,)).fetchone()[0]
    log(f"ingest: {total} new fact(s) for {owner}")
    if pending:
        log(f"ingest: {pending} awaiting review. Run `facts` to read them, then "
            f"`facts --approve all`. Unapproved facts are never used in a draft.")
    return 0


def cmd_facts(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    owner = (args.owner or "self").strip().lower()

    if args.approve or args.reject or args.delete:
        return apply_fact_edits(conn, args, owner)

    rows = conn.execute(
        "SELECT * FROM facts WHERE owner = ? ORDER BY kind, id", (owner,)).fetchall()
    if not rows:
        log(f"facts: nothing stored for {owner}. Run `ingest` first.")
        return 0
    kind = None
    for row in rows:
        if row["kind"] != kind:
            kind = row["kind"]
            print(f"\n[{kind}]")
        mark = "x" if row["approved"] else " "
        print(f"  ({mark}) {row['id']:>4}  {row['text']}")
        print(f"          source: {row['source']}")
    approved = sum(1 for r in rows if r["approved"])
    print(f"\n{approved}/{len(rows)} approved for {owner}. "
          f"(x) means usable in a draft.")
    print("Approve with `facts --approve all` or `facts --approve 3,4,7`.")
    return 0


def apply_fact_edits(conn: sqlite3.Connection, args: argparse.Namespace,
                     owner: str) -> int:
    for spec, sql, label in (
        (args.approve, "UPDATE facts SET approved = 1", "approved"),
        (args.reject, "UPDATE facts SET approved = 0", "rejected"),
        (args.delete, "DELETE FROM facts", "deleted"),
    ):
        if not spec:
            continue
        if spec.strip().lower() == "all":
            cur = conn.execute(f"{sql} WHERE owner = ?", (owner,))
        else:
            ids = [int(x) for x in re.findall(r"\d+", spec)]
            if not ids:
                log(f"facts: could not read any id from {spec!r}")
                return 1
            marks = ",".join("?" * len(ids))
            cur = conn.execute(f"{sql} WHERE owner = ? AND id IN ({marks})",
                               (owner, *ids))
        conn.commit()
        log(f"facts: {cur.rowcount} {label}")
    return 0


# --------------------------------------------------------------------------
# fact selection
# --------------------------------------------------------------------------

STOPWORDS = frozenset("""
a an and are as at be by for from has have how in into is it its of on or that
the their there these this to was were what when which who will with your you
research study studies work works using use used based towards toward via
""".split())


def terms(text: str) -> set[str]:
    """Content words, crudely singularised so 'networks' matches 'network'."""
    out = set()
    for word in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(word) < 3 or word in STOPWORDS:
            continue
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.add(word)
    return out


def score_fact(topic_terms: set[str], fact: str) -> float:
    """Overlap with the professor's topic, damped by fact length."""
    fact_terms = terms(fact)
    if not fact_terms or not topic_terms:
        return 0.0
    return len(topic_terms & fact_terms) / (len(fact_terms) ** 0.5)


def select_facts(conn: sqlite3.Connection, topic: str, owner: str = "self",
                 limit: int | None = None) -> list[sqlite3.Row]:
    """The few approved facts worth spending prompt budget on for one contact.

    Lexical overlap, not embeddings: deterministic, instant, no second model in
    RAM. At a few dozen facts it is hard to beat, and a wrong pick costs one
    slightly less relevant sentence rather than a hallucination.
    """
    limit = limit if limit is not None else env_int("FACTS_PER_DRAFT")
    rows = conn.execute(
        "SELECT * FROM facts WHERE owner = ? AND approved = 1 ORDER BY id",
        (owner,)).fetchall()
    if not rows or limit <= 0:
        return []
    topic_terms = terms(topic)
    ranked = sorted(rows, key=lambda r: (-score_fact(topic_terms, r["text"]), r["id"]))
    chosen = ranked[:limit]
    # Always keep some grounding in who the sender actually is, even when the
    # topic happens to match only their publications.
    if owner == "self" and not any(r["kind"] == "resume" for r in chosen):
        resume = next((r for r in ranked if r["kind"] == "resume"), None)
        if resume and chosen:
            chosen[-1] = resume
    return sorted(chosen, key=lambda r: r["id"])


def fact_lines(rows: list[sqlite3.Row]) -> str:
    return "\n".join(f"- {r['text']}" for r in rows)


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
courses, no dates, no institutions, no shared acquaintances that are not listed. \
Pick the two or three sender facts closest to the professor's topic and leave the \
rest out. A short email that uses three facts beats a long one that uses all of them.
- Anything under RECIPIENT FACTS is the professor's own work. You may refer to it \
as theirs. Never claim it as the sender's.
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
{sender_facts}
RECIPIENT FACTS:
{recipient_facts}
"""

DRAFT_USER = """Professor name: {name}
Research topic: {topic}

Write the JSON object now."""


def build_draft_prompt(name: str, topic: str, bio: str,
                       sender_facts: list | None = None,
                       recipient_facts: list | None = None) -> tuple[str, str]:
    sender = fact_lines(sender_facts or [])
    recipient = fact_lines(recipient_facts or [])
    system = DRAFT_SYSTEM.format(
        bio=bio.strip() or ("" if sender else "(none provided)"),
        sender_facts=sender + "\n" if sender else "",
        recipient_facts=recipient if recipient else
        "(none provided, refer to the research topic only)",
    )
    return system, DRAFT_USER.format(name=name, topic=topic or "their research")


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
    # Em dash and double hyphen are hard failures: both read as machine output.
    # En dash is NOT, because it is correct in ranges like 2019-2024, so it is
    # only warned about. Gating on it would reject legitimate citations.
    for token, label in (("—", "an em dash"), ("--", "a double hyphen")):
        if token in body or token in subject:
            return False, f"contains {label}"
    if "!" in body or "!" in subject:
        return False, "contains an exclamation mark"
    if re.search(r"^\s*(dear|hi|hello|greetings)\b", body, re.IGNORECASE):
        return False, "model wrote its own greeting"
    if re.search(r"\b(best regards|kind regards|sincerely|best,|warm regards)\b",
                 body, re.IGNORECASE):
        return False, "model wrote its own sign-off"
    return True, ""


def draft_warnings(subject: str, body: str) -> list[str]:
    """Things worth a look that must not block the draft."""
    notes = []
    if "–" in (subject or "") or "–" in (body or ""):
        notes.append("en dash present, correct in ranges like 2019-2024, "
                     "wrong as sentence punctuation")
    return notes


def signature_block() -> str:
    name = env("SENDER_NAME").strip() or "(set SENDER_NAME)"
    extra = env("SENDER_SIGNATURE").strip()
    lines = ["Best,", name]
    if extra:
        lines.extend(extra.split("\n"))
    return "\n".join(lines)


def opt_out_line() -> str:
    return OPT_OUT_LINE_FOLLOWUP if env_bool("FOLLOWUP_ENABLED") else OPT_OUT_LINE


def assemble_email(prof_name: str, paragraph: str) -> str:
    """Greeting, opt-out and signature are template text, never model output."""
    return "\n\n".join([
        f"Dear Professor {last_name(prof_name)},",
        paragraph.strip(),
        opt_out_line(),
        signature_block(),
    ])


GROUNDING_SYSTEM = """You check a paragraph against a list of permitted facts.

Return ONLY: {"unsupported": ["...", "..."]}

List every concrete claim the paragraph makes about the writer or the reader \
that the facts do not support: names, numbers, dates, institutions, job titles, \
publications, awards, courses, tools, shared acquaintances, prior meetings.

Ignore opinions, interest in a topic, requests for a call, offers of \
availability, and general statements about the field. Those need no support.

If every concrete claim is supported, return {"unsupported": []}."""


def check_grounding(paragraph: str, facts: list[str]) -> tuple[bool, str]:
    """Second pass: does the draft assert anything the facts do not support?

    This is the only validator whose failure mode is reputational rather than
    cosmetic, so it gets its own model call. It fails open: if the check itself
    errors the draft still stands, because a human reads every draft before
    `send` anyway.
    """
    if not env_bool("GROUNDING_CHECK") or not facts:
        return True, ""
    listed = "\n".join(f"- {f}" for f in facts)
    try:
        raw = ollama_chat(GROUNDING_SYSTEM,
                          f"FACTS:\n{listed}\n\nPARAGRAPH:\n{paragraph}")
    except Exception as exc:  # noqa: BLE001 - ollama down or timing out
        log(f"  grounding check skipped ({exc})")
        return True, ""
    claims = extract_json(raw).get("unsupported", [])
    if not isinstance(claims, list):
        return True, ""
    claims = [str(c).strip() for c in claims if str(c).strip()][:3]
    if claims:
        return False, "unsupported claim: " + "; ".join(claims)
    return True, ""


def draft_one(name: str, topic: str, sender_facts: list | None = None,
              recipient_facts: list | None = None) -> tuple[str | None, str | None, str]:
    """Return (subject, assembled_body, reason). Retries once on a bad draft."""
    system, user = build_draft_prompt(name, topic, env("SENDER_BIO"),
                                      sender_facts, recipient_facts)
    permitted = [env("SENDER_BIO").strip()] if env("SENDER_BIO").strip() else []
    permitted += [r["text"] for r in (sender_facts or [])]
    permitted += [r["text"] for r in (recipient_facts or [])]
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
            ok, reason = check_grounding(paragraph, permitted)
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
    approved = conn.execute(
        "SELECT COUNT(*) FROM facts WHERE owner = 'self' AND approved = 1").fetchone()[0]
    if not env("SENDER_BIO").strip() and not approved:
        log("draft: no SENDER_BIO and no approved facts, the model has nothing "
            "to work from. Set SENDER_BIO or run `ingest`.")
    unapproved = conn.execute(
        "SELECT COUNT(*) FROM facts WHERE owner = 'self' AND approved = 0").fetchone()[0]
    if unapproved:
        log(f"draft: {unapproved} fact(s) still unapproved and unused, "
            f"see `facts --approve all`")

    drafted = failed = 0
    for row in rows:
        log(f"draft: {row['name']} <{row['email']}>")
        mine = select_facts(conn, row["research_topic"], "self")
        theirs = select_facts(conn, row["research_topic"], row["email"],
                              env_int("RECIPIENT_FACTS_PER_DRAFT"))
        if mine or theirs:
            log(f"  facts: {len(mine)} sender, {len(theirs)} recipient")
        subject, body, reason = draft_one(row["name"], row["research_topic"],
                                          mine, theirs)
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
        for note in draft_warnings(subject, body):
            log(f"  note: {note}")
    log(f"draft: {drafted} drafted, {failed} left Pending")
    return 0


# --------------------------------------------------------------------------
# the approval gate
#
# Approval is recorded against a hash of what was approved. Before anything is
# sent the current draft is re-hashed and compared, so editing a body after
# approval silently voids it rather than sending unreviewed text.
# --------------------------------------------------------------------------

def canonical_message(to_addr: str, subject: str, body: str) -> bytes:
    """The bytes the hash is taken over.

    Deliberately NOT the assembled MIME message. That would fold in the Date
    header, a fresh Message-ID, base64 line wrapping and transfer encoding, so
    the hash would differ every time and no approval would ever match. Hash the
    semantic content instead, normalised so that trailing whitespace and
    Unicode form cannot cause a spurious mismatch.
    """
    def norm(text: str) -> str:
        text = unicodedata.normalize("NFC", text or "")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return "\n".join(line.rstrip() for line in text.split("\n")).strip()

    return "\x1e".join([norm(to_addr).lower(), norm(subject), norm(body)]).encode("utf-8")


def approval_hash(to_addr: str, subject: str, body: str) -> str:
    return hashlib.sha256(canonical_message(to_addr, subject, body)).hexdigest()


def approval_log_path() -> str:
    return env("APPROVAL_LOG")


def append_approval(entry: dict) -> None:
    """Append only. Approvals are never rewritten, only superseded."""
    path = approval_log_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def approved_hashes() -> set[str]:
    """Hashes currently approved: every approve, minus every later revoke."""
    path = approval_log_path()
    if not os.path.exists(path):
        return set()
    live: set[str] = set()
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            digest = entry.get("sha256")
            if not digest:
                continue
            if entry.get("action") == "revoke":
                live.discard(digest)
            elif entry.get("action") == "approve":
                live.add(digest)
    return live


def pending_text(row: sqlite3.Row, replies: bool = False) -> tuple[str, str]:
    """The subject and body awaiting approval, cold draft or reply."""
    if replies:
        return (row["reply_subject"] or ""), (row["reply_body"] or "")
    return (row["draft_subject"] or ""), (row["draft_body"] or "")


def is_approved(row: sqlite3.Row, replies: bool = False) -> bool:
    if not env_bool("REQUIRE_APPROVAL"):
        return True
    subject, body = pending_text(row, replies)
    return approval_hash(row["email"], subject, body) in approved_hashes()


def awaiting_rows(conn: sqlite3.Connection, replies: bool,
                  only_id: int | None = None) -> list[sqlite3.Row]:
    query = ("SELECT * FROM professors WHERE reply_body IS NOT NULL AND reply_body != ''"
             if replies else "SELECT * FROM professors WHERE status = 'Drafted'")
    params: list = []
    if only_id:
        query += " AND id = ?"
        params.append(only_id)
    return conn.execute(query + " ORDER BY id", params).fetchall()


def cmd_approve(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    replies = getattr(args, "reply", False)
    rows = awaiting_rows(conn, replies, args.id)
    if not rows:
        log(f"approve: nothing {'to reply to' if replies else 'Drafted'}")
        return 0
    kind = "reply" if replies else "draft"
    if args.revoke:
        for row in rows:
            subject, body = pending_text(row, replies)
            append_approval({
                "action": "revoke", "id": row["id"], "email": row["email"],
                "kind": kind, "sha256": approval_hash(row["email"], subject, body),
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            log(f"approve: revoked [{row['id']}] {row['email']}")
        return 0

    if not args.id and not args.all:
        log(f"approve: pass --id N, or --all to approve every pending {kind}. "
            f"Read them with `review` first.")
        return 1
    live = approved_hashes()
    done = 0
    for row in rows:
        subject, body = pending_text(row, replies)
        digest = approval_hash(row["email"], subject, body)
        if digest in live:
            log(f"approve: [{row['id']}] {row['email']} already approved")
            continue
        append_approval({
            "action": "approve", "id": row["id"], "email": row["email"],
            "kind": kind, "subject": subject, "sha256": digest,
            "words": word_count(body),
            "by": os.environ.get("USER") or os.environ.get("USERNAME") or "",
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        done += 1
        log(f"approve: [{row['id']}] {row['email']} {digest[:12]} ({kind})")
    log(f"approve: {done} approved, logged to {approval_log_path()}")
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


def reply_outcome(row: sqlite3.Row) -> dict:
    """State after a reply goes out. Clears the pending reply either way."""
    fields: dict = {"reply_subject": None, "reply_body": None, "reply_kind": None}
    kind = row["reply_kind"]
    if kind == "followup":
        fields["followup_count"] = (row["followup_count"] or 0) + 1
        fields["followup_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    elif kind in ("soft_no", "referral"):
        # We said we would stop. The row is done.
        fields["status"] = "Closed"
    return fields


def cmd_send(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    replies = getattr(args, "reply", False)
    cap = args.limit if args.limit is not None else env_int("MAX_SENDS_PER_RUN")
    rows = awaiting_rows(conn, replies, args.id)[:cap]
    if not rows:
        log(f"send: nothing {'to reply to' if replies else 'Drafted'}")
        return 0

    dry = env_bool("DRY_RUN")
    if not dry and not (env("SMTP_PASSWORD") and sender_address()):
        log("send: SMTP_PASSWORD or SENDER_EMAIL missing, refusing to send")
        return 1
    log(f"send: {len(rows)} message(s), cap {cap}{', DRY_RUN' if dry else ''}")

    # The gate lives here, in the same function as the only sendmail call for
    # cold drafts, rather than in a helper something could route around.
    if env_bool("REQUIRE_APPROVAL"):
        live = approved_hashes()
        gated = []
        flag = " --reply" if replies else ""
        for row in rows:
            subject, body = pending_text(row, replies)
            if approval_hash(row["email"], subject, body) in live:
                gated.append(row)
            else:
                log(f"send: [{row['id']}] {row['email']} not approved, or edited "
                    f"since approval. Run `approve{flag} --id {row['id']}`.")
        rows = gated
        if not rows:
            log(f"send: nothing approved. `review`, then `approve{flag} --all`.")
            return 1

    server = None if dry else smtp_connect()
    delay, jitter = env_int("SEND_DELAY_SECONDS"), env_int("SEND_JITTER_SECONDS")
    sent = 0
    try:
        for i, row in enumerate(rows):
            mid = email.utils.make_msgid(domain=sender_address().split("@")[-1] or None)
            subject, body = pending_text(row, replies)
            msg = build_plain_message(row["name"], row["email"], subject, body, mid)
            if replies and row["message_id"]:
                msg["In-Reply-To"] = row["message_id"]
                msg["References"] = row["message_id"]
            try:
                deliver(msg, row["email"], server)
            except Exception as exc:  # noqa: BLE001 - one bad address must not stop the run
                log(f"send: FAILED {row['email']}: {exc}")
                touch(conn, row["id"], notes=f"send failed: {exc}")
                continue
            if not dry and replies:
                touch(conn, row["id"], **reply_outcome(row))
            elif not dry:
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
# replies and one capped follow-up
#
# Nothing here sends. Every one of these writes a draft to reply_subject /
# reply_body and waits for `approve --reply` then `send --reply`, exactly like
# a cold draft.
# --------------------------------------------------------------------------

REFERRAL_HINTS = (
    "my colleague", "you might contact", "you should contact", "reach out to",
    "speak to", "talk to", "better fit", "suggest you write", "cc'ing",
    "copying", "introduce you", "recommend you contact",
)


def looks_like_referral(text: str) -> bool:
    low = (text or "").lower()
    return any(hint in low for hint in REFERRAL_HINTS)


REPLY_SYSTEM = """You write the middle paragraph of a short reply from a \
student to a professor who answered their cold email with a question.

Return ONLY a JSON object: {{"body": "..."}}

Rules:
- Answer the professor's question directly, in the first sentence.
- Use ONLY the facts listed below. If the facts do not answer the question, \
say plainly that you will cover it on a call rather than inventing an answer.
- Between 30 and 80 words.
- No greeting, no sign-off, no signature. Those are added by the program.
- No em dashes. No exclamation marks. No flattery.
- Never use square brackets, angle brackets or curly braces.

FACTS:
{facts}

THEIR QUESTION:
{question}"""


def soft_no_reply(name: str) -> str:
    return "\n\n".join([
        f"Dear Professor {last_name(name)},",
        "Thank you for the reply and for taking the time. I understand, and I "
        "will not take up more of it. If your situation changes I would still "
        "be glad to talk.",
        signature_block(),
    ])


def referral_reply(name: str) -> str:
    return "\n\n".join([
        f"Dear Professor {last_name(name)},",
        "Thank you for pointing me in a better direction. If you are willing "
        "to share their name, or to copy them on a short note, I would "
        "appreciate it. If not, I will write to them directly and will not "
        "trouble you again.",
        signature_block(),
    ])


def followup_body(name: str, subject: str) -> str:
    return "\n\n".join([
        f"Dear Professor {last_name(name)},",
        f"I wrote a little over a week ago about {subject.lower().lstrip('re: ')} "
        f"and I know how full a term gets. If a short call is not useful, no "
        f"reply is needed and this is the last you will hear from me.",
        signature_block(),
    ])


def draft_question_reply(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[str | None, str]:
    """Model-written answer to a question, grounded in the same fact set."""
    mine = select_facts(conn, row["research_topic"], "self")
    permitted = [env("SENDER_BIO").strip()] if env("SENDER_BIO").strip() else []
    permitted += [r["text"] for r in mine]
    if not permitted:
        return None, "no facts to answer from, set SENDER_BIO or run ingest"
    system = REPLY_SYSTEM.format(facts="\n".join(f"- {f}" for f in permitted),
                                 question=(row["last_reply"] or "")[:1500])
    reason = "no attempt"
    for attempt in (1, 2):
        try:
            raw = ollama_chat(system, "Write the JSON object now.")
        except Exception as exc:  # noqa: BLE001 - ollama down or timing out
            return None, f"model call failed: {exc}"
        paragraph = strip_think(str(extract_json(raw).get("body", ""))).strip()
        words = word_count(paragraph)
        if not 25 <= words <= 100:
            reason = f"reply body {words} words, wanted 25 to 100"
        elif has_placeholder(paragraph) or "—" in paragraph or "!" in paragraph:
            reason = "reply contains a placeholder, em dash or exclamation"
        else:
            ok, why = check_grounding(paragraph, permitted)
            if ok:
                return "\n\n".join([
                    f"Dear Professor {last_name(row['name'])},",
                    paragraph,
                    signature_block(),
                ]), ""
            reason = why
        log(f"  attempt {attempt} rejected: {reason}")
    return None, reason


def cmd_reply(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    query = ("SELECT * FROM professors WHERE status = 'Replied' "
             "AND last_intent IS NOT NULL")
    params: list = []
    if args.id:
        query += " AND id = ?"
        params.append(args.id)
    rows = conn.execute(query + " ORDER BY id", params).fetchall()
    if not rows:
        log("reply: nothing waiting on a reply")
        return 0

    drafted = 0
    for row in rows:
        intent = row["last_intent"]
        referral = looks_like_referral(row["last_reply"])
        if intent == "Hard No":
            log(f"reply: [{row['id']}] Hard No, nothing to send. Closing.")
            touch(conn, row["id"], status="Closed")
            continue
        if intent == "OOO":
            log(f"reply: [{row['id']}] out of office, waiting rather than replying")
            continue
        if intent == "Positive" and not referral:
            log(f"reply: [{row['id']}] Positive, the invite is the reply")
            continue

        log(f"reply: [{row['id']}] {row['name']} ({intent}"
            + (", referral" if referral else "") + ")")
        if referral:
            body, kind, reason = referral_reply(row["name"]), "referral", ""
        elif intent == "Question":
            body, reason = draft_question_reply(conn, row)
            kind = "question"
        else:                                    # Soft No and Unknown
            body, kind, reason = soft_no_reply(row["name"]), "soft_no", ""
        if not body:
            log(f"  no draft: {reason}")
            touch(conn, row["id"], notes=f"reply draft failed: {reason}")
            continue
        subject = row["draft_subject"] or "your note"
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        touch(conn, row["id"], reply_subject=subject, reply_body=body, reply_kind=kind)
        drafted += 1
        log(f"  drafted a {kind} reply, review it with `review --replies`")
    log(f"reply: {drafted} reply draft(s). None will send without "
        f"`approve --reply` then `send --reply`.")
    return 0


def followup_max() -> int:
    return max(0, min(env_int("FOLLOWUP_MAX"), FOLLOWUP_CEILING))


def cmd_followup(args: argparse.Namespace) -> int:
    conn = db_connect()
    db_init(conn)
    if not env_bool("FOLLOWUP_ENABLED"):
        log("followup: FOLLOWUP_ENABLED is 0, nothing to do. Read the "
            "deliverability section before turning it on.")
        return 0
    cap = followup_max()
    if cap < 1:
        log("followup: FOLLOWUP_MAX is 0")
        return 0

    after = env_int("FOLLOWUP_AFTER_DAYS")
    window = env_int("FOLLOWUP_WINDOW_DAYS")
    rows = conn.execute(
        "SELECT * FROM professors WHERE status = 'Sent' AND replied_at IS NULL"
        " AND sent_at IS NOT NULL AND followup_count < ?"
        " AND julianday('now') - julianday(sent_at) BETWEEN ? AND ?"
        " ORDER BY sent_at LIMIT ?",
        (cap, after, window, args.limit)).fetchall()
    if not rows:
        log(f"followup: nobody is between {after} and {window} days out "
            f"without a reply")
        return 0

    drafted = skipped = 0
    for row in rows:
        # The promise made in the original email wins over the current config.
        if OPT_OUT_LINE in (row["draft_body"] or ""):
            log(f"followup: [{row['id']}] {row['email']} was told there would be "
                f"no follow-up. Not writing again.")
            skipped += 1
            continue
        subject = row["draft_subject"] or "my earlier note"
        touch(conn, row["id"],
              reply_subject=subject if subject.lower().startswith("re:") else f"Re: {subject}",
              reply_body=followup_body(row["name"], subject),
              reply_kind="followup")
        drafted += 1
        log(f"followup: [{row['id']}] {row['email']} drafted")
    log(f"followup: {drafted} drafted, {skipped} skipped. Cap is {cap} per "
        f"contact, enforced in code. Approve and send them like any reply.")
    return 0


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
    # Claim the slot before sending so a crash cannot double-book it. Under
    # DRY_RUN nothing is claimed: a rehearsal must not consume a real slot.
    if not env_bool("DRY_RUN"):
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
    replies = getattr(args, "replies", False)
    if args.id:
        rows = conn.execute("SELECT * FROM professors WHERE id = ?", (args.id,)).fetchall()
    else:
        rows = awaiting_rows(conn, replies)
    if not rows:
        print("Nothing to review. Run `draft` first."
              if not replies else "No reply drafts. Run `reply` or `followup`.")
        return 0
    for row in rows:
        subject, body = pending_text(row, replies)
        print("=" * 72)
        print(f"[{row['id']}] {row['name']} <{row['email']}>  ({row['status']})")
        print(f"topic:   {row['research_topic']}")
        if replies:
            print(f"kind:    {row['reply_kind']}  (in reply to their {row['last_intent']})")
            if row["last_reply"]:
                excerpt = " ".join((row["last_reply"] or "").split())[:200]
                print(f"they said: {excerpt}")
        print(f"subject: {subject}")
        print("-" * 72)
        print(body)
        for note in draft_warnings(subject, body):
            print(f"\nnote: {note}")
        if row["notes"]:
            print(f"\nnotes: {row['notes']}")
        if env_bool("REQUIRE_APPROVAL"):
            state = "yes" if is_approved(row, replies) else "not approved"
            print(f"\napproval: {state}")
    flag = " --reply" if replies else ""
    print("=" * 72)
    print(f"{len(rows)} draft(s). `approve{flag} --id N` then `send{flag}`, "
          f"or `skip <id>` to drop one.")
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
    reason = args.reason or row["notes"] or "skipped manually"
    if getattr(args, "not_accepting", False):
        # Distinct from an ordinary close: this lab is out for the whole cycle,
        # so advisor.py should never resurface it either.
        reason = f"not accepting students. {args.reason or ''}".strip()
        exclude_candidate(conn, row["email"], reason)
    touch(conn, row["id"], status="Closed", notes=reason)
    log(f"skip: {row['name']} <{row['email']}> is now Closed ({reason})")
    return 0


def exclude_candidate(conn: sqlite3.Connection, address: str, reason: str) -> None:
    """Push an outreach outcome back to the advisor pipeline, if it is in use."""
    have = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='candidates'"
    ).fetchone()
    if not have:
        return
    cur = conn.execute(
        "UPDATE candidates SET status = 'Excluded', blocked_reason = ?,"
        " updated_at = datetime('now') WHERE email = ? COLLATE NOCASE",
        (reason, address))
    conn.commit()
    if cur.rowcount:
        log(f"skip: also excluded from the advisor candidate list")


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

    facts = conn.execute(
        "SELECT owner, SUM(approved) a, COUNT(*) c FROM facts GROUP BY owner "
        "ORDER BY owner = 'self' DESC, owner").fetchall()
    if facts:
        print("facts")
        for row in facts:
            print(f"  {row['owner']:<28} {row['a'] or 0}/{row['c']} approved")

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

    p_ingest = sub.add_parser("ingest", help="distill a resume and papers into facts")
    p_ingest.add_argument("path", nargs="?", help="file or directory (default: PROFILE_DIR)")
    p_ingest.add_argument("--owner", help="'self' (default) or a contact email, "
                                          "for that professor's own papers")
    p_ingest.add_argument("--kind", choices=("resume", "paper", "other"),
                          help="override the kind guessed from the filename")
    p_ingest.add_argument("--replace", action="store_true",
                          help="drop this owner's existing facts first")
    p_ingest.add_argument("--yes", action="store_true",
                          help="approve the extracted facts without review")
    p_ingest.set_defaults(func=cmd_ingest)

    p_facts = sub.add_parser("facts", help="review the facts drafts may use")
    p_facts.add_argument("--owner", help="'self' (default) or a contact email")
    p_facts.add_argument("--approve", help="'all' or a list of ids, e.g. 3,4,7")
    p_facts.add_argument("--reject", help="'all' or a list of ids")
    p_facts.add_argument("--delete", help="'all' or a list of ids")
    p_facts.set_defaults(func=cmd_facts)

    p_draft = sub.add_parser("draft", help="write drafts for Pending contacts")
    p_draft.add_argument("--limit", type=int, default=50, help="max rows (default: 50)")
    p_draft.set_defaults(func=cmd_draft)

    p_review = sub.add_parser("review", help="print drafts for a human read")
    p_review.add_argument("--id", type=int, help="show one contact by id")
    p_review.add_argument("--replies", action="store_true",
                          help="review reply and follow-up drafts instead")
    p_review.set_defaults(func=cmd_review)

    p_appr = sub.add_parser("approve", help="approve drafts for sending (hashed, logged)")
    p_appr.add_argument("--id", type=int, help="approve one contact by id")
    p_appr.add_argument("--all", action="store_true", help="approve every pending draft")
    p_appr.add_argument("--revoke", action="store_true", help="withdraw approval")
    p_appr.add_argument("--reply", action="store_true",
                        help="approve reply drafts rather than cold drafts")
    p_appr.set_defaults(func=cmd_approve)

    p_send = sub.add_parser("send", help="send Drafted mail (manual, rate limited)")
    p_send.add_argument("--limit", type=int, default=None, help="override MAX_SENDS_PER_RUN")
    p_send.add_argument("--id", type=int, help="send one contact by id")
    p_send.add_argument("--reply", action="store_true",
                        help="send approved replies and follow-ups")
    p_send.set_defaults(func=cmd_send)

    p_rep = sub.add_parser("reply", help="draft replies to Question, Soft No and referrals")
    p_rep.add_argument("--id", type=int)
    p_rep.set_defaults(func=cmd_reply)

    p_fup = sub.add_parser("followup", help="one capped follow-up, off by default")
    p_fup.add_argument("--limit", type=int, default=25)
    p_fup.set_defaults(func=cmd_followup)

    p_skip = sub.add_parser("skip", help="close a contact without sending")
    p_skip.add_argument("who", help="contact id or email address")
    p_skip.add_argument("--reason", help="note to store")
    p_skip.add_argument("--not-accepting", action="store_true",
                        help="terminal: also exclude from the advisor candidate list")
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
