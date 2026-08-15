#!/usr/bin/env python3
"""advisor.py: the evidence pipeline in front of outreach.py.

Finds candidate PhD advisors from open bibliographic and funding data, records
what a human verified and where, ranks what survives, and promotes the result
into the outreach table that outreach.py already drafts and sends from.

    discover -> enrich -> checklist -> verify -> email -> rank -> promote
                                                                    |
                                              outreach.py draft/send/poll

The split is deliberate. Publications, authorship position and NIH funding are
machine readable, so they are fetched. Whether a lab page is current, whether a
PI sits on a PhD program's faculty list, and whether they are taking students
this cycle are not, so the program fetches the evidence links and refuses to
advance a candidate until a person records an answer and a source URL.

Nothing here guesses an email address. No new dependencies: stdlib only, on top
of the two outreach.py already uses.

Data sources, all free and keyless:
    OpenAlex        https://api.openalex.org
    NCBI E-utils    https://eutils.ncbi.nlm.nih.gov/entrez/eutils
    NIH RePORTER    https://api.reporter.nih.gov/v2
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from outreach import (  # noqa: E402 - local module, path fixed above
    db_connect, db_init, env, env_int, load_dotenv, log, terms,
)

OPENALEX = "https://api.openalex.org"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
REPORTER = "https://api.reporter.nih.gov/v2/projects/search"

# NIH asks for under one request per second. NCBI allows three without a key.
RATE_LIMITS = {
    "api.reporter.nih.gov": 1.05,
    "eutils.ncbi.nlm.nih.gov": 0.35,
    "api.openalex.org": 0.11,
}
_LAST_CALL: dict[str, float] = {}

CAND_STATUSES = ("Discovered", "Verified", "Blocked", "Promoted", "Excluded")

# The checks a person has to make, because no free structured source has them.
CHECKS: dict[str, tuple[str, bool]] = {
    "lab_website_current": ("Lab website shows activity within about two years", True),
    "program_faculty": ("Listed as faculty of an active PhD program", True),
    "phd_students_listed": ("Current PhD students named on the lab page", False),
    "accepting_students": ("Any public word on taking students this cycle", False),
    "mentorship_signals": ("Trainee outcomes, alumni placements, lab turnover", False),
}
RESULTS = ("yes", "no", "unclear")

ADVISOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS programs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    institution TEXT NOT NULL COLLATE NOCASE,
    name        TEXT NOT NULL COLLATE NOCASE,
    url         TEXT NOT NULL DEFAULT '',
    cap         INTEGER NOT NULL DEFAULT 2,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(institution, name)
);

CREATE TABLE IF NOT EXISTS candidates (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    openalex_id    TEXT NOT NULL UNIQUE,
    orcid          TEXT,
    institution    TEXT NOT NULL DEFAULT '',
    program_id     INTEGER REFERENCES programs(id),
    email          TEXT,
    email_source   TEXT,
    theme          TEXT NOT NULL DEFAULT '',
    topics         TEXT NOT NULL DEFAULT '',
    theme_works    INTEGER NOT NULL DEFAULT 0,
    senior_works   INTEGER NOT NULL DEFAULT 0,
    last_work_year INTEGER,
    grant_state    TEXT NOT NULL DEFAULT 'unknown',
    grant_end      TEXT,
    grant_summary  TEXT NOT NULL DEFAULT '',
    identity       TEXT NOT NULL DEFAULT 'unchecked',
    identity_note  TEXT NOT NULL DEFAULT '',
    tier           INTEGER,
    tier_note      TEXT NOT NULL DEFAULT '',
    tier_source    TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'Discovered',
    blocked_reason TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS works (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    venue        TEXT NOT NULL DEFAULT '',
    year         INTEGER,
    doi          TEXT,
    pmid         TEXT,
    position     TEXT NOT NULL DEFAULT '',
    corresponding INTEGER NOT NULL DEFAULT 0,
    UNIQUE(candidate_id, title)
);

CREATE TABLE IF NOT EXISTS grants (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    core_num     TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    agency       TEXT NOT NULL DEFAULT '',
    pi_name      TEXT NOT NULL DEFAULT '',
    org          TEXT NOT NULL DEFAULT '',
    start_date   TEXT,
    end_date     TEXT,
    amount       INTEGER,
    UNIQUE(candidate_id, core_num)
);

-- One row per human check. checked_at drives the staleness rule.
CREATE TABLE IF NOT EXISTS evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    item         TEXT NOT NULL,
    result       TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    source_url   TEXT NOT NULL DEFAULT '',
    checked_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(candidate_id, item)
);

CREATE INDEX IF NOT EXISTS idx_candidates_status ON candidates(status);
CREATE INDEX IF NOT EXISTS idx_evidence_cand     ON evidence(candidate_id);
"""

ADVISOR_DEFAULTS = {
    "OPENALEX_MAILTO": "",
    "DISCOVER_FROM_YEAR": "2021",
    "DISCOVER_MIN_WORKS": "2",
    "DISCOVER_PAGE_SIZE": "200",
    "TARGET_INSTITUTIONS": "",
    "GRANT_RUNWAY_MONTHS": "24",
    "VERIFY_MAX_AGE_DAYS": "60",
    "PROGRAM_CAP": "2",
    "CACHE_DIR": "evidence/cache",
}


def cfg(key: str) -> str:
    return os.environ.get(key, ADVISOR_DEFAULTS.get(key, ""))


def cfg_int(key: str) -> int:
    try:
        return int(cfg(key).strip())
    except (AttributeError, ValueError):
        return int(ADVISOR_DEFAULTS.get(key, "0"))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# http: throttled, cached, snapshot to disk
# --------------------------------------------------------------------------

def cache_path(key: str) -> str:
    root = cfg("CACHE_DIR")
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")


def http_json(url: str, payload: dict | None = None, refresh: bool = False) -> dict:
    """GET, or POST when payload is given. Cached on disk; that cache is also
    the evidence snapshot, so a verification can be re-read months later."""
    key = url + ("\n" + json.dumps(payload, sort_keys=True) if payload else "")
    path = cache_path(key)
    if not refresh and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)["body"]
        except (OSError, ValueError, KeyError):
            pass

    host = urllib.parse.urlparse(url).netloc
    gap = RATE_LIMITS.get(host, 0.2)
    waited = time.monotonic() - _LAST_CALL.get(host, 0.0)
    if waited < gap:
        time.sleep(gap - waited)
    _LAST_CALL[host] = time.monotonic()

    headers = {"Accept": "application/json",
               "User-Agent": f"prof-outreach ({cfg('OPENALEX_MAILTO') or 'local'})"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed hosts
        body = json.loads(resp.read().decode("utf-8", "replace"))

    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"url": url, "payload": payload,
                   "fetched_at": now_utc().isoformat(timespec="seconds"),
                   "body": body}, fh)
    return body


