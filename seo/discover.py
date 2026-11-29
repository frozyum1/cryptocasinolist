#!/usr/bin/env python3
"""Find what to write next and what to improve, from real search data.

Sources (each optional; missing credentials just skip that source):
  - Bing Webmaster keyword research (BING_WEBMASTER_API_KEY): related queries
    with monthly impressions for our seed topics, per market.
  - Google Search Console (GSC_SERVICE_ACCOUNT_JSON): what we already show up
    for, and pages ranking on page 2-3 that a rewrite could push up.

Output:
  - new keyword rows (status 'planned', with impressions and related queries)
    in data/keywords.json, after Claude groups queries into pages so related
    searches share one strong page instead of many thin ones;
  - data/opportunities.json with refresh targets for the autopilot.

  python3 seo/discover.py [--dry-run]
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import intent  # noqa: E402
import llm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = "https://cryptocasinolist.io/"
GSC_PROPERTY = os.environ.get("GSC_PROPERTY", "sc-domain:cryptocasinolist.io")
MARKETS = [("us", "en-US", "en"), ("gb", "en-GB", "en"), ("ru", "ru-RU", "ru"), ("br", "pt-BR", "pt"), ("es", "es-ES", "es")]
SEEDS = {
    "en": ["crypto casino", "bitcoin casino", "crypto casino bonus", "no kyc casino", "usdt casino",
           "provably fair", "crash gambling", "stake alternative", "crypto gambling", "plinko", "mines game",
           # Added 2026-11-16: the original eleven seeds were exhausted (0-1 new ideas a week).
           "dice gambling", "limbo casino game", "keno crypto", "crypto slots", "bitcoin roulette",
           "crypto blackjack", "casino free spins crypto", "crypto casino withdrawal", "casino wagering",
           "bitcoin dice", "casino house edge", "crypto casino vs"],
    "ru": ["крипто казино", "биткоин казино", "казино без верификации", "краш игра",
           "бонус крипто казино", "казино usdt", "вывод из казино на криптокошелек"],
    "pt": ["cassino cripto", "cassino bitcoin", "crash aposta", "bônus cassino cripto", "cassino usdt", "jogo mines"],
    "es": ["casino cripto", "casino bitcoin", "juego crash", "bono casino cripto", "casino usdt", "juego mines"],
}
SEEN = "data/seen-queries.json"
SEEN_DAYS = 90      # a query Claude has already triaged is not sent again for this long
TRIAGE_BATCH = 150
TRIAGE_BATCHES = 3  # per run; ~1,500 relevant queries come back, so the backlog clears in about a month
RELEVANT = re.compile(r"casino|cassino|казино|gambl|bet|slot|crash|plinko|mines|dice|limbo|keno|poker|roulette|blackjack|"
                      r"bonus|bônus|бонус|kyc|provably|stake|usdt|bitcoin|btc|crypto|cripto|крипто|wager|rtp|jackpot", re.I)


def load_json(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(os.path.join(ROOT, path), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


# ── Bing ────────────────────────────────────────────────────────────────────

def bing_related(key, q, country, language):
    end = datetime.date.today() - datetime.timedelta(days=3)
    start = end - datetime.timedelta(days=30)
    params = urllib.parse.urlencode({"apikey": key, "q": q, "country": country, "language": language,
                                     "startDate": start.isoformat(), "endDate": end.isoformat()})
    url = f"https://ssl.bing.com/webmaster/api.svc/json/GetRelatedKeywords?{params}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Content-Type": "application/json"}), timeout=30) as r:
        return json.load(r).get("d") or []


def from_bing():
    key = os.environ.get("BING_WEBMASTER_API_KEY")
    if not key:
        print("bing: no BING_WEBMASTER_API_KEY, skipped")
        return []
    found = {}
    for country, language, lang in MARKETS:
        for seed in SEEDS[lang]:
            try:
                rows = bing_related(key, seed, country, language)
            except Exception as e:  # noqa: BLE001 - one bad market must not stop the run
                print(f"bing: {seed!r} {country}: {type(e).__name__} {e}")
                continue
            for r in rows:
                q = (r.get("Query") or "").strip().lower()
                imp = int(r.get("Impressions") or r.get("BroadImpressions") or 0)
                if q and RELEVANT.search(q):
                    k = (q, lang)
                    found[k] = max(found.get(k, 0), imp)
    print(f"bing: {len(found)} relevant queries")
    return [{"q": q, "lang": lang, "impressions": imp, "source": "bing"} for (q, lang), imp in found.items()]


# ── Google Search Console ──────────────────────────────────────────────────

def gsc_rows():
    raw = os.environ.get("GSC_SERVICE_ACCOUNT_JSON")
    if not raw:
        print("gsc: no GSC_SERVICE_ACCOUNT_JSON, skipped")
        return []
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    creds = service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
    end = datetime.date.today() - datetime.timedelta(days=3)
    body = {"startDate": (end - datetime.timedelta(days=28)).isoformat(), "endDate": end.isoformat(),
            "dimensions": ["query", "page"], "rowLimit": 5000}
    url = f"https://www.googleapis.com/webmasters/v3/sites/{urllib.parse.quote(GSC_PROPERTY, safe='')}/searchAnalytics/query"
    resp = AuthorizedSession(creds).post(url, json=body, timeout=60)
    resp.raise_for_status()
    rows = resp.json().get("rows", [])
    print(f"gsc: {len(rows)} query/page rows")
    return [{"q": r["keys"][0], "page": r["keys"][1], "impressions": r["impressions"], "clicks": r["clicks"],
             "position": r["position"]} for r in rows]


def refresh_targets(rows, manifest):
    """Pages on positions 5-30 with real impressions: the cheapest traffic to win."""
    by_url = {p["url"]: p for p in manifest["pages"] if p["file"].startswith("content/")}  # never generated hubs
    agg = {}
    for r in rows:
        if 5 <= r["position"] <= 30 and r["page"] in by_url:
            a = agg.setdefault(r["page"], {"impressions": 0, "queries": []})
            a["impressions"] += r["impressions"]
            a["queries"].append(f"{r['q']} (pos {r['position']:.0f}, {r['impressions']} impr.)")
    out = []
    for url, a in sorted(agg.items(), key=lambda kv: -kv[1]["impressions"]):
        if a["impressions"] >= 20:
            out.append({"file": by_url[url]["file"], "impressions": a["impressions"],
                        "reason": "ranks on page 2-3 for: " + "; ".join(a["queries"][:8])})
    return out


# ── Grouping new queries into pages ─────────────────────────────────────────

TRIAGE_SYSTEM = """You plan pages for cryptocasinolist.io, a crypto casino comparison and guides site (EN, RU, PT, ES).
Group the candidate search queries into pages. One page per distinct search intent; near-duplicates and
reformulations go into the same page as 'related'. Prefer extending an existing page (merge_into) when it already
covers the intent. Drop queries that are navigational for another brand's login, illegal, about sports betting
odds (we have no sportsbook), adult, or would need facts we cannot verify (e.g. a named casino we do not list,
country-specific law). Slugs: lowercase, hyphens, prefixed by language for non-English (ru/, pt/, es/), with
guides/ for how-to and explainer topics and compare/ for X vs Y.

