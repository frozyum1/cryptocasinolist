#!/usr/bin/env python3
"""SEO autopilot for cryptocasinolist.io: runs daily in GitHub Actions, no human needed.

Each run:
  1. (Mondays, or --discover) find new queries and refresh targets from Bing / Search Console.
  2. Write one new page for the best planned keyword.
  3. Rewrite one existing page: a page-2 ranking from Search Console first, else the thinnest page.
  4. Every page goes through seo/review.py, with up to three drafts, each given the reviewer's
     findings on the one before. Publishable pages are committed to main and deployed. A page
     that still fails is thrown away and its findings are kept, so the next try starts from them;
     nothing waits for a person. A topic that fails on two days, or is rejected, is marked 'skip'.
  5. Once a week, measure the results (seo/metrics.py): clicks, impressions, indexed pages.
  6. (Mondays) write the weekly report into ONE open issue: results first, then activity.
  7. Re-check one competitor's facts against its own site when they are a month old (seo/factcheck.py).

The autopilot paces itself on what Google has actually taken in (plan()). While fewer than
30% of the pages are indexed it writes no new pages: adding to a site Google is not reading
only deepens the backlog. Between 30% and 60% it writes long-tail pages only. Rewrites follow
evidence, never keyword volume: a page Search Console shows on page 2-3, a page Google crawled
and declined, or a thin page. Until 2026-11-30 rewrites also chased Bing's related-keyword
volume, which bent pages towards searches they could not answer ("stake poker", "fair payout
casinos canada") while 55 of 56 pages were not indexed at all.

A step that crashes is recorded and the run carries on. If the final quality gate fails, the
day's pages are taken back out, the topic is charged a failure, and the log is still pushed, so
one bad draft can never stop the pipeline for days (20-22 November: three runs lost that way).

Discovery also runs when fewer than a week of planned topics is left, so the queue cannot run dry
between Mondays.

Controls (repo variables): AUTOPILOT=on | pr-only | off, AUTOPILOT_NEW_PER_RUN (default 1),
AUTOPILOT_REFRESH_PER_RUN (default 1), AUTOPILOT_MIN_SCORE (default 8). Not wired into the
workflow file, so they take their defaults unless added there: AUTOPILOT_ON_FAIL=retry | pr
(pr opens a pull request for a failed page, the old behaviour), AUTOPILOT_ATTEMPTS (default 3).

  python3 seo/autopilot.py [--discover] [--no-git]
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import draft  # noqa: E402
import llm  # noqa: E402
import review  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODE = os.environ.get("AUTOPILOT", "on")
NEW_PER_RUN = int(os.environ.get("AUTOPILOT_NEW_PER_RUN", "1"))
REFRESH_PER_RUN = int(os.environ.get("AUTOPILOT_REFRESH_PER_RUN", "1"))
ON_FAIL = os.environ.get("AUTOPILOT_ON_FAIL", "retry")
MAX_ATTEMPTS = max(1, int(os.environ.get("AUTOPILOT_ATTEMPTS", "3")))
MAX_TOPIC_FAILS = 2           # days a new topic may fail review before it is skipped
REFRESH_COOLDOWN_DAYS = 45    # after a published refresh
REFRESH_RETRY_DAYS = 7        # after a failed one
REFRESH_MAX_FAILS = 3         # failed tries inside the cooldown window before the page is left alone
MIN_QUEUE = 7                 # planned topics; fewer than this triggers discovery on any day
INDEX_GATE_NEW = 0.30         # share of pages Google must have indexed before new ones are written
INDEX_GATE_HEAD = 0.60        # below this, long-tail topics only
LONG_TAIL_CAP = 500           # monthly impressions counted per topic while long-tail only
REPORT_TITLE = "SEO autopilot weekly report"
DISCOVERY_MIN_GAP_DAYS = 3
NEVER_REFRESH = {"privacy", "404", "responsible-gambling", "about"}
TODAY = datetime.date.today().isoformat()
USE_GIT = True


def sh(*cmd, check=True):
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def jload(path, default):
    p = os.path.join(ROOT, path)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def jsave(path, data):
    with open(os.path.join(ROOT, path), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def build():
    sh(sys.executable, "build.py")


# ── One unit of work: write, review (one retry with feedback), then ship ─────

def findings(report, limit=6):
    """The reviewer's objections, short enough to keep in the log and feed to the next draft."""
    items = report.get("problems") or (report.get("unsupported_claims", []) + report.get("rule_violations", [])
                                       + report.get("quality_issues", []))
    return [str(x)[:400] for x in items[:limit]]


