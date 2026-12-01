#!/usr/bin/env python3
"""Daily internship watcher: scans GitHub internship lists, scores new postings against
your preferences, and appends the best ones to a Google Sheet via an Apps Script webhook.

Subcommands:
  fetch   Pull all sources, filter, score, dedupe against seen-state and the sheet,
          write candidates.json (ranked). Prints a compact table.
  post    Append a JSON list of rows (default: selected.json) to the sheet and mark
          every fetched candidate as seen.
  ping    Check the webhook config works (reads existing sheet rows).

Config (env vars take precedence over config.json):
  JOB_WATCHER_WEBHOOK_URL, JOB_WATCHER_TOKEN
  JOB_WATCHER_TERMS          comma-separated terms to consider, e.g. "W27,S27" (default) or
                             "S27,F27". Postings for any other term are dropped.
  JOB_WATCHER_PRIORITY_TERM  which term in JOB_WATCHER_TERMS gets the bigger score boost;
                             defaults to the first term listed.
  JOB_WATCHER_PREFER_CANADA  1 (default) or 0
Seen-state is kept in the sheet's hidden _seen tab, so runs can be stateless (cloud).

Stdlib only.
"""
import html
import os
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CANDIDATES_PATH = HERE / "candidates.json"
CONFIG_PATH = HERE / "config.json"

def load_config():
    cfg = {}
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
    except Exception:
        pass
    env = os.environ
    terms_raw = env.get("JOB_WATCHER_TERMS") or cfg.get("terms") or "W27,S27"
    terms = [t.strip().upper() for t in terms_raw.split(",") if t.strip()]
    return {
        "webhook_url": env.get("JOB_WATCHER_WEBHOOK_URL") or cfg.get("webhook_url", ""),
        "token": env.get("JOB_WATCHER_TOKEN") or cfg.get("token", ""),
        "terms": terms,
        "priority_term": (env.get("JOB_WATCHER_PRIORITY_TERM") or cfg.get("priority_term") or (terms[0] if terms else "W27")).upper(),
        "prefer_canada": str(env.get("JOB_WATCHER_PREFER_CANADA", cfg.get("prefer_canada", "1"))).lower() not in ("0", "false", "no"),
    }


# Normally only postings this recent (days) are considered. Seen-state is the primary
# dedupe; this just bounds the window and ignores stale re-shuffles.
RECENT_DAYS = 3
# If nothing unseen was posted within RECENT_DAYS, fall back to postings up to this old.
MAX_AGE_DAYS = 7
TOP_N_CANDIDATES = 30

SIMPLIFY_JSON = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json"
CANADA_MD = "https://raw.githubusercontent.com/negarprh/Canadian-Tech-Internships-2027/main/README.md"
SPEEDY = [
    ("speedyapply-SWE", "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/README.md"),
    ("speedyapply-SWE-intl", "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/INTERN_INTL.md"),
    ("speedyapply-AI", "https://raw.githubusercontent.com/speedyapply/2027-AI-College-Jobs/main/README.md"),
    ("speedyapply-AI-intl", "https://raw.githubusercontent.com/speedyapply/2027-AI-College-Jobs/main/INTERN_INTL.md"),
]

NOW = datetime.now(timezone.utc)

# ---------------------------------------------------------------- helpers

def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "job-watcher"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s)).replace(" ", " ").strip()


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def norm_company(s):
    s = norm(s)
    s = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|technologies|technology|group|the)\b", " ", s)
    return re.sub(r"\s+", "", s)


def norm_url(u):
    if not u:
        return ""
    p = urllib.parse.urlsplit(u.strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
         if not k.lower().startswith("utm") and k.lower() not in ("ref", "embed", "source")]
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"),
                                    urllib.parse.urlencode(q), ""))


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default

# ---------------------------------------------------------------- classification

