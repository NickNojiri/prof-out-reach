# prof-outreach

A local-first cold-outreach agent for emailing professors. It drafts short
emails with a small local model, waits for you to approve them, sends them at a
human pace, reads the replies, and books a call when someone says yes.

Everything runs on your machine. SQLite holds the state, [Ollama](https://ollama.com)
runs the model, `smtplib` and `imaplib` move the mail. There is no cloud API, no
OAuth consent screen, no SaaS account, and no GPU requirement.

Two pip dependencies, `ollama` and `icalendar`. Everything else is the standard
library.

## What it does

```
ingest   your resume and papers        -> facts, awaiting review
facts    you approve the facts once
import   CSV of contacts               -> Pending
draft    one model call per contact    -> Drafted     (automatable)
review   you read the drafts
send     manual, rate limited          -> Sent
poll     read inbound, classify intent -> Replied / Closed   (automatable)
         a Positive reply also books a slot and mails an invite -> Scheduled
stats    where everything stands
```

`run` means **draft + poll**. It never sends. Sending only happens when you type
`send`, and even then only for rows you have already seen in `review`.

## Setup

```bash
# 1. model
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:3b

# 2. project
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 3. config
cp .env.example .env
$EDITOR .env          # SENDER_BIO matters more than anything else here

# 4. optional but recommended: ground the drafts in your real documents
mkdir -p profile/papers
cp ~/Documents/resume.pdf profile/
cp ~/Documents/my-paper.pdf profile/papers/
.venv/bin/python outreach.py ingest
.venv/bin/python outreach.py facts            # read them
.venv/bin/python outreach.py facts --approve all

# 5. go
.venv/bin/python outreach.py init
.venv/bin/python outreach.py import professors.example.csv
.venv/bin/python outreach.py draft
.venv/bin/python outreach.py review
.venv/bin/python outreach.py send        # DRY_RUN=1 first, always
.venv/bin/python outreach.py poll
.venv/bin/python outreach.py stats
```

Requires Python 3.10+.

### Mail credentials

Use an **app password**, never your account password. On Gmail that means 2FA
plus an app password from your Google account security page; the SMTP/IMAP
hostnames in `.env.example` are already the Gmail ones. Port 587 (STARTTLS) and
port 465 (implicit SSL) are both handled, chosen by the port number.

### The CSV

`name,email,research_topic`, header row required. `topic` is accepted as an
alias for `research_topic`. Duplicate email addresses are skipped
case-insensitively, so re-importing a longer list is safe.

### SENDER_BIO

The model is instructed to use **only** facts it has been given and to invent
nothing else. `SENDER_BIO` is the floor: three or four short, concrete, true
sentences covering who you are, what you have actually built or studied, what
you want, and when you are free. It is included in every draft. If you never
run `ingest`, it is the only thing the model knows about you, and a draft
cannot cite a paper the bio does not mention.

## Grounding drafts in your resume and papers

`ingest` reads your real documents so drafts can cite what you have actually
done, instead of paraphrasing four sentences of bio at forty professors.

```bash
mkdir -p profile/papers
cp resume.pdf profile/
cp my-paper.pdf profile/papers/
outreach.py ingest                     # distil into facts
outreach.py facts                      # read every one of them
outreach.py facts --approve all        # or --approve 3,4,7
```

`.txt`, `.md`, `.docx` and `.pdf` are read. `ingest` walks subdirectories and
guesses each document's kind from its path (`resume`/`cv`, `paper`/`preprint`/
`thesis`/`arxiv`, otherwise `other`); `--kind` overrides the guess.

### Why documents are distilled instead of pasted in

A resume is around 600 words and a paper is 8,000. `OLLAMA_NUM_CTX` defaults to
2048 tokens, so a single paper does not fit, let alone three plus a resume. Even
if it fit, a 3B model handed 30,000 words of context writes worse cold emails,
not better.

So the documents are read once, offline, and reduced to a list of short atomic
claims with provenance:

```
[resume]
  (x)    3  Holds an MSc in Computer Science from Example University, 2026
          source: resume.pdf#1
[paper]
  (x)    7  Authored a paper introducing a sparse attention benchmark suite
          source: papers/my-paper.pdf#2
  ( )    8  The benchmark reduces memory use by 40 percent on LongBench
          source: papers/my-paper.pdf#4
```

