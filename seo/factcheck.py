#!/usr/bin/env python3
"""Re-check each competitor's facts against the casino's own published pages, with no person.

The monthly "facts review" issue asked a human to open every casino and update the data file.
Nobody did: by late November four casinos still carried a 5 September date and the site printed
"not verified this month" next to their offers. This does the same check with Claude and
Anthropic's web search and fetch tools, restricted to the casino's own domain.

Rules that keep an automatic check honest:
  - Only the casino's own site counts as a source. A fact is confirmed or changed only with the
    page URL and a quote from it; anything else stays as it was, with its old date.
  - A changed value is applied only when it has the right shape (four languages, a number, a
    yes/no) AND its quote backs it. Ratings, ranks and launch years are never touched.
  - `verified_at` moves to today only when every core fact (KYC, withdrawals, coins) was
    confirmed or corrected. The offer has its own date (`bonus.verified_at`).
  - Lumenbet is skipped: its facts are ours, and its offer is read from the live API at build.
  - A field listed in a casino's `locked` was set by the owner: it is not asked about or changed.
  - Hands-on tests (`test_log`) can never come from here.

  python3 seo/factcheck.py [--casino stake] [--dry-run]
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import llm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = "data/casinos.json"
MAX_AGE_DAYS = 30        # re-check a casino once its facts are older than this
RETRY_DAYS = 7           # after a check that could not confirm the core facts
PER_RUN = 1              # casinos per autopilot run: the check is slow and uses web tools
LANGS = ("en", "ru", "pt", "es")
CORE = ("kyc_note", "withdrawal", "coins")
TEXT_FIELDS = ("licence", "coins", "kyc_note", "withdrawal", "bonus_summary")
BOOL_FIELDS = ("usdt_trc20", "sportsbook", "prediction_markets", "provably_fair")
FIELDS = TEXT_FIELDS + BOOL_FIELDS + ("slots", "kyc")
KYC_LEVELS = ("none", "level", "often", "required")

SYSTEM = """You verify facts about an online crypto casino for a comparison site, using web search and web fetch on the casino's OWN website only (its main site, help centre, terms, promotions and FAQ pages).

For each field you are given, decide:
- confirmed: a page on the casino's own site states it, or states something the current value summarises fairly.
- changed: a page on the casino's own site clearly states something different. Give the corrected value.
- unverifiable: you could not find it on the casino's own site (blocked page, not published, ambiguous). This is a normal, honest answer; never guess, and never use a review site, forum, affiliate page or your memory as the source.