CA_PAT = re.compile(
    r"\b(canada|ontario|quebec|québec|british columbia|alberta|toronto|waterloo|kitchener|ottawa|"
    r"montr[eé]al|vancouver|calgary|edmonton|markham|mississauga|burnaby|halifax|winnipeg|"
    r"victoria|kanata|oakville|brampton|vaughan|richmond hill|guelph|hamilton|london, on)\b"
    r"|,\s*(on|qc|bc|ab|ns|mb|sk|nb)\b", re.I)

EXCLUDE_ROLE = re.compile(
    r"\b(hardware|mechanical|electrical|civil|chemical|pcb|pcba|asic|fpga|rtl|analog|rf|"
    r"manufacturing|process engineer|sales|marketing|recruit|finance|accounting|legal|"
    r"product manag|program manag|project manag|business analyst|designer|ux|ui/ux|"
    r"trader|trading intern|supply chain|operations intern|hr |human resources|optical|"
    r"ecu|avionics|aerospace engineer|structural|materials|biomedical|"
    r"phd|ph\.d|master'?s|ms/phd|mba|new grad|graduate program|apprentice(ship)?)\b", re.I)

# A location string that names a country outside the US and Canada ("London, UK", "Paris, France",
# "Singapore"). Postings whose every location matches are dropped. "London, ON" and "New Mexico"
# are deliberately not matched.
ABROAD_PAT = re.compile(
    r"\b(uk|united kingdom|england|scotland|wales|northern ireland|ireland|france|germany|"
    r"(the )?netherlands|switzerland|spain|italy|portugal|poland|czechia|czech republic|hungary|"
    r"romania|austria|belgium|sweden|denmark|norway|finland|estonia|lithuania|latvia|luxembourg|"
    r"greece|turkey|serbia|croatia|bulgaria|ukraine|israel|uae|united arab emirates|india|"
    r"sri lanka|pakistan|bangladesh|china|hong kong|taiwan|singapore|japan|(south )?korea|vietnam|"
    r"malaysia|indonesia|philippines|thailand|australia|new zealand|brazil|(?<!new )mexico|"
    r"colombia|argentina|chile|peru|egypt|nigeria|kenya|south africa)\s*$", re.I)

# Postings that require the applicant to already be in their graduating year; the title rarely
# says this, but it's a hard "can't apply" when it does, unlike the soft scoring below.
GRAD_YEAR_EXCLUDE = re.compile(
    r"\b(class of|graduating|expected graduation)\D{0,12}20(2[5-8])\b|"
    r"\bsenior[- ]year\b|\bfinal[- ]year\b|\brising senior\b", re.I)

# Titles centered on mobile app dev (iOS/Android/React Native) - weak personal fit, not a hard
# exclude since e.g. "Software Engineer, Mobile Platform" can still be backend-adjacent.
MOBILE_FOCUS = re.compile(r"\b(ios|android|swift|kotlin|react native|mobile app)\b", re.I)

ML_PAT = re.compile(r"\b(machine learning|ml|ai|artificial intelligence|deep learning|llm|"
                    r"computer vision|nlp|applied scien|research engineer|genai|perception)\b", re.I)
SWE_PAT = re.compile(r"\b(software|developer|swe|sde|backend|back end|full ?stack|frontend|"
                     r"front end|platform engineer|infrastructure|devops|sre|site reliability|"
                     r"mobile|cloud engineer|web|programmer|application develop)\b", re.I)
GENERIC_ENG = re.compile(r"\b(engineer|engineering)\b", re.I)
SOFTWARE_CATS = {"Software", "Software Engineering", "AI/ML/Data", "Data Science, AI & Machine Learning"}
# 8+ month commitments ("8 months", "8-month", "12 month", "6-8 months", "fall/winter"); "4 or 8
# months" still allows 4. Many extended co-ops (esp. Canadian) never spell out the length in the
# listing at all - see FLEX_4/duration below, which flags that case for caution instead.
LONG_TERM = re.compile(r"\b(8|12|16)[ -]?months?\b|\b(eight|twelve|sixteen)[ -]?months?\b|\b8[ -]?mo\b|"
                       r"\bextended\b|\boff[- ]cycle\b|\bfall\s*/\s*winter\b|\bwinter\s*/\s*summer\b", re.I)