At draft time, only the handful of facts relevant to *that* professor's
`research_topic` are put in the prompt, chosen by content-word overlap. That is
lexical retrieval, not embeddings, on purpose: it is deterministic, instant,
needs no second model resident in RAM, and at a few dozen facts it is hard to
beat. A bad pick costs one slightly less relevant sentence, not a fabrication.
`FACTS_PER_DRAFT` (default 6) bounds the prompt; at least one resume fact is
always kept so the model knows who is writing.

### Facts are reviewed once, before they can be used

New facts land **unapproved** and unapproved facts are never put in a prompt.
This is the one gate worth its friction: distillation is itself a model call, so
a fact list is exactly where a hallucination would enter the system and then
appear, confidently, in every email you send. Reading forty short lines once is
cheaper than catching a fabricated job title in draft thirty.

`ingest --yes` approves as it goes if you would rather not. `facts --reject` and
`facts --delete` take ids or `all`, and re-running `ingest` never duplicates a
fact it already stored.

### The professor's papers, not just yours

`--owner` attaches facts to a contact instead of to you:

```bash
outreach.py ingest profile/kowalski/ --owner m.kowalski@example.edu --kind paper
```

Those facts go into a separate `RECIPIENT FACTS` block, and the prompt is
explicit that this is the professor's own work and must never be claimed as the
sender's. This is usually the higher-value half: a first sentence about the
specific thing they published is what makes a cold email not read like a
mailshot. It is entirely manual and local, though. Nothing is fetched from
arXiv or anywhere else.

### PDFs and the two-dependency rule

There is no pip PDF library here, because the constraint is two dependencies.
Instead:

- **`pdftotext`** (from `poppler-utils`, a system package, not pip) is used when
  it is on `PATH`. This is the good path. `apt install poppler-utils` or
  `brew install poppler`.
- Otherwise a **built-in extractor** inflates the content streams with `zlib`
  and pulls out the text-showing operators. It handles ordinary PDFs from LaTeX
  and Word. It does not resolve font encodings, so CID-keyed documents come out
  as noise.
- Output that fails a **sanity check** (letter ratio, presence of common words)
  is discarded rather than fed to the model, and `ingest` tells you which file
  and what to do about it. A scanned PDF has no text layer at all; OCR it or
  save the content as `.txt`.

`.docx` needs no fallback: it is a zip of XML, and `zipfile` is stdlib.

### The grounding check

With facts in play, each draft gets a second model call that asks which concrete
claims in the paragraph the facts do not support. Any unsupported claim rejects
the draft and triggers the retry, with the claim recorded in `notes`.

This is the only validator whose failure mode is reputational rather than
cosmetic. A stray em dash is embarrassing; a fabricated citation sent to the one
person who would immediately know it is fabricated is not recoverable. It costs
one extra call per draft. It fails open if the check itself errors, because a
human still reads every draft before `send`. `GROUNDING_CHECK=0` disables it.

`profile/` is gitignored. Your resume does not belong in the repository, and
neither do the facts derived from it, which live in the gitignored database.

## Commands

| Command | What it does |
| --- | --- |
| `init` | Create `professors.db` (WAL mode) and report unset config. |
| `ingest [path] [--owner] [--kind] [--replace] [--yes]` | Distil a resume and papers into reviewable facts. |
| `facts [--owner] [--approve] [--reject] [--delete]` | List facts, or approve/reject/delete by id or `all`. |
| `import <csv>` | Load contacts as Pending, skipping duplicate addresses. |
| `draft [--limit N]` | One model call per Pending row, plus a grounding check. Validates, retries once, stores as Drafted. |
| `review [--id N]` | Print drafts for a human read. |
| `send [--limit N] [--id N]` | Send Drafted mail. Manual, rate limited, capped. |
| `skip <id\|email> [--reason]` | Close a contact without sending. |
| `poll` | Read inbound mail, match it to a contact, classify the intent, invite on Positive. |
| `run [--limit N]` | Cron entry point: `draft` then `poll`. Never sends. |
| `stats` | Counts by status, reply rate, intent breakdown, upcoming meetings. |

Global flags: `--env-file PATH` (default `.env`) and `--db PATH` (overrides
`DB_PATH`).

## Environment variables

Read from `.env` by a small parser built into `outreach.py`. Values already
present in the real environment win over the file, which is what makes
`DRY_RUN=1 python outreach.py send` work.