def produce(kind, path, make, original=None, feedback=None):
    """make(feedback) returns page text. Returns (publishable, report, attempts).

    feedback: findings from an earlier day's failed try, so the first draft already avoids them.
    """
    report = {}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            text = make(feedback)
        except llm.LLMError as e:
            return False, {"stage": "llm", "problems": [str(e)], "feedback": str(e)}, attempt
        with open(os.path.join(ROOT, path), "w", encoding="utf-8") as f:
            f.write(text)
        try:
            ok, report = review.review(path, original)
        except llm.LLMError as e:
            return False, {"stage": "llm", "problems": [f"review failed: {e}"], "feedback": str(e)}, attempt
        print(f"  {kind} attempt {attempt}: {'PUBLISHABLE' if ok else 'not publishable'} "
              f"({report.get('stage')} score={report.get('score', '-')})")
        if ok or report.get("verdict") == "reject":
            return ok, report, attempt
        feedback = report.get("feedback")
    return False, report, MAX_ATTEMPTS


def ship(kind, path, title, ok, report):
    """Publish to main or open a PR. Returns a short outcome string."""
    if not USE_GIT:
        return "local only (--no-git)"
    if ok and MODE == "on":
        sh("git", "add", path)
        sh("git", "commit", "-m", f"autopilot {kind}: {title}\n\nReviewer score {report.get('score')}: {report.get('summary', '')}")
        return "published"
    if not ok and ON_FAIL != "pr":
        # Nobody merges these by hand, so a pull request is a dead end. The caller discards
        # the draft and keeps the findings for the next try.
        return "held back"
    branch = f"autopilot/{kind}-{re.sub(r'[^a-z0-9-]+', '-', os.path.basename(path)[:-5])}-{TODAY}"
    sh("git", "checkout", "-b", branch)
    sh("git", "add", path)
    sh("git", "commit", "-m", f"autopilot {kind} (needs review): {title}")
    sh("git", "push", "-u", "origin", branch)
    findings = report.get("problems") or (report.get("unsupported_claims", []) + report.get("rule_violations", []) + report.get("quality_issues", []))
    body = (f"The autopilot wrote this {kind} but did not publish it.\n\n"
            f"**Why:** {'autopilot is in pr-only mode' if ok else 'the review did not pass'} "
            f"(stage: {report.get('stage')}, score: {report.get('score', '-')}).\n\n"
            + "\n".join(f"- {x}" for x in findings[:20])
            + f"\n\n{report.get('summary', '')}\n\nMerge to publish, or close to discard.")
    url = sh("gh", "pr", "create", "--title", f"Autopilot {kind}: {title}", "--body", body, "--base", "main", "--head", branch)
    sh("git", "checkout", "main")
    return f"PR {url}"


def discard(path, existed):
    if existed:
        sh("git", "checkout", "--", path)
    elif os.path.exists(os.path.join(ROOT, path)):
        os.remove(os.path.join(ROOT, path))


# ── Steps ────────────────────────────────────────────────────────────────────