# --------------------------------------------------------------------------
# names
# --------------------------------------------------------------------------

SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md", "dphil", "dsc", "mph"}


def split_name(full: str) -> tuple[str, str, str]:
    """'Jennifer A. Smith, MD PhD' -> ('Jennifer', 'A', 'Smith')."""
    cleaned = re.sub(r"[,.]", " ", full or "")
    parts = [p for p in cleaned.split() if p and p.lower().strip(".") not in SUFFIXES]
    parts = [p for p in parts if not re.fullmatch(r"(?i)(dr|prof|professor)", p)]
    if not parts:
        return "", "", ""
    if len(parts) == 1:
        return "", "", parts[0]
    first, last = parts[0], parts[-1]
    middle = parts[1][0] if len(parts) > 2 else ""
    return first, middle, last


def name_key(full: str) -> str:
    first, _, last = split_name(full)
    return f"{last.lower()}|{first[:1].lower()}"


def norm_org(text: str) -> set[str]:
    """Institution tokens, for loose matching between OpenAlex and RePORTER."""
    drop = {"university", "of", "the", "school", "medicine", "medical", "center",
            "centre", "college", "institute", "hospital", "health", "and", "at",
            "system", "inc", "dept", "department"}
    return {w for w in re.findall(r"[a-z]+", (text or "").lower())
            if len(w) > 2 and w not in drop}


def orgs_match(a: str, b: str) -> bool:
    ta, tb = norm_org(a), norm_org(b)
    return bool(ta and tb and ta & tb)


# --------------------------------------------------------------------------
# discovery: OpenAlex
# --------------------------------------------------------------------------

def target_institutions() -> list[str]:
    return [s.strip() for s in cfg("TARGET_INSTITUTIONS").split(";") if s.strip()]


def openalex_works(theme: str, from_year: int, per_page: int,
                   refresh: bool = False) -> list[dict]:
    params = {
        "filter": f"title_and_abstract.search:{theme},"
                  f"from_publication_date:{from_year}-01-01,"
                  f"type:article",
        "per-page": str(min(per_page, 200)),
        "sort": "cited_by_count:desc",
    }
    if cfg("OPENALEX_MAILTO"):
        params["mailto"] = cfg("OPENALEX_MAILTO")
    url = f"{OPENALEX}/works?" + urllib.parse.urlencode(params)
    return http_json(url, refresh=refresh).get("results", []) or []


def harvest_candidates(works: list[dict], wanted: list[str]) -> dict[str, dict]:
    """Tally senior authors across the theme's recent literature.

    The last-position author on a biomedical paper is the PI in the great
    majority of cases, which is exactly the person worth writing to.
    """
    found: dict[str, dict] = {}
    for work in works:
        year = work.get("publication_year")
        for authorship in work.get("authorships") or []:
            author = authorship.get("author") or {}
            aid = (author.get("id") or "").rsplit("/", 1)[-1]
            name = author.get("display_name") or ""
            if not aid or not name:
                continue
            institutions = [i.get("display_name", "")
                            for i in authorship.get("institutions") or []]
            if wanted and not any(orgs_match(inst, w)
                                  for inst in institutions for w in wanted):
                continue
            entry = found.setdefault(aid, {
                "openalex_id": aid, "name": name, "orcid": author.get("orcid"),
                "institution": institutions[0] if institutions else "",
                "theme_works": 0, "senior_works": 0, "last_work_year": None,
                "topics": set(), "works": [],
            })
            entry["theme_works"] += 1
            senior = authorship.get("author_position") == "last"
            if senior:
                entry["senior_works"] += 1
            if year and (entry["last_work_year"] or 0) < year:
                entry["last_work_year"] = year
            if institutions and not entry["institution"]:
                entry["institution"] = institutions[0]
            for topic in (work.get("topics") or [])[:2]:
                if topic.get("display_name"):
                    entry["topics"].add(topic["display_name"])
            entry["works"].append({
                "title": (work.get("title") or "")[:400],
                "venue": ((work.get("primary_location") or {}).get("source") or {})
                          .get("display_name", "") or "",
                "year": year,
                "doi": (work.get("doi") or "").replace("https://doi.org/", "") or None,
                "pmid": (work.get("ids") or {}).get("pmid", "").rsplit("/", 1)[-1] or None,
                "position": authorship.get("author_position") or "",
                "corresponding": 1 if authorship.get("is_corresponding") else 0,
            })
    return found


def cmd_discover(args: argparse.Namespace) -> int:
    conn = open_db()
    wanted = ([args.institution] if args.institution else target_institutions())
    from_year = args.from_year or cfg_int("DISCOVER_FROM_YEAR")
    log(f"discover: '{args.theme}' since {from_year}"
        + (f", institutions: {len(wanted)}" if wanted else ", any institution"))
    try:
        works = openalex_works(args.theme, from_year,
                               args.page_size or cfg_int("DISCOVER_PAGE_SIZE"),
                               refresh=args.refresh)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"discover: OpenAlex request failed: {exc}")
        return 1
    log(f"discover: {len(works)} work(s) returned")

    people = harvest_candidates(works, wanted)
    min_works = args.min_works or cfg_int("DISCOVER_MIN_WORKS")
    kept = {k: v for k, v in people.items()
            if v["senior_works"] >= 1 and v["theme_works"] >= min_works}
    log(f"discover: {len(people)} author(s) in scope, {len(kept)} with "
        f"{min_works}+ theme works and a senior authorship")

    added = updated = 0
    for entry in sorted(kept.values(), key=lambda e: -e["senior_works"]):
        row = conn.execute("SELECT * FROM candidates WHERE openalex_id = ?",
                           (entry["openalex_id"],)).fetchone()
        if row and row["status"] in ("Excluded", "Promoted"):
            continue
        fields = {
            "name": entry["name"],
            "orcid": (entry["orcid"] or "").rsplit("/", 1)[-1] or None,
            "institution": entry["institution"],
            "theme": args.theme,
            "topics": "; ".join(sorted(entry["topics"])[:5]),
            "theme_works": entry["theme_works"],
            "senior_works": entry["senior_works"],
            "last_work_year": entry["last_work_year"],
        }
        if row:
            set_fields(conn, row["id"], **fields)
            cand_id, updated = row["id"], updated + 1
        else:
            cur = conn.execute(
                "INSERT INTO candidates(openalex_id, name, orcid, institution, theme,"
                " topics, theme_works, senior_works, last_work_year)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (entry["openalex_id"], *[fields[k] for k in
                 ("name", "orcid", "institution", "theme", "topics",
                  "theme_works", "senior_works", "last_work_year")]))
            cand_id, added = cur.lastrowid, added + 1
        for work in sorted(entry["works"], key=lambda w: -(w["year"] or 0))[:12]:
            conn.execute(
                "INSERT OR IGNORE INTO works(candidate_id, title, venue, year, doi,"
                " pmid, position, corresponding) VALUES (?,?,?,?,?,?,?,?)",
                (cand_id, work["title"], work["venue"], work["year"], work["doi"],
                 work["pmid"], work["position"], work["corresponding"]))
    conn.commit()
    log(f"discover: {added} new, {updated} updated. Next: `enrich`.")
    return 0