### Identity

| Variable | Default | Meaning |
| --- | --- | --- |
| `SENDER_NAME` | *(empty)* | Your name. Used in the From header and signature. |
| `SENDER_EMAIL` | *(empty)* | Your address. Falls back to `SMTP_USER`. |
| `SENDER_BIO` | *(empty)* | The only facts the model may use. See above. |
| `SENDER_SIGNATURE` | *(empty)* | Extra signature lines under your name. `\n` splits lines. |

### Documents

| Variable | Default | Meaning |
| --- | --- | --- |
| `PROFILE_DIR` | `profile` | Where `ingest` looks when given no path. Gitignored. |
| `INGEST_CHUNK_CHARS` | `3000` | Document characters per distillation call. Chunk plus prompt must fit `INGEST_NUM_CTX`. |
| `INGEST_NUM_CTX` | `4096` | Context used during `ingest` only. Ingest needs more room than drafting; it runs once, so the extra RAM is temporary. |
| `FACTS_PER_DRAFT` | `6` | Your facts allowed into one draft prompt. |
| `RECIPIENT_FACTS_PER_DRAFT` | `3` | The professor's facts allowed into one draft prompt. |
| `GROUNDING_CHECK` | `1` | Second pass per draft checking for claims the facts do not support. |

### Model

| Variable | Default | Meaning |
| --- | --- | --- |
| `OLLAMA_MODEL` | `qwen2.5:3b` | Any Ollama model tag. |
| `OLLAMA_KEEP_ALIVE` | `0s` | How long Ollama keeps the model in RAM after a call. `0s` unloads immediately, which is what you want for a cron job on a laptop. |
| `OLLAMA_TEMPERATURE` | `0` | Deterministic by default. |
| `OLLAMA_NUM_CTX` | `2048` | Context window. Raising it costs RAM. |
| `OLLAMA_TIMEOUT_SECONDS` | `180` | Per-call timeout. Raise it on slow CPUs. |
| `OLLAMA_HOST` | *(ollama default)* | Read by the `ollama` client itself if you run the server elsewhere on your LAN. |

### Outbound mail

| Variable | Default | Meaning |
| --- | --- | --- |
| `SMTP_HOST` | `smtp.gmail.com` | |
| `SMTP_PORT` | `587` | `587` uses STARTTLS, `465` uses implicit SSL. |
| `SMTP_USER` | *(empty)* | Usually your address. |
| `SMTP_PASSWORD` | *(empty)* | App password. |

### Inbound mail

| Variable | Default | Meaning |
| --- | --- | --- |
| `IMAP_HOST` | `imap.gmail.com` | |
| `IMAP_PORT` | `993` | |
| `IMAP_USER` | *(empty)* | Falls back to `SENDER_EMAIL`. |
| `IMAP_PASSWORD` | *(empty)* | App password. `poll` refuses to run without it. |
| `IMAP_FOLDER` | `INBOX` | Opened read-only. |
| `IMAP_LOOKBACK_DAYS` | `14` | Bound on the `SINCE` search. Keep it a bit longer than your slowest expected reply. |

### Pacing

| Variable | Default | Meaning |
| --- | --- | --- |
| `MAX_SENDS_PER_RUN` | `12` | Hard cap per `send` invocation. |
| `SEND_DELAY_SECONDS` | `45` | Base pause between sends. |
| `SEND_JITTER_SECONDS` | `20` | Random 0 to N seconds added to each pause. |
| `DRY_RUN` | `0` | `1` prints each message instead of sending it, and changes no rows. |

### Meetings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MEETING_HOURS` | `10,11,13,14,15` | Candidate start hours, local to `MEETING_TIMEZONE`. |
| `MEETING_LEAD_DAYS` | `3` | Earliest slot is this many days out. |
| `MEETING_DURATION_MINUTES` | `15` | |
| `MEETING_TIMEZONE` | `UTC` | IANA name, e.g. `Europe/London`. Resolved with stdlib `zoneinfo`. |
| `MEETING_LOCATION` | `Video call, link to follow` | Goes in the invite's LOCATION. |

### Storage

| Variable | Default | Meaning |
| --- | --- | --- |
| `DB_PATH` | `professors.db` | SQLite file. WAL is enabled on connect. |

## Choosing a model

