"""Free local company-domain discovery. Search results are candidates, not ownership proof."""
import re
import time
import sqlite3
import random
import ipaddress
import math
import json
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from urllib.parse import urlparse, urljoin
from xml.etree import ElementTree as ET
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS
from rapidfuzz.fuzz import ratio

DATA_DIR = Path("local_data")
DATA_DIR.mkdir(exist_ok=True)
DB = DATA_DIR / "domain_finder.sqlite3"
HEADERS = {"User-Agent": "BWC-DomainFinder/1.0 (respectful company website research)"}
EXCLUDE = {
    "linkedin.com", "facebook.com", "instagram.com", "youtube.com", "twitter.com",
    "x.com", "reddit.com", "glassdoor.com", "indeed.com", "crunchbase.com",
    "zoominfo.com", "kompass.com", "europages.com", "wikipedia.org",
    "wikidata.org", "northdata.de", "yellowpages.com", "dnb.com",
    "amazon.com", "google.com", "duckduckgo.com", "bing.com",
}
LEGAL = {
    "gmbh", "ag", "se", "ug", "mbh", "co", "ltd", "limited", "inc",
    "corp", "corporation", "llc", "bv", "srl", "sa", "pvt",
    "private", "plc", "kg", "and", "the", "of",
}


# Process-local provider cooldowns. Bing RSS shares Bing's cooldown.
PROVIDERS = ("duckduckgo", "bing", "google", "wikidata")
_PROVIDER_UNTIL = {}


def provider_wait(provider):
    return max(0, math.ceil(_PROVIDER_UNTIL.get(provider, 0) - time.monotonic()))


def all_providers_wait():
    return min(provider_wait(provider) for provider in PROVIDERS)


