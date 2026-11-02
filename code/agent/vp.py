#!/usr/bin/env python3
"""
The VP — night sweep and prep desk for the PM. The coded stages cost ZERO Claude
tokens; the final review stage is one Opus session (model and effort from roster.py).

David, 2026-08-14: "this local model at night should sweep as much as possible and
ensure enough prep is ready for the PM. It should act as a VP now, review everything
and have the material ready for the PM when it turns on."

The nightly chain used to be three commands stapled together in a crontab line
(refresh_cards -> numwatch -> quality scan) whose only output was three log files
nobody read. This is the same work plus the intel and dossier legs, run in dependency
order, with one deliverable: data/vp_brief.md — the desk the PM sits down at.

DOCTRINE (token-efficiency skill, David 2026-08-11): everything here is code or a LOCAL
model. Local output is preparation and navigation, NEVER a filter — the VP narrows where
the PM looks and never decides what it may see. Every raw source stays fully available,
and the brief says plainly what it could not verify.

Stages (each degrades independently; one failure never blocks the rest):
  1 cards     refresh_cards.py     code   XBRL -> fincard.json per name
  2 numbers   numwatch.py run      LOCAL  audits the PM's own prose against the filings
  3 quality   quality.py scan      code   rolls findings into the queue
  4 intel     feeds.py refresh     code   news/filings/earnings/13D radar
  5 score     relevance.py         LOCAL  scores headlines for the held book
  6 triage    scout.py run         LOCAL  mechanism-scores the origination funnel
  7 dossiers  dossier.py build     LOCAL  quote-verified terms for every held name
  8 brief     diffbrief.py         code   the coded delta since the last session
  9 vp_brief  (this file)          code   consolidates 1-8 into the PM's desk

CLI: vp.py sweep [--fast]      --fast skips dossier rebuilds (stage 7)
     vp.py brief               rebuild vp_brief.md from existing artifacts only
"""
import datetime as dt
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import time
from pathlib import Path


def _stamp():
    """Provenance stamp so this brief's CONTENT drift is measurable later, not just its age.
    On 2026-08-19 this brief read three hours old and described a six-hour-old world."""
    try:
        import asof
        return asof.stamp()
    except Exception:
        return ""



HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
ROOT = ENGINE.parent
DATA = HERE / "data"
NAMES = HERE / "names"
JOURNAL = HERE / "journal"
VENV = ENGINE / ".venv" / "bin" / "python"
PY = str(VENV) if VENV.exists() else "python3"


def _j(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def _write(path, text):
    """Atomic — the PM may be reading this while the sweep rewrites it."""
    path = Path(path)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def run(label, cmd, timeout=1800):
    """Run one stage. Never raises — a stage that fails is REPORTED, not fatal, because
    a half-swept desk the PM knows about beats a missing one it doesn't."""
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "").strip().splitlines()
        ok = p.returncode == 0
        tail = out[-1][:200] if out else ""
        err = "" if ok else ((p.stderr or "").strip().splitlines() or [""])[-1][:200]
        # The LAST stdout line summarises a stage only if the stage prints a summary. For a
        # stage that prints one row per item — `asof.py filings` — the last line is whichever
        # row happened to sort last, and on a FAILING run that line can be a PASSING row: the
        # sweep rendered '| filings | **FAILED** | ... | ok  MSGS card=... |' for three nights
        # while hiding the row that actually failed (ETD, a superseded filing on an active
        # candidate). On failure, carry the first line that is NOT a pass (ask vp.py-122).
        # `N/A` is not a failure either: asof.py prints an out-of-scope row (a 20-F filer)
        # as N/A with ok=True, and it never moves the exit code. Without it here the stage
        # note read 'N/A MDXH … not failing' on 09-16/17/18/22 while the row that actually
        # failed the stage (SUPRSD GPI, an 8-K filed 2026-09-08) went unnamed.
        fail_line = ""
        if not ok:
            for ln in out:
                t = ln.strip()
                if t and not t.lower().startswith(("ok", "pass", "[ok", "n/a")):
                    fail_line = t[:200]
                    break
    except subprocess.TimeoutExpired:
        ok, tail, err, fail_line = False, "", f"timed out after {timeout}s", ""
    except Exception as e:
        ok, tail, err, fail_line = False, "", f"{type(e).__name__}: {e}"[:200], ""
    dur = time.time() - t0
    st = {"stage": label, "ok": ok, "seconds": round(dur, 1), "out": tail, "err": err,
          "fail_line": fail_line}
    print(f"  [{'ok ' if ok else 'FAIL'}] {label:<10} {dur:6.1f}s  {_stage_note(st)}")
    return st


def _stage_note(st):
    """What a stage row should SAY. On a pass, its summary; on a failure, the evidence of
    the failure — never a passing row that merely happened to print last."""
    if st.get("ok"):
        return st.get("out") or st.get("err") or ""
    return st.get("fail_line") or st.get("err") or st.get("out") or ""


# ---------------------------------------------------------------- the brief
def held_names():
    pf = _j(DATA / "portfolio.json", {})
    return [p["symbol"] for p in pf.get("positions", []) if p.get("symbol")]


def _cash_sleeve():
    """mode.CASH_SLEEVE (SGOV, the T-bill ETF free cash sits in) — cash, not a company: it has
    no CIK and no filings, so the dossier stage has nothing to build (decision:28201185)."""
    try:
        sys.path.insert(0, str(ENGINE))
        import mode as _m
        return _m.cash_sleeve()
    except Exception:
        return set()


# candidates.json `kind` -> local_read.py --kind (the three documents it knows how to find)
LOCAL_READ_KIND = {"13D": "sc13d", "activist-13D": "sc13d", "reg-effective": "reg_effective",
                   "spin-registration": "spin", "spinoff": "spin"}