For confirmed and changed you must give source_url (a page you actually fetched or that appeared in a search result on the casino's domain) and quote (the exact words from that page, at most 300 characters, that support your answer). A changed numeric or yes/no value must be readable from the quote itself.

new_value, only for changed, is a JSON string:
- text fields (licence, coins, kyc_note, withdrawal, bonus_summary): an object with the same short factual wording in four languages, {"en": "...", "ru": "...", "pt": "...", "es": "..."}, each at most 110 characters, in the style of the current value. No marketing words.
- yes/no fields: true or false.
- slots: a count like "3,000+".
- kyc: one of "none", "level", "often", "required" (whether ID is needed to withdraw).
For confirmed and unverifiable, new_value is an empty string."""

SCHEMA = {
    "type": "object",
    "properties": {
        "fields": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "field": {"type": "string", "enum": list(FIELDS)},
                "status": {"type": "string", "enum": ["confirmed", "changed", "unverifiable"]},
                "source_url": {"type": "string"},
                "quote": {"type": "string"},
                "new_value": {"type": "string"},
            },
            "required": ["field", "status", "source_url", "quote", "new_value"],
            "additionalProperties": False}},
        "summary": {"type": "string"},
    },
    "required": ["fields", "summary"],
    "additionalProperties": False,
}


def load():
    with open(os.path.join(ROOT, DATA), encoding="utf-8") as f:
        return json.load(f)


def save(data):
    with open(os.path.join(ROOT, DATA), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def domain(url):
    return urllib.parse.urlparse(url if "//" in url else "//" + url).netloc.lower().removeprefix("www.")


def on_site(url, casino):
    """True when url is on the casino's own domain or a subdomain of it."""
    host, own = domain(url or ""), domain(casino["url"])
    return bool(host) and (host == own or host.endswith("." + own))


def current(casino, field):
    if field == "bonus_summary":
        return (casino.get("bonus") or {}).get("summary")
    return casino.get(field)


def due(casino, today, attempts=None):
    """Whether this casino should be checked now. attempts: {id: last attempt ISO date}."""
    if casino["id"] == "lumenbet":
        return False
    dates = [d for d in (casino.get("verified_at"), (casino.get("bonus") or {}).get("verified_at")) if d]
    oldest = min(dates) if len(dates) == 2 else None  # a missing date counts as never checked
    if oldest and (today - datetime.date.fromisoformat(oldest)).days <= MAX_AGE_DAYS:
        return False
    last = (attempts or {}).get(casino["id"])
    return not last or (today - datetime.date.fromisoformat(last)).days >= RETRY_DAYS


def queue(data, today, attempts=None):
    """Casinos to check, the stalest first."""
    todo = [c for c in data["casinos"] if due(c, today, attempts)]
    return sorted(todo, key=lambda c: c.get("verified_at") or "")


def parse_value(field, raw):
    """The corrected value in the data file's shape, or None when it does not have that shape."""
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        v = raw
    if field in TEXT_FIELDS:
        if isinstance(v, dict) and all(isinstance(v.get(l), str) and 2 <= len(v[l].strip()) <= 120 for l in LANGS):
            return {l: v[l].strip() for l in LANGS}
        return None
    if field in BOOL_FIELDS:
        return v if isinstance(v, bool) else None
    if field == "slots":
        return v if isinstance(v, str) and re.fullmatch(r"\d{1,3}(,\d{3})*\+?", v.strip()) else None
    if field == "kyc":
        return v if v in KYC_LEVELS else None
    return None


def quote_backs(field, value, quote):
    """A changed number must be readable in the quote; text and yes/no only need a real quote."""
    if len(quote.strip()) < 12:
        return False
    if field == "slots":
        digits = re.sub(r"\D", "", value)
        return digits in re.sub(r"[^\d]", "", quote)
    return True


def apply(casino, report, today):
    """Apply one casino's report to its data in place. Returns the outcome for the log."""
    confirmed, changed, unresolved, rejected = [], [], [], []
    locked = set(casino.get("locked") or ())  # set by the owner: never asked about, never changed
    for item in report.get("fields", []):
        field, status = item["field"], item["status"]
        if field in locked:
            continue
        if status == "unverifiable":
            unresolved.append(field)
            continue
        if not on_site(item.get("source_url"), casino) or len((item.get("quote") or "").strip()) < 12:
            rejected.append(f"{field}: source is not a quoted page on {domain(casino['url'])}")
            unresolved.append(field)
            continue
        if status == "confirmed":
            confirmed.append(field)
            continue
        value = parse_value(field, item.get("new_value"))
        if value is None or not quote_backs(field, value if isinstance(value, str) else "", item["quote"]):
            rejected.append(f"{field}: proposed change has the wrong shape or the quote does not back it")
            unresolved.append(field)
            continue
        if value == current(casino, field):
            confirmed.append(field)
            continue
        if field == "bonus_summary":
            casino.setdefault("bonus", {})["summary"] = value
        else:
            casino[field] = value
        changed.append({"field": field, "source": item["source_url"], "quote": item["quote"][:300]})

    resolved = set(confirmed) | {c["field"] for c in changed}
    iso = today.isoformat()
    core_ok = all(f in resolved for f in CORE)
    if core_ok:
        casino["verified_at"] = iso
        casino["verified_by"] = "automated check of the casino's own pages"
        casino["unconfirmed"] = sorted(set(unresolved) - {"bonus_summary"})
    if "bonus_summary" in resolved:
        bonus = casino.setdefault("bonus", {})
        bonus["verified_at"] = iso
        src = next((i["source_url"] for i in report["fields"] if i["field"] == "bonus_summary"), None)
        if src:
            bonus["verified_source"] = src
    return {"casino": casino["id"], "verified": core_ok, "offer_verified": "bonus_summary" in resolved,
            "confirmed": sorted(confirmed), "changed": changed, "unresolved": sorted(set(unresolved)),
            "rejected": rejected, "summary": (report.get("summary") or "")[:300]}


def ask(casino):
    host = domain(casino["url"])
    fields = {f: current(casino, f) for f in FIELDS if f not in (casino.get("locked") or ())}
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 8, "allowed_domains": [host]},
             {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 10, "allowed_domains": [host]}]
    prompt = (f"Casino: {casino['name']}\nOwn site: {casino['url']} (start there, then its help centre, terms and "
              f"promotions pages on {host} and its subdomains)\n\nCurrent values to check:\n"
              + json.dumps(fields, ensure_ascii=False, indent=1)
              + "\n\nCheck every field and answer for each one.")
    return llm.call(SYSTEM, [prompt], effort="high", schema=SCHEMA, max_tokens=32000, tools=tools)


def run(today=None, only=None, dry_run=False, attempts=None, limit=PER_RUN, asker=ask):
    """Check the casinos that are due. Returns a list of outcomes; never raises for one casino."""
    today = today or datetime.date.today()
    data = load()
    todo = [c for c in data["casinos"] if c["id"] == only] if only else queue(data, today, attempts)[:limit]
    outcomes = []
    for casino in todo:
        try:
            outcome = apply(casino, asker(casino), today)
        except llm.LLMError as e:
            outcome = {"casino": casino["id"], "verified": False, "offer_verified": False, "confirmed": [],
                       "changed": [], "unresolved": [], "rejected": [], "failed": True, "summary": f"check failed: {e}"[:300]}
        outcomes.append(outcome)
        print(f"factcheck {casino['id']}: verified={outcome['verified']} offer={outcome['offer_verified']} "
              f"changed={[c['field'] for c in outcome['changed']]} unresolved={outcome['unresolved']}")
    if outcomes and not dry_run:
        save(data)
    return outcomes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--casino")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    print(json.dumps(run(only=a.casino, dry_run=a.dry_run), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