def step_new(log, todo=None):
    todo = todo or plan(None)
    keywords = jload("data/keywords.json", {"keywords": []})
    done = 0
    while done < todo["new"]:
        pages = draft.existing_pages()
        row = draft.pick(keywords, pages, head=todo["head"], cap=todo["cap"])
        if not row:
            print("new: nothing planned")
            return
        path = draft.next_filename(pages, row["slug"])
        print(f"new: '{row['q']}' -> {path}")
        ok, rep, attempts = produce("page", path, lambda fb: draft.write_new(row, pages, fb),
                                    feedback=row.get("feedback"))
        if rep.get("stage") == "llm":
            # The API failed (bad key, no credit, outage): nothing is wrong with
            # the topic, so it stays planned and is tried again next run.
            discard(path, existed=False)
            outcome = "llm error"
            print(f"::warning::Claude call failed, '{row['q']}' stays planned: {'; '.join(rep.get('problems', []))[:200]}")
            log.append({"date": TODAY, "action": "new", "q": row["q"], "file": path, "outcome": outcome,
                        "score": None, "attempts": attempts})
            return
        if rep.get("verdict") == "reject":
            discard(path, existed=False)
            row["status"] = "skip"
            row["note"] = f"autopilot {TODAY}: {rep.get('summary') or '; '.join(rep.get('problems', []))}"[:300]
            outcome = "skipped"
        else:
            title = re.search(r"^title:\s*(.*)$", open(os.path.join(ROOT, path), encoding="utf-8").read(), re.M).group(1)
            outcome = ship("page", path, title, ok, rep)
            if outcome == "published":
                row["status"] = "live"
                row.pop("fails", None)
                row.pop("feedback", None)
            elif outcome == "held back":
                discard(path, existed=False)
                row["fails"] = row.get("fails", 0) + 1
                row["feedback"] = "\n".join("- " + f for f in findings(rep))
                if row["fails"] >= MAX_TOPIC_FAILS:
                    row["status"] = "skip"
                    row["note"] = f"autopilot {TODAY}: failed review on {row['fails']} days; last: {rep.get('summary') or row['feedback']}"[:300]
            else:
                row["status"] = "drafted"
        jsave("data/keywords.json", keywords)
        entry = {"date": TODAY, "action": "new", "q": row["q"], "file": path, "outcome": outcome,
                 "score": rep.get("score"), "attempts": attempts}
        if outcome != "published":
            entry["findings"] = findings(rep)
        log.append(entry)
        done += 1


def reason_queries(entry):
    """The searches a refresh was asked to cover (from the entry, or parsed from an old log reason)."""
    if entry.get("queries"):
        return [q.lower() for q in entry["queries"]]
    reason = entry.get("reason", "")
    if not reason.startswith("also cover"):
        return []
    return [q.strip().lower() for q in reason.split(": ", 1)[-1].split(";") if q.strip()]


CRAWLED_REASON = ("Google crawled this page and chose not to index it. Make it clearly more useful and more "
                  "specific than a generic page on the topic: answer the title's question first, add the detail "
                  "and worked examples a searcher needs, and cut filler and anything the data cannot support")


def site_state(history):
    """How far Google has taken the site in, from the newest snapshot that measured it (or None)."""
    for snap in reversed(history or []):
        idx = snap.get("index") or {}
        if idx.get("checked"):
            return {"date": snap["date"], "indexed": idx["indexed"], "checked": idx["checked"],
                    "share": idx["indexed"] / idx["checked"], "clicks": (snap.get("google") or {}).get("clicks", 0),
                    "crawled_not_indexed": idx.get("crawled_not_indexed", [])}
    return None


def plan(state, new_per_run=None):
    """What a run may write, given what Google has indexed: {"new", "head", "cap", "why"}."""
    new_per_run = NEW_PER_RUN if new_per_run is None else new_per_run
    if state is None:
        return {"new": new_per_run, "head": True, "cap": None,
                "why": "Indexing has not been measured (no Search Console access), so pages are written at the configured rate."}
    got = "%d of %d pages indexed on %s" % (state["indexed"], state["checked"], state["date"])
    if state["share"] < INDEX_GATE_NEW:
        return {"new": 0, "head": False, "cap": LONG_TAIL_CAP,
                "why": "No new pages: %s, below the %d%% needed. Writing resumes by itself once Google "
                       "has indexed that share." % (got, INDEX_GATE_NEW * 100)}
    if state["share"] < INDEX_GATE_HEAD:
        return {"new": new_per_run, "head": False, "cap": LONG_TAIL_CAP,
                "why": "Long-tail pages only: %s. Head terms wait for %d%%." % (got, INDEX_GATE_HEAD * 100)}
    return {"new": new_per_run, "head": True, "cap": None, "why": "All topics open: %s." % got}