Tag each page with the searcher's intent: choose_casino (picking, comparing, reviewing a casino), bonus,
play (depositing, withdrawing, getting started at a crypto casino), game_guide (how a casino game works),
general_crypto (crypto with no gambling angle: prices, wallets, "what is bitcoin"), or other (including free
non-gambling games such as minesweeper, solitaire or "google minesweeper": the searcher wants to play for free,
not to gamble). Drop general_crypto and other queries entirely, and never merge them into an existing page,
unless the page can genuinely answer them for a gambler (e.g. "best crypto for casino deposits" is play, "xrp
price" is dropped, "minesweeper online free" is dropped)."""

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"pages": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "q": {"type": "string"}, "lang": {"type": "string"}, "slug": {"type": "string"},
            "tier": {"type": "string", "enum": ["head", "mid", "long"]},
            "intent": {"type": "string", "enum": ["choose_casino", "bonus", "play", "game_guide", "general_crypto", "other"]},
            "merge_into": {"type": "string"}, "related": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["q", "lang", "slug", "tier", "intent", "merge_into", "related"],
        "additionalProperties": False}}},
    "required": ["pages"], "additionalProperties": False,
}


def topic_key(slug, lang="en"):
    """One identity per topic, so the same page is not planned twice under two spellings.

    The queue held /compare/usdc-vs-usdt/ and /compare/usdt-vs-usdc/, /guides/crypto-slots/ and
    /crypto-slots/, /pt/guides/como-funciona-o-crash/ and /pt/guias/como-funciona-o-crash/.
    The folder and the word order do not make a different page; the words of the last segment do.
    """
    parts = [p for p in slug.strip("/").split("/") if p]
    if parts and parts[0] in ("ru", "pt", "es", "tr"):
        lang, parts = parts[0], parts[1:]
    return lang, frozenset(w for w in re.split(r"[^\w]+", parts[-1].lower()) if w) if parts else frozenset()


def seen_key(c):
    return f"{c['q'].lower()}|{c['lang']}"