FLEX_4 = re.compile(r"\b4[\s_-]*(or|/|to|-)[\s_-]*8\b|\b(4|four)[ -]?months?\b", re.I)
LOW_FIT = re.compile(r"\b(analyst|firmware|embedded|solutions engineer|support engineer|it intern)\b", re.I)
DATA_PAT = re.compile(r"\b(data scien|data engineer|analytics engineer)\b", re.I)
QA_PAT = re.compile(r"\b(qa|quality assurance|test|tester|verification|validation)\b", re.I)
# Common ML/infra/backend keywords -> small relevance bonus
FIT_PAT = re.compile(r"\b(pytorch|infrastructure|platform|backend|back end|full ?stack|devops|"
                     r"ci/cd|cloud|distributed|ml ?ops|mlops|inference|llm|agent|developer tools|"
                     r"compiler|kubernetes|data platform)\b", re.I)


def role_kind(title, category=""):
    if EXCLUDE_ROLE.search(title) or GRAD_YEAR_EXCLUDE.search(title):
        return None
    if ML_PAT.search(title):
        return "ML"
    if DATA_PAT.search(title):
        return "DS"
    if SWE_PAT.search(title):
        return "SWE"
    # bare "Engineering Intern" only counts when Simplify filed it under software
    if GENERIC_ENG.search(title) and category in SOFTWARE_CATS:
        return "SWE"
    return None