def refresh_candidates(log, opps, thin_warnings, slug_of, today, crawled=()):
    """[(file, reason, queries)] in the order to try them.

    Sources, strongest evidence first: Search Console rankings on page 2-3, pages Google crawled
    and declined (crawled: their content files), then thin pages. Targets built from keyword
    volume alone ("also cover these searches") are ignored; see the module docstring.

    A page is left alone for 45 days after a published refresh. A failed try (discarded, held
    back, or an unmerged pull request) only blocks it for a week, up to three failures: until
    2026-11-16 a failure counted like a success, which locked the four thinnest pages out for
    45 days each and stopped refreshes altogether. A target is also dropped when a published
    refresh of the same page already covered every search it lists.
    """
    def days_ago(e):
        return (today - datetime.date.fromisoformat(e["date"])).days

    blocked, covered = set(), {}
    by_file = {}
    for e in log:
        if e["action"] == "refresh":
            by_file.setdefault(e["file"], []).append(e)
    for f, entries in by_file.items():
        published = [e for e in entries if e["outcome"] == "published"]
        failed = [e for e in entries if e["outcome"] != "published" and days_ago(e) <= REFRESH_COOLDOWN_DAYS]
        covered[f] = {q for e in published for q in reason_queries(e)}
        if any(days_ago(e) <= REFRESH_COOLDOWN_DAYS for e in published):
            blocked.add(f)
        elif failed and (len(failed) >= REFRESH_MAX_FAILS or min(days_ago(e) for e in failed) < REFRESH_RETRY_DAYS):
            blocked.add(f)

    out = []
    for o in opps:
        if o["reason"].startswith("also cover"):
            continue
        queries = [q.lower() for q in (o.get("queries") or reason_queries(o))]
        already = queries and set(queries) <= covered.get(o["file"], set())
        if o["file"] not in blocked and not already:
            out.append((o["file"], o["reason"], queries))
    seen = {f for f, _, _ in out}
    for f in crawled:
        if f not in blocked and f not in seen and slug_of.get(f) not in NEVER_REFRESH:
            out.append((f, CRAWLED_REASON, []))
            seen.add(f)
    thin = []
    for w in thin_warnings:
        m = re.match(r"(content/\S+\.html): (\d+) words, below", w)
        if m and m.group(1) not in blocked and slug_of.get(m.group(1)) not in NEVER_REFRESH:
            thin.append((int(m.group(2)), m.group(1), f"thin content: {m.group(2)} words"))
    seen = {f for f, _, _ in out}
    out += [(f, r, []) for _, f, r in sorted(thin) if f not in seen]
    return out


def last_findings(log, path):
    """Findings from the most recent failed refresh of this page, for the next draft to avoid."""
    for e in reversed(log):
        if e["action"] == "refresh" and e["file"] == path:
            return "\n".join("- " + f for f in e.get("findings", [])) or None
    return None


