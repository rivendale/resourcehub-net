#!/usr/bin/env python3
"""Build resourcehub.net: a public directory of data sources, research papers, people to follow, repo reviews and demos.
Python standard library only.

    build.py [--entries entries] [--schemas schemas] [--out site]

entries/<section>/<id>.json is the source of truth, one reviewed entry per file. schemas/common.schema.json
holds the fields every entry carries; schemas/<section>.schema.json the rest. Output: one HTML page per
section, entries/<section>/<id>.json, index.json, llms.txt, llms-full.txt, feed.xml, and the merged
per-section schemas under schemas/. The build writes a temp dir and swaps it in only when everything
succeeded, so a bad entry leaves the previous site untouched. RH_NOW (ISO UTC) pins the clock for tests.

What the build refuses (tests/FAILURES.md): anything off-schema, unknown fields, characters XML forbids, a URL
that is not a plain https URL (credentials, odd hosts), a redirect or tracker host (and its subdomains), a query key not on the allow-list, and an --out
directory it did not make. feed.xml carries the newest 50 entries; every other output carries all of
them. Truth is the review gate's job, not the build's.
"""
import argparse
import datetime
import email.utils
import errno
import html
import json
import os
import re
import shutil
import sys
import tempfile
import unicodedata
import urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
SITE = "https://resourcehub.net"
SECTIONS = [
    ("sources", "Sources", "Official data feeds, APIs, datasets, models, standards and references across subjects, each with "
                "how to access it and when its link was last checked."),
    ("papers", "Papers", "Research papers worth reading, linked to the primary source, across every field."),
    ("people", "People", "People producing consistently useful public work, and where to start with each."),
    ("repos", "Repo reviews", "Open-source repositories, each marked Reviewed with a focus level against a stated need."),
    ("demos", "Demos", "Dated demonstrations of what AI systems can do, as a record of progress."),
]
# On every page, in index.json, llms.txt, llms-full.txt and the feed.
DISCLAIMER = ("Data only. Entries describe what a source or project is, how to reach it and what it found; nothing here is "
              "investment, tax or legal advice, a recommendation or a ranking. Read each provider's own terms: access rules "
              "and licences change.")
# Listing language stays neutral: these words rank or recommend, so the build refuses them in our own prose.
RANKING = re.compile(r"\b(best|leading|top|number one|recommend(?:s|ed|ing|ations?)?|must-have|world-class|premier)\b", re.I)
RANKING_FIELDS = {"sources": ("provides", "access_note", "link_note"),
                  "repos": ("what_it_is", "focus_reason", "measured_against", "tests_ci", "does_not_do")}
# The people line: official government designation lists (sanctions, exclusions) may be listed; a source whose main
# use is searching people by name may not. Review applies the line; these hosts, held under it, fail the build so a
# held source cannot come back by accident. Add a host when review holds one; remove it only on a recorded decision.
PEOPLE_SEARCH_HOSTS = {"opencorporates.com", "opensanctions.org", "adviserinfo.sec.gov", "nansen.ai", "attomdata.com"}
# A held host named anywhere in a string, as a domain token (subdomains included): prose ships word for word in
# index.json and llms.txt, where an agent may follow "https:/nansen.ai" or a bare "nansen.ai" as readily as a link.
# Left edge: not inside a longer label or identifier. Right edge: not continuing into another label (".example"),
# a local part ("@") or an identifier ("_"); a sentence-ending dot or a port still counts.
PEOPLE_SEARCH_TOKENS = [(h, re.compile(r"(?<![a-z0-9_-])" + re.escape(h) + r"(?![a-z0-9_-]|\.[a-z0-9_-]|@)"))
                        for h in sorted(PEOPLE_SEARCH_HOSTS)]
DOTS = {ord("。"): "."}   # the ideographic full stop (NFKC also maps U+FF61 to it): IDNA reads it as a dot
DEFANGED = re.compile(r"[\[(]\.[\])]")   # "nansen[.]ai", "nansen(.)ai": the common defanged spelling


def people_tokens(text):
    """Held hosts named in text. Decode first, until stable (HTML entities, then percent-encoding; bounded), so a
    decoded character is normalised too; then NFKC, drop every format (Cf), combining (Mn, Me) character, which
    includes zero-width characters, soft hyphens, joiners and variation selectors; map dot look-alikes; lowercase."""
    t = text
    for _ in range(3):
        decoded = urllib.parse.unquote(html.unescape(t))
        if decoded == t:
            break
        t = decoded
    t = unicodedata.normalize("NFKC", t)
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Mn", "Me")).translate(DOTS)
    t = DEFANGED.sub(".", t).lower()
    return {h for h, rx in PEOPLE_SEARCH_TOKENS if rx.search(t)}
TRACKER_HOSTS = {"t.co", "bit.ly", "share.google", "lnkd.in", "buff.ly", "ow.ly", "tinyurl.com", "goo.gl"}
# Query keys a published link may carry. An allow-list, because nine review rounds showed a blocklist of
# identifying keys never converges (authToken, PHPSESSID, ck_subscriber_id, a custom-domain substack's r...).
# Any other key is refused: link the clean URL, or add the key here after checking it cannot identify a reader.
ALLOWED_QUERY_KEYS = {"id", "p", "page", "q", "lang", "hl", "tab"}
# Keys that are harmless only on particular hosts (and their subdomains): YouTube's t is a timestamp, but X's t
# is a share-tracking token; Scholar's user names the profile's subject, not the reader.
HOST_QUERY_KEYS = {"youtube.com": {"v", "t", "list", "index"}, "youtu.be": {"t", "list", "index"},
                   "scholar.google.com": {"user"}}