# --------------------------------------------------------------------------
# enrichment: NIH RePORTER + PubMed, with disambiguation
# --------------------------------------------------------------------------

def reporter_projects(first: str, last: str, org: str,
                      refresh: bool = False) -> list[dict]:
    payload = {
        "criteria": {"pi_names": [{"first_name": first, "last_name": last}]},
        "include_fields": ["ProjectNum", "CoreProjectNum", "ProjectTitle",
                           "AgencyIcAdmin", "PrincipalInvestigators",
                           "Organization", "ProjectStartDate", "ProjectEndDate",
                           "AwardAmount", "FiscalYear"],
        "offset": 0, "limit": 50,
        "sort_field": "project_end_date", "sort_order": "desc",
    }
    if org:
        payload["criteria"]["org_names"] = [org]
    return http_json(REPORTER, payload=payload, refresh=refresh).get("results", []) or []


def parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def first_name_conflict(one: str, two: str) -> bool:
    """True when two given names cannot belong to the same person.

    Surname plus first initial is not enough: Jennifer Smith and Jane Smith at
    one institution share a key. When both sides give a full given name they
    must agree exactly. That is deliberately strict, so 'Jenny' and 'Jennifer'
    read as different people. Dropping a real grant costs an opportunity;
    attaching someone else's grant puts a false statement in an email.
    """
    left, right = (one or "").strip(". ").lower(), (two or "").strip(". ").lower()
    if not left or not right:
        return False
    if len(left) == 1 or len(right) == 1:
        return left[0] != right[0]
    return left != right


def disambiguate(candidate_name: str, institution: str,
                 projects: list[dict]) -> tuple[str, list[dict], str]:
    """Decide whether RePORTER results really belong to this person.

    Returns (identity, matched_projects, note). 'ambiguous' blocks the
    candidate: a grant attributed to the wrong J. Smith becomes a fabricated
    fact in an email, which is the exact failure the whole pipeline exists to
    prevent. Zero matches is not ambiguity, it is simply no NIH funding found.
    """
    cand_first, _, _ = split_name(candidate_name)
    want_key = name_key(candidate_name)
    matched: list[dict] = []
    elsewhere: dict[str, list[dict]] = {}
    given_names: set[str] = set()
    skipped = 0

    for project in projects:
        for pi in project.get("principal_investigators") or []:
            pi_first = pi.get("first_name") or ""
            pi_name = " ".join(x for x in (pi_first, pi.get("middle_name"),
                                           pi.get("last_name")) if x)
            if name_key(pi_name) != want_key:
                continue
            if first_name_conflict(cand_first, pi_first):
                skipped += 1
                break
            org = (project.get("organization") or {}).get("org_name", "")
            if institution and org and not orgs_match(org, institution):
                elsewhere.setdefault(org.lower(), []).append(project)
            else:
                matched.append(project)
                if len(pi_first.strip(". ")) > 1:
                    given_names.add(pi_first.strip(". ").lower())
            break

    prefix = f"{skipped} project(s) skipped on a first-name mismatch; " if skipped else ""
    others = ", ".join(sorted(elsewhere)[:3])
    if matched and len(given_names) > 1:
        return ("ambiguous", matched,
                f"{prefix}two given names share this surname here: "
                f"{', '.join(sorted(given_names))}")
    if matched and elsewhere:
        return ("ambiguous", matched,
                f"{prefix}same name also funded at: {others}. Confirm which is this person.")
    if elsewhere:
        return ("ambiguous", [],
                f"{prefix}name matches only at other institutions: {others}")
    if not matched:
        return "resolved", [], f"{prefix}no NIH project found for this name"
    return ("resolved", matched,
            f"{prefix}{len(matched)} project(s) matched on name and institution")


def grant_state_of(projects: list[dict]) -> tuple[str, date | None]:
    """'funded' when a project runs at least GRANT_RUNWAY_MONTHS out."""
    ends = [d for d in (parse_day(p.get("project_end_date")) for p in projects) if d]
    if not ends:
        return "none", None
    latest = max(ends)
    horizon = date.today() + timedelta(days=30 * cfg_int("GRANT_RUNWAY_MONTHS"))
    if latest >= horizon:
        return "funded", latest
    if latest >= date.today():
        return "ending", latest
    return "expired", latest


def pubmed_pmids(name: str, institution: str, refresh: bool = False) -> list[str]:
    first, _, last = split_name(name)
    term = f"{last} {first[:1]}[Author]"
    if institution:
        term += f" AND {institution.split(',')[0]}[Affiliation]"
    url = f"{EUTILS}/esearch.fcgi?" + urllib.parse.urlencode(
        {"db": "pubmed", "term": term, "retmax": "10", "sort": "date",
         "retmode": "json"})
    result = http_json(url, refresh=refresh).get("esearchresult") or {}
    return list(result.get("idlist") or [])