All three of these run on CPU with no GPU. Figures below are for the default
4-bit quantised tags and are **indicative**, taken on an 8-core x86 laptop with
`OLLAMA_NUM_CTX=2048`. Your numbers will move with core count, memory
bandwidth and context size, so measure rather than trust the table:

```bash
time .venv/bin/python outreach.py draft --limit 1
```

| Model | Download | Resident RAM while generating | Seconds per draft | Notes |
| --- | --- | --- | --- | --- |
| `llama3.2:1b` | ~1.3 GB | ~2 GB | ~5 to 10 s | Fastest. Ignores the word count often enough that you will see retries and some rows left Pending. Fine for classification, weak for drafting. |
| `qwen3:1.7b` | ~1.4 GB | ~2.5 GB | ~10 to 20 s | Better instruction following than llama3.2:1b. Emits `<think>` blocks even at temperature 0, which is why `strip_think()` exists. Those blocks also make it slower than its size suggests. |
| `qwen2.5:3b` | ~1.9 GB | ~3.5 GB | ~20 to 40 s | The default. Reliably honours "no em dashes", the word budget and the JSON shape, so most drafts pass on the first attempt. |

Roughly: a 40-contact `draft` run takes a coffee break on the 3b model and is
still comfortably inside a nightly cron window. Because `OLLAMA_KEEP_ALIVE=0s`,
the model is unloaded when the run ends and the RAM comes back.

Two things cost extra calls. `GROUNDING_CHECK` adds one call per draft, so
budget roughly double the per-draft figure above. `ingest` is one call per
~3000 characters, which is a handful for a resume and a few dozen for a paper,
but it runs once rather than per contact, and `INGEST_NUM_CTX=4096` makes it
briefly heavier on RAM than drafting. Ingest a long paper on the 3b model and
go make the coffee.

If drafts keep getting rejected, look at the reason printed for each attempt
before reaching for a bigger model. "body too short" usually means the bio is
too thin to write 35 words from.

## Automating it

`run` = `draft` + `poll`. It never sends.

```
0 9 * * * /usr/bin/flock -n /tmp/prof-outreach.lock /path/.venv/bin/python /path/outreach.py run >> /path/agent.log 2>&1
```

Optional, poll more often during the working day so a Positive reply gets its
invite the same morning it arrives:

```
*/30 9-18 * * 1-5 /usr/bin/flock -n /tmp/prof-outreach.lock /path/.venv/bin/python /path/outreach.py poll >> /path/agent.log 2>&1
```

Things that bite people here:

- **Cron has a bare environment.** No `PATH` worth relying on, no virtualenv, no
  shell profile, and the working directory is your home directory rather than
  the project. Every path in the crontab must be absolute. Because the working
  directory is wrong, also make the config explicit if you rely on it:
  `... outreach.py --env-file /path/.env --db /path/professors.db run`.
- **`flock -n` is not optional.** A `draft` run holding a 3b model in RAM can
  outlast the next tick, and two `poll` runs racing on the same mailbox is how
  you double-handle a reply. `-n` makes the second copy exit immediately rather
  than queue up.
- **Cron cannot approve anything.** Drafts pile up as Drafted and wait for you.
  That is the design, not an oversight.
- **Ollama must be running** as a service for the user cron runs as.

## Design notes

**The model writes one paragraph.** The greeting, the opt-out line and the
signature are assembled in Python from templates. A small model cannot be
trusted with a sign-off, and those three parts should be identical in every
email anyway.

**Every draft is validated before it can be sent.** Body between 35 and 100
words, no bracket placeholders (`[Your Name]`, `{{x}}`, `<Name>`), no em dashes,
no exclamation marks, no model-written greeting or sign-off, and then the
grounding check above. A failing draft is retried once; if it fails again the
row stays Pending with the reason in `notes`. Nothing broken gets queued.

**Quoted history is stripped before classification.** Lines starting with `>`,
and everything from `On ... wrote:`, `-----Original Message`, `From: ...@`,
`Sent from my` or `Get Outlook for` onwards. Without this the classifier sees a
quoted copy of your own enthusiastic pitch under a two-word decline and calls it
Positive. This single function does more for small-model accuracy than any
prompt tweak.

**Classification degrades in stages.** JSON from the model, validated against
the six labels; then a substring scan over the reply; then `Unknown`. Only
`Positive` triggers an action. `Soft No`, `OOO` and `Question` just record the
reply for you to read, and `Hard No` closes the contact.