def candidate_desk(n=5):
    """The VP's candidate desk (David, 2026-08-27: the VP must put "at least 5 options
    per day considered" on the table). Picks the n candidates most worth preparing
    tonight — underwriting first, then pm_reviewed, then triage score — skipping held
    names. Prep is CODE (dossier.py: filings pulled, terms quote-verified, fincard
    built); the Opus review then owes each one a VERDICT, and the PM's morning read
    starts from prepared evidence instead of a cold filing. Returns
    [{tk, status, why, build}] — build=False when the dossier is already fresh (<5d),
    which still counts as considered tonight."""
    import time as _t
    held = set(held_names())
    c = _j(DATA / "candidates.json", {}).get("items", [])
    items = c if isinstance(c, list) else list(c.values())
    rank = {"underwriting": 0, "pm_reviewed": 1, "triaged": 2, "pre_triaged": 3}

    def score(it):
        tr = it.get("triage")
        return (tr or {}).get("score", 0) if isinstance(tr, dict) else 0
    out, seen = [], set()
    for it in sorted(items, key=lambda i: (rank.get(i.get("status"), 9), -score(i))):
        tk = (it.get("ticker") or "").upper()
        if not tk or tk in held or tk in seen or rank.get(it.get("status"), 9) > 3:
            continue
        seen.add(tk)
        # a pm_reviewed row whose own note records a kill is a verdict, not a lead
        note_hd = (it.get("pm_note") or "")[:120].upper()
        if any(w in note_hd for w in ("VOID", "DROP", "REJECT", "PASS —", "PASS:")):
            continue
        mf = NAMES / tk / "manifest.json"
        fresh = mf.exists() and (_t.time() - mf.stat().st_mtime) < 5 * 86400
        why = (it.get("pm_note") or it.get("detail") or "")[:200]
        out.append({"tk": tk, "status": it.get("status"), "why": why, "build": not fresh,
                    "kind": it.get("kind"), "url": it.get("url")})
        if len(out) >= n:
            break
    return out


def card_state(tk):
    """Freshness + flags for one name's code-computed numbers."""
    c = _j(NAMES / tk / "fincard.json", {})
    if not c:
        return {"has": False}
    flags = c.get("flags") or []
    F = c.get("figures") or {}
    stale = [k for k, v in F.items() if isinstance(v, dict) and v.get("STALE")]
    return {"has": True, "built": str(c.get("built") or c.get("built_at") or c.get("as_of") or "")[:19],
            "figures": len(F), "flags": flags, "stale": stale}


def numcheck_rows(tk):
    return (_j(NAMES / tk / "numcheck.json", {}) or {}).get("findings") or []