def cmd_enrich(args: argparse.Namespace) -> int:
    conn = open_db()
    query = "SELECT * FROM candidates WHERE status IN ('Discovered','Blocked')"
    params: list = []
    if args.id:
        query, params = "SELECT * FROM candidates WHERE id = ?", [args.id]
    rows = conn.execute(query + " ORDER BY senior_works DESC, id LIMIT ?",
                        (*params, args.limit)).fetchall()
    if not rows:
        log("enrich: nothing to do")
        return 0

    for row in rows:
        first, _, last = split_name(row["name"])
        log(f"enrich: [{row['id']}] {row['name']} ({row['institution'] or 'no institution'})")
        try:
            projects = reporter_projects(first, last, row["institution"],
                                         refresh=args.refresh)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log(f"  RePORTER failed: {exc}")
            continue

        identity, matched, note = disambiguate(row["name"], row["institution"], projects)
        state, end = grant_state_of(matched)
        conn.execute("DELETE FROM grants WHERE candidate_id = ?", (row["id"],))
        for project in matched:
            conn.execute(
                "INSERT OR IGNORE INTO grants(candidate_id, core_num, title, agency,"
                " pi_name, org, start_date, end_date, amount) VALUES (?,?,?,?,?,?,?,?,?)",
                (row["id"], project.get("core_project_num") or project.get("project_num") or "?",
                 (project.get("project_title") or "")[:300],
                 (project.get("agency_ic_admin") or {}).get("abbreviation", ""),
                 "; ".join(p.get("full_name", "") for p in
                           (project.get("principal_investigators") or [])[:3]),
                 (project.get("organization") or {}).get("org_name", ""),
                 str(parse_day(project.get("project_start_date")) or ""),
                 str(parse_day(project.get("project_end_date")) or ""),
                 int(project.get("award_amount") or 0)))

        summary = "; ".join(
            f"{p.get('core_project_num', '?')} to {parse_day(p.get('project_end_date')) or '?'}"
            for p in matched[:3])
        fields = {
            "identity": identity, "identity_note": note,
            "grant_state": state, "grant_end": str(end) if end else None,
            "grant_summary": summary,
        }
        if identity == "ambiguous":
            fields.update(status="Blocked",
                          blocked_reason=f"identity: {note}")
            log(f"  BLOCKED, {note}")
        else:
            if row["status"] == "Blocked" and row["blocked_reason"].startswith("identity"):
                fields.update(status="Discovered", blocked_reason="")
            log(f"  grants: {state}" + (f", latest end {end}" if end else "")
                + f" ({note})")

        if not args.skip_pubmed:
            try:
                pmids = pubmed_pmids(row["name"], row["institution"], refresh=args.refresh)
                if pmids:
                    log(f"  pubmed: {len(pmids)} recent record(s), newest PMID {pmids[0]}")
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log(f"  pubmed lookup failed: {exc}")
        set_fields(conn, row["id"], **fields)
    conn.commit()
    log("enrich: done. Next: `checklist <id>`.")
    return 0


# --------------------------------------------------------------------------
# the human checks
# --------------------------------------------------------------------------

def evidence_links(row: sqlite3.Row) -> dict[str, str]:
    quoted = urllib.parse.quote_plus(f"{row['name']} {row['institution']}")
    first, _, last = split_name(row["name"])
    return {
        "web search": f"https://duckduckgo.com/?q={quoted}+lab",
        "program faculty": "https://duckduckgo.com/?q=" + quoted.replace("+", "+")
                           + "+PhD+program+faculty",
        "openalex": f"https://openalex.org/{row['openalex_id']}",
        "pubmed": "https://pubmed.ncbi.nlm.nih.gov/?term="
                  + urllib.parse.quote_plus(f"{last} {first[:1]}[Author]"),
        "nih reporter": "https://reporter.nih.gov/search/results?pi_name="
                        + urllib.parse.quote_plus(f"{last}, {first}"),
    }


def cmd_checklist(args: argparse.Namespace) -> int:
    conn = open_db()
    row = get_candidate(conn, args.id)
    if not row:
        return 1
    recorded = {e["item"]: e for e in conn.execute(
        "SELECT * FROM evidence WHERE candidate_id = ?", (row["id"],))}

    print("=" * 74)
    print(f"[{row['id']}] {row['name']}   {row['institution']}")
    print(f"status {row['status']}  |  theme works {row['theme_works']} "
          f"(senior {row['senior_works']})  |  last work {row['last_work_year'] or '?'}")
    print(f"topics: {row['topics'] or '(none)'}")
    print(f"grants: {row['grant_state']}"
          + (f", latest end {row['grant_end']}" if row["grant_end"] else "")
          + (f"  [{row['grant_summary']}]" if row["grant_summary"] else ""))
    print(f"identity: {row['identity']} - {row['identity_note'] or 'n/a'}")
    if row["status"] == "Blocked":
        print(f"BLOCKED: {row['blocked_reason']}")

    works = conn.execute(
        "SELECT * FROM works WHERE candidate_id = ? ORDER BY year DESC LIMIT 5",
        (row["id"],)).fetchall()
    if works:
        print("-" * 74)
        print("recent work (from OpenAlex, position is this person's):")
        for work in works:
            star = "*" if work["corresponding"] else " "
            print(f" {star} {work['year'] or '????'} [{work['position'] or '?':<6}] "
                  f"{work['title'][:70]}")
            if work["venue"]:
                print(f"       {work['venue'][:66]}")

    print("-" * 74)
    print("open these:")
    for label, url in evidence_links(row).items():
        print(f"  {label:<16} {url}")

    print("-" * 74)
    print("record each check (required ones marked !):")
    for item, (label, required) in CHECKS.items():
        prior = recorded.get(item)
        mark = "!" if required else " "
        if prior:
            age = age_days(prior["checked_at"])
            stale = "  STALE" if age > cfg_int("VERIFY_MAX_AGE_DAYS") else ""
            print(f" {mark} [{prior['result']:^7}] {item:<22} {age}d ago{stale}")
            if prior["source_url"]:
                print(f"              {prior['source_url'][:60]}")
        else:
            print(f" {mark} [       ] {item:<22} {label}")
    print(f"\n  advisor.py verify {row['id']} --item lab_website_current "
          f"--result yes --url https://...")
    if not row["email"]:
        print(f"  advisor.py email {row['id']} name@institution.edu --source https://...")
    print("=" * 74)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    conn = open_db()
    row = get_candidate(conn, args.id)
    if not row:
        return 1
    if args.item not in CHECKS:
        log(f"verify: unknown item {args.item!r}. One of: {', '.join(CHECKS)}")
        return 1
    if args.result not in RESULTS:
        log(f"verify: result must be one of {', '.join(RESULTS)}")
        return 1
    if args.result != "unclear" and not args.url:
        log("verify: --url is required unless the result is 'unclear'. "
            "A check with no source is not a check.")
        return 1

    conn.execute(
        "INSERT INTO evidence(candidate_id, item, result, detail, source_url, checked_at)"
        " VALUES (?,?,?,?,?,datetime('now'))"
        " ON CONFLICT(candidate_id, item) DO UPDATE SET"
        " result=excluded.result, detail=excluded.detail,"
        " source_url=excluded.source_url, checked_at=excluded.checked_at",
        (row["id"], args.item, args.result, args.detail or "", args.url or ""))
    conn.commit()
    log(f"verify: [{row['id']}] {args.item} = {args.result}")
    refresh_status(conn, row["id"])
    return 0