def step_refresh(log, state=None):
    opps = jload("data/opportunities.json", {"refresh": []})["refresh"]
    gate = json.loads(sh(sys.executable, "seo/check.py", "--json", check=False))
    manifest = jload("build-manifest.json", {"pages": []})["pages"]
    slug_of = {p["file"]: p["slug"] for p in manifest}
    by_path = {("/" + p["slug"] + "/" if p["slug"] else "/"): p["file"] for p in manifest if p["file"].startswith("content/")}
    crawled = [by_path[u] for u in (state or {}).get("crawled_not_indexed", []) if u in by_path]
    todo = refresh_candidates(log, opps, gate["warnings"], slug_of, datetime.date.today(), crawled)
    for path, reason, queries in todo[:REFRESH_PER_RUN]:
        original = open(os.path.join(ROOT, path), encoding="utf-8").read()
        print(f"refresh: {path} ({reason[:80]})")
        ok, rep, attempts = produce("refresh", path, lambda fb: draft.refresh(path, reason, draft.existing_pages(), fb),
                                    original, feedback=last_findings(log, path))
        if rep.get("stage") == "llm" or rep.get("verdict") == "reject":
            discard(path, existed=True)
            outcome = "llm error" if rep.get("stage") == "llm" else "discarded"
        else:
            title = re.search(r"^title:\s*(.*)$", open(os.path.join(ROOT, path), encoding="utf-8").read(), re.M).group(1)
            outcome = ship("refresh", path, title, ok, rep)
            if outcome != "published":
                discard(path, existed=True)
        entry = {"date": TODAY, "action": "refresh", "file": path, "reason": reason[:200], "outcome": outcome,
                 "score": rep.get("score"), "attempts": attempts}
        if queries:
            entry["queries"] = queries
        if outcome != "published":
            entry["findings"] = findings(rep)
        log.append(entry)


def needs_attention(keywords, gate_warnings, todo=None):
    """What the autopilot cannot fix itself, for the weekly report."""
    lines = []
    planned = sum(1 for k in keywords if k["status"] == "planned")
    if planned < MIN_QUEUE and (todo is None or todo["new"]):
        lines.append(f"Only {planned} planned topics are left (about {planned // max(NEW_PER_RUN, 1)} days of new pages). "
                     "Discovery runs every few days, not only on Mondays, until the queue is refilled.")
    stale = [w.split("data: ", 1)[1] for w in gate_warnings if w.startswith("data:") and "last verified" in w]
    if stale:
        lines.append("Facts the automated check has not yet confirmed on the casino's own site (it retries weekly; "
                     "their offers print 'not verified this month' until it does): "
                     + "; ".join(s.split(" facts last verified ")[0] + " (" + s.split(" facts last verified ")[1].split(";")[0] + ")" for s in stale))
    untested = [w.split("data: ", 1)[1].split(" has no test_log")[0] for w in gate_warnings if "has no test_log" in w]
    if untested:
        lines.append("Only a person can do this one: no real deposit/withdrawal test is recorded for "
                     + ", ".join(untested) + ". Until `test_log` has entries the site says its figures come from "
                     "each casino's published pages, which is true, and no page claims hands-on testing.")
    claims = sorted({w.split(":", 1)[0] for w in gate_warnings if "hands-on claim" in w})
    if claims:
        lines.append("Pages that claim hands-on testing with nothing in the data behind it: " + ", ".join(claims))
    return lines


def run_health():
    """One line on the last week of scheduled runs, so a string of red runs cannot go unseen."""
    try:
        runs = json.loads(sh("gh", "run", "list", "--workflow", "autopilot.yml", "--limit", "8",
                             "--json", "conclusion,createdAt"))
    except Exception:  # noqa: BLE001
        return None
    done = [r for r in runs if r.get("conclusion")]
    bad = [r["createdAt"][:10] for r in done if r["conclusion"] != "success"]
    if not done:
        return None
    return ("All %d recent runs succeeded." % len(done)) if not bad else (
        "%d of the last %d runs failed (%s)." % (len(bad), len(done), ", ".join(sorted(bad))))