def brief(stages=None):
    ts = _now()
    pf = _j(DATA / "portfolio.json", {})
    thesis = _j(DATA / "thesis.json", {})
    feed = _j(DATA / "feed.json", {})
    q = _j(DATA / "quality_queue.json", {})
    cands = _j(DATA / "candidates.json", {}).get("items", {})
    held = held_names()

    L = []
    L.append(f"# VP prep brief — {ts}")
    L.append("")
    L.append("_Prepared by the VP night sweep: code + LOCAL models only, zero Claude tokens. "
             "This is PREPARATION, not a filter — every raw source named here is fully available "
             "and you should drill into it wherever a decision depends on it. Where I could not "
             "verify something I say so; do not read silence as clearance._")
    L.append("")

    # --- what actually ran, so the PM can trust or distrust each section
    if stages:
        L += _stage_table(stages)

    # --- feed integrity first: a stale section changes what silence means
    deg = feed.get("degraded") or []
    L.append("## Feed integrity")
    L.append("")
    if deg:
        aso = feed.get("as_of") or {}
        for sec in deg:
            L.append(f"- ⚠ **{sec}** did NOT refresh — carried over from {aso.get(sec, 'an earlier fetch')}. "
                     f"'No new {sec}' means UNKNOWN, not quiet.")
        if feed.get("vendor_errors"):
            L.append(f"- vendor errors: {'; '.join(feed['vendor_errors'][-3:])}")
    else:
        L.append(f"- All sections refreshed at {feed.get('fetched_at', '?')}. "
                 f"Universe: {', '.join(feed.get('universe') or []) or '—'}")
    L.append("")

    # --- the book, name by name: numbers, their audit, and the anchor
    L.append("## Your book — numbers prepped, and what I could not clear")
    L.append("")
    total_open = 0
    for p in pf.get("positions", []):
        tk = p.get("symbol")
        cs = card_state(tk)
        rows = numcheck_rows(tk)
        total_open += len(rows)
        th = (thesis or {}).get(tk) or {}
        L.append(f"### {tk} — {p.get('qty')} sh @ ${p.get('avg_cost')}, mark ${p.get('price')} "
                 f"({p.get('pnl_pct')}%)")
        if cs.get("has"):
            L.append(f"- fincard rebuilt {cs['built']} · {cs['figures']} figures"
                     + (f" · ⚠ {len(cs['flags'])} flags" if cs["flags"] else " · no flags")
                     + (f" · STALE: {', '.join(cs['stale'][:4])}" if cs["stale"] else ""))
            for f in cs["flags"][:3]:
                L.append(f"  - flag: {f[:150]}")
        else:
            L.append("- ⚠ **no fincard** — rebuild the dossier before you act on this name.")
        if th:
            L.append(f"- anchor: implied {th.get('implied_value')} · deadline {th.get('deadline')} "
                     f"· last re-underwrite {th.get('last_reunderwrite', '—')}")
        if rows:
            L.append(f"- **numbers watchdog: {len(rows)} open finding(s) on YOUR prose** —")
            for r in rows[:6]:
                L.append(f"  - {r[:180]}")
            if len(rows) > 6:
                L.append(f"  - …and {len(rows) - 6} more in `names/{tk}/numcheck.json`")
        else:
            L.append("- numbers watchdog: clean.")
        L.append("")
    L.append(f"_Watchdog blind spot: it compares against the SUBJECT's fincard, so a correctly-cited "
             f"third-party figure flags UNSOURCED. 'Cited to <third party> and verified in the memo "
             f"audit' clears a row — do not re-derive it._")
    L.append("")

    # --- the funnel, pre-triaged so the PM spends judgment not search
    counts = q.get("counts") or {}
    # KPI watch (LEARNING.md, 2026-09-01): the numbers each thesis lives on, first
    try:
        import learn
        L += ["## KPI watch — the numbers the PM said each thesis lives on", "", learn.kpi_table(), ""]
    except Exception as e:
        L += ["## KPI watch", "", f"_learn.py unavailable ({type(e).__name__})_", ""]
    L.append("## Data-quality queue")
    L.append("")
    L.append(f"- open {counts.get('open', 0)} · planned {counts.get('planned', 0)} "
             f"· accepted {counts.get('accepted', 0)} · resolved {counts.get('resolved', 0)}")
    L.append("")

    ranked = sorted(
        [c for c in cands.values() if (c.get("status") or "") in ("pre_triaged", "triaged", "new")],
        key=lambda c: -((c.get("triage") or {}).get("score") or (c.get("pre") or {}).get("plausible") or 0))
    L.append("## Origination funnel — top of the scout queue")
    L.append("")
    if ranked:
        L.append("| score | kind | ticker | what | status |")
        L.append("|---|---|---|---|---|")
        for c in ranked[:12]:
            sc = (c.get("triage") or {}).get("score") or (c.get("pre") or {}).get("plausible") or 0
            L.append(f"| {sc} | {c.get('kind', '')} | {c.get('ticker') or '—'} | "
                     f"{str(c.get('detail', ''))[:70].replace('|', '/')} | {c.get('status', '')} |")
        L.append("")
        L.append("_A triage score is a LEAD, never a thesis. Record your verdict ON the candidate "
                 "(status pm_reviewed + pm_note) so the funnel remembers._")
    else:
        L.append("_Queue empty — nothing pre-triaged since the last sweep._")
    L.append("")

    # --- what the VP is explicitly handing over
    prep = _j(DATA / "vp_candidate_prep.json", {})
    desk = prep.get("considered") or []
    L.append("## Candidate desk — options prepared for consideration")
    if desk:
        L.append(f"_Prepped {prep.get('as_of', '?')} (David 2026-08-27: at least 5 options "
                 f"per day considered). Dossiers under `names/<TK>/` — terms quote-verified, "
                 f"fincard built. The review below owes each a verdict._")
        for d in desk:
            cs = card_state(d["tk"])
            L.append(f"- **{d['tk']}** ({d['status']}) — {d['why'][:160]}")
            if cs.get("has"):
                L.append(f"  - fincard {cs.get('built', '?')} · {cs.get('figures', 0)} figures"
                         + (f" · ⚠ {len(cs['flags'])} flag(s)" if cs.get("flags") else "")
                         + (f" · STALE: {', '.join(cs['stale'][:3])}" if cs.get("stale") else ""))
            else:
                L.append("  - no fincard yet — tonight's dossier build creates it")
    else:
        L.append("- EMPTY — no eligible candidates. That is a finding, not a quiet day: "
                 "the funnel produced nothing worth preparing.")
    L.append("")

    # --- what the VP is explicitly handing over
    L.append("## Handover — what is ready, and what needs your judgment")
    L.append("")
    L.append("Ready (done, cite it rather than redoing it):")
    L.append(f"- fincards rebuilt for {len([t for t in held if card_state(t).get('has')])}/{len(held)} held names")
    L.append(f"- your prose audited against the filings — {total_open} open finding(s) listed above")
    L.append(f"- intel refreshed; headlines scored; {len(ranked)} candidates pre-triaged with mechanisms attached")
    L.append(f"- dossiers/terms available under `names/<TK>/` for every held name")
    L.append(f"- the coded delta since your last session is in `data/session_brief.md`")
    L.append("")
    L.append("Needs YOUR judgment (I am code and a local model — I do not decide):")
    L.append("- every open watchdog finding above: source it, fix it, or clear it with a reason")
    try:
        _t = analyst_target()
    except Exception:
        _t = None
    L.append("- tonight's analyst slot: " + (f"**{_t[0]}** — {_t[2]}" if _t
             else "nothing qualified (no held-name event, empty candidate desk)"))
    L.append("- the funnel: which leads earn real underwriting, which get dropped with a note")
    L.append("- anything a flag or STALE marker touches — a flagged number is not a number yet")
    L.append("")
    # brief() rewrites the file, which DROPS any VP review appended by a previous run —
    # correct, because a review written against an older brief is exactly the staleness this
    # system exists to catch. But silence would read as "there was no review", so say it.
    L += ["", "---", "",
          "_**VP review (judgment layer) has not run against this brief.** The sixteen coded "
          "stages above are complete; the Opus pass that triages them for you is separate "
          "and appends below when it finishes. If you are reading this line, it has not — "
          "treat the stage output as raw and do your own triage._"]
    # ASKS, BEFORE THE TRADING DAY (David 2026-08-19: the VP should "ensure all asks are
    # addressed for the PM before the trading day and highlight areas not addressed"). The PM
    # wakes at 14:05Z; this brief is written overnight (see crontab), so it is the last
    # checkpoint between an ask being filed and the PM trading without having seen it.
    try:
        import asks as _asks
        _open = [a for a in _asks.load()["asks"] if a["status"] == "open"]
        _pm = [a for a in _open if a["to"] == "pm"]
        _unacked = [a for a in _pm if not a.get("acked")]
        _stale = _asks.stale()
        A = ["", "## Asks — what is waiting on you before the open", ""]
        if not _open:
            A.append("_Nothing open. Every ask filed by any role has been decided._")
        else:
            A.append(f"**{len(_pm)} addressed to YOU, {len(_unacked)} not yet acknowledged.** "
                     f"{len(_open)} open across all roles.")
            A.append("")
            if _pm:
                A += ["| id | from | age | ask |", "|---|---|---|---|"]
                for a in _pm:
                    mark = "" if a.get("acked") else " **← UNREAD**"
                    A.append(f"| `{a['id']}` | {a['by']} | {_asks.age_days(a)}d | "
                             f"{str(a['ask'])[:110]}{mark} |")
                A.append("")
            other = [a for a in _open if a["to"] != "pm"]
            if other:
                A.append("Open elsewhere — not yours to do, but you own the fact that they "
                         "move: " + ", ".join(f"`{a['id']}`&rarr;{a['to']} "
                                              f"({_asks.age_days(a)}d)" for a in other))
            if _stale:
                A += ["", f"**⚠ {len(_stale)} ask(s) past the 4-day line with a cron-driven "
                          f"owner — contract C15 is failing on these:** "
                          + ", ".join(a["id"] for a in _stale)]
        L += A
    except Exception as _e:
        L += ["", "## Asks", "",
              f"_asks channel unavailable ({type(_e).__name__}) — check `asks.py` before "
              f"assuming nothing is waiting._"]

    _write(DATA / "vp_brief.md", "\n".join(L) + _stamp())
    return DATA / "vp_brief.md", total_open



# ---------------------------------------------------------------- the review pass
# David, 2026-08-18: "promote the VP to the best claude sonnet model for now. give it a
# little boost in intelligence until things run smoothly."
#
# The sixteen stages above are code and local models and still cost zero Claude tokens.
# What they cannot do is JUDGE their own output: a stage table can say "numwatch: 99
# findings" but not "94 of those are the same label-matching defect and here are the 5
# that are real". That triage is what the PM was doing by hand every session, at Opus
# prices, on material a cheaper model can sort.
#
# HARD RULE, unchanged: this is PREPARATION, NEVER A FILTER. The review is APPENDED to
# the brief; it may not delete, downgrade or hide a single coded finding. Everything it
# says is labelled as the VP's opinion so the PM can disagree with it, and if it fails
# the brief still stands exactly as the coded stages wrote it.
# The review's instructions are prompts/vp.md (PM-owned), rendered by prompts.py.