**Replies are deduplicated by Message-ID.** Every inbound Message-ID goes into
`seen_messages` whether or not it matched a contact, so re-running `poll` on an
overlapping `SINCE` window can never double-handle a reply or send a second
invite. Inbound mail is matched by `In-Reply-To`/`References` against the stored
Message-ID first and by sender address only as a fallback, so a reply forwarded
from a departmental secretary still lands on the right row.

**Slots are claimed before the invite is sent.** `meeting_at` is written first,
then the mail goes out. If sending fails the slot stays taken, which is the
safe direction to fail: you might have to move a meeting, but you will never
offer the same 10am to two people.

**Invites are UTC, not TZID.** `DTSTART`/`DTEND` are emitted as UTC instants. A
`TZID=` parameter without a matching `VTIMEZONE` block is invalid iCalendar and
Outlook will reject the file. The message is `multipart/mixed` wrapping a
`multipart/alternative` of `text/plain` plus an inline
`text/calendar; method=REQUEST` part, with the same bytes attached again as
`invite.ics`. The inline part is what makes Gmail and Outlook render
accept/decline buttons; the attachment is the fallback for everything else.

**Mailbox reads are non-destructive.** IMAP is opened read-only and fetches use
`BODY.PEEK[]`, so polling never marks your mail as read.

## Deliverability, and why there is no follow-up sequence

There is deliberately no "bump" email, no three-touch sequence, no reminder
after seven days. This is not a missing feature.

- **Volume is what gets you filtered.** A new sender on a personal mailbox has
  no reputation. Sending steadily, in small batches, with real gaps, keeps you
  in the range where a provider treats you as a person rather than as a
  campaign. `MAX_SENDS_PER_RUN=12` with 45 seconds plus jitter between messages
  is the entire strategy, and it is why `send` is manual.
- **Follow-ups multiply your volume by the number of touches** while adding the
  one signal spam filters weight most heavily: repeated unsolicited mail to a
  recipient who did not engage. Two follow-ups turn 40 emails into 120, most of
  them to people who already decided.
- **Non-reply is an answer.** The opt-out line says so explicitly: *"If now is
  not a good time, no reply is needed and I will not follow up."* Sending a
  follow-up after that makes the email a lie, and professors are exactly the
  audience who will notice.
- **The reply rate you care about is per-contact quality, not per-send
  persistence.** A specific first sentence about someone's actual research beats
  three generic touches. That is where `SENDER_BIO`, `research_topic` and the
  35-to-100-word budget are aimed.

Practical hygiene that matters more than any sequence: send from a real mailbox
you read, keep the subject plain, keep the body short, never attach anything to
a first email, and act on `Hard No` immediately. `skip` and the automatic close
on `Hard No` exist so a decline is permanent.

The one exception the tool does make is the invite on a `Positive` reply, and
that is a response to an explicit yes, not a follow-up.

## Files

```
outreach.py              everything
requirements.txt         ollama, icalendar
.env.example             copy to .env
professors.example.csv   the CSV shape
.gitignore               .env, *.db, *.db-wal, *.db-shm, agent.log, profile/
profile/                 your resume and papers, created by you, never committed
```

`.env`, the database, `agent.log` and `profile/` are gitignored. Do not commit
them: the database holds other people's email addresses and the contents of
their replies, and `profile/` holds your CV.

## Database

`professors`: `id`, `name`, `email` (UNIQUE COLLATE NOCASE), `research_topic`,
`status`, `draft_subject`, `draft_body`, `message_id`, `sent_at`, `replied_at`,
`last_intent`, `last_reply`, `meeting_at`, `notes`, `created_at`, `updated_at`.

Status is one of `Pending`, `Drafted`, `Sent`, `Replied`, `Scheduled`, `Closed`.
Intent is one of `Positive`, `Soft No`, `Hard No`, `OOO`, `Question`, `Unknown`.

`facts`: `id`, `owner` (`self` or a contact email), `kind` (`resume`, `paper`,
`other`), `text`, `source`, `approved`, `created_at`, with `UNIQUE(owner, text)`
so re-ingesting is idempotent.

`seen_messages(message_id PRIMARY KEY, seen_at)` is the inbound dedupe log.

It is a plain SQLite file. Read it with `sqlite3 professors.db` whenever the CLI
does not show you what you want.