def cmd_email(args: argparse.Namespace) -> int:
    """Addresses are typed in by a person. Guessing them burns the mailbox."""
    conn = open_db()
    row = get_candidate(conn, args.id)
    if not row:
        return 1
    address = args.address.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", address):
        log(f"email: {address!r} does not look like an address")
        return 1
    clash = conn.execute("SELECT id, name FROM candidates WHERE email = ? "
                         "COLLATE NOCASE AND id != ?", (address, row["id"])).fetchone()
    if clash:
        log(f"email: already on candidate {clash['id']} ({clash['name']})")
        return 1
    set_fields(conn, row["id"], email=address, email_source=args.source or "")
    conn.execute(
        "INSERT INTO evidence(candidate_id, item, result, detail, source_url, checked_at)"
        " VALUES (?,'email_verified','yes',?,?,datetime('now'))"
        " ON CONFLICT(candidate_id, item) DO UPDATE SET detail=excluded.detail,"
        " source_url=excluded.source_url, checked_at=excluded.checked_at",
        (row["id"], address, args.source or ""))
    conn.commit()
    log(f"email: [{row['id']}] {address}")
    refresh_status(conn, row["id"])
    return 0


def age_days(stamp: str) -> int:
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return 10_000
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, (now_utc() - when).days)


def readiness(conn: sqlite3.Connection, cand_id: int) -> tuple[bool, list[str]]:
    """Everything standing between a candidate and `promote`."""
    row = conn.execute("SELECT * FROM candidates WHERE id = ?", (cand_id,)).fetchone()
    blockers: list[str] = []
    if not row:
        return False, ["no such candidate"]
    if row["status"] == "Excluded":
        blockers.append("excluded")
    if row["identity"] == "ambiguous":
        blockers.append("identity ambiguous, resolve before use")
    if not row["email"]:
        blockers.append("no verified email address")

    recorded = {e["item"]: e for e in conn.execute(
        "SELECT * FROM evidence WHERE candidate_id = ?", (cand_id,))}
    max_age = cfg_int("VERIFY_MAX_AGE_DAYS")
    for item, (_, required) in CHECKS.items():
        got = recorded.get(item)
        if not got:
            blockers.append(f"{item} not checked")
            continue
        if required and got["result"] == "no":
            blockers.append(f"{item} failed")
        if age_days(got["checked_at"]) > max_age:
            blockers.append(f"{item} stale ({age_days(got['checked_at'])}d)")
    return (not blockers), blockers


def refresh_status(conn: sqlite3.Connection, cand_id: int) -> None:
    row = conn.execute("SELECT * FROM candidates WHERE id = ?", (cand_id,)).fetchone()
    if not row or row["status"] in ("Promoted", "Excluded"):
        return
    ready, blockers = readiness(conn, cand_id)
    failed = [b for b in blockers if b.endswith("failed")]
    if failed:
        set_fields(conn, cand_id, status="Blocked", blocked_reason="; ".join(failed))
    elif ready:
        set_fields(conn, cand_id, status="Verified", blocked_reason="")
        log(f"  [{cand_id}] now Verified, all checks recorded")
    elif row["status"] == "Blocked" and not failed:
        set_fields(conn, cand_id, status="Discovered", blocked_reason="")
    conn.commit()


# --------------------------------------------------------------------------
# ranking
# --------------------------------------------------------------------------

def fit_prior(row: sqlite3.Row, theme: str) -> float:
    """A weak ordering hint, not a score. Topic overlap plus senior output."""
    overlap = terms(theme) & terms(f"{row['topics']} {row['theme']}")
    recency = 0.0
    if row["last_work_year"]:
        recency = max(0.0, 1.0 - (date.today().year - row["last_work_year"]) / 5.0)
    return len(overlap) + min(row["senior_works"], 6) / 3.0 + recency


def capacity(row: sqlite3.Row, checks: dict) -> str:
    """Can this lab actually take a student? Funding runway plus program seat."""
    seat = checks.get("program_faculty")
    program = seat["result"] if seat is not None else None
    if row["grant_state"] == "funded" and program == "yes":
        return "strong"
    if row["grant_state"] in ("funded", "ending") or program == "yes":
        return "partial"
    return "weak"