def _review_slot_budget(timeout, analyst_est_min=25):
    """(wait_seconds, deadline) for review()'s claudeq slot — a DEADLINE, not a fixed 90 min.

    Ask vp.py-184. On 2026-09-08 the sweep ran long (three 900s dossier timeouts), review
    reached claudeq.slot() at ~07:15Z, ops:numbers held the slot from 06:30Z for 135 min,
    and slot()'s fixed timeout_s=5400 expired ONE MINUTE before numbers released. The stage
    failed closed, the PM traded at 14:05Z on a brief with no VP review, and ops verify
    reported `misses: []`. An ops session is ALLOWED 120-150 min, so a fixed 90-minute wait
    is structurally shorter than a legitimate holder.

    The real constraint is the trade session: the review must FINISH before it reads the
    brief. Until 2026-11-01 that meant the 09:05-14:05Z usage lookback (band start 09:05Z);
    with the 5-hour window gone (David 11-01, memo weekly-guard-no-band) the band is off and
    the deadline is the 14:05Z trade reservation less the queue's margin. If the box ever
    switches the band back on (config/claudeq.json "band"), its start is the deadline again.
    So wait until (deadline - review timeout - the analyst's estimate), the last instant
    starting is still useful, rather than an arbitrary 90 minutes.
    Outside a weekday there is no trade session to beat and the old bound stands."""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        import claudeq
        c = claudeq.cfg()
        band = c.get("band") or []
        if band:
            bh, bm, margin = band[0][0], band[0][1], 0
        else:
            bh, bm, margin = 14, 5, int(c.get("margin_min", 5))
    except Exception:
        bh, bm, margin = 14, 5, 5
    if now.weekday() >= 5:                       # no trade session today
        return 5400, None
    deadline = now.replace(hour=bh, minute=bm, second=0, microsecond=0) \
        - dt.timedelta(minutes=margin) - dt.timedelta(seconds=timeout) \
        - dt.timedelta(minutes=analyst_est_min)
    if deadline <= now:
        return 0, deadline
    return int(min((deadline - now).total_seconds(), 5 * 3600)), deadline




def _record_gate_funnel():
    """funnel_counts row for the gate stage — v3 §7's ">=3 gate passes" was the one quota
    line with no counter behind it (the roster brief showed it as NO ROWS)."""
    try:
        g = _j(ENGINE / "research" / "_evidence" / "gate.json", {})
        rows = g.get("names") or g.get("results") or g
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            return
        npass = sum(1 for r in rows if isinstance(r, dict)
                    and str(r.get("verdict", "")).lower() == "pass")
        import feeds
        feeds.funnel_record("gate:pass", len(rows), npass)
    except Exception:
        pass


def _defer_review(deadline, reason):
    """Re-file the VP review as a claudeq backstop for the post-trade window (vp.py-184).

    NOT a silent failure and NOT a fail-closed drop: the stage reports, the alert path sees
    a failed stage, and the review still runs later, labelled late."""
    now = dt.datetime.now(dt.timezone.utc)
    base = deadline or now
    nb = base.replace(hour=14, minute=10, second=0, microsecond=0)
    if nb <= now:
        nb += dt.timedelta(days=1)
    try:
        import claudeq
        q = claudeq.enqueue("vp", args={"stage": "review"}, sub="review", key="vp:review",
                            tier=35, not_before=nb.timestamp(), by="vp sweep")
        qmsg = q.get("msg") or ("queued" if q.get("queued") else "filed")
    except Exception as e:
        qmsg = f"BACKSTOP FILING FAILED: {type(e).__name__}: {e}"
    msg = f"deferred ({reason}) — refiled for {nb:%Y-%m-%d %H:%M}Z: {qmsg}"
    print(f"  [FAIL] {'review':<10} {0:6.1f}s  {msg}")
    return {"stage": "review", "ok": False, "seconds": 0, "out": "", "err": msg[:200]}


def _pm_prep_today(stage=None):
    """hibernate (mode.py, 2026-09-20): the Claude prep stages run only on the PM's day.
    Asked PER STAGE since 2026-09-21, because lean runs `review` and not `analyst`."""
    try:
        sys.path.insert(0, str(ENGINE))
        import mode as _labmode
        return _labmode.pm_prep_today(stage=stage)
    except Exception:
        return True