def report_body(log, todo=None, health=None):
    import metrics
    since = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    week = [e for e in log if e["date"] >= since]
    kw = jload("data/keywords.json", {"keywords": []})["keywords"]
    planned = sum(1 for k in kw if k["status"] == "planned")
    gate = json.loads(sh(sys.executable, "seo/check.py", "--json", check=False))
    lines = metrics.report_lines(jload(metrics.HISTORY, []))
    lines += ["", "## What the autopilot is doing", ""]
    if todo:
        lines.append("- " + todo["why"])
    lines.append("- Rewrites follow evidence only: Search Console rankings on page 2-3, pages Google crawled and "
                 "declined, and thin pages.")
    if health:
        lines.append("- Run health: " + health)
    attention = needs_attention(kw, gate["warnings"], todo)
    if attention:
        lines += ["", "## Not fixed automatically", ""] + [f"- {a}" for a in attention]
    lines += ["", f"## Autopilot activity {since} to {TODAY}", "",
              f"- Published: {sum(1 for e in week if e['outcome'] == 'published')}",
              f"- Failed review and held back for another try: {sum(1 for e in week if e['outcome'] == 'held back' or str(e['outcome']).startswith('PR'))}",
              f"- Skipped or discarded: {sum(1 for e in week if e['outcome'] in ('skipped', 'discarded'))}",
              f"- Crashed or taken back out: {sum(1 for e in week if e['outcome'] in ('error', 'reverted'))}",
              f"- Keywords still planned: {planned}", "", "| Date | Action | Page | Outcome | Score | Drafts |", "| --- | --- | --- | --- | --- | --- |"]
    lines += [f"| {e['date']} | {e['action']} | {e.get('q') or e.get('casino') or e['file']} | {e['outcome']} | {e.get('score') or '-'} | {e.get('attempts') or '-'} |" for e in week]
    facts = [e for e in week if e["action"] == "factcheck" and e.get("changed")]
    if facts:
        lines += ["", "Facts corrected from the casinos' own pages:", ""]
        for e in facts:
            for c in e["changed"]:
                lines.append(f"- **{e['casino']}** {c['field']} ({e['date']}): \"{c['quote'][:160]}\" - {c['source']}")
    failed = [e for e in week if e.get("findings")]
    if failed:
        lines += ["", "Why items were held back or failed:", ""]
        for e in failed:
            lines.append(f"- **{e.get('q') or e.get('casino') or e['file']}** ({e['date']}): " + " / ".join(f[:200] for f in e["findings"][:3]))
    return "\n".join(lines)


def publish_report(body):
    """Keep exactly one open report issue: today's is updated in place, older ones are closed.

    Each run used to open a new issue. Nine piled up unread, four of them from the same Monday.
    """
    title = f"{REPORT_TITLE} {TODAY}"
    with open(os.path.join(ROOT, ".report.md"), "w", encoding="utf-8") as f:
        f.write(body)
    try:
        issues = json.loads(sh("gh", "issue", "list", "--state", "open", "--limit", "100", "--json", "number,title") or "[]")
        reports = [i for i in issues if i["title"].startswith(REPORT_TITLE)]
        same = [i for i in reports if i["title"] == title]
        if same:
            sh("gh", "issue", "edit", str(same[0]["number"]), "--body-file", ".report.md")
        else:
            sh("gh", "issue", "create", "--title", title, "--body-file", ".report.md")
        for i in reports:
            if i["title"] != title or i in same[1:]:
                sh("gh", "issue", "close", str(i["number"]), "--comment", f"Superseded by the report of {TODAY}.", check=False)
    finally:
        os.remove(os.path.join(ROOT, ".report.md"))


def weekly_report(log, todo=None):
    body = report_body(log, todo, run_health() if USE_GIT else None)
    if USE_GIT:
        publish_report(body)
    else:
        print(body)


def discovery_due(args, monday, todo=None):
    if args.discover or monday:
        return True
    if todo is not None and not todo["new"]:
        return False  # nothing is being written, so an empty queue is not a problem yet
    planned = sum(1 for k in jload("data/keywords.json", {"keywords": []})["keywords"] if k["status"] == "planned")
    last = jload("data/opportunities.json", {}).get("updated", "2000-01-01")
    gap = (datetime.date.today() - datetime.date.fromisoformat(last)).days
    return planned < MIN_QUEUE and gap >= DISCOVERY_MIN_GAP_DAYS