def title_key(title):
    t = norm(title)
    t = re.sub(r"\b(winter|summer|spring|fall|autumn)\b|\b20\d\d\b|\b(co op|coop|intern|internship|"
               r"\d+ ?months?|4|8|12|16)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


TERM_ORDER = ("W27", "S27", "F27")
# Season named together with 2027 (English and French), in TERM_ORDER.
TERM_WITH_YEAR = {
    "W27": re.compile(r"(winter|hiver)\b[^|]{0,20}2027|2027[^|]{0,5}(winter|hiver)|"
                      r"jan(uary)?\.?\s*(-|–|to)?\s*\w*\s*2027|spring\s*2027|\bw27\b"),
    "S27": re.compile(r"(summer|été)\b[^|]{0,20}2027|2027[^|]{0,5}(summer|été)|may\s*2027|\bs27\b"),
    "F27": re.compile(r"(fall|autumn|automne)\b[^|]{0,20}2027|2027[^|]{0,5}(fall|autumn|automne)|"
                      r"sept(ember)?\s*2027|\bf27\b"),
}
# A bare season word with no year. The sources are 2027 lists, so this still names the 2027 term.
# Bare "spring" is left out: "Spring Boot" is far more common in titles than a Spring term.
TERM_BARE = {
    "W27": re.compile(r"\b(winter|hiver)\b"),
    "S27": re.compile(r"\b(summer|été)\b"),
    "F27": re.compile(r"\b(fall|autumn|automne)\b"),
}


def terms_from_text(text):
    """2027 terms a title names, in TERM_ORDER; ["OLD"] if it only names 2026; [] if none."""
    t = text.lower()
    found = [k for k in TERM_ORDER if TERM_WITH_YEAR[k].search(t)]
    if found:
        return found
    if "2026" in t:
        return ["OLD"]
    return [k for k in TERM_ORDER if TERM_BARE[k].search(t)]


def pick_term(found, cfg):
    """The term to file a posting under: the priority term if it's among `found`, else the first
    configured one, else the first found (which the caller then drops). None if `found` is empty."""
    wanted = [t for t in found if t in cfg["terms"]]
    if cfg["priority_term"] in wanted:
        return cfg["priority_term"]
    return (wanted or found or [None])[0]


def also_open_note(found, term):
    others = [t for t in dict.fromkeys(found) if t != term and t != "OLD"]
    return f"also open for {'/'.join(others)}" if others else ""


def all_abroad(locs):
    locs = [l.strip() for l in locs if l and l.strip()]
    return bool(locs) and all(ABROAD_PAT.search(l) and not CA_PAT.search(l) for l in locs)


def short_location(locs):
    """Collapse a list of location strings to the style used in the sheet."""
    locs = [l.strip() for l in locs if l and l.strip()]
    if not locs:
        return "?"
    ca = [l for l in locs if CA_PAT.search(l)]
    pick = ca if ca else locs
    cities = []
    for l in pick:
        if re.search(r"remote", l, re.I):
            c = "Remote" + (" (Canada)" if CA_PAT.search(l) else "")
        else:
            c = re.split(r",", l)[0].strip()
            c = {"SF": "San Francisco", "NYC": "NYC", "New York City": "NYC", "New York": "NYC"}.get(c, c)
        if c not in cities:
            cities.append(c)
    s = ", ".join(cities[:3]) + (f" +{len(cities) - 3}" if len(cities) > 3 else "")
    if len(locs) > len(pick):
        s += " (+US)"
    return s

# ---------------------------------------------------------------- sources

# Simplify term tags -> (term, note), in precedence order when the priority term isn't among them.
SIMPLIFY_TERM_TAGS = [
    ("Winter 2027", "W27", ""),
    ("Spring 2027", "W27", "US 'Spring 2027' (~Jan-May)"),
    # New postings tagged Winter 2026 are almost always the upcoming winter.
    ("Winter 2026", "W27", "tagged 'Winter 2026' - verify start date"),
    ("Summer 2027", "S27", ""),
    ("Fall 2027", "F27", ""),
]


def from_simplify(cfg):
    out = []
    data = json.loads(get(SIMPLIFY_JSON))
    cutoff = (NOW - timedelta(days=MAX_AGE_DAYS)).timestamp()
    for x in data:
        if not x.get("active") or not x.get("is_visible", True):
            continue
        if (x.get("date_posted") or 0) < cutoff:
            continue
        if x.get("sponsorship") == "U.S. Citizenship is Required":
            continue
        degrees = x.get("degrees") or []
        if degrees and "Bachelor's" not in degrees:
            continue
        tags = x.get("terms") or []
        # A listing can carry several terms ("Summer 2027, Fall 2027"); file it under the priority
        # term when that's one of them, so multi-term postings aren't lost to an earlier term.
        tagged = [(code, note) for tag, code, note in SIMPLIFY_TERM_TAGS if tag in tags]
        if tagged:
            found = [code for code, _ in tagged]
            term = pick_term(found, cfg)
            note = next(n for code, n in tagged if code == term)
            note = "; ".join(s for s in (note, also_open_note(found, term)) if s)
        else:
            term, note = pick_term(terms_from_text(x.get("title", "")), cfg), ""
        if term not in cfg["terms"]:
            continue
        out.append(dict(
            source="Simplify", company=x.get("company_name", ""), title=x.get("title", ""),
            locations=x.get("locations") or [], term=term, url=x.get("url", ""),
            posted=datetime.fromtimestamp(x["date_posted"], timezone.utc).date().isoformat(),
            category=x.get("category", ""), note=note, top_company=False,
        ))
    return out


def term_for_title(title, cfg):
    """(term, note) for a list row whose only term signal is its title, or (None, "") to drop it.
    A title naming no season gets the priority term marked uncertain ("F27?"): these are 2027
    lists, but most such postings are for the main summer cycle, so it needs checking."""
    found = terms_from_text(title)
    if not found:
        return cfg["priority_term"] + "?", "season not stated"
    term = pick_term(found, cfg)
    if term not in cfg["terms"]:
        return None, ""
    return term, also_open_note(found, term)


def from_canada(cfg):
    out = []
    md = get(CANADA_MD)
    last_company = ""
    cutoff = (NOW - timedelta(days=MAX_AGE_DAYS)).date()
    for line in md.splitlines():
        if not line.startswith("|") or "---" in line or line.startswith("| Company"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        company, role, loc, apply_cell, date_s = cells[:5]
        company = strip_tags(re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", company)).strip("* ")
        if company in ("↳", ""):
            company = last_company
        else:
            last_company = company
        m = re.search(r"\]\((https?://[^)\s]+)\)\s*$", apply_cell) or re.search(r"\((https?://[^)\s]+)\)", apply_cell)
        if not m or "🔒" in apply_cell:
            continue
        try:
            posted = datetime.strptime(date_s.strip(), "%b %d, %Y").date()
        except ValueError:
            continue
        if posted < cutoff:
            continue
        term, note = term_for_title(strip_tags(role), cfg)
        if term is None:
            continue
        out.append(dict(source="Canadian-Tech-Internships", company=company, title=strip_tags(role),
                        locations=[strip_tags(loc)], term=term, url=m.group(1),
                        posted=posted.isoformat(), category="", note=note, top_company=False))
    return out


def from_speedy(name, url, cfg):
    out = []
    md = get(url)
    section = ""
    for line in md.splitlines():
        if "TABLE_FAANG_START" in line:
            section = "FAANG"
        elif "TABLE_QUANT_START" in line:
            section = "QUANT"
        elif re.search(r"TABLE_.*_START", line):
            section = "OTHER"
        if not line.startswith("| <") and not line.startswith("| **"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        company = strip_tags(cells[0])
        title = strip_tags(cells[1])
        loc = strip_tags(cells[2])
        link = re.search(r'href="([^"]+)"', cells[-2])
        age = re.match(r"(\d+)d", cells[-1].strip())
        if not link or not age:
            continue
        days = int(age.group(1))
        if days > MAX_AGE_DAYS:
            continue
        # The INTERN_INTL lists are non-US; only their Canadian rows are of use (the rest are
        # Europe/Asia, often without a country, e.g. "Berlin", so ABROAD_PAT can't catch them).
        if url.endswith("INTERN_INTL.md") and not CA_PAT.search(loc):
            continue
        term, note = term_for_title(title, cfg)
        if term is None:
            continue
        out.append(dict(source=name, company=company, title=title, locations=[loc], term=term,
                        url=link.group(1), posted=(NOW - timedelta(days=days)).date().isoformat(),
                        category="", note=note, top_company=(section == "FAANG")))
    return out

# ---------------------------------------------------------------- scoring

def score(c, cfg):
    s = 0
    reasons = []
    base_term = c["term"].rstrip("?")
    uncertain = c["term"].endswith("?")
    if base_term == cfg["priority_term"]:
        s += 25 if uncertain else 40
    else:
        s += 15 if uncertain else 20
    loc_text = " ".join(c["locations"])
    c["canada"] = bool(CA_PAT.search(loc_text))
    if c["canada"] and cfg["prefer_canada"]:
        s += 30
        reasons.append("Canada")
    elif re.search(r"remote", loc_text, re.I):
        s += 8
        reasons.append("Remote")
    kind = c["kind"]
    s += {"ML": 22, "SWE": 20, "DS": 8}[kind]
    if FIT_PAT.search(c["title"]):
        s += 5
        reasons.append("resume fit")
    if QA_PAT.search(c["title"]) and kind != "ML":
        s -= 8
    if LOW_FIT.search(c["title"]):
        s -= 10
    if MOBILE_FOCUS.search(c["title"]):
        s -= 12
    title_url = c["title"] + " " + c["url"]
    duration_stated = bool(LONG_TERM.search(title_url) or FLEX_4.search(title_url))
    c["long_term"] = bool(LONG_TERM.search(title_url)) and not FLEX_4.search(title_url)
    if c["long_term"]:
        s -= 25
        c["note"] = "; ".join(x for x in (c["note"], "8+ month term") if x)
    elif not duration_stated:
        # Listing doesn't say how long the term is; several past "4-month" assumptions turned
        # out to be 8-month co-ops once opened, so treat unstated length as a mild risk, not a pass.
        s -= 5
        c["note"] = "; ".join(x for x in (c["note"], "duration not stated - verify not 8-month") if x)
    if c["top_company"] or "🔥" in c.get("raw_company", ""):
        s += 10
        reasons.append("top co.")
    if len(c["sources"]) > 1:
        s += 3
    c["score"] = s
    c["reasons"] = reasons
    return c

# ---------------------------------------------------------------- sheet webhook

def webhook_cfg():
    cfg = load_config()
    if not cfg["webhook_url"] or not cfg["token"]:
        sys.exit("Missing webhook_url/token (set JOB_WATCHER_WEBHOOK_URL / JOB_WATCHER_TOKEN or config.json)")
    return cfg


def sheet_state():
    """-> (existing rows, seen dict) from the sheet."""
    cfg = webhook_cfg()
    url = cfg["webhook_url"] + "?" + urllib.parse.urlencode({"token": cfg["token"]})
    res = json.loads(get(url))
    if not res.get("ok"):
        sys.exit(f"Webhook error: {res.get('error')}")
    return res["rows"], res.get("seen", {})


def post_payload(payload):
    cfg = webhook_cfg()
    body = json.dumps({"token": cfg["token"], **payload}).encode()
    req = urllib.request.Request(cfg["webhook_url"], data=body,
                                 headers={"Content-Type": "application/json"})
    # Apps Script answers POST with a 302 to googleusercontent; urllib follows it as a GET,
    # which is exactly how the result is meant to be fetched.
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def in_sheet(c, existing):
    """True if the sheet already has this posting (same URL, or same company+term with a
    role whose words are all contained in this posting's title)."""
    u = norm_url(c["url"])
    cc = norm_company(c["company"])
    tw = set(norm(c["title"]).split())
    for r in existing:
        if u and norm_url(r.get("url", "")) == u:
            return True
        rterm = str(r.get("term", "")).strip().upper()
        # a blank Term on an existing row matches any term
        if norm_company(r.get("company", "")) == cc and rterm in ("", c["term"].rstrip("?")):
            rw = set(norm(r.get("role", "")).split()) - {"intern", "internship", "co", "op", "coop"}
            if rw and rw <= tw:
                return True
    return False

# ---------------------------------------------------------------- commands

def cmd_fetch():
    cfg = load_config()
    raw, errors = [], []
    term_label = "/".join(cfg["terms"])
    for label, fn in [("Simplify", lambda: from_simplify(cfg)), ("Canada", lambda: from_canada(cfg))] + \
                     [(n, (lambda n=n, u=u: from_speedy(n, u, cfg))) for n, u in SPEEDY]:
        try:
            got = fn()
            raw += got
            print(f"  {label}: {len(got)} recent {term_label} postings", file=sys.stderr)
        except Exception as e:
            errors.append(f"{label}: {e}")
            print(f"  {label}: ERROR {e}", file=sys.stderr)

    # merge duplicates across sources
    merged, by_url = {}, {}
    for c in raw:
        kind = role_kind(c["title"], c.get("category", ""))
        if not kind or all_abroad(c["locations"]):
            continue
        c["kind"] = kind
        c["raw_company"] = c["company"]
        c["company"] = c["company"].replace("🔥", "").strip()
        key = norm_company(c["company"]) + "|" + title_key(c["title"])
        ukey = norm_url(c["url"])
        if key not in merged and ukey in by_url:
            key = by_url[ukey]
        if key in merged:
            m = merged[key]
            m["sources"].append(c["source"])
            m["top_company"] |= c["top_company"]
            if c["term"] != m["term"] and cfg["priority_term"] in (c["term"], m["term"]):
                # same role posted separately per term: keep the priority-term link, mention the other
                other_term = m["term"] if c["term"] == cfg["priority_term"] else c["term"]
                if c["term"] == cfg["priority_term"]:
                    for k in ("title", "url", "term", "posted", "locations"):
                        m[k] = c[k]
                m["note"] = "; ".join(x for x in (m["note"], f"also posted for {other_term}") if x)
            continue
        c["sources"] = [c["source"]]
        c["key"] = key
        merged[key] = c
        by_url[ukey] = key

    try:
        existing, seen = sheet_state()
    except SystemExit as e:
        errors.append(f"sheet read: {e}")
        existing, seen = [], {}

    cands, skipped_seen, skipped_sheet = [], 0, 0
    for c in merged.values():
        if c["key"] in seen or norm_url(c["url"]) in seen:
            skipped_seen += 1
            continue
        if in_sheet(c, existing):
            skipped_sheet += 1
            continue
        cands.append(score(c, cfg))

    recent_cutoff = (NOW - timedelta(days=RECENT_DAYS)).date().isoformat()
    recent = [c for c in cands if c["posted"] >= recent_cutoff]
    fallback = not recent and bool(cands)
    if not fallback:
        # older postings stay unseen so a later quiet day can still use them
        cands = recent
    else:
        for c in cands:
            c["note"] = "; ".join(x for x in (c["note"], "older posting") if x)
    cands.sort(key=lambda c: (c["score"], c["posted"]), reverse=True)
    out = []
    for i, c in enumerate(cands):
        out.append(dict(
            rank=i + 1, score=c["score"], company=c["company"], title=c["title"],
            location=short_location(c["locations"]), locations_full=c["locations"],
            term=c["term"], kind=c["kind"], canada=c["canada"], long_term=c["long_term"], url=c["url"],
            posted=c["posted"], sources=c["sources"], reasons=c["reasons"], note=c["note"],
            key=c["key"],
        ))
    CANDIDATES_PATH.write_text(json.dumps(
        {"generated": NOW.isoformat(), "errors": errors, "total_new": len(out),
         "window_days": MAX_AGE_DAYS if fallback else RECENT_DAYS, "fallback": fallback,
         "skipped_seen": skipped_seen, "skipped_in_sheet": skipped_sheet,
         # keys marked seen on post: all recent ones normally, only the reviewed ones on a fallback day
         "all_keys": [c["key"] for c in (out[:TOP_N_CANDIDATES] if fallback else out)],
         "candidates": out[:TOP_N_CANDIDATES]}, indent=1, ensure_ascii=False))

    if fallback:
        print(f"No unseen postings in the last {RECENT_DAYS} days; fell back to the last {MAX_AGE_DAYS} days.")
    print(f"new={len(out)} window={MAX_AGE_DAYS if fallback else RECENT_DAYS}d skipped_seen={skipped_seen} skipped_in_sheet={skipped_sheet} errors={errors}")
    for c in out[:TOP_N_CANDIDATES]:
        print(f"{c['rank']:>2} {c['score']:>3} {c['term']:<4} {c['kind']:<3} {c['company'][:22]:<22} "
              f"{c['title'][:60]:<60} {c['location'][:28]}")


def cmd_post(path):
    rows = load_json(path, None)
    if rows is None:
        sys.exit(f"Can't read {path}")
    cols = ["role", "company", "location", "term", "platform", "date_applied", "status", "notes"]
    for r in rows:
        for k in cols:
            r.setdefault(k, "")
        n = str(r["notes"]).strip()
        if not n.startswith("From Claude"):
            r["notes"] = "From Claude" + (" · " + n if n else "")
    # mark everything from today's fetch as seen, so overflow isn't re-considered tomorrow
    cand = load_json(CANDIDATES_PATH, {})
    keys = list(cand.get("all_keys", [])) + [norm_url(r["platform"]) for r in rows]
    res = post_payload({"rows": rows, "seen": keys, "today": NOW.date().isoformat()})
    print(json.dumps(res))
    if not res.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "fetch"
    if cmd == "fetch":
        cmd_fetch()
    elif cmd == "post":
        cmd_post(sys.argv[2] if len(sys.argv) > 2 else str(HERE / "selected.json"))
    elif cmd == "ping":
        rows, seen = sheet_state()
        print(f"OK: {len(rows)} existing rows, {len(seen)} seen keys")
    else:
        sys.exit(__doc__)