def review(timeout=1800):
    """Launch the VP's review over the brief the coded stages just wrote. OPUS since the org
    chart moved it there (roster.py vp=opus) — this docstring said Sonnet until 2026-09-21."""
    if not _pm_prep_today("review"):
        print("  [skip] review     lab mode: review does not run (mode.py pm_prep_today)")
        return {"stage": "review", "ok": True, "seconds": 0, "out": "skipped: lab mode", "err": ""}
    sys.path.insert(0, str(ENGINE / "research"))
    import runner
    ok, msg = runner.auth_check()
    if not ok:
        print(f"  [FAIL] review     auth: {msg}")
        return {"stage": "review", "ok": False, "seconds": 0, "out": "", "err": msg[:200]}
    nomcp = ENGINE / "config" / "ops_mcp.json"
    if not nomcp.exists():
        nomcp.parent.mkdir(parents=True, exist_ok=True)
        nomcp.write_text(json.dumps({"_doc": "no MCP — the VP has no broker and no external tools",
                                     "mcpServers": {}}, indent=1))
    try:
        import prompts
        # + the single-turn contract: the VP reads a desk and writes a brief in ONE turn,
        # and until 2026-09-21 only ops roles were told that (see prompts.mechanics()).
        prompt = prompts.render("vp") + prompts.mechanics()
    except Exception as e:
        print(f"  [FAIL] review     prompt did not render: {e}")
        return {"stage": "review", "ok": False, "seconds": 0, "out": "", "err": str(e)[:200]}
    t0 = time.time()
    try:
        # ONE CLAUDE SESSION AT A TIME (claudeq): wait for the slot — a queued research job
        # may be live — then run. The wait is outside the stage timeout.
        import claudeq
        wait_s, deadline = _review_slot_budget(timeout)
        if wait_s <= 0:
            return _defer_review(deadline, f"past the {deadline:%H:%M}Z pre-trade start deadline")
        with claudeq.slot("vp review", "vp", "review", timeout_s=wait_s):
            p = subprocess.run([runner.CLAUDE_BIN, "-p", prompt, "--dangerously-skip-permissions",
                                "--strict-mcp-config", "--mcp-config", str(nomcp),
                                "--model", runner.job_model("vp"), "--effort", runner.job_effort("vp")],
                               cwd=str(ROOT), capture_output=True, text=True,
                               timeout=timeout, env=runner.clean_env())
        out = (p.stdout or "").strip().splitlines()
        ok2, tail = p.returncode == 0, (out[-1][:200] if out else "")
        err = "" if ok2 else ((p.stderr or "").strip().splitlines() or [""])[-1][:200]
        if not ok2 and claudeq.limit_reset("\n".join(out[-3:]) + err):
            err = f"USAGE LIMIT — {err or tail}"[:200]
    except subprocess.TimeoutExpired:
        ok2, tail, err = False, "", f"timed out after {timeout}s"
    except TimeoutError as e:
        # The slot never freed before the deadline. This is the 2026-09-08 path exactly
        # (ask vp.py-184): failing closed here is what let the PM trade on an unreviewed
        # brief. Defer it to the post-trade window instead of dropping it.
        try:
            return _defer_review(_review_slot_budget(timeout)[1], str(e)[:120])
        except Exception:
            ok2, tail, err = False, "", str(e)[:200]
    except Exception as e:
        ok2, tail, err = False, "", f"{type(e).__name__}: {e}"[:200]
    dur = time.time() - t0
    print(f"  [{'ok ' if ok2 else 'FAIL'}] {'review':<10} {dur:6.1f}s  {tail or err}")
    return {"stage": "review", "ok": ok2, "seconds": round(dur, 1), "out": tail, "err": err}


def rotation_name():
    """The held name with the oldest documents-first re-underwrite (thesis.json), or None.
    Kept as the tie-break inside analyst_target(), NOT as the selector — see there."""
    th = _j(DATA / "thesis.json", {})
    best = None
    for tk in held_names():
        t = th.get(tk) or {}
        key = str(t.get("last_reunderwrite") or "0000-00-00")
        if best is None or key < best[1]:
            best = (tk, key)
    return best


def held_events(tk, since):
    """Why this held name would earn tonight's analyst slot, as a list of stated reasons.
    Empty list = nothing moved, and re-underwriting it is re-affirmation.

    The five triggers are the PM's (ask coo-149, STRATEGY v3 §4, 2026-09-06): the analyst's
    two real catches — MBGL capex 2026-09-02, ARI ICD cover 2026-09-03 — both came from
    documents already on file, never from the calendar reaching a name's turn. `since` is
    the name's last_reunderwrite date (YYYY-MM-DD); '0000-00-00' means never, and a name
    never re-underwritten always qualifies."""
    if not since or since == "0000-00-00":
        return ["never re-underwritten"]
    why = []

    # 1. a new SUBSTANTIVE filing since the last re-underwrite. Form 4 is deliberately
    #    excluded here and handled only by the open-market tripwire below: on 2026-09-06
    #    MBGL's entire "new filing" evidence was eight identical code-A RSU grants and one
    #    code-F tax withholding — the exact non-event feeds.py-124 was written to collapse,
    #    and it would have bought an Opus re-underwrite of a name where nothing happened.
    feed = _j(DATA / "feed.json", {})
    rows = [r for r in ((feed.get("filings") or {}).get(tk) or [])
            if str(r.get("date") or "") > since]
    subst = [r for r in rows if str(r.get("form")) != "4"]
    if subst:
        forms = sorted({str(r.get("form")) for r in subst})
        why.append(f"{len(subst)} filing(s) since {since}: {', '.join(forms)}")

    # 4. insider tripwire — an OPEN-MARKET Form 4 (code P/S) that is NOT a 10b5-1 plan
    #    trade. Grants (code A) and tax withholding (code F) are excluded because they are
    #    not decisions (feeds.py-124); a 10b5-1 sale is excluded because it is a decision
    #    the insider made months earlier, which is the whole point of the repro at
    #    journal/ops/2026-08-27_pm_form4_no_transaction_fields_repro.py — LYFT's 2026-09-03
    #    filing is a code-S sale of 13,204 sh that its own footnote attributes to a plan,
    #    and it would otherwise have bought the whole nightly analyst slot on its own.
    om = [r for r in rows if str(r.get("form")) == "4"
          and str(r.get("transaction_code") or "").upper() in ("P", "S")
          and not r.get("rule_10b5_1")]
    if om:
        why.append("insider tripwire: " + ", ".join(
            f"{r.get('filer') or '?'} {r.get('transaction_code')} {r.get('shares') or '?'}sh"
            + (" (10b5-1)" if r.get("rule_10b5_1") else "")
            for r in om[:3]))

    # 2. a KPI breach on this name
    try:
        sys.path.insert(0, str(HERE))
        import learn
        br = [b for b in learn.kpi_breaches() if (b.get("symbol") or b.get("ticker")) == tk]
        if br:
            why.append(f"{len(br)} KPI breach(es)")
    except Exception:
        pass

    # 3. a thesis-vs-price alert raised since the last re-underwrite
    al = _j(DATA / "alerts.json", [])
    tvp = [a for a in (al if isinstance(al, list) else [])
           if a.get("symbol") == tk and a.get("kind") == "thesis-vs-price"
           and str(a.get("ts") or "")[:10] > since]
    if tvp:
        why.append(f"thesis-vs-price alert {str(tvp[-1].get('ts'))[:10]}")

    # 5. down 15% or more against cost
    for pos in (_j(DATA / "portfolio.json", {}).get("positions") or []):
        if pos.get("symbol") == tk and (pos.get("pnl_pct") is not None) and pos["pnl_pct"] <= -15:
            why.append(f"{pos['pnl_pct']:.1f}% vs cost")
    return why