def measure(force=False):
    """Take the results snapshot when one is due (weekly, and always before a report). Never stops the run."""
    import metrics
    history = jload(metrics.HISTORY, [])
    if not (force or metrics.due(history)):
        return
    try:
        snap = metrics.collect(jload("build-manifest.json", {"pages": []}))
    except Exception as e:  # noqa: BLE001
        print(f"metrics failed: {type(e).__name__}: {e}")
        return
    jsave(metrics.HISTORY, metrics.record(history, snap))
    g, b, idx = snap.get("google") or {}, snap.get("bing") or {}, snap.get("index") or {}
    print(f"metrics: google {g.get('clicks', '-')} clicks / {g.get('impressions', '-')} impressions, "
          f"bing {b.get('clicks', '-')} / {b.get('impressions', '-')}, "
          f"indexed {idx.get('indexed', '-')} of {idx.get('checked', '-')}, sitemap {snap.get('sitemap', '-')}"
          + (f"; notes: {'; '.join(snap['notes'])}" if snap.get("notes") else ""))


def step_factcheck(log):
    """Re-check the stalest competitor's facts on its own site; keep the change only if the site still builds."""
    import factcheck
    # An API failure is not an attempt: the casino is tried again on the next run.
    attempts = {e["casino"]: e["date"] for e in log if e["action"] == "factcheck" and e["outcome"] != "llm error"}
    outcomes = factcheck.run(attempts=attempts)
    if not outcomes:
        return
    broken = None
    try:
        build()
    except RuntimeError as e:
        broken = str(e)[:300]
        if USE_GIT:
            sh("git", "checkout", "--", factcheck.DATA)
            build()
    for o in outcomes:
        notes = (["could not confirm on the casino's own site: " + ", ".join(o["unresolved"])] if o["unresolved"] else []) + o["rejected"]
        if o.get("failed"):
            notes = [o["summary"]]
        outcome = "reverted" if broken else "llm error" if o.get("failed") else ("verified" if o["verified"] else "unconfirmed")
        log.append({"date": TODAY, "action": "factcheck", "casino": o["casino"], "file": factcheck.DATA, "outcome": outcome,
                    "changed": [] if broken else o["changed"],
                    **({"findings": ([f"the corrected data broke the build: {broken}"] if broken else notes)[:6]} if broken or notes else {})})
    if USE_GIT and not broken and sh("git", "status", "--porcelain", "--", factcheck.DATA, check=False):
        names = ", ".join(o["casino"] for o in outcomes)
        sh("git", "add", factcheck.DATA)
        sh("git", "commit", "-m", f"autopilot facts: re-checked {names} against the casino's own pages")


def guarded(name, fn, log):
    """Run one step. A crash is logged and cleaned up; it never costs the rest of the run."""
    try:
        fn()
        return True
    except Exception as e:  # noqa: BLE001 - any step may fail; the run must still record and push
        print(f"::warning::autopilot step '{name}' crashed: {type(e).__name__}: {str(e)[:300]}")
        if USE_GIT:
            sh("git", "checkout", "main", check=False)
            sh("git", "checkout", "--", "content", check=False)
            sh("git", "clean", "-fdq", "content", check=False)
        log.append({"date": TODAY, "action": name, "file": "-", "outcome": "error",
                    "findings": [f"{type(e).__name__}: {e}"[:400]]})
        return False


DATA_FILES = ("data/keywords.json", "data/autopilot-log.json", "data/opportunities.json",
              "data/seen-queries.json", "data/metrics.json")


def gate_errors():
    r = subprocess.run([sys.executable, "seo/check.py", "--json"], cwd=ROOT, capture_output=True, text=True)
    try:
        return json.loads(r.stdout)["errors"]
    except (ValueError, KeyError):
        return [f"quality gate did not run: {(r.stderr or r.stdout).strip()[-300:]}"]