def cooldown_after_error(provider, exc):
    """Honor explicit throttling and temporary service failures without bypassing them."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    message = (type(exc).__name__ + " " + str(exc)).lower()
    throttled = status in (403, 429) or any(
        phrase in message for phrase in ("ratelimit", "rate limit", "too many requests", "captcha", "429")
    )
    temporary = status == 503 or isinstance(exc, requests.Timeout)
    if not (throttled or temporary):
        return 0
    seconds = 300 if throttled else 60
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after:
        try:
            seconds = max(seconds, int(retry_after))
        except (ValueError, TypeError):
            try:
                seconds = max(seconds, math.ceil((parsedate_to_datetime(retry_after)
                                                  - datetime.now(timezone.utc)).total_seconds()))
            except (ValueError, TypeError, OverflowError):
                pass
    _PROVIDER_UNTIL[provider] = max(_PROVIDER_UNTIL.get(provider, 0),
                                    time.monotonic() + seconds)
    return provider_wait(provider)


def provider_error(provider, exc):
    wait = cooldown_after_error(provider, exc)
    return f"{provider}: {type(exc).__name__} {str(exc)[:80]}" + (
        f" (cooldown {wait}s)" if wait else ""
    )


def _create_results(cx):
    cx.execute("""CREATE TABLE IF NOT EXISTS results(
        company TEXT NOT NULL, country TEXT NOT NULL DEFAULT '',
        domain TEXT, confidence INTEGER DEFAULT 0,
        evidence_url TEXT, evidence_title TEXT, matched_name TEXT,
        status TEXT DEFAULT 'pending', notes TEXT DEFAULT '',
        checked_at TEXT, PRIMARY KEY(company, country)
    )""")


def connect():
    cx = sqlite3.connect(DB, timeout=30)
    try:
        # Serialize schema changes and roll back the entire migration on error.
        with cx:
            cx.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in cx.execute("PRAGMA table_info(results)")}
            if columns and "country" not in columns:
                cx.execute("ALTER TABLE results RENAME TO results_legacy")
                _create_results(cx)
                cx.execute("""INSERT INTO results(company, country, domain, confidence,
                    evidence_url, evidence_title, matched_name, status, notes, checked_at)
                    SELECT company, '', domain, confidence, evidence_url, evidence_title,
                           matched_name, status, notes, checked_at FROM results_legacy""")
                cx.execute("DROP TABLE results_legacy")
            else:
                _create_results(cx)
            cx.execute('''CREATE TABLE IF NOT EXISTS research_cache(
                cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at REAL NOT NULL
            )''')
            cx.execute("DELETE FROM research_cache WHERE expires_at <= ?", (time.time(),))
            cx.execute("""CREATE TABLE IF NOT EXISTS research_queue(
                position INTEGER PRIMARY KEY, company TEXT NOT NULL, country TEXT NOT NULL,
                UNIQUE(company, country)
            )""")
            cx.execute("""CREATE TABLE IF NOT EXISTS candidate_snapshots(
                company TEXT NOT NULL, country TEXT NOT NULL, payload TEXT NOT NULL,
                evaluated_at TEXT NOT NULL, PRIMARY KEY(company, country)
            )""")
        return cx
    except Exception:
        cx.close()
        raise


def company_key(company, country=""):
    return str(company or "").strip(), str(country or "").strip()


def normalize(name):
    text = str(name or "").casefold().replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text)).strip()


def tokens(name):
    return [s for s in normalize(name).split() if s not in LEGAL and len(s) > 1]


def domain_from(url):
    """Accept only HTTP(S) public-looking DNS hostnames, not IP literals."""
    try:
        if not isinstance(url, str) or not url.strip():
            return ""
        url = url.strip()
        p = urlparse(url if "://" in url else "https://" + url)
        if p.scheme not in ("http", "https") or p.username is not None or p.password is not None:
            return ""
        if p.port not in (None, 80, 443):
            return ""
        hostname = (p.hostname or "").rstrip(".").lower().encode("idna").decode("ascii")
        hostname = hostname.removeprefix("www.")
        try:
            ipaddress.ip_address(hostname)
            return ""
        except ValueError:
            pass
        labels = hostname.split(".")
        if (len(labels) < 2 or len(hostname) > 253 or not labels[-1][0:1].isalpha()
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
                or labels[-1] in {"local", "localhost", "internal", "lan", "home"}
                or any(hostname == x or hostname.endswith("." + x) for x in EXCLUDE)):
            return ""
        return hostname
    except (ValueError, TypeError, UnicodeError):
        return ""


def name_fit(company, text):
    """Name fit is deliberately conservative for short and ambiguous names."""
    wanted = set(tokens(company))
    if not wanted:
        return 0
    sample_tokens = set(tokens(text))
    if not sample_tokens:
        return 0
    present = len(wanted & sample_tokens)
    coverage = present / len(wanted)
    extras = len(sample_tokens - wanted)
    # Do not treat 'AGRO AG' and 'Danish Agro' as an exact company match.
    if len(wanted) <= 2 and extras:
        coverage *= 0.60
    clean = " ".join(tokens(company))
    comparable = " ".join(tokens(text))
    fuzzy = ratio(clean, comparable) / 100 if comparable else 0
    return max(0, min(1, coverage * 0.85 + fuzzy * 0.15))


def discover_search(company, country="", max_results=6, pause=2.0):
    """Try different public search backends with explicit failure reporting."""
    short = " ".join(tokens(company))
    queries = [f'"{company}" {country} official website'.strip()]
    if short and normalize(short) != normalize(company):
        queries.append(f'"{short}" {country} company website'.strip())
    candidates, errors = {}, []
    for query in queries[:2]:
        for backend in ("duckduckgo", "bing", "google"):
            if provider_wait(backend):
                continue
            try:
                with DDGS(timeout=15) as client:
                    results = list(client.text(query, backend=backend, max_results=max_results))
                for item in results:
                    url = item.get("href") or item.get("url") or ""
                    dom = domain_from(url)
                    if not dom:
                        continue
                    item["search_source"] = backend
                    if dom not in candidates:
                        candidates[dom] = dict(item, href=url, discovery_sources=[backend])
                    elif backend not in candidates[dom]["discovery_sources"]:
                        candidates[dom]["discovery_sources"].append(backend)
                if len(candidates) >= max_results:
                    return candidates, errors
            except Exception as exc:
                errors.append(provider_error(backend, exc))
            time.sleep(pause + random.uniform(0, 0.5))
        # Unofficial libraries change; Bing RSS offers a second public discovery path,
        # subject to availability and service access rules.
        if len(candidates) < max_results and not provider_wait("bing"):
            try:
                resp = requests.get("https://www.bing.com/search",
                                    params={"q": query, "format": "rss"},
                                    headers=HEADERS, timeout=(5, 15))
                resp.raise_for_status()
                root = ET.fromstring(resp.content[:250000])
                for item in root.findall(".//item"):
                    url = item.findtext("link") or ""
                    dom = domain_from(url)
                    if not dom:
                        continue
                    candidate = {
                        "href": url, "title": item.findtext("title") or "",
                        "body": item.findtext("description") or "",
                        "search_source": "bing-rss", "discovery_sources": ["bing-rss"],
                    }
                    if dom not in candidates:
                        candidates[dom] = candidate
                    elif "bing-rss" not in candidates[dom]["discovery_sources"]:
                        candidates[dom]["discovery_sources"].append("bing-rss")
            except Exception as exc:
                errors.append("RSS " + provider_error("bing", exc))
            time.sleep(pause)
    for provider in ("duckduckgo", "bing", "google"):
        if provider_wait(provider) and not any(provider in err for err in errors):
            errors.append(f"{provider}: cooldown {provider_wait(provider)}s")
    return candidates, errors


def discover_wikidata(company, max_results=4):
    """Retrieve official-website (P856) candidates for closely named entities."""
    if provider_wait("wikidata"):
        return {}, [f"wikidata: cooldown {provider_wait('wikidata')}s"]
    endpoint = "https://www.wikidata.org/w/api.php"
    candidates = {}
    errors = []
    try:
        response = requests.get(endpoint, params={
            "action": "wbsearchentities", "search": company, "language": "en",
            "type": "item", "limit": 8, "format": "json",
        }, headers=HEADERS, timeout=(5, 12))
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            raise ValueError("Wikidata search API error")
        matches = [item for item in payload.get("search", [])
                   if re.fullmatch(r"Q[1-9][0-9]*", item.get("id", ""))
                   and max([name_fit(company, item.get("label", ""))]
                           + [name_fit(company, alias) for alias in item.get("aliases", [])]) >= 0.85]
        if not matches:
            return candidates, errors
        response = requests.get(endpoint, params={
            "action": "wbgetentities", "ids": "|".join(item["id"] for item in matches),
            "props": "claims", "format": "json",
        }, headers=HEADERS, timeout=(5, 12))
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            raise ValueError("Wikidata entity API error")
        for item in matches:
            entity = payload.get("entities", {}).get(item["id"], {})
            for claim in entity.get("claims", {}).get("P856", []):
                if claim.get("rank") == "deprecated":
                    continue
                url = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
                if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                    continue
                dom = domain_from(url)
                if not dom:
                    continue
                candidates.setdefault(dom, {
                    "href": url, "title": item.get("label", ""), "body": item.get("description", ""),
                    "search_source": "wikidata", "source_entity": "https://www.wikidata.org/wiki/" + item["id"],
                    "discovery_sources": ["wikidata"],
                })
                if len(candidates) >= max_results:
                    return candidates, errors
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        errors.append(provider_error("wikidata", exc))
    return candidates, errors


def site_evidence(url):
    """Read bounded HTML and follow only redirects within the candidate hostname."""
    original = domain_from(url)
    if not original or not url.startswith(("http://", "https://")):
        return "", "", "Invalid candidate URL", ""
    current = url
    try:
        for _ in range(5):
            with requests.get(current, headers=HEADERS, timeout=(5, 12),
                              allow_redirects=False, stream=True) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        return "", "", "Redirect missing location", current
                    target = urljoin(current, location)
                    if not target.startswith(("http://", "https://")) or domain_from(target) != original:
                        return "", "", "Cross-host or excluded redirect; manual review required", current
                    current = target
                    continue
                if response.status_code != 200 or "text/html" not in response.headers.get("content-type", "").lower():
                    return "", "", "Site unavailable or non-HTML", current
                chunks = bytearray()
                for chunk in response.iter_content(chunk_size=16384):
                    chunks.extend(chunk[:300000 - len(chunks)])
                    if len(chunks) >= 300000:
                        break
                soup = BeautifulSoup(bytes(chunks), "html.parser")
                title = soup.title.get_text(" ", strip=True) if soup.title else ""
                meta = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
                desc = meta.get("content", "") if meta else ""
                h1 = " ".join(x.get_text(" ", strip=True) for x in soup.find_all("h1", limit=2))
                return title[:250], (title + " " + desc + " " + h1)[:1200], "", current
        return "", "", "Redirect limit exceeded", current
    except (requests.RequestException, ValueError) as e:
        return "", "", type(e).__name__, current


CACHE_TTL = 24 * 60 * 60
CACHE_VERSION = 1


def cache_key(kind, *parts):
    return json.dumps([CACHE_VERSION, kind, *parts], ensure_ascii=False)


def cache_get(cx, key):
    if cx is None:
        return None
    row = cx.execute("SELECT payload FROM research_cache WHERE cache_key=? AND expires_at>?",
                     (key, time.time())).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except (ValueError, TypeError):
            return None
    return None


def cache_put(cx, key, payload):
    if cx is None:
        return
    with cx:
        cx.execute("""INSERT INTO research_cache(cache_key, payload, expires_at) VALUES (?,?,?)
                   ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload,
                       expires_at=excluded.expires_at""",
                   (key, json.dumps(payload, ensure_ascii=False), time.time() + CACHE_TTL))


def clear_research_cache(cx):
    with cx:
        cx.execute("DELETE FROM research_cache")


def discover_candidates(company, country, max_results, pause, cx=None, refresh=False):
    """Reuse only nonempty, error-free discovery results; never cache outages."""
    key = cache_key("candidates", *company_key(company, country), max_results)
    if not refresh:
        cached = cache_get(cx, key)
        if isinstance(cached, dict) and cached:
            return cached, [], True
    candidates, errors = discover_search(company, country, max_results, pause)
    structured, structured_errors = discover_wikidata(company)
    errors.extend(structured_errors)
    for dom, candidate in candidates.items():
        if dom not in structured:
            structured[dom] = candidate
            continue
        # Keep source provenance, but do not count duplicate discovery paths as
        # independent proof or change the homepage-based ranking.
        existing = structured[dom]
        sources = existing.setdefault("discovery_sources", [existing.get("search_source", "unknown")])
        for source in candidate.get("discovery_sources", [candidate.get("search_source", "unknown")]):
            if source and source not in sources:
                sources.append(source)
        entities = existing.setdefault("source_entities", [])
        if existing.get("source_entity") and existing["source_entity"] not in entities:
            entities.append(existing["source_entity"])
        if candidate.get("source_entity"):
            if candidate["source_entity"] not in entities:
                entities.append(candidate["source_entity"])
    if structured and not errors:
        # Persist only fields used by the scorer, not arbitrary upstream metadata.
        clean = {dom: {field: str(item.get(field) or "") for field in
                       ("href", "title", "body", "search_source", "source_entity")}
                 | {"discovery_sources": list(item.get("discovery_sources", [])),
                    "source_entities": list(item.get("source_entities", []))}
                 for dom, item in structured.items()}
        cache_put(cx, key, clean)
    return structured, errors, False


def cached_site_evidence(url, cx=None, refresh=False):
    key = cache_key("homepage", url)
    if not refresh:
        cached = cache_get(cx, key)
        if isinstance(cached, list) and len(cached) == 4:
            return tuple(cached), True
    result = site_evidence(url)
    if not result[2] and result[1]:
        cache_put(cx, key, result)
    return result, False


def lookup(company, country="", max_results=6, pause=2.0, cx=None, refresh=False):
    """Discover candidate domains and check whether site content supports ownership."""
    candidates, errors, cached_discovery = discover_candidates(company, country, max_results, pause, cx, refresh)
    scored = []
    site_errors = []
    for dom, result in list(candidates.items())[:max_results + 4]:
        url = result.get("href", "")
        (title, evidence, err, final_url), cached_homepage = cached_site_evidence(url, cx, refresh)
        if err:
            site_errors.append(f"{dom}: {err}")
        search_title = result.get("title", "")
        search_snippet = result.get("body", "")
        discovery_sources = result.get("discovery_sources", [])
        other_sources = [source for source in discovery_sources
                         if source != result.get("search_source")]
        # Titles often contain an exact brand followed by a marketing tagline.
        # A title alone is weaker than full-page evidence, so cap its contribution.
        title_parts = re.split(r"\s+[|–—-]\s+|\s*\|\s*", title)
        title_score = max((name_fit(company, part) for part in title_parts), default=0)
        company_score = max(name_fit(company, evidence), min(0.78, title_score))
        search_score = max(name_fit(company, search_title), name_fit(company, search_snippet))
        # Pages may be unrelated despite matching name fragments.
        if company_score >= 0.85:
            confidence = min(92, int(65 + company_score * 25))
        elif company_score >= 0.65:
            confidence = min(74, int(40 + company_score * 40))
        elif company_score >= 0.40:
            confidence = min(55, int(18 + company_score * 55))
        else:
            confidence = min(35, int(search_score * 35))
        if err:
            confidence = min(confidence, 32)
        scored.append({
            "domain": dom, "confidence": confidence,
            "evidence_url": final_url or url, "evidence_title": title or search_title,
            "matched_name": search_title,
            "homepage_evidence": evidence,
            "access_error": err,
            "discovery_url": url,
            "discovery_sources": list(dict.fromkeys(discovery_sources or [result.get("search_source", "unknown")])),
            "source_entities": list(dict.fromkeys([entity for entity in
                [result.get("source_entity", ""), *result.get("source_entities", [])] if entity])),
            "name_score": round(company_score, 3),
            "country_evidence": "unknown",
            "cached_homepage": cached_homepage,
            "cached_discovery": cached_discovery,
            "notes": f"Search: {result.get('search_source', 'unknown')}. "
                     + (err or "Compared website title, meta description and headings")
                     + (f"; entity: {result['source_entity']}" if result.get("source_entity") else "")
                     + (f"; other discovery paths (not independent verification): {', '.join(other_sources)}"
                        if other_sources else ""),
        })
        if cached_homepage:
            scored[-1]["notes"] += "; cached homepage evidence (up to 24h old)"
        else:
            time.sleep(max(0.5, pause / 2))

    scored.sort(key=lambda row: row["confidence"], reverse=True)
    # Keep the evaluated alternatives even when none qualifies as a suggestion.
    snapshot = [dict(row, rank=rank) for rank, row in enumerate(scored, 1)]
    if not scored or scored[0]["confidence"] < 40:
        return {
            "domain": "", "confidence": 0, "evidence_url": "",
            "evidence_title": "", "matched_name": "",
            "status": "review",
            "candidates": snapshot,
            "notes": "No defensible domain match. " + "; ".join((site_errors + errors)[:3]),
        }
    best = dict(scored[0])
    if len(scored) > 1 and best["confidence"] - scored[1]["confidence"] < 10:
        best["confidence"] = min(best["confidence"], 60)
        best["notes"] += "; competing plausible domains"
    best["status"] = "review"
    if cached_discovery:
        best["notes"] += "; cached discovery (up to 24h old)"
    if errors:
        best["notes"] += "; some search sources unavailable: " + "; ".join(errors[:2])
    if site_errors:
        best["notes"] += "; some candidate sites unavailable: " + "; ".join(site_errors[:2])
    best["candidates"] = snapshot
    return best


def load_queue(cx):
    """Return the current local worklist in import order."""
    return cx.execute("SELECT company, country FROM research_queue ORDER BY position").fetchall()


def save_queue(cx, companies, replace=False):
    """Append distinct company/country pairs or explicitly replace the worklist."""
    pairs = list(dict.fromkeys(company_key(company, country) for company, country in companies))
    pairs = [pair for pair in pairs if pair[0]]
    if not pairs:
        return len(load_queue(cx))
    with cx:
        cx.execute("BEGIN IMMEDIATE")
        if replace:
            cx.execute("DELETE FROM research_queue")
        cx.executemany("INSERT OR IGNORE INTO research_queue(company, country) VALUES (?,?)", pairs)
    return len(load_queue(cx))


def clear_queue(cx):
    """Remove the worklist only; never delete research results or cache."""
    with cx:
        cx.execute("DELETE FROM research_queue")


def queue_progress(companies, saved_rows):
    saved = {company_key(row["company"], row.get("country", "")): row for row in saved_rows}
    counts = {"pending": 0, "suggested": 0, "unmatched": 0, "approved": 0, "rejected": 0}
    for company, country in dict.fromkeys(companies):
        row = saved.get(company_key(company, country))
        if row is None:
            counts["pending"] += 1
        elif row.get("status") in ("approved", "rejected"):
            counts[row["status"]] += 1
        elif row.get("domain"):
            counts["suggested"] += 1
        else:
            counts["unmatched"] += 1
    return counts


def eligible_companies(companies, saved_rows, retry_unmatched=False):
    """Keep manually approved or rejected results out of automated retries."""
    saved = {company_key(row["company"], row.get("country", "")): row for row in saved_rows}
    pending = []
    seen = set()
    for company, country in companies:
        key = company_key(company, country)
        if not key[0] or key in seen:
            continue
        seen.add(key)
        row = saved.get(key)
        if row is None or (retry_unmatched and not row.get("domain")
                           and row.get("status") not in {"approved", "rejected"}):
            pending.append(key)
    return pending


def load_candidate_snapshot(cx, company, country=""):
    """Return the latest nonempty evaluated shortlist, independent of the cache."""
    row = cx.execute("SELECT payload, evaluated_at FROM candidate_snapshots WHERE company=? AND country=?",
                     company_key(company, country)).fetchone()
    if row is None:
        return [], ""
    return json.loads(row[0]), row[1]


def safe_spreadsheet_cell(value):
    """Escape untrusted text that spreadsheet software could evaluate as a formula."""
    if not isinstance(value, str):
        return value
    stripped = value.lstrip()
    if value.startswith(("\t", "\r")) or stripped.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def safe_spreadsheet_records(records):
    """Escape untrusted text fields in saved-result rows before CSV/XLSX export."""
    return [
        {key: safe_spreadsheet_cell(value) for key, value in record.items()}
        for record in records
    ]


def candidate_export_rows(company, country, candidates, evaluated_at="", current_domain="", current_status=""):
    """Flatten a saved shortlist for spreadsheet export without losing its evidence context."""
    fields = (
        ("Company", company), ("Country", country), ("Evaluated at", evaluated_at),
        ("Current domain", current_domain), ("Current status", current_status),
    )
    rows = []
    for item in candidates:
        row = {name: safe_spreadsheet_cell(value) for name, value in fields}
        row.update({
            "Rank": item.get("rank", ""),
            "Candidate domain": safe_spreadsheet_cell(item.get("domain", "")),
            "Confidence": item.get("confidence", ""),
            "Name fit": item.get("name_score", ""),
            "Country evidence": safe_spreadsheet_cell(item.get("country_evidence", "")),
            "Discovery sources": safe_spreadsheet_cell("; ".join(map(str, item.get("discovery_sources") or []))),
            "Discovery URL": safe_spreadsheet_cell(item.get("discovery_url", "")),
            "Evidence URL": safe_spreadsheet_cell(item.get("evidence_url", "")),
            "Evidence title": safe_spreadsheet_cell(item.get("evidence_title", "")),
            "Matched name": safe_spreadsheet_cell(item.get("matched_name", "")),
            "Homepage evidence": safe_spreadsheet_cell(item.get("homepage_evidence", "")),
            "Access error": safe_spreadsheet_cell(item.get("access_error", "")),
            "Source entities": safe_spreadsheet_cell("; ".join(map(str, item.get("source_entities") or []))),
            "Notes": safe_spreadsheet_cell(item.get("notes", "")),
        })
        rows.append(row)
    return rows


def select_candidate_for_review(cx, company, country, domain):
    """Save a shortlist candidate as the current suggestion without approving it."""
    company, country = company_key(company, country)
    if not company:
        raise ValueError("Company name is required")
    selected_domain = domain_from(domain)
    if not selected_domain:
        raise ValueError("A valid public domain is required")

    snapshot = cx.execute(
        "SELECT payload FROM candidate_snapshots WHERE company=? AND country=?",
        (company, country),
    ).fetchone()
    if snapshot is None:
        raise ValueError("No saved candidate evidence exists for this company and country")
    candidates = json.loads(snapshot[0])
    candidate = next(
        (item for item in candidates
         if domain_from(item.get("domain", "")) == selected_domain),
        None,
    )
    if candidate is None:
        raise ValueError("Select a domain from the saved candidate evidence")

    with cx:
        existing = cx.execute(
            "SELECT status, notes FROM results WHERE company=? AND country=?",
            (company, country),
        ).fetchone()
        if existing and (existing[0] or "").casefold() in {"approved", "rejected"}:
            raise ValueError("Approved or rejected results cannot be replaced")

        rank = candidate.get("rank", "")
        note = f"Manually selected from saved candidate evidence (rank {rank}) for review."
        notes = " | ".join(part for part in (existing[1] if existing else "", note) if part)
        cx.execute(
            """INSERT INTO results(company, country, domain, confidence, evidence_url,
                    evidence_title, matched_name, status, notes, checked_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(company, country) DO UPDATE SET
                    domain=excluded.domain, confidence=excluded.confidence,
                    evidence_url=excluded.evidence_url, evidence_title=excluded.evidence_title,
                    matched_name=excluded.matched_name, status='review',
                    notes=excluded.notes, checked_at=excluded.checked_at
                WHERE COALESCE(results.status, '') NOT IN ('approved', 'rejected')""",
            (company, country, selected_domain, candidate.get("confidence", 0),
             candidate.get("evidence_url", ""), candidate.get("evidence_title", ""),
             candidate.get("matched_name", ""), "review", notes,
             datetime.now(timezone.utc).isoformat()),
        )
    return candidate


def add_manual_candidate(cx, company, country, domain, evidence_url, note=""):
    """Append a manually found domain with its source, without scoring or approving it."""
    company, country = company_key(company, country)
    if not company:
        raise ValueError("Company name is required")
    candidate_domain = domain_from(domain)
    if not candidate_domain:
        raise ValueError("A valid public domain is required")
    source_url = str(evidence_url or "").strip()
    parsed_source = urlparse(source_url)
    if parsed_source.scheme not in ("http", "https") or not domain_from(source_url):
        raise ValueError("A public HTTP(S) evidence URL is required")

    existing = cx.execute(
        "SELECT status FROM results WHERE company=? AND country=?", (company, country)
    ).fetchone()
    if existing is None:
        raise ValueError("Research this company/country before adding candidate evidence")
    if (existing[0] or "").casefold() in {"approved", "rejected"}:
        raise ValueError("Approved or rejected results cannot be changed")

    snapshot = cx.execute(
        "SELECT payload FROM candidate_snapshots WHERE company=? AND country=?",
        (company, country),
    ).fetchone()
    candidates = json.loads(snapshot[0]) if snapshot else []
    if any(domain_from(item.get("domain", "")) == candidate_domain for item in candidates):
        raise ValueError("This domain is already in the saved candidate evidence")
    if len(candidates) >= 20:
        raise ValueError("The shortlist is full; remove a candidate before adding another")

    candidate = {
        "rank": max((item.get("rank", 0) for item in candidates), default=0) + 1,
        "domain": candidate_domain,
        "confidence": 0,
        "name_score": 0,
        "country_evidence": "unknown",
        "discovery_sources": ["manual"],
        "discovery_url": source_url,
        "evidence_url": source_url,
        "evidence_title": "",
        "matched_name": "",
        "homepage_evidence": "",
        "access_error": "",
        "source_entities": [],
        "cached_homepage": False,
        "cached_discovery": False,
        "notes": "Manually entered; domain ownership and country have not been independently verified."
                + (f" Reviewer note: {str(note).strip()}" if str(note).strip() else ""),
    }
    candidates.append(candidate)
    with cx:
        cx.execute(
            """INSERT INTO candidate_snapshots(company, country, payload, evaluated_at)
               VALUES (?,?,?,?) ON CONFLICT(company, country) DO UPDATE SET
               payload=excluded.payload, evaluated_at=excluded.evaluated_at""",
            (company, country, json.dumps(candidates, ensure_ascii=False),
             datetime.now(timezone.utc).isoformat()),
        )
    return candidate


def write_result(cx, company, result, country=""):
    company, country = company_key(company, country)
    if not company:
        raise ValueError("Company name is required")
    with cx:
        cursor = cx.execute("""INSERT INTO results(company, country, domain, confidence, evidence_url, evidence_title,
                matched_name, status, notes, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(company, country) DO UPDATE SET
                domain=excluded.domain, confidence=excluded.confidence,
                evidence_url=excluded.evidence_url, evidence_title=excluded.evidence_title,
                matched_name=excluded.matched_name, status=excluded.status,
                notes=excluded.notes, checked_at=excluded.checked_at
            WHERE COALESCE(results.status, '') NOT IN ('approved', 'rejected')""",
            (company, country, result.get("domain", ""), result.get("confidence", 0),
             result.get("evidence_url", ""), result.get("evidence_title", ""),
             result.get("matched_name", ""), result.get("status", "review"),
             result.get("notes", ""), datetime.now(timezone.utc).isoformat()))
        if cursor.rowcount and result.get("candidates"):
            # No empty/error-only retry may erase an earlier shortlist.
            cx.execute("""INSERT INTO candidate_snapshots(company, country, payload, evaluated_at)
                VALUES (?,?,?,?) ON CONFLICT(company, country) DO UPDATE SET
                payload=excluded.payload, evaluated_at=excluded.evaluated_at""",
                (company, country, json.dumps(result["candidates"], ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat()))