def analyst_target():
    """WHO gets tonight's analyst slot, and the stated reason — EVENT-driven, not calendar.

    A held name earns the nightly Opus slot only when `held_events()` finds something
    that moved; among those that qualify, the one re-underwritten longest ago goes first, so
    the rotation still exists — it just no longer runs on an empty calendar. When no held
    name qualifies, the slot goes to the top of the CANDIDATE DESK (underwriting first, then
    pm_reviewed by triage score — candidate_desk() already ranks it), which is the PM's point
    in coo-149: a quiet book should spend its overnight analyst on the newest idea rather than
    re-affirming a thesis no document has touched.

    Returns (ticker, last_reunderwrite, reason) or None when there is nothing at all to read.
    prompts/analyst.md already handles a candidate: it is told to re-underwrite ${SYMBOL} from
    the documents, and 'never' is a legitimate ${LAST_REUNDERWRITE}."""
    th = _j(DATA / "thesis.json", {})
    qualified = []
    for tk in held_names():
        last = str((th.get(tk) or {}).get("last_reunderwrite") or "0000-00-00")
        ev = held_events(tk, last)
        if ev:
            qualified.append((last, tk, "; ".join(ev)))
    if qualified:
        qualified.sort()
        last, tk, why = qualified[0]
        return (tk, last, f"held, event-driven — {why}")
    try:
        desk = candidate_desk(1)
    except Exception as e:
        desk = []
        print(f"  [warn] analyst    candidate_desk failed ({type(e).__name__}: {e})")
    if desk:
        c = desk[0]
        return (c["tk"], "never",
                f"no held name had an event — candidate desk: {c.get('status', '?')}"
                f"{', ' + c['why'] if c.get('why') else ''}")
    rot = rotation_name()
    if rot:
        return (rot[0], rot[1], "fallback: no events and an empty candidate desk")
    return None


def analyst(timeout=2400, take_slot=True):
    """The overnight ANALYST (Opus): a documents-first re-underwrite of the rotation name so
    the PM judges an analyst's work instead of doing it (David, 2026-09-01 — the human split:
    the analyst re-derives, the PM decides). Instructions: prompts/analyst.md (PM-owned)."""
    if not _pm_prep_today("analyst"):
        print("  [skip] analyst    lab mode: analyst does not run (mode.py pm_prep_today)")
        return {"stage": "analyst", "ok": True, "seconds": 0, "out": "skipped: lab mode", "err": ""}
    sys.path.insert(0, str(ENGINE / "research"))
    import runner
    ok, msg = runner.auth_check()
    if not ok:
        print(f"  [FAIL] analyst    auth: {msg}")
        return {"stage": "analyst", "ok": False, "seconds": 0, "out": "", "err": msg[:200]}
    rot = analyst_target()
    if not rot:
        print("  [skip] analyst    no held names and no candidates")
        return {"stage": "analyst", "ok": True, "seconds": 0, "out": "nothing to read", "err": ""}
    tk, last, why = rot
    print(f"  [pick] analyst    {tk} — {why}")
    memos = sorted(JOURNAL.glob(f"*_{tk}_*.md"))
    try:
        import prompts
        prompt = prompts.render("analyst", SYMBOL=tk, LAST_REUNDERWRITE=last if last != "0000-00-00" else "never",
                                MEMOS=", ".join(str(m) for m in memos[-4:]) or "(no memos yet)") + prompts.mechanics()
    except Exception as e:
        print(f"  [FAIL] analyst    prompt did not render: {e}")
        return {"stage": "analyst", "ok": False, "seconds": 0, "out": "", "err": str(e)[:200]}
    nomcp = ENGINE / "config" / "ops_mcp.json"
    t0 = time.time()
    try:
        import claudeq
        # claudeq.slot() is NOT re-entrant: when the QUEUE dispatches this stage it already
        # holds the slot, and a child waiting on its own parent's hold would sit out the full
        # 5,400s timeout. take_slot=False is that path, and only that path.
        with (claudeq.slot("vp analyst", "vp", "analyst") if take_slot
              else contextlib.nullcontext()):
            p = subprocess.run([runner.CLAUDE_BIN, "-p", prompt, "--dangerously-skip-permissions",
                                "--strict-mcp-config", "--mcp-config", str(nomcp),
                                "--model", runner.job_model("analyst"), "--effort", runner.job_effort("analyst")],
                               cwd=str(ROOT), capture_output=True, text=True, timeout=timeout, env=runner.clean_env())
        out = (p.stdout or "").strip().splitlines()
        ok2 = p.returncode == 0 and (DATA / "analyst_brief.md").exists() \
            and (time.time() - (DATA / "analyst_brief.md").stat().st_mtime) < timeout + 60
        tail = out[-1][:200] if out else ""
        err = "" if ok2 else (((p.stderr or "").strip().splitlines() or ["no analyst_brief.md written"])[-1][:200])
    except subprocess.TimeoutExpired:
        ok2, tail, err = False, "", f"timed out after {timeout}s"
    except Exception as e:
        ok2, tail, err = False, "", f"{type(e).__name__}: {e}"[:200]
    dur = time.time() - t0
    refiled = ""
    if not ok2 and take_slot:
        # A limit death is NOT a result. The 2026-09-04 sweep lost the whole overnight
        # re-underwrite to "You've hit your session limit · resets 8:50am (UTC)" and the PM
        # got nothing that morning — while the queue was sitting there, empty, from 08:50Z
        # until the 14:05Z trade session. Re-file it; claudeq starts it in the first window
        # that fits, which is before the trade session (ask vp.py-127).
        blob = f"{err} {tail}"
        try:
            import claudeq
            if claudeq.limit_reset(blob):
                r = claudeq.enqueue("vp", {"stage": "analyst"}, sub="analyst",
                                    by="vp-sweep-limit-retry",
                                    not_before=claudeq.limit_reset(blob).timestamp())
                refiled = f" — RE-FILED to the Claude queue ({r.get('msg') or 'queued'})"
        except Exception as e:
            refiled = f" — re-file failed: {type(e).__name__}"
    print(f"  [{'ok ' if ok2 else 'FAIL'}] {'analyst':<10} {dur:6.1f}s  {tk}: {tail or err}{refiled}")
    return {"stage": "analyst", "ok": ok2, "seconds": round(dur, 1), "out": tail,
            "err": (err + refiled)[:200], "fail_line": ""}


def launch_analyst(now=False):
    """File (or, when the queue dispatches it, start) a standalone analyst re-underwrite.

    Detached and logged, the same shape as ops.launch(), so claudeq gets back a pid it can
    hold the slot against. --no-slot because the queue is already holding it."""
    if not now:
        sys.path.insert(0, str(ENGINE))
        import claudeq
        return claudeq.enqueue("vp", {"stage": "analyst"}, sub="analyst", by="vp-analyst")
    logp = ENGINE / "logs" / "vp_analyst.log"
    logp.parent.mkdir(exist_ok=True)
    log = open(logp, "w")
    proc = subprocess.Popen(["python3", str(HERE / "vp.py"), "analyst", "--no-slot"],
                            cwd=str(HERE), stdout=log, stderr=log, start_new_session=True)
    try:
        sys.path.insert(0, str(ENGINE))
        import claudeq
        claudeq.watcher(proc.pid)
    except Exception:
        pass
    return {"ok": True, "msg": "vp analyst launched", "pid": proc.pid, "log": str(logp)}