MARKER = ".resourcehub-build"   # only a directory carrying this is ever replaced
# JSON allows these, XML 1.0 does not (and entries are single-line text): controls incl. newline and tab,
# the non-characters U+FFFE/U+FFFF, and lone surrogates.
FORBIDDEN = re.compile("[\x00-\x1f\x7f\ufffe\uffff\ud800-\udfff]")
# A plain https URL: an ASCII host of dot-separated labels, an optional port, then path/query/fragment
# with no whitespace or backslash. Anything else (credentials, a percent-encoded or missing host, a
# backslash a browser would rewrite) is refused rather than parsed charitably.
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
URL_RE = re.compile(rf"^https://(?P<host>{LABEL}(?:\.{LABEL})+)(?::(?P<port>[0-9]{{1,5}}))?(?P<rest>[/?#][^\s\\\"'<>]*)?$")
# Only scheme:// is a URL ("BERT: ..." is not). It ends at an ASCII space, so a non-breaking space inside it
# stays part of the candidate and URL_RE refuses the whole thing.
URL_IN_TEXT = re.compile(r"[a-z][a-z0-9+.-]*://[^ ]+", re.I)
TRAILING = ".,;:!?)]}\"'>"   # sentence punctuation and quotes/brackets around a URL, stripped from its end only
_writes = 0


def die(msg):
    print(f"build.py: {msg}", file=sys.stderr)
    sys.exit(1)


def esc(s):
    return html.escape(str(s), quote=True)


def today():
    now = os.environ.get("RH_NOW")
    t = datetime.datetime.fromisoformat(now.replace("Z", "+00:00")) if now else datetime.datetime.now(datetime.timezone.utc)
    return t.date()


# ---- schemas -------------------------------------------------------------------------------------

def load_schemas(schema_dir):
    common = json.load(open(os.path.join(schema_dir, "common.schema.json")))
    merged = {}
    for sec, _, _ in SECTIONS:
        s = json.load(open(os.path.join(schema_dir, f"{sec}.schema.json")))
        m = dict(s)
        m["properties"] = {**common["properties"], **s["properties"]}
        m["required"] = common["required"] + [r for r in s["required"] if r not in common["required"]]
        m["additionalProperties"] = False
        merged[sec] = m
    return merged


TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict, "null": type(None)}