def recover(log, start, errors):
    """The site fails its gate after today's work: take today's pages and fact changes back out.

    Plans, measurements and the log survive. Each page that was published today goes back to
    'planned' with a failure and the gate's errors as feedback, so it is redrafted, not repeated.
    Returns the errors that remain afterwards (problems that were already on main), or [].
    """
    print("::warning::final quality gate failed; today's changes are taken back out: " + " | ".join(errors[:5])[:600])
    kept = {}
    for path in DATA_FILES:
        full = os.path.join(ROOT, path)
        if os.path.exists(full):
            kept[path] = open(full, encoding="utf-8").read()
    if USE_GIT:
        sh("git", "reset", "--hard", start)
    for path, text in kept.items():
        if path != "data/autopilot-log.json":
            with open(os.path.join(ROOT, path), "w", encoding="utf-8") as f:
                f.write(text)
    keywords = jload("data/keywords.json", {"keywords": []})
    feedback = "\n".join("- " + e for e in errors[:6])
    for e in log:
        if e["date"] != TODAY or e["outcome"] not in ("published", "verified", "unconfirmed"):
            continue
        if e["action"] == "new":
            for row in keywords["keywords"]:
                if row["q"] == e.get("q"):
                    row["status"], row["fails"], row["feedback"] = "planned", row.get("fails", 0) + 1, feedback
                    if row["fails"] >= MAX_TOPIC_FAILS:
                        row["status"], row["note"] = "skip", f"autopilot {TODAY}: broke the site's quality gate twice"
        e["outcome"] = "reverted"
        e["findings"] = [x[:400] for x in errors[:6]]
        e.pop("changed", None)
    jsave("data/keywords.json", keywords)
    build()
    return gate_errors()


def push():
    """Push main; if it moved while the run was working, replay on top of it once."""
    try:
        sh("git", "push", "origin", "main")
    except RuntimeError:
        sh("git", "pull", "--rebase", "origin", "main")
        sh("git", "push", "origin", "main")


def main():
    global USE_GIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--no-git", action="store_true", help="write files locally, no commits, PRs or issues")
    args = ap.parse_args()
    USE_GIT = not args.no_git
    if MODE == "off":
        print("autopilot is off (repo variable AUTOPILOT=off)")
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("::warning::ANTHROPIC_API_KEY secret is not set; autopilot skipped")
        return
    import metrics
    monday = datetime.date.today().weekday() == 0
    log = jload("data/autopilot-log.json", [])
    start = sh("git", "rev-parse", "HEAD") if USE_GIT else None
    build()

    # Measure first, so today's decisions use this week's indexing figures, not last week's.
    guarded("measure", lambda: measure(force=monday), log)
    state = site_state(jload(metrics.HISTORY, []))
    todo = plan(state)
    print("plan: " + todo["why"])

    if discovery_due(args, monday, todo):
        import discover
        guarded("discover", lambda: discover.main([], new_topics=bool(todo["new"])), log)
        build()
    guarded("new", lambda: step_new(log, todo), log)
    build()
    guarded("refresh", lambda: step_refresh(log, state), log)
    guarded("factcheck", lambda: step_factcheck(log), log)

    build()
    errors = gate_errors()
    remaining = recover(log, start, errors) if errors else []
    jsave("data/autopilot-log.json", log)
    if USE_GIT:
        for path in DATA_FILES:
            if os.path.exists(os.path.join(ROOT, path)):
                sh("git", "add", path)
        if sh("git", "status", "--porcelain", "--", "data", check=False):
            sh("git", "commit", "-m", f"autopilot: keyword plan and log {TODAY}")
        push()
        if any(e["date"] == TODAY and e["outcome"] in ("published", "verified", "unconfirmed") for e in log):
            sh("gh", "workflow", "run", "pages.yml", "--ref", "main")
    if monday:
        guarded("report", lambda: weekly_report(log, todo), [])
    if remaining:
        raise SystemExit("the site fails its quality gate with problems that were already on main: " + " | ".join(remaining[:5]))


if __name__ == "__main__":
    main()