def _asof_header(title):
    """Provenance block for the brief. Never fatal — a brief without a header
    beats no brief."""
    try:
        import asof
        return asof.header(title) + "\n"
    except Exception as e:
        return f"_(provenance header unavailable: {type(e).__name__})_\n\n"


def _stage_table(stages):
    L = ["## What I ran for you", "",
         "| stage | result | took | note |", "|---|---|---|---|"]
    for st in stages:
        L.append(f"| {st['stage']} | {'ok' if st['ok'] else '**FAILED**'} | {st['seconds']}s | "
                 f"{_stage_note(st)[:90].replace('|', '/')} |")
    bad = [st["stage"] for st in stages if not st["ok"]]
    L += ["",
          (f"**{len(bad)} stage(s) failed: {', '.join(bad)} — treat anything downstream of "
           f"them as UNPREPARED and do it yourself.**" if bad
           else "**All stages clean.** The desk below is fully prepped."),
          ""]
    return L


def _restate_stages(path, stages):
    """Rewrite vp_brief.md's stage table in place, once every stage has a result.

    brief() renders the table from the stages known WHEN IT RUNS, and it has to run before
    the review so the review has something to read — so review, analyst, desk and drift
    never appeared. It cannot simply be re-rendered by calling brief() again, because the
    review APPENDS to the file brief() would overwrite. So only the table is replaced."""
    try:
        txt = pathlib.Path(path).read_text()
    except Exception:
        return False
    start = txt.find("## What I ran for you")
    if start < 0:
        return False
    nxt = txt.find("\n## ", start + 1)
    if nxt < 0:
        return False
    new = txt[:start] + "\n".join(_stage_table(stages)) + txt[nxt:]
    pathlib.Path(path).write_text(new)
    return True


def _alert_state_changed(bad):
    """True when the SET of failing stages differs from the previous sweep's.

    ~/CLAUDE.md mandates alert-on-state-change, and the comment beside this push has said
    'on state, not on every run' since it was written — but there was no state comparison
    in the code, so David's phone took a critical-tier page on all 14 sweeps that have run
    since the drift stage existed, every one of them naming the same permanently-red stage.
    A page that arrives every night is not a page (ask vp.py-121)."""
    f = DATA / "vp_sweep_state.json"
    now = sorted(bad)
    try:
        prev = json.loads(f.read_text()).get("bad")
        prev = sorted(prev) if isinstance(prev, list) else None
    except Exception:
        prev = None
    try:
        f.write_text(json.dumps({"bad": now, "at": _now()}, indent=1))
    except Exception:
        pass
    return prev is None or prev != now