def cmd_rank(args: argparse.Namespace) -> int:
    conn = open_db()
    if args.set:
        return set_tiers(conn, args.set)

    rows = conn.execute(
        "SELECT * FROM candidates WHERE status IN ('Discovered','Verified') "
        "ORDER BY id").fetchall()
    if not rows:
        log("rank: no live candidates")
        return 0
    theme = args.theme or (rows[0]["theme"] if rows else "")
    scored = []
    for row in rows:
        checks = {e["item"]: e for e in conn.execute(
            "SELECT * FROM evidence WHERE candidate_id = ?", (row["id"],))}
        scored.append((fit_prior(row, theme), capacity(row, checks), row))
    scored.sort(key=lambda t: (-t[0], t[2]["id"]))

    if args.auto:
        for index, (_, cap, row) in enumerate(scored):
            tier = 1 if (index < max(1, len(scored) // 4) and cap == "strong") else \
                   2 if cap in ("strong", "partial") else 3
            set_fields(conn, row["id"], tier=tier, tier_source="auto",
                       tier_note=f"capacity {cap}")
        conn.commit()
        log(f"rank: provisional tiers set for {len(scored)} candidate(s). "
            f"They stay marked 'auto' until you confirm with --set.")

    print(f"{'id':>4}  {'tier':<5} {'cap':<8} {'fit':>5}  {'grants':<8} "
          f"{'sr':>3}  name / institution")
    print("-" * 96)
    for score, cap, row in scored:
        tier = f"{row['tier']}{'?' if row['tier_source'] == 'auto' else ''}" \
            if row["tier"] else "-"
        print(f"{row['id']:>4}  {tier:<5} {cap:<8} {score:>5.1f}  "
              f"{row['grant_state']:<8} {row['senior_works']:>3}  "
              f"{row['name'][:34]} / {row['institution'][:28]}")
    print("-" * 96)
    print("Sort into three piles, do not score out of a hundred:")
    print("  1 = write to this one   2 = plausible   3 = not this cycle")
    print("  advisor.py rank --set 12:1,7:1,3:2,9:3")
    return 0


def set_tiers(conn: sqlite3.Connection, spec: str) -> int:
    changed = 0
    for pair in re.findall(r"(\d+)\s*:\s*([123])", spec):
        cand_id, tier = int(pair[0]), int(pair[1])
        if not conn.execute("SELECT 1 FROM candidates WHERE id = ?", (cand_id,)).fetchone():
            log(f"rank: no candidate {cand_id}")
            continue
        set_fields(conn, cand_id, tier=tier, tier_source="human")
        changed += 1
    conn.commit()
    if not changed:
        log("rank: nothing matched. Format is --set 12:1,7:2")
        return 1
    log(f"rank: {changed} tier(s) set")
    return 0


# --------------------------------------------------------------------------
# promotion into the outreach table
# --------------------------------------------------------------------------

def program_for(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
    if row["program_id"]:
        return conn.execute("SELECT * FROM programs WHERE id = ?",
                            (row["program_id"],)).fetchone()
    return conn.execute("SELECT * FROM programs WHERE institution = ? COLLATE NOCASE"
                        " ORDER BY id LIMIT 1", (row["institution"],)).fetchone()


def program_load(conn: sqlite3.Connection, program: sqlite3.Row) -> int:
    """How many people we have already written to inside one umbrella program.

    Faculty in the same program talk to each other. Six near-identical emails
    landing in one department reads as a campaign no matter how good each one is.
    """
    return conn.execute(
        "SELECT COUNT(*) FROM candidates c WHERE c.status = 'Promoted' AND ("
        " c.program_id = ? OR (c.program_id IS NULL AND c.institution = ? COLLATE NOCASE))",
        (program["id"], program["institution"])).fetchone()[0]


def research_topic_line(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """What outreach.py will hand the model as `research_topic`."""
    if row["topics"]:
        return row["topics"].split(";")[0].strip()
    work = conn.execute(
        "SELECT title FROM works WHERE candidate_id = ? AND position = 'last'"
        " ORDER BY year DESC LIMIT 1", (row["id"],)).fetchone()
    return (work["title"] if work else row["theme"])[:200]


def cmd_promote(args: argparse.Namespace) -> int:
    conn = open_db()
    query = ("SELECT * FROM candidates WHERE status = 'Verified'"
             + (" AND tier <= ?" if args.tier else "") + " ORDER BY tier, id")
    rows = conn.execute(query, (args.tier,) if args.tier else ()).fetchall()
    if args.id:
        rows = [r for r in rows if r["id"] == args.id] or \
            ([get_candidate(conn, args.id)] if get_candidate(conn, args.id) else [])
    if not rows:
        log("promote: nothing Verified. Run `status` to see what is missing.")
        return 0

    promoted = skipped = 0
    for row in rows:
        ready, blockers = readiness(conn, row["id"])
        if not ready:
            log(f"promote: [{row['id']}] {row['name']} blocked: {'; '.join(blockers)}")
            skipped += 1
            continue
        if not row["tier"]:
            log(f"promote: [{row['id']}] {row['name']} has no tier, run `rank` first")
            skipped += 1
            continue
        program = program_for(conn, row)
        if program:
            load = program_load(conn, program)
            if load >= program["cap"]:
                log(f"promote: [{row['id']}] {row['name']} skipped, "
                    f"{program['institution']} / {program['name']} already has "
                    f"{load} of {program['cap']} contacted")
                skipped += 1
                continue
        topic = research_topic_line(conn, row)
        try:
            conn.execute(
                "INSERT INTO professors(name, email, research_topic, status, notes)"
                " VALUES (?,?,?,'Pending',?)",
                (row["name"], row["email"], topic,
                 f"advisor candidate {row['id']}, tier {row['tier']}, "
                 f"grants {row['grant_state']}"))
        except sqlite3.IntegrityError:
            log(f"promote: [{row['id']}] {row['email']} already in the outreach table")
            set_fields(conn, row["id"], status="Promoted")
            conn.commit()
            continue
        set_fields(conn, row["id"], status="Promoted")
        conn.commit()
        promoted += 1
        log(f"promote: [{row['id']}] {row['name']} -> Pending ({topic[:50]})")
    log(f"promote: {promoted} promoted, {skipped} skipped. "
        f"Now: outreach.py draft")
    return 0


def cmd_exclude(args: argparse.Namespace) -> int:
    conn = open_db()
    row = get_candidate(conn, args.id)
    if not row:
        return 1
    set_fields(conn, row["id"], status="Excluded",
               blocked_reason=args.reason or "excluded manually")
    conn.commit()
    log(f"exclude: [{row['id']}] {row['name']} will not resurface in discover")
    return 0


# --------------------------------------------------------------------------
# call preparation
# --------------------------------------------------------------------------

QUESTION_BANK = [
    ("their work", [
        "Which direction in {topic} are you most likely to push next?",
        "What is currently the hardest part of that problem for the lab?",
        "How much of the work is method development versus application?",
    ]),
    ("the lab", [
        "How large is the group now, and how is it split between students and postdocs?",
        "How do projects usually get assigned to a new student?",
        "How often do you meet students one to one?",
    ]),
    ("admissions", [
        "Which PhD program would I apply to in order to be able to rotate with you?",
        "Are you expecting to take a student in the next cycle?",
        "Is there anything in an application you weigh more heavily than the rest?",
    ]),
    ("outcomes", [
        "Where have your recent students gone after the PhD?",
        "What do the students who do well in your lab tend to have in common?",
    ]),
]

# Deliberately not asked. Each one either puts the professor on the spot or
# asks them to do something admissions controls, not them.
AVOID = [
    "Will you write to admissions for me?",
    "Can you guarantee me a rotation or a place?",
    "What are my chances of getting in?",
    "Anything already answered on the lab website.",
]


def cmd_brief(args: argparse.Namespace) -> int:
    """Everything known about one person, assembled for a call."""
    conn = open_db()
    row = None
    if str(args.who).isdigit():
        row = conn.execute("SELECT * FROM candidates WHERE id = ?",
                           (int(args.who),)).fetchone()
    if not row:
        row = conn.execute("SELECT * FROM candidates WHERE email = ? COLLATE NOCASE",
                           (str(args.who),)).fetchone()
    if not row:
        log(f"brief: no candidate matching {args.who!r}")
        return 1

    prof = conn.execute("SELECT * FROM professors WHERE email = ? COLLATE NOCASE",
                        (row["email"] or "",)).fetchone()
    topic = (row["topics"] or row["theme"] or "your work").split(";")[0].strip()

    print("=" * 74)
    print(f"CALL BRIEF: {row['name']}")
    print(f"{row['institution']}")
    if prof and prof["meeting_at"]:
        local = datetime.fromisoformat(prof["meeting_at"]).astimezone()
        print(f"meeting: {local:%A %d %B %Y, %H:%M %Z}")
    if row["email"]:
        print(f"email:   {row['email']}")
    print("=" * 74)

    works = conn.execute(
        "SELECT * FROM works WHERE candidate_id = ? ORDER BY year DESC LIMIT 6",
        (row["id"],)).fetchall()
    if works:
        print("\nTHEIR RECENT WORK")
        for work in works:
            role = {"first": "first author", "last": "senior author"}.get(
                work["position"], work["position"] or "author")
            print(f"  {work['year'] or '????'}  {work['title'][:64]}")
            print(f"        {work['venue'][:50]}  ({role}"
                  + (", corresponding" if work["corresponding"] else "") + ")")

    grants = conn.execute(
        "SELECT * FROM grants WHERE candidate_id = ? ORDER BY end_date DESC",
        (row["id"],)).fetchall()
    if grants:
        print("\nFUNDING")
        for grant in grants:
            money = f"${grant['amount']:,}" if grant["amount"] else "amount unstated"
            print(f"  {grant['core_num']}  {grant['agency']}  "
                  f"{grant['start_date']} to {grant['end_date']}  {money}")
            if grant["title"]:
                print(f"        {grant['title'][:62]}")
    else:
        print(f"\nFUNDING\n  none found in RePORTER ({row['identity_note'] or 'not checked'})")

    checks = conn.execute(
        "SELECT * FROM evidence WHERE candidate_id = ? ORDER BY item", (row["id"],)).fetchall()
    if checks:
        print("\nWHAT WAS VERIFIED, AND WHERE")
        for check in checks:
            print(f"  {check['result']:<8} {check['item']:<22} "
                  f"{age_days(check['checked_at'])}d ago")
            if check["source_url"]:
                print(f"           {check['source_url'][:58]}")
            if check["detail"]:
                print(f"           note: {check['detail'][:58]}")

    if prof:
        print("\nTHE THREAD")
        print(f"  status {prof['status']}"
              + (f", sent {prof['sent_at'][:10]}" if prof["sent_at"] else "")
              + (f", replied {prof['replied_at'][:10]}" if prof["replied_at"] else ""))
        if prof["last_intent"]:
            print(f"  their last reply read as: {prof['last_intent']}")
        if prof["last_reply"]:
            excerpt = " ".join(prof["last_reply"].split())[:300]
            print(f"  \"{excerpt}\"")

    print("\nASK THEM")
    for heading, questions in QUESTION_BANK:
        print(f"  {heading}:")
        for question in questions:
            print(f"    - {question.format(topic=topic)}")
    print("\nDO NOT ASK")
    for item in AVOID:
        print(f"    - {item}")

    print("\nAFTER THE CALL, a thank-you to adapt:")
    print("-" * 74)
    print(thank_you_draft(row["name"], topic))
    print("-" * 74)
    return 0


def thank_you_draft(name: str, topic: str) -> str:
    _, _, last = split_name(name)
    return "\n".join([
        f"Dear Professor {last},",
        "",
        f"Thank you for the time today. The part about {topic} was the most "
        f"useful thing I have heard while working out where to apply, and it "
        f"changed how I am thinking about my own plan.",
        "",
        "[One sentence on a specific thing they said, and what you will do about it.]",
        "",
        "I will follow the application route you described. Thank you again.",
        "",
        env("SENDER_NAME") or "(set SENDER_NAME)",
    ])


def cmd_sync(args: argparse.Namespace) -> int:
    """Pull outreach outcomes back into the candidate list.

    A lab that said no, or that is not taking students, should never come back
    out of `discover` next time the theme is searched.
    """
    conn = open_db()
    rows = conn.execute(
        "SELECT c.id cid, c.name, p.status, p.last_intent, p.notes FROM candidates c"
        " JOIN professors p ON p.email = c.email COLLATE NOCASE"
        " WHERE c.status != 'Excluded'").fetchall()
    closed = 0
    for row in rows:
        terminal = row["last_intent"] == "Hard No" or (
            row["status"] == "Closed" and "not accepting" in (row["notes"] or "").lower())
        if terminal:
            reason = row["notes"] or f"outreach ended: {row['last_intent'] or row['status']}"
            conn.execute("UPDATE candidates SET status='Excluded', blocked_reason=?,"
                         " updated_at=datetime('now') WHERE id=?", (reason[:200], row["cid"]))
            closed += 1
            log(f"sync: excluded [{row['cid']}] {row['name']} ({reason[:50]})")
    conn.commit()
    log(f"sync: {closed} candidate(s) excluded from future discovery")
    return 0


# --------------------------------------------------------------------------
# programs and status
# --------------------------------------------------------------------------

def cmd_programs(args: argparse.Namespace) -> int:
    conn = open_db()
    if args.add:
        institution, _, name = args.add.partition(":")
        if not institution.strip() or not name.strip():
            log("programs: use --add 'Institution:Program name'")
            return 1
        conn.execute("INSERT OR IGNORE INTO programs(institution, name, url, cap)"
                     " VALUES (?,?,?,?)",
                     (institution.strip(), name.strip(), args.url or "",
                      args.cap or cfg_int("PROGRAM_CAP")))
        conn.commit()
        log(f"programs: added {institution.strip()} / {name.strip()}")
    rows = conn.execute("SELECT * FROM programs ORDER BY institution, name").fetchall()
    if not rows:
        print("No programs yet. advisor.py programs --add 'Stanford:Cancer Biology'")
        return 0
    for row in rows:
        print(f"[{row['id']:>3}] {row['institution']} / {row['name']}  "
              f"cap {program_load(conn, row)}/{row['cap']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    conn = open_db()
    total = conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
    if not total:
        print("No candidates. advisor.py discover --theme '...'")
        return 0
    print(f"{'candidates':<14}{total}")
    for status in CAND_STATUSES:
        count = conn.execute("SELECT COUNT(*) FROM candidates WHERE status = ?",
                             (status,)).fetchone()[0]
        print(f"  {status:<12}{count}")

    rows = conn.execute(
        "SELECT * FROM candidates WHERE status IN ('Discovered','Blocked') ORDER BY id"
    ).fetchall()
    if rows:
        print("\nwaiting on a person:")
        for row in rows:
            _, blockers = readiness(conn, row["id"])
            print(f"  [{row['id']:>3}] {row['name'][:30]:<30} "
                  f"{'; '.join(blockers[:3])[:56]}")
    ready = conn.execute(
        "SELECT COUNT(*) FROM candidates WHERE status = 'Verified'").fetchone()[0]
    if ready:
        print(f"\n{ready} verified and ready to promote")
    stale = conn.execute(
        "SELECT COUNT(DISTINCT candidate_id) FROM evidence WHERE "
        "julianday('now') - julianday(checked_at) > ?",
        (cfg_int("VERIFY_MAX_AGE_DAYS"),)).fetchone()[0]
    if stale:
        print(f"{stale} candidate(s) have checks older than "
              f"{cfg_int('VERIFY_MAX_AGE_DAYS')} days and need re-checking")
    return 0


# --------------------------------------------------------------------------
# plumbing
# --------------------------------------------------------------------------

def open_db() -> sqlite3.Connection:
    conn = db_connect()
    db_init(conn)
    conn.executescript(ADVISOR_SCHEMA)
    conn.commit()
    return conn


def set_fields(conn: sqlite3.Connection, cand_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE candidates SET {cols}, updated_at = datetime('now')"
                 f" WHERE id = ?", (*fields.values(), cand_id))


def get_candidate(conn: sqlite3.Connection, cand_id: int) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM candidates WHERE id = ?", (cand_id,)).fetchone()
    if not row:
        log(f"no candidate with id {cand_id}")
    return row


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="advisor",
        description="Evidence pipeline: discover, verify, rank, promote into "
                    "outreach.py. Machine facts are fetched; the rest is checked "
                    "by a person and recorded with its source.")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--db", help="override DB_PATH")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the advisor tables").set_defaults(
        func=lambda a: (open_db(), log("init: advisor tables ready"))[1] or 0)

    p_prog = sub.add_parser("programs", help="umbrella programs and their caps")
    p_prog.add_argument("--add", help="'Institution:Program name'")
    p_prog.add_argument("--url")
    p_prog.add_argument("--cap", type=int, help="max contacts in this program")
    p_prog.set_defaults(func=cmd_programs)

    p_disc = sub.add_parser("discover", help="find senior authors in a theme")
    p_disc.add_argument("--theme", required=True, help="research theme to search")
    p_disc.add_argument("--institution", help="one institution, overrides the env list")
    p_disc.add_argument("--from-year", type=int)
    p_disc.add_argument("--min-works", type=int)
    p_disc.add_argument("--page-size", type=int)
    p_disc.add_argument("--refresh", action="store_true", help="bypass the cache")
    p_disc.set_defaults(func=cmd_discover)

    p_enr = sub.add_parser("enrich", help="NIH grants and PubMed, with disambiguation")
    p_enr.add_argument("--id", type=int)
    p_enr.add_argument("--limit", type=int, default=25)
    p_enr.add_argument("--skip-pubmed", action="store_true")
    p_enr.add_argument("--refresh", action="store_true")
    p_enr.set_defaults(func=cmd_enrich)

    p_chk = sub.add_parser("checklist", help="what to open and what to record")
    p_chk.add_argument("id", type=int)
    p_chk.set_defaults(func=cmd_checklist)

    p_ver = sub.add_parser("verify", help="record one human check")
    p_ver.add_argument("id", type=int)
    p_ver.add_argument("--item", required=True, choices=list(CHECKS))
    p_ver.add_argument("--result", required=True, choices=RESULTS)
    p_ver.add_argument("--url", help="where you saw it, required unless unclear")
    p_ver.add_argument("--detail")
    p_ver.set_defaults(func=cmd_verify)

    p_mail = sub.add_parser("email", help="record a manually found address")
    p_mail.add_argument("id", type=int)
    p_mail.add_argument("address")
    p_mail.add_argument("--source", help="the page you copied it from")
    p_mail.set_defaults(func=cmd_email)

    p_rank = sub.add_parser("rank", help="three piles, not a hundred points")
    p_rank.add_argument("--theme", help="theme to measure fit against")
    p_rank.add_argument("--auto", action="store_true", help="provisional tiers")
    p_rank.add_argument("--set", help="'12:1,7:2,3:3'")
    p_rank.set_defaults(func=cmd_rank)

    p_pro = sub.add_parser("promote", help="verified candidates -> outreach Pending")
    p_pro.add_argument("--tier", type=int, help="only this tier or better")
    p_pro.add_argument("--id", type=int)
    p_pro.set_defaults(func=cmd_promote)

    p_exc = sub.add_parser("exclude", help="never resurface this candidate")
    p_exc.add_argument("id", type=int)
    p_exc.add_argument("--reason")
    p_exc.set_defaults(func=cmd_exclude)

    p_brief = sub.add_parser("brief", help="call brief from stored evidence")
    p_brief.add_argument("who", help="candidate id or email address")
    p_brief.set_defaults(func=cmd_brief)

    sub.add_parser("sync", help="pull outreach outcomes back into the candidate list"
                   ).set_defaults(func=cmd_sync)
    sub.add_parser("status", help="pipeline state").set_defaults(func=cmd_status)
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
    except urllib.error.HTTPError as exc:
        log(f"http {exc.code} from {exc.url}: {exc.reason}")
        return 1
    except urllib.error.URLError as exc:
        log(f"network error: {exc.reason}. Every source here needs internet.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