def fresh_candidates(candidates, keywords, seen, today):
    """The next batch for triage: unknown to the plan, not triaged recently, worth most first.

    Without the 'seen' filter every weekly run sent Claude the same 150 highest-volume
    queries, which it had already merged or dropped, so discovery found nothing new and
    the long tail (where a ten-week-old site can rank) was never looked at.
    """
    known = set()
    for k in keywords["keywords"]:
        known.add(k["q"].lower())
        known.update(r.lower() for r in k.get("related", []))
    cutoff = (today - datetime.timedelta(days=SEEN_DAYS)).isoformat()
    fresh = [c for c in candidates
             if c["q"].lower() not in known and seen.get(seen_key(c), "") < cutoff
             and intent.WEIGHTS[intent.classify(c["q"])] >= 0.3]
    fresh.sort(key=lambda c: -intent.score(c))
    return fresh[:TRIAGE_BATCH]


def triage(candidates, keywords, pages, seen=None, today=None):
    today = today or datetime.date.today()
    seen = {} if seen is None else seen
    fresh = fresh_candidates(candidates, keywords, seen, today)
    if not fresh:
        return [], []
    listing = "\n".join(f"{c['q']} [{c['lang']}] {c.get('impressions', '?')} impr." for c in fresh)
    existing = "\n".join(f"/{s}/ - {t}" for _, s, t in pages)
    result = llm.call(TRIAGE_SYSTEM, ["Existing pages:\n" + existing,
                                      "Candidate queries (impressions are monthly):\n" + listing + "\n\nGroup them."],
                      effort="medium", schema=TRIAGE_SCHEMA, max_tokens=32000)
    for c in fresh:  # only once Claude has answered: a failed call leaves them for the next run
        seen[seen_key(c)] = today.isoformat()
    imp = {c["q"].lower(): c.get("impressions", 0) for c in fresh}
    new_rows, merges = [], []
    have_slugs = {k["slug"] for k in keywords["keywords"]} | {s for _, s, _ in pages}
    have_topics = {topic_key(s) for s in have_slugs}
    for p in result["pages"]:
        total = imp.get(p["q"].lower(), 0) + sum(imp.get(r.lower(), 0) for r in p["related"])
        if p["intent"] in ("general_crypto", "other"):
            continue  # not worth a page, and not worth bending an existing one towards
        if p["merge_into"]:
            merges.append({"slug": p["merge_into"].strip("/"), "queries": [p["q"]] + p["related"], "impressions": total})
        elif p["intent"] == "general_crypto":
            continue  # no gambling angle: not worth a page on this site
        elif p["slug"].strip("/") not in have_slugs and topic_key(p["slug"], p["lang"]) not in have_topics:
            have_topics.add(topic_key(p["slug"], p["lang"]))
            new_rows.append({"q": p["q"], "lang": p["lang"], "tier": p["tier"], "slug": p["slug"].strip("/"),
                             "status": "planned", "priority": 40, "impressions": total, "related": p["related"],
                             "intent": p["intent"],
                             "found": datetime.date.today().isoformat()})
    return new_rows, merges


def main(argv=None, new_topics=True):
    """new_topics=False refreshes only the Search Console targets: no Bing calls, no triage."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    from draft import existing_pages
    keywords = load_json("data/keywords.json")
    pages = existing_pages()
    manifest = load_json("build-manifest.json")

    gsc = gsc_rows()
    candidates = (from_bing() + [{"q": r["q"], "lang": "en", "impressions": r["impressions"], "source": "gsc"}
                                 for r in gsc if r["position"] > 10]) if new_topics else []
    seen = load_json(SEEN) if os.path.exists(os.path.join(ROOT, SEEN)) else {}
    new_rows, merges = [], []
    for _ in range(TRIAGE_BATCHES if candidates else 0):
        try:
            rows, more = triage(candidates, {"keywords": keywords["keywords"] + new_rows}, pages, seen)
        except llm.LLMError as e:  # keep what the earlier batches found
            print(f"discover: triage batch failed: {e}")
            break
        taken = {r["slug"] for r in new_rows}
        new_rows += [r for r in rows if r["slug"] not in taken]
        merges += more
        if not rows and not more:
            break

    # Refresh targets come from real rankings only. Queries Claude merged into an existing page
    # used to be added here as "also cover these searches" and drove a rewrite a day by keyword
    # volume; they now only keep those queries from being triaged again (seen-queries.json).
    opportunities = {"updated": datetime.date.today().isoformat(), "refresh": refresh_targets(gsc, manifest)}
    print(f"discover: {len(new_rows)} new page ideas, {len(opportunities['refresh'])} refresh targets")
    for r in new_rows[:10]:
        print(f"  + {r['q']} [{r['lang']}] -> /{r['slug']}/ ({r['impressions']} impr.)")
    if args.dry_run:
        return
    keywords["keywords"].extend(new_rows)
    cutoff = (datetime.date.today() - datetime.timedelta(days=SEEN_DAYS)).isoformat()
    save_json(SEEN, {k: v for k, v in sorted(seen.items()) if v >= cutoff})
    save_json("data/keywords.json", keywords)
    save_json("data/opportunities.json", opportunities)


if __name__ == "__main__":
    main()