def sweep(fast=False, bench_minutes=60, bench_fill=400, no_review=False):
    t0 = time.time()
    print(f"VP night sweep — {_now()}")
    stages = []
    stages.append(run("cards", [PY, "refresh_cards.py"], 900))
    stages.append(run("numbers", ["python3", "numwatch.py", "run"], 2400))
    stages.append(run("quality", ["python3", "quality.py", "scan"], 600))
    stages.append(run("intel", [PY, "feeds.py", "refresh"], 900))
    stages.append(run("score", ["python3", "relevance.py"], 900))
    stages.append(run("triage", ["python3", "scout.py", "run"], 1200))
    if not fast:
        sleeve = _cash_sleeve()
        for tk in held_names():
            if tk in sleeve:
                continue
            stages.append(run(f"dossier:{tk}", ["python3", "dossier.py", "build", tk], 900))
        # candidate desk (David 2026-08-27): >=5 options prepared per sweep, coded
        desk = candidate_desk()
        (DATA / "vp_candidate_prep.json").write_text(json.dumps(
            {"as_of": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
             "considered": desk}, indent=1))
        for d in desk:
            if d["build"]:
                stages.append(run(f"cand:{d['tk']}", ["python3", "dossier.py", "build", d["tk"]], 900))
            # vp.py-233 (2026-09-26): the seller-only LOCAL READ (local_read.py, signals'
            # vp.py-173) on every seller-shaped desk candidate — one whole-document call on
            # the GPU, zero Claude tokens; the scout card picks up the verified holder/share
            # count on its next run. Skipped when the name's read is under 5 days old, the
            # same freshness rule as the dossier, so a candidate that sits on the desk all
            # week is read once, not nightly.
            lk = LOCAL_READ_KIND.get(d.get("kind") or "")
            lr = NAMES / d["tk"] / "local_read.json"
            if lk and not (lr.exists() and (time.time() - lr.stat().st_mtime) < 5 * 86400):
                # a 13D's own row carries the filing URL; local_read's feed lookup only sees
                # the current feed window, which a desk candidate has usually rolled out of
                via = ["--url", d["url"]] if lk == "sc13d" and d.get("url") else []
                stages.append(run(f"seller:{d['tk']}", ["python3", "local_read.py", "seller",
                                                        d["tk"], "--kind", lk, *via], 600))
    # Thesis-shaped reading (REVIEW-PLAN §8.1, 2026-09-12): every NEW document the dossier
    # stages just pulled, read with the name's own kill / KPI / prediction questions
    # (watch.py, prompts/watch.md). ~25 s per 20k-char passage on the dense role, so the cap
    # bounds the first nights' backlog (~113 docs on 09-12) to roughly 25 minutes. Fires into
    # alerts.json on a verified kill "yes" or a KPI crossing; never decides, never trades.
    stages.append(run("watch", ["python3", "watch.py", "run", "--max-chunks", "60"], 2400))
    # The reading pass. Unlike every stage above it, this one is BOUNDED BY TIME, not by a
    # work list — it reads until the window closes. That is the point: the model is free and
    # the night is long (David 2026-08-14: "can run for hours every night"). The queue is
    # durable, so whatever it does not finish tonight is waiting tomorrow.
    stages.append(run("bench:fill", ["python3", "bench.py", "fill", "--limit", str(bench_fill)], 900))
    stages.append(run("bench:read", ["python3", "bench.py", "work",
                                     "--minutes", str(bench_minutes), "--model", "fast"],
                      bench_minutes * 60 + 300))
    stages.append(run("bench:rank", ["python3", "bench.py", "rank"], 300))
    # Price the top leads so the Funnel and the brief carry numbers, not bare tickers.
    stages.append(run("bench:cards", ["python3", "bench.py", "cards", "--limit", "15"], 1800))
    # The coded pre-teardown gate (STRATEGY-v3 §7 stage 2, ask vp.py-178). gate.py writes
    # gate.json + pass_card.json but nothing scheduled it — it only ever ran when someone
    # typed it, so "teardowns on names that fail the coded gate" (v3 §9) had no enforcement.
    # AFTER dossier/bench:cards, which populate the facts.json it reads; idempotent and fast.
    stages.append(run("gate", [PY, str(ENGINE / "research" / "gate.py"), "sweep"], 300))
    _record_gate_funnel()
    # ORDER IS LOAD-BEARING BELOW THIS LINE (2026-09-05, ask vp.py-121).
    # Every stage above CHANGES state the desk documents quote — cards, the unknowns
    # register, the quality queue, the bench roll. Every stage below WRITES a desk
    # document. When a writer ran before a producer, the document it wrote was stale the
    # moment the producer finished, and the `drift` stage at the end of the sweep reported
    # it — correctly. That is why drift had FAILED on 14 of the 14 sweeps in which it has
    # ever existed: the sweep was building its own drift. Producers first, writers second,
    # drift last as the proof.
    stages.append(run("unknowns", ["python3", "unknowns.py", "scan"], 600))
    stages.append(run("bench:brief", ["python3", "bench.py", "brief"], 300))
    stages.append(run("brief", ["python3", "diffbrief.py"], 300))
    stages.append(run("roster", ["python3", "roster.py", "brief"], 300))
    # Freshness of every desk input, on the two clocks that matter — market time (stale in
    # minutes, and only while the market is open) and filing time (updates once a quarter,
    # current until the issuer files again). Non-fatal: it reports, the PM decides.
    stages.append(run("identity", ["python3", "sweepcheck.py", "identity"], 300))
    stages.append(run("filings", ["python3", "asof.py", "filings"], 600))
    path, nfind = brief(stages)
    # The review reads the brief, so it must run after brief() writes it — and it appends
    # rather than being folded in, so a review failure leaves the coded brief intact.
    if not fast and not no_review:
        stages.append(review())
        stages.append(analyst())
    # The packet (desk.py): one file the PM reads first, built from every brief above.
    stages.append(run("desk", ["python3", "desk.py", "build"], 300))
    # Content drift: which desk documents describe a world that has since moved. File age
    # cannot see this — on 2026-08-19 every input read "ok" while the brief described a
    # six-hour-old world. LAST, so it audits the FINISHED desk: every document above has
    # now been rewritten, so a drift row here means a real ordering or freshness defect
    # rather than the sweep catching itself mid-construction (ask vp.py-121).
    # `asof check` measures data/vp_brief.md, which brief() writes ABOVE — so while this
    # stage ran before brief() it could only ever read the PREVIOUS sweep's file and
    # reported the brief as a day stale at the instant it was written (ask asof.py-092,
    # cause (a): self-reference). It belongs with drift, after the desk is finished.
    stages.append(run("asof", ["python3", "asof.py", "check"], 300))
    stages.append(run("drift", ["python3", "asof.py", "drift"], 300))
    # The stage table inside vp_brief.md was rendered by brief() above and therefore stopped
    # at 'filings' — review, analyst, desk and drift were invisible to every reader of the
    # brief, which is how a usage-limit death of the analyst went unnoticed for a morning
    # (ask vp.py-127). Restate it now that every stage has a result.
    _restate_stages(path, stages)
    bad = [s["stage"] for s in stages if not s["ok"]]
    print(f"\nVP sweep done in {(time.time() - t0) / 60:.1f} min · "
          f"{len(stages) - len(bad)}/{len(stages)} stages ok · {nfind} open watchdog finding(s)")
    print(f"-> {path}")
    # Silent exit-0 failure is the cardinal sin (PROJECT_STANDARDS §1). Until now the VP
    # could die entirely at 20:40 and the first anyone knew was the PM opening a stale
    # brief sixteen hours later. A FAILED stage means the PM must do that work by hand,
    # which it can only do if it is told — so failures go to `alerts`, on state, not on
    # every run.
    if bad and not _alert_state_changed(bad):
        print(f"  (alert suppressed: the same {len(bad)} stage(s) failed last sweep — "
              f"alert-on-state-change, ~/CLAUDE.md)")
    elif bad:
        # Name the cause. A limit death and the two nightly soft-fails (drift, filings) used to
        # share one headline; the PM's own retrospective (2026-09-04) had to dig the cause out
        # of vp_sweep.log line 414.
        limited = [s["stage"] for s in stages if not s["ok"]
                   and ("limit" in (s.get("err") or "").lower() or "limit" in (s.get("out") or "").lower())]
        head = f"USAGE LIMIT killed {', '.join(limited)} · " if limited else ""
        try:
            subprocess.run([str(pathlib.Path.home() / "maintenance/bin/notify.sh"), "alerts",
                            "VP night sweep", f"{head}{len(bad)}/{len(stages)} stage(s) FAILED: "
                            f"{', '.join(bad)[:160]} — the PM's desk is incomplete for tomorrow"],
                           capture_output=True, timeout=30)
        except Exception as e:
            print(f"  (alert push failed: {type(e).__name__})")
    elif _alert_state_changed(bad):
        print("  (all stages green — recovered since the last sweep)")
    return 1 if bad else 0


if __name__ == "__main__":
    a = sys.argv[1:2]
    if a == ["sweep"]:
        m = int(sys.argv[sys.argv.index("--bench-minutes") + 1]) if "--bench-minutes" in sys.argv else 60
        sys.exit(sweep(fast="--fast" in sys.argv, bench_minutes=m,
                       no_review="--no-review" in sys.argv))
    if a == ["analyst"]:
        r = analyst(take_slot="--no-slot" not in sys.argv)
        sys.exit(0 if r["ok"] else 1)
    if a == ["review"]:
        r = review()
        sys.exit(0 if r["ok"] else 1)
    if a == ["brief"]:
        p, n = brief()
        print(f"{p} ({n} open findings)")
        sys.exit(0)
    sys.exit("usage: vp.py sweep [--fast] | vp.py brief | vp.py analyst [--no-slot]")