def validate(value, schema, where):
    """The JSON Schema subset the schemas use. Returns a list of 'path: problem' strings."""
    errs = []
    # Typed: in Python 1 == True, but the JSON schema means the boolean.
    if "const" in schema and not (value == schema["const"] and type(value) is type(schema["const"])):
        return [f"{where}: must be {json.dumps(schema['const'])}"]
    types = schema.get("type")
    if types:
        types = types if isinstance(types, list) else [types]
        ok = any(isinstance(value, TYPES[t]) and not (t == "integer" and isinstance(value, bool)) for t in types)
        if not ok:
            return [f"{where}: expected {'/'.join(types)}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{where}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, str):
        if FORBIDDEN.search(value):
            errs.append(f"{where}: contains a forbidden character (XML 1.0)")
        if "pattern" in schema and not re.search(schema["pattern"], value, re.ASCII):   # \d means 0-9 only
            errs.append(f"{where}: {value!r} does not match {schema['pattern']}")
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 10 ** 9):
            errs.append(f"{where}: length {len(value)} outside {schema.get('minLength', 0)}..{schema.get('maxLength')}")
    if isinstance(value, int) and not isinstance(value, bool) and value < schema.get("minimum", value):
        errs.append(f"{where}: below minimum {schema['minimum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10 ** 9):
            errs.append(f"{where}: {len(value)} items outside {schema.get('minItems', 0)}..{schema.get('maxItems')}")
        for i, item in enumerate(value):
            errs += validate(item, schema.get("items", {}), f"{where}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for r in schema.get("required", []):
            if r not in value:
                errs.append(f"{where}: missing required field '{r}'")
        if schema.get("additionalProperties") is False:
            for k in value:
                if k not in props:
                    errs.append(f"{where}: unknown field '{k}' (schemas forbid extra fields)")
        if len(value) < schema.get("minProperties", 0):
            errs.append(f"{where}: needs at least {schema['minProperties']} field(s)")
        for k, v in value.items():
            if k in props:
                errs += validate(v, props[k], f"{where}.{k}")
    return errs


# ---- link safety ---------------------------------------------------------------------------------

def strings(value, where):
    if isinstance(value, str):
        yield where, value
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from strings(v, f"{where}[{i}]")
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings(v, f"{where}.{k}")


def url_problems(s, path):
    if not s.lower().startswith("https://"):
        return [f"{path}: {s!r} is not https"]
    if "@" in re.split(r"[/?#]", s[len("https://"):], maxsplit=1)[0]:
        return [f"{path}: the URL embeds credentials (user@ or user:pass@); never publish them"]
    m = URL_RE.match(s)
    if not m:
        return [f"{path}: {s!r} is not a plain https URL with an ASCII host"]
    errs = []
    if m.group("port") and not 1 <= int(m.group("port")) <= 65535:
        errs.append(f"{path}: port {m.group('port')} is outside 1..65535")
    host = m.group("host").lower()
    u = urllib.parse.urlsplit(s)
    if any(host == t or host.endswith("." + t) for t in TRACKER_HOSTS):
        errs.append(f"{path}: {host} is a redirect/tracker; link the primary source")
    dpath, dfrag = urllib.parse.unquote(u.path), urllib.parse.unquote(u.fragment)   # %64 is d, %3B is ;
    if host.endswith("substack.com") and "/redirect/" in dpath:
        errs.append(f"{path}: a substack /redirect/ link embeds a subscriber token; link the post itself")
    if re.search(r";[^/]*=", dpath):
        errs.append(f"{path}: a path parameter (;name=value, e.g. ;jsessionid=) can carry a session; drop it")
    if any(c in dfrag for c in "=?&"):
        errs.append(f"{path}: the fragment {u.fragment!r} carries data, not just an anchor; drop it")
    allowed = ALLOWED_QUERY_KEYS.union(*(keys for h, keys in HOST_QUERY_KEYS.items()
                                         if host == h or host.endswith("." + h)))
    for seg in re.split(r"[&;]", u.query):
        k = urllib.parse.unquote_plus(seg.split("=", 1)[0])
        if seg and k not in allowed:
            errs.append(f"{path}: query key '{k}' is not allow-listed (ALLOWED_QUERY_KEYS); link the clean URL")
    return errs


def link_problems(entry, where):
    """Every URL in every string, whole-field or inside prose, meets the same rules."""
    errs = []
    for path, text in strings(entry, where):
        if re.match(r"^[a-z][a-z0-9+.-]*://[^ ]*$", text, re.I):
            # A URL field (no ASCII space) is checked whole, never a prefix of it; URL_RE then refuses any
            # other whitespace, so a non-breaking space cannot hide the rest of the URL.
            candidates = [(text, False)]
        else:
            candidates = [(m.group(0), (m.start(), m.end()) != (0, len(text))) for m in URL_IN_TEXT.finditer(text)]
        for cand, in_prose in candidates:
            # Each scheme:// starts a URL of its own: two links glued together, or an archive.org wrapper,
            # are checked as separate URLs, each against every rule.
            pieces = [p for p in re.split(r"(?<![a-z0-9+.-])(?=[a-z][a-z0-9+.-]*://)", cand, flags=re.I) if p]
            for i, url in enumerate(pieces):
                if in_prose or i < len(pieces) - 1:
                    url = url.rstrip(TRAILING)   # punctuation before the next URL or ending a sentence
                errs += url_problems(url, path)
    return errs


DATE_FIELDS = ("added", "date", "pushed", "reviewed_on", "last_commit", "last_checked", "counted_on")
FUTURE_FIELDS = ("added", "last_checked", "counted_on", "last_commit")   # a check or count cannot postdate the build


def date_problems(entry, where):
    """The schemas check a date's shape; this checks it is a real calendar date (YYYY, YYYY-MM or YYYY-MM-DD)."""
    errs = []
    for k in DATE_FIELDS:
        v = entry.get(k)
        if not isinstance(v, str) or not re.fullmatch(r"\d{4}(-\d{2}){0,2}", v, re.ASCII):
            continue
        try:
            parts = [int(x) for x in v.split("-")]
            datetime.date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)
        except ValueError:
            errs.append(f"{where}.{k}: {v!r} is not a real date")
    return errs


def rule_problems(entry, where):
    """Rules that span fields: neutral wording, dated snapshots, and an explained, unverified link failure."""
    errs = []
    for k in RANKING_FIELDS.get(entry.get("section"), ()):
        m = RANKING.search(entry.get(k) or "") if isinstance(entry.get(k), str) else None
        if m:
            errs.append(f"{where}.{k}: ranking or recommending word {m.group(0)!r}; describe, do not rank")
    # The people line reads every URL in every field of every section: a link, a paper's code, a person's links,
    # or a URL inside prose. Each scheme:// run (to whitespace, a closing bracket or a quote) is split where another
    # scheme:// starts, stripped of sentence punctuation and parsed; the host is percent-decoded, lowercased and
    # stripped of a trailing dot, so userinfo, ports and %-encoding cannot hide it.
    held = set()
    for _, text in strings(entry, where):
        held.update(people_tokens(text))
        for run in re.findall(r"[a-z][a-z0-9+.-]*://[^\s\"'<>)\]}]+", text, re.I):
            for piece in re.split(r"(?<![a-z0-9+.-])(?=[a-z][a-z0-9+.-]*://)", run, flags=re.I):
                try:
                    host = urllib.parse.urlsplit(piece.rstrip(TRAILING)).hostname or ""
                except ValueError:   # a malformed port or bracket; link_problems() reports the URL itself
                    host = ""
                host = urllib.parse.unquote(host).lower().rstrip(".")
                if host and any(host == h or host.endswith("." + h) for h in PEOPLE_SEARCH_HOSTS):
                    held.add(host)
    for host in sorted(held):
        errs.append(f"{where}: {host} is held: its main use is searching people by name (PEOPLE_SEARCH_HOSTS)")
    if entry.get("section") == "repos" and isinstance(entry.get("releases_last_year"), int) \
            and entry["releases_last_year"] > 0 and not entry.get("latest_release"):
        errs.append(f"{where}.latest_release: {entry['releases_last_year']} releases in the year but no latest release named")
    if entry.get("section") == "sources":
        if ("stars" in entry or "likes" in entry) and "counted_on" not in entry:
            errs.append(f"{where}: stars or likes need counted_on, the date they were counted")
        if entry.get("link_check") in ("bot-blocked", "timeout"):
            if "link_note" not in entry:
                errs.append(f"{where}: link_check {entry['link_check']!r} needs a link_note saying why the entry is kept")
            if entry.get("claim") == "verified":
                errs.append(f"{where}: claim cannot be 'verified' when the page could not be read (link_check {entry['link_check']!r})")
    return errs


# ---- load ----------------------------------------------------------------------------------------

def load_entries(entries_dir, schemas):
    entries, seen, errs = {s: [] for s, _, _ in SECTIONS}, {}, []
    known = {s for s, _, _ in SECTIONS}
    for name in sorted(os.listdir(entries_dir)):   # nothing outside the sections is silently skipped
        if name not in known and name != ".gitkeep":
            errs.append(f"{name}: unexpected entry path; entries live in {', '.join(sorted(known))}/")
    for sec in sorted(known - set(os.listdir(entries_dir))):
        errs.append(f"{sec}/: missing section directory (it holds a .gitkeep when empty)")
    for sec, _, _ in SECTIONS:
        d = os.path.join(entries_dir, sec)
        if not os.path.isdir(d):
            if os.path.exists(d):
                errs.append(f"{sec}: is not a directory")
            continue
        for name in sorted(os.listdir(d)):
            if name == ".gitkeep":
                continue
            if not name.endswith(".json") or not os.path.isfile(os.path.join(d, name)):
                errs.append(f"{os.path.join(sec, name)}: unexpected entry path; only <id>.json files belong here")
                continue
            path = os.path.join(sec, name)
            try:
                e = json.load(open(os.path.join(d, name), encoding="utf-8"))
            except (ValueError, UnicodeDecodeError) as x:
                errs.append(f"{path}: not valid JSON ({x})")
                continue
            if not isinstance(e, dict):
                errs.append(f"{path}: not a JSON object")
                continue
            if e.get("section") != sec:
                errs.append(f"{path}: section is {e.get('section')!r} but the file is under {sec}/")
                continue
            problems = validate(e, schemas[sec], path) + link_problems(e, path) + date_problems(e, path) + rule_problems(e, path)
            eid = e.get("id") if isinstance(e.get("id"), str) else None   # validate() already reported a bad type
            if eid is not None and eid != name[:-5]:
                problems.append(f"{path}: id {eid!r} differs from the file name")
            for k in FUTURE_FIELDS:
                if isinstance(e.get(k), str) and re.match(r"^\d{4}-\d{2}-\d{2}$", e[k], re.ASCII):
                    try:
                        # One day of slack: an author east of UTC writes today's date before UTC does.
                        if datetime.date.fromisoformat(e[k]) > today() + datetime.timedelta(days=1):
                            problems.append(f"{path}: {k} {e[k]} is in the future")
                    except ValueError:
                        pass   # date_problems() already reported it
            if eid is not None and eid in seen:
                problems.append(f"{path}: id {eid!r} is also used by {seen[eid]}")
            if eid is not None:
                seen.setdefault(eid, path)
            if problems:
                errs += problems
            else:
                entries[sec].append(e)
    if errs:
        die("refusing to build:\n  " + "\n  ".join(errs))
    for sec in entries:
        entries[sec].sort(key=lambda e: (e["added"], e["id"]), reverse=True)
    # The directory lists alphabetically within each subject: a date order would read as a ranking.
    entries["sources"].sort(key=lambda e: (e["subject"], e["name"].casefold(), e["id"]))
    return entries


# ---- render --------------------------------------------------------------------------------------

LIGHT = "--bg:#fbfaf7;--fg:#1d1d1b;--muted:#5d5b55;--line:#e3e0d8;--card:#ffffff;--accent:#2b5c8a;--v:#2f6b3a;--u:#8a6a12;--h:#9a3a2a;--o:#55507a;--on:#ffffff"
DARK = "--bg:#141413;--fg:#ecebe6;--muted:#a3a198;--line:#2d2c29;--card:#1c1b19;--accent:#86b4e0;--v:#7fbf88;--u:#d9b55a;--h:#e08a78;--o:#a9a3d6;--on:#141413"
# Appearance: no data-theme attribute is Auto (follows the system); theme.js sets light or dark from localStorage before first paint.
CSS = ":root{" + LIGHT + ";color-scheme:light}\n" \
    "@media (prefers-color-scheme:dark){:root:not([data-theme]){" + DARK + ";color-scheme:dark}}\n" \
    'html[data-theme="dark"]{' + DARK + ';color-scheme:dark}\nhtml[data-theme="light"]{' + LIGHT + ";color-scheme:light}\n" + """*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
.wrap{max-width:860px;margin:0 auto;padding:24px 16px 64px}
header{display:flex;flex-wrap:wrap;gap:4px 24px;align-items:center;border-bottom:1px solid var(--line);padding-bottom:12px}
header a.home{display:inline-flex;align-items:center;min-height:44px;font-weight:700;font-size:1.15rem;color:var(--fg);text-decoration:none}
nav{display:flex;flex-wrap:wrap;gap:0 6px;flex:1 1 auto}
nav a{display:inline-flex;align-items:center;min-height:44px;min-width:44px;justify-content:center;padding:0 8px;color:var(--muted);text-decoration:none;white-space:nowrap}
nav a[aria-current]{color:var(--fg);font-weight:600}
.appearance{display:flex;align-items:center;gap:6px;font-size:.85rem;color:var(--muted)}
.appearance select{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:0 8px;min-height:44px}
.appearance[hidden]{display:none}
a{color:var(--accent)}h1{font-size:1.6rem;margin:28px 0 6px}p.lede{color:var(--muted);margin:0 0 20px}
article{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px;margin:14px 0}
article h2{font-size:1.1rem;margin:0 0 4px}article p{margin:6px 0}.meta{color:var(--muted);font-size:.88rem}
.tag{display:inline-block;font-size:.78rem;border:1px solid var(--line);border-radius:999px;padding:1px 8px;margin:2px 4px 2px 0}
.tag.claim-verified,.tag.claim-unverified,.tag.claim-hype,.tag.claim-opinion{color:var(--on);border-color:transparent;font-weight:600}
.tag.claim-verified{background:var(--v)}.tag.claim-unverified{background:var(--u)}.tag.claim-hype{background:var(--h)}.tag.claim-opinion{background:var(--o)}
.sections{display:grid;gap:12px}.sections article{margin:0}
footer{margin-top:40px;color:var(--muted);font-size:.85rem;border-top:1px solid var(--line);padding-top:12px}
footer p{margin:6px 0}.footlinks{display:flex;flex-wrap:wrap;gap:0 8px}
footer a{display:inline-flex;align-items:center;min-height:44px;min-width:44px;padding:0 6px}
dt{font-weight:600;margin-top:6px}dd{margin:0 0 4px}
.disclaimer{color:var(--fg)}
form.filter{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:flex-start;margin:0 0 8px}
form.filter label{display:flex;flex-direction:column;font-size:.85rem;color:var(--muted);flex:1 1 160px;min-width:0}
form.filter input,form.filter select{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);
border-radius:6px;padding:0 8px;width:100%;height:2.75rem;margin-top:2px}
form.filter button{font:inherit;color:var(--on);background:var(--accent);border:0;border-radius:6px;padding:0 16px;min-height:44px;align-self:flex-end}
#shown{color:var(--muted);font-size:.88rem;margin:0 0 4px}
form.filter[hidden]{display:none}
#recent{margin:24px 0}#recent h2{font-size:1.1rem;margin:0 0 6px}#recent ul{list-style:none;margin:0;padding:0}
#recent li{border-top:1px solid var(--line)}#recent a{display:inline-flex;align-items:center;min-height:44px}
"""

# Same-origin, no tracking, nothing stored, no network: hides the cards that do not match the search box and the
# selects. Each select's name is the card attribute it matches (data-subject, data-claim, ...; a tag attribute
# holds several space-separated values). State is kept in the URL query (?q=...&claim=...), per page.
FILTER_JS = """(function () {
  var quick = document.getElementById("quick");
  if (quick) {
    quick.addEventListener("submit", function (e) {
      e.preventDefault();
      var q = quick.elements.q.value.trim();
      location.href = "/" + quick.elements.section.value + "/" + (q ? "?q=" + encodeURIComponent(q) : "");
    });
    quick.hidden = false;
  }
  var form = document.getElementById("filter");
  if (!form) return;
  var cards = Array.prototype.slice.call(document.querySelectorAll("article[data-card]"));
  var shown = document.getElementById("shown");
  var selects = Array.prototype.slice.call(form.querySelectorAll("select"));
  var noun = shown.getAttribute("data-noun") || "shown";
  function holds(card, name, want) {
    return (card.getAttribute("data-" + name) || "").split(" ").indexOf(want) !== -1;
  }
  function apply(save) {
    var q = form.elements.q.value.trim().toLowerCase(), n = 0, params = new URLSearchParams();
    if (form.elements.q.value.trim()) params.set("q", form.elements.q.value.trim());
    selects.forEach(function (s) { if (s.value) params.set(s.name, s.value); });
    cards.forEach(function (c) {
      var ok = !q || c.textContent.toLowerCase().indexOf(q) !== -1;
      selects.forEach(function (s) { if (ok && s.value && !holds(c, s.name, s.value)) ok = false; });
      c.hidden = !ok;
      if (ok) n++;
    });
    shown.textContent = n + " of " + cards.length + " " + noun;
    if (save) {
      var qs = params.toString();
      history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
    }
  }
  var start = new URLSearchParams(location.search);
  if (start.get("q")) form.elements.q.value = start.get("q");
  selects.forEach(function (s) {
    var v = start.get(s.name);
    if (v && Array.prototype.some.call(s.options, function (o) { return o.value === v; })) s.value = v;
  });
  form.addEventListener("input", function () { apply(true); });
  form.addEventListener("change", function () { apply(true); });
  form.addEventListener("submit", function (e) { e.preventDefault(); apply(true); });
  form.hidden = false;
  apply(false);
})();
"""

# Same-origin and blocking, loaded in <head> so the chosen theme is on <html> before first paint (no flash). Auto is
# the default and means no data-theme attribute; only an explicit Light or Dark is remembered, in localStorage.
THEME_JS = """(function () {
  var KEY = "rh-theme", root = document.documentElement, saved = "auto";
  try { saved = localStorage.getItem(KEY) || "auto"; } catch (e) {}
  if (saved !== "light" && saved !== "dark") saved = "auto";
  function set(v) { if (v === "auto") root.removeAttribute("data-theme"); else root.setAttribute("data-theme", v); }
  set(saved);
  document.addEventListener("DOMContentLoaded", function () {
    var sel = document.getElementById("theme");
    if (!sel) return;
    sel.value = saved;
    sel.addEventListener("change", function () {
      saved = sel.value;
      set(saved);
      try { if (saved === "auto") localStorage.removeItem(KEY); else localStorage.setItem(KEY, saved); } catch (e) {}
    });
    sel.parentNode.hidden = false;
  });
})();
"""


def label(slug):
    """Display form of an enum value: macro-and-markets -> Macro and markets."""
    return slug.replace("-", " ").capitalize()


APPEARANCE = ('<label class="appearance" hidden>Appearance <select id="theme" name="theme">'
              '<option value="auto">Auto</option><option value="light">Light</option><option value="dark">Dark</option></select></label>')


def page(title, body, current=None, desc=""):
    here = ' aria-current="page"'
    nav = "".join(f'<a href="/{s}/"{here if s == current else ""}>{esc(t)}</a>' for s, t, _ in SECTIONS)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title><meta name="description" content="{esc(desc)}">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="/style.css"><script src="/theme.js"></script><link rel="alternate" type="application/rss+xml" title="resourcehub.net" href="/feed.xml">
</head><body><div class="wrap"><header><a class="home" href="/">resourcehub.net</a><nav>{nav}</nav>{APPEARANCE}</header>
<main>{body}</main>
<footer><p class="footlinks"><span>Every entry is also JSON:</span> <a href="/index.json">index.json</a> <a href="/llms.txt">llms.txt</a>
<a href="/feed.xml">RSS</a> <a href="https://github.com/rivendale/resourcehub-net">Source and review history</a></p>
<p>A link is a reference, not an endorsement. <span class="disclaimer">{esc(DISCLAIMER)}</span></p></footer>
</div></body></html>
"""


def claim(c):
    return f'<span class="tag claim-{esc(c)}">{esc(c)}</span>'


def link(u, text=None):
    return f'<a href="{esc(u)}" rel="noopener">{esc(text or u)}</a>'


def card(e):
    s, j = e["section"], f'/entries/{e["section"]}/{e["id"]}.json'
    meta = f'<p class="meta">added {esc(e["added"])} · reviewed by {esc(e["reviewed_by"])}{" · agent-written" if e["agent_written"] else ""} · <a href="{j}">json</a></p>'
    if s == "papers":
        tags = "".join(f'<span class="tag">{esc(t)}</span>' for t in e["tags"])
        code = f' · {link(e["code"], "code")}' if e["code"] else ""
        return (f'<article id="{esc(e["id"])}" data-card data-claim="{esc(e["claim"])}" data-tag="{esc(" ".join(e["tags"]))}"><h2>{link(e["link"], e["title"])}</h2>'
                f'<p class="meta">{esc(", ".join(e["authors"]))} · {esc(e["date"])} · {esc(e["publication"])}{code}</p>'
                f'<p>{claim(e["claim"])} {esc(e["takeaway"])}</p><dl><dt>Key result</dt><dd>{esc(e["key_result"])}</dd>'
                f'<dt>Why it matters</dt><dd>{esc(e["why_it_matters"])}</dd></dl><p>{tags}</p>{meta}</article>')
    if s == "people":
        links = " · ".join(link(u, k) for k, u in sorted(e["links"].items()))
        start = "".join(f"<li>{link(u)}</li>" for u in e["start_here"])
        return (f'<article id="{esc(e["id"])}" data-card><h2>{esc(e["name"])}</h2><p class="meta">{esc(e["affiliation"])} · {esc(e["focus"])}</p>'
                f'<p>{esc(e["why"])}</p><p>{links}</p><dl><dt>Start here</dt><dd><ul>{start}</ul></dd></dl>{meta}</article>')
    if s == "sources":
        access = label(e["access"]) + (f' ({e["access_note"]})' if e.get("access_note") else "")
        facts = [f'License: {esc(e["license"])}'] if e.get("license") else []
        if "stars" in e:
            facts.append(f'{e["stars"]:,} GitHub stars on {esc(e["counted_on"])}')
        if "likes" in e:
            facts.append(f'{e["likes"]:,} Hugging Face likes on {esc(e["counted_on"])}')
        note = e.get("link_note")
        if e["link_check"] == "ok":
            check = f"link opened; {esc(note)}" if note else "link opened and read"
        else:
            check = f'{esc(e["link_check"])}: {esc(note)}'
        return (f'<article id="{esc(e["id"])}" data-card data-claim="{esc(e["claim"])}" data-subject="{esc(e["subject"])}" data-access="{esc(e["access"])}" data-kind="{esc(e["kind"])}">'
                f'<h2>{link(e["url"], e["name"])}</h2>'
                f'<p class="meta">{esc(label(e["subject"]))} · {esc(e["kind"])} · access: {esc(access)}</p>'
                f'<p>{claim(e["claim"])} {esc(e["provides"])}</p>'
                + (f'<p class="meta">{" · ".join(facts)}</p>' if facts else "")
                + f'<p class="meta">Checked {esc(e["last_checked"])} (US Eastern): {check}</p>{meta}</article>')
    if s == "repos":
        rel = f'{e["releases_last_year"]} release{"" if e["releases_last_year"] == 1 else "s"} in the year to review'
        rel += f' (latest {esc(e["latest_release"])})' if e["latest_release"] else " (none published)"
        return (f'<article id="{esc(e["id"])}" data-card data-focus="{esc(e["focus"])}"><h2>{link(e["url"], e["repo"])}</h2>'
                f'<p class="meta">{esc(e["language"])} · {esc(e["license"])} · {e["stars_at_review"]:,} stars at review · last commit {esc(e["last_commit"])} · '
                f'{e["open_issues"]:,} open issue{"" if e["open_issues"] == 1 else "s"} · {rel}</p>'
                f'<p><span class="tag">Reviewed {esc(e["reviewed_on"])}</span><span class="tag">focus: {esc(e["focus"])}</span></p><p>{esc(e["what_it_is"])}</p>'
                f'<dl><dt>Measured against</dt><dd>{esc(e["measured_against"])}</dd><dt>Why this focus</dt><dd>{esc(e["focus_reason"])}</dd>'
                f'<dt>Does not do</dt><dd>{esc(e["does_not_do"])}</dd><dt>Tests and CI</dt><dd>{esc(e["tests_ci"])}</dd></dl>{meta}</article>')
    return (f'<article id="{esc(e["id"])}" data-card data-claim="{esc(e["claim"])}" data-tag="{esc(e["capability_tag"])}"><h2>{link(e["link"], e["title"])}</h2>'
            f'<p class="meta">{esc(e["date"])} · {esc(e["model_or_system"])} · <span class="tag">{esc(e["capability_tag"])}</span></p>'
            f'<p>{claim(e["claim"])} {esc(e["what_it_shows"])}</p>{meta}</article>')


def summary_line(e):
    title = e.get("title") or e.get("name") or e.get("repo")
    gist = e.get("takeaway") or e.get("why") or e.get("what_it_is") or e.get("what_it_shows") or e.get("provides")
    return title, gist


# Per section: (select name = card attribute, all-option text, entry field(s) that feed it). People has the search box only.
FILTERS = {"sources": (("subject", "All subjects", ("subject",)), ("access", "Any access", ("access",)), ("claim", "Any claim", ("claim",))),
           "papers": (("claim", "Any claim", ("claim",)), ("tag", "Any tag", ("tags",))),
           "people": (),
           "repos": (("focus", "Any focus", ("focus",)),),
           "demos": (("claim", "Any claim", ("claim",)), ("tag", "Any capability", ("capability_tag",)))}
NOUNS = {"sources": ("source", "sources"), "papers": ("paper", "papers"), "people": ("person", "people"),
         "repos": ("repo review", "repo reviews"), "demos": ("demo", "demos")}


def section_filter(section, entries):
    """Search box and selects for a section page. Hidden until filter.js runs, so a reader without JavaScript sees
    the full list rather than controls that do nothing."""
    def options(fields):
        vals = set()
        for e in entries:
            for f in fields:
                v = e[f]
                vals.update(v if isinstance(v, list) else [v])
        return "".join(f'<option value="{esc(v)}">{esc(label(v))}</option>' for v in sorted(vals))
    selects = "".join(f'<label>{esc(label(name))}<select name="{name}"><option value="">{esc(any_)}</option>{options(fields)}</select></label>'
                      for name, any_, fields in FILTERS[section])
    one, many = NOUNS[section]
    note = ('<p class="meta">Listed alphabetically within each subject; the order is not a ranking.</p>' if section == "sources" else "")
    return (f'<form id="filter" class="filter" role="search" hidden><label>Search<input type="search" name="q" autocomplete="off"></label>'
            f'{selects}</form><p id="shown" data-noun="shown" aria-live="polite">{len(entries)} {one if len(entries) == 1 else many}</p>'
            f'{note}<script src="/filter.js" defer></script>')


def fault(point):
    """Test seam: RH_FAULT=write|swap makes the build fail at that point (tests/run.py, F11c)."""
    if os.environ.get("RH_FAULT") == point:
        raise OSError(f"injected fault at {point}")


def write(path, text):
    global _writes
    _writes += 1
    if _writes == 3:
        fault("write")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def render(entries, schemas, out):
    every = sorted((e for es in entries.values() for e in es), key=lambda e: (e["added"], e["id"]), reverse=True)
    stamp = every[0]["added"] if every else today().isoformat()
    write(f"{out}/{MARKER}", "written by build.py; marks this directory as safe to replace\n")
    write(f"{out}/style.css", CSS)
    write(f"{out}/.nojekyll", "")
    write(f"{out}/robots.txt", "User-agent: *\nAllow: /\n")
    write(f"{out}/favicon.svg",
          '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="resourcehub.net">'
          '<rect width="64" height="64" rx="14" fill="#132a2e"/>'
          '<rect x="14" y="16" width="16" height="14" rx="3" fill="#5eead4"/>'
          '<rect x="34" y="16" width="16" height="14" rx="3" fill="#94a3b8"/>'
          '<rect x="14" y="34" width="36" height="14" rx="3" fill="#f8fafc"/></svg>\n')
    write(f"{out}/agents.txt",
          "# resourcehub.net — agent discovery\n"
          f"Site: {SITE}/\n"
          f"LLMs: {SITE}/llms.txt\n"
          f"LLMs-Full: {SITE}/llms-full.txt\n"
          f"Index-JSON: {SITE}/index.json\n"
          f"Feed: {SITE}/feed.xml\n"
          f"Schemas: {SITE}/schemas/<section>.schema.json\n"
          "Access: public read-only static catalog; no authentication required.\n")
    write(f"{out}/.well-known/security.txt",
          "Contact: https://github.com/rivendale/resourcehub-net/security/advisories/new\n"
          f"Canonical: {SITE}/.well-known/security.txt\n"
          "Preferred-Languages: en\n"
          "Expires: 2027-11-30T23:59:59.000Z\n")
    write(f"{out}/filter.js", FILTER_JS)
    write(f"{out}/theme.js", THEME_JS)
    label_of = {s: t for s, t, _ in SECTIONS}
    blocks = "".join(f'<article><h2><a href="/{s}/">{esc(t)}</a></h2><p>{esc(d)}</p><p class="meta">{len(entries[s])} entr{"y" if len(entries[s]) == 1 else "ies"}</p></article>'
                     for s, t, d in SECTIONS)
    quick = ('<form id="quick" class="filter" role="search" action="/sources/" method="get" hidden><label>Search<input type="search" name="q" autocomplete="off"></label>'
             '<label>In<select name="section">' + "".join(f'<option value="{s}">{esc(t)}</option>' for s, t, _ in SECTIONS)
             + '</select></label><button type="submit">Search</button></form>')
    recent = ('<section id="recent"><h2>Recently added</h2><ul>' + "".join(
        f'<li><a href="/{e["section"]}/#{esc(e["id"])}">{esc(summary_line(e)[0])}</a> <span class="meta">{esc(label_of[e["section"]])} · added {esc(e["added"])}</span></li>'
        for e in every[:5]) + '</ul></section>') if every else ""
    write(f"{out}/index.html", page("resourcehub.net", f'<h1>Resources, data and research</h1><p class="lede">A public directory of '
          f'data sources, research papers, people, open-source repository reviews and demos, each entry reviewed before it is published '
          f'and available as JSON.</p>{quick}{recent}<div class="sections">{blocks}</div><script src="/filter.js" defer></script>',
          desc="A public, reviewed directory of data sources, research papers, people, repo reviews and demos."))
    for s, t, d in SECTIONS:
        body = "".join(card(e) for e in entries[s]) or '<p class="lede">No entries yet.</p>'
        if entries[s]:
            body = section_filter(s, entries[s]) + body
        write(f"{out}/{s}/index.html", page(f"{t} · resourcehub.net", f"<h1>{esc(t)}</h1><p class=\"lede\">{esc(d)}</p>{body}", s, d))
        for e in entries[s]:
            write(f"{out}/entries/{s}/{e['id']}.json", json.dumps(e, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        write(f"{out}/schemas/{s}.schema.json", json.dumps(schemas[s], indent=2, sort_keys=True) + "\n")
    write(f"{out}/index.json", json.dumps({"site": SITE, "disclaimer": DISCLAIMER, "updated": stamp, "count": len(every),
          "entries": [{"id": e["id"], "section": e["section"], "added": e["added"], "title": summary_line(e)[0],
                       "json": f"{SITE}/entries/{e['section']}/{e['id']}.json"} for e in every]},
          indent=2, ensure_ascii=False) + "\n")
    llms = [f"# resourcehub.net\n\n> A public, reviewed directory of data sources, research papers, people to follow, open-source "
            f"repo reviews and AI demos. Every entry is JSON; schemas at {SITE}/schemas/<section>.schema.json.\n\n{DISCLAIMER}\n"]
    full = list(llms)
    for s, t, d in SECTIONS:
        llms.append(f"\n## {t}\n\n")
        full.append(f"\n## {t}\n\n{d}\n\n")
        for e in entries[s]:
            title, gist = summary_line(e)
            llms.append(f"- [{title}]({SITE}/entries/{s}/{e['id']}.json): {gist}\n")
            full.append(f"### {title}\n\n```json\n{json.dumps(e, indent=2, ensure_ascii=False, sort_keys=True)}\n```\n\n")
    write(f"{out}/llms.txt", "".join(llms))
    write(f"{out}/llms-full.txt", "".join(full))
    items = []
    for e in every[:50]:
        title, gist = summary_line(e)
        when = email.utils.format_datetime(datetime.datetime.fromisoformat(e["added"]).replace(tzinfo=datetime.timezone.utc))
        url = f"{SITE}/{e['section']}/#{e['id']}"
        items.append(f"<item><title>{esc(title)}</title><link>{esc(url)}</link><guid isPermaLink=\"false\">{esc(SITE)}/entries/"
                     f"{esc(e['section'])}/{esc(e['id'])}.json</guid><pubDate>{when}</pubDate><description>{esc(gist)}</description></item>")
    write(f"{out}/feed.xml", '<?xml version="1.0" encoding="utf-8"?>\n<rss version="2.0"><channel><title>resourcehub.net</title>'
          f"<link>{SITE}/</link><description>Reviewed data sources, research papers, people, repos and demos. {esc(DISCLAIMER)}</description>"
          + "".join(items) + "</channel></rss>\n")


def exchange(a, b):
    """Swap two paths in one atomic step (Linux renameat2 RENAME_EXCHANGE), so the live site is never
    missing. False where the kernel or filesystem cannot; the caller then falls back to two renames."""
    if os.environ.get("RH_FAULT", "").startswith("fallback"):   # test seam: exercise the two-rename path
        return False
    try:
        import ctypes
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except Exception:   # no ctypes, no libc symbol, or CDLL(None) unsupported (Windows): fall back
        return False
    if fn(-100, os.fsencode(a), -100, os.fsencode(b), 2) == 0:   # AT_FDCWD, RENAME_EXCHANGE
        return True
    err = ctypes.get_errno()
    if err in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
        return False
    raise OSError(err, os.strerror(err), b)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--entries", default=os.path.join(ROOT, "entries"))
    ap.add_argument("--schemas", default=os.path.join(ROOT, "schemas"))
    ap.add_argument("--out", default=os.path.join(ROOT, "site"))
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    parent = os.path.dirname(out)
    if os.path.islink(out):
        die(f"refusing to replace {out}: it is a symlink; point --out at the real directory")
    if not os.path.isdir(a.entries):
        die(f"entries directory {a.entries} does not exist; refusing to publish an empty site over the real one")
    schemas = load_schemas(a.schemas)
    entries = load_entries(a.entries, schemas)
    if os.path.exists(out) and not os.path.isfile(os.path.join(out, MARKER)):
        die(f"refusing to replace {out}: it is not a previous build (no {MARKER})")
    os.makedirs(parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".site-", dir=parent)
    os.chmod(tmp, 0o755)   # mkdtemp makes it 0700
    try:
        render(entries, schemas, tmp)
        for r, ds, fs in os.walk(tmp):   # readable by a web server whatever the builder's umask
            for n in ds:
                os.chmod(os.path.join(r, n), 0o755)
            for n in fs:
                os.chmod(os.path.join(r, n), 0o644)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    try:
        fault("swap")
        swapped = os.path.exists(out) and exchange(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if swapped:   # tmp now holds the previous site
        shutil.rmtree(tmp)
        print(f"built {sum(len(v) for v in entries.values())} entries into {out} (atomic swap)")
        return
    old = None
    if os.path.exists(out):
        old = tempfile.mkdtemp(prefix=".site-old-", dir=parent)
        try:
            fault("fallback-aside")
            os.rename(out, os.path.join(old, "site"))
        except BaseException:   # the old site never moved: drop the scaffolding and leave it be
            shutil.rmtree(old, ignore_errors=True)
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    try:
        fault("fallback-rename")
        os.rename(tmp, out)
    except BaseException:
        if old:   # put the previous site back before giving up
            os.rename(os.path.join(old, "site"), out)
            shutil.rmtree(old, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if old:
        shutil.rmtree(old)
    print(f"built {sum(len(v) for v in entries.values())} entries into {out}")


if __name__ == "__main__":
    main()
