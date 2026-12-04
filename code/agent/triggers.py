#!/usr/bin/env python3
"""
Trigger engine — coded, event-driven escalation instead of fixed clock times.

Cron runs this every 5 minutes during US market hours. Each run is cheap, pure
Python (Finnhub quotes + EDGAR + files already on disk). It does NOTHING unless
a rule trips; then it escalates in one of two ways:

  ALERT  -> append to data/alerts.json (shown on the dashboard /agent page) and
            push to David's phone via ntfy.sh (topic in config/triggers.json —
            install the ntfy app and subscribe to that topic).
  ACTION -> additionally launch a headless Claude decision session (loop.py
            trade) — ONLY for agent-book events, only while funded, and capped
            per day. This is how the agent book reacts to events in minutes
            instead of at the next cron slot; Claude still writes its memo
            before any order, per MANDATE.md.

Rules — HELD NAMES ONLY (David, 2026-07-30: no watchlist noise; every alert names the
book it hits and quantifies impact), with ONE deliberate exception: rule 9's buy_below
watch also covers researched-but-unheld Follow names, since "held" doesn't mean anything
for a name with no position yet. Thresholds in config/triggers.json; dedupe in
data/trigger_state.json:
  1. Held name moves >= threshold (BROKERA: price_move_pct_holdings; agent: agent_action_move_pct,
     which also triggers an ACTION decision session) -> ALERT with book + $/% impact
  2. New 8-K/material filing TODAY by a held name -> ALERT (+ACTION if agent-held 8-K)
  3. New 13D on a held name / earnings today for a held name -> ALERT with position context
  4. Agent book drawdown >= agent_drawdown_alert_pct vs its funded baseline -> ALERT (David decides;
     no auto-liquidation — there are no kill conditions by design)

TEST MODE (David reopened Stocks for it 2026-10-03, decision:20b23fef): `triggers.py run --dry`
(alias `triggers.py test`) evaluates every rule against live data and PRINTS what it would do —
no alerts.json row, no push, no decision session, no trigger_state/industry_cache write, and the
resting-order guard runs dry: it names the orders it would cancel, cancels none, and leaves
guard_state.json alone, so a test run cannot vouch for a dead cron guard in C32. The COO and the
signals engineer test with this; the bare `run` is cron's, and it can cancel live orders.

CLI: triggers.py run [--dry] | triggers.py test | triggers.py test-push
"""
import datetime as dt
import json
import pathlib
import os
import sys
from pathlib import Path

def _write_json(path, obj, indent=1):
    """Atomic write. feeds/triggers/mcp_sync all rewrite these files on cron while the
    PM session and the dashboard are reading them — feed.json in particular is written
    by the :00 feed refresh at the same minute the trade session starts. A plain
    write_text truncates first, so a reader can catch an empty or half-written file and
    conclude the world is empty. Same-dir temp + os.replace makes the swap atomic."""
    path = pathlib.Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=indent))
    os.replace(tmp, path)


import requests

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
DATA = HERE / "data"
CONF = ENGINE / "config"
sys.path.insert(0, str(HERE))
import feeds  # noqa: E402  (fh_get, cik_map, UA, universe)
import loop   # noqa: E402
import learn  # noqa: E402  (kpi_breaches: reads data/kpis.json sources, judges hit/miss)
if str(ENGINE) not in sys.path:
    sys.path.append(str(ENGINE))
import follow  # noqa: E402  (names David stopped following — rules 1b and 9 skip them)

STATE_F = DATA / "trigger_state.json"
ALERTS_F = DATA / "alerts.json"
BASELINE = 10000.0


def _j(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def cfg():
    c = _j(CONF / "triggers.json", {})
    c.setdefault("price_move_pct_holdings", 5.0)
    c.setdefault("price_move_pct_watch", 8.0)
    c.setdefault("agent_action_move_pct", 7.0)
    c.setdefault("agent_drawdown_alert_pct", 10.0)
    c.setdefault("max_auto_trade_sessions_per_day", 3)
    c.setdefault("ntfy_topic", "")
    # thesis-vs-price contradiction watch (added 2026-08-12 — the missing LBRDP
    # tripwire: the error announced itself through STILLNESS, not a move)
    c.setdefault("thesis_gap_alert_pct", 12.0)      # market >=12% below memo's implied value
    c.setdefault("thesis_gap_persist_days", 10)     # ...for 10 consecutive market days
    # position drawdown vs COST -> forced document-first re-underwrite (pro practice:
    # a drawdown triggers a formal fresh-look review, not an auto-add or auto-sell)
    c.setdefault("reunderwrite_drawdown_pct", 15.0)
    # single industry/theme group >= this % of agent equity -> concentration alert
    c.setdefault("concentration_alert_pct", 30.0)
    return c


def corp_actions(c, tk):
    """Corporate actions (cash distributions) recorded for tk in config "corporate_actions",
    keyed by ticker to a list of {ex_date, amount_per_share, kind, doc}. Accepts a bare dict
    for a single action too. An entry with no ex_date yet (amount known, date not) is inert —
    it contributes nothing until the ex_date is filled in from a primary document."""
    raw = (c.get("corporate_actions") or {}).get(tk)
    if not raw:
        return []
    return raw if isinstance(raw, list) else [raw]


def _kpi_set_ts(sym, kpi_name):
    """The 'set' timestamp of a kpis.json row (sym, kpi) — read directly rather than via
    learn.kpi_breaches(), which doesn't carry it through. learn.py is coo-owned; this stays
    a plain file read inside triggers.py's own rule."""
    for r in (_j(DATA / "kpis.json", {}) or {}).get(sym, []):
        if r.get("kpi") == kpi_name:
            return r.get("set")
    return None


def _trading_days_since(iso_ts):
    """Weekday count between an ISO timestamp and now (today counts as 0). Used to keep
    Rule 8 from ACTIONing on a KPI the currently-running PM session just set two minutes
    earlier (triggers.py-099, 2026-09-02: a KPI set at 14:13Z fired a second concurrent PM
    session at 14:15Z judging a number that session itself had just written)."""
    if not iso_ts:
        return 999
    try:
        d0 = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).date()
    except Exception:
        return 999
    d1 = dt.datetime.now(dt.timezone.utc).date()
    days, cur = 0, d0
    while cur < d1:
        cur += dt.timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


def stale_quote(q):
    """Is this quote describing a session other than today's?

    Finnhub's `c` is the LAST trade price, so outside the session it is the PRIOR close and
    `t` still carries the prior session's timestamp (verified 2026-09-12T08:17:20Z: TLS
    c=3.95 pc=4.68 t=1789156800 -> 2026-09-11T20:00:00Z). Cron is `*/5 13-20 * * 1-5` UTC
    and the regular session opens at 13:30Z, so SIX runs a day land pre-open on a stale
    quote. Rule 1 has guarded this since triggers.py-074 (the TLS +8.6% re-fire 30 min
    before the 2026-08-28 open); rules 1b and 9 read the same field and did not, which is
    worse than a duplicate because alert() burns the day's dedupe key on the stale fire and
    then stays silent through the real intraday crossing. One predicate, used by all three
    (proof: journal/ops/2026-09-12_hunt_preopen_level_and_buybelow_repro.py).

    Missing `t` is NOT treated as stale — Finnhub has omitted it, and a rule that goes dark
    on a missing field is the silent-filter failure this engine keeps being bitten by."""
    t = q.get("t")
    if not t:
        return False
    try:
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).date() != \
            dt.datetime.now(dt.timezone.utc).date()
    except Exception:
        return False


def cum_distributions(c, tk, as_of=None):
    """Total $/share tk has distributed with ex_date <= as_of (default today). Used to keep
    a position's cost basis and a thesis's implied value comparable to a post-distribution
    price — see triggers.py-040: a liquidating REIT's cash distribution reads as a crash to
    any rule that doesn't know cash left the share price on purpose."""
    as_of = as_of or dt.date.today().isoformat()
    return sum(a.get("amount_per_share") or 0 for a in corp_actions(c, tk)
               if a.get("ex_date") and a["ex_date"] <= as_of)


def today_distribution(c, tk):
    """$/share tk distributes today (ex_date == today), if any."""
    today_s = dt.date.today().isoformat()
    return sum(a.get("amount_per_share") or 0 for a in corp_actions(c, tk) if a.get("ex_date") == today_s)


def priced_follow_names(root=None):
    """(tk, verdict, buy_below, overall) for every research folder whose lenses.json says Buy
    below / Follow with a buy_below — rule 9's list. A name David stopped following is skipped
    (follow.py, 2026-09-27: "don't need to update things i don't care about"): its verdict
    stays on disk, its push does not fire. Its price_levels entry is parked by follow.stop(),
    and level_plans() skips it, so rule 1b stays silent too."""
    out, stop = [], follow.stopped(CONF)
    for lf in sorted(Path(root or ENGINE.parent).glob("*/analysis/lenses.json")):
        ov = (_j(lf, {}) or {}).get("overall") or {}
        verdict, buy_below = ov.get("verdict"), ov.get("buy_below")
        if verdict not in ("Buy below", "Follow") or not buy_below:
            continue
        tk = lf.parent.parent.name.rsplit("-", 1)[-1].upper()
        if tk not in stop:
            out.append((tk, verdict, buy_below, ov))
    return out


def level_plans(c):
    """Rule 1b's list: triggers.json price_levels minus the names David stopped following.
    follow.stop() parks a name's level, but an update session already running at the stop (or a
    forced one) can write a fresh price_levels entry afterwards — without this check that level
    would push for a name he stopped (review 2026-09-27)."""
    stop = follow.stopped(CONF)
    return {tk: lv for tk, lv in (c.get("price_levels") or {}).items()
            if isinstance(lv, dict) and str(tk).upper() not in stop}


def held_symbols():
    brokera = [t for t, m in _j(CONF / "positions.json", {}).items() if (m.get("shares") or 0) > 0]
    agent = [p.get("symbol") for p in _j(DATA / "portfolio.json", {}).get("positions", []) if p.get("symbol")]
    return brokera, agent


def move_context(tk):
    """triggers.py-192: the first minutes of triaging a price-move alert are spent by
    hand establishing whether the move is name-specific or sector-wide, and whether a
    new document exists. Fold that into the alert itself: same-day move of tk's nearest
    peer(s) (data/peers.json, PM-owned — a tk with no entry just gets the index) + SPY,
    and the two newest feed headlines. Best-effort: any missing piece is omitted, never
    fatal to the alert."""
    parts = []
    peers = (_j(DATA / "peers.json", {}) or {}).get(tk) or []
    for sym in peers + ["SPY"]:
        q = feeds.fh_get("quote", symbol=sym) or {}
        p, pv = q.get("c"), q.get("pc")
        if p and pv:
            parts.append(f"{sym} {(p - pv) / pv * 100:+.1f}%")
    headlines = [n.get("headline") for n in (_j(DATA / "feed.json", {}).get("news") or {}).get(tk, [])[:2]
                 if n.get("headline")]
    ctx = " | ".join(parts)
    if headlines:
        ctx += ("; " if ctx else "") + "news: " + " / ".join(headlines)
    return ctx


_DRY = False   # set by run(dry=True): print instead of push/write/launch (TEST MODE above)


def push(topic, title, msg, nkind=None):
    """Routed through Mission Control's notify.sh so box-wide tiering sees it
    (PROJECT_STANDARDS §1). `topic` is kept for signature compatibility and is the
    same string the `stocks` channel resolves to; the channel is what we pass now."""
    if not topic:
        return
    if _DRY:
        print(f"  [dry] would push: {title} — {msg[:160]}")
        return
    import sys as _s, os as _o
    _s.path.insert(0, _o.path.dirname(_o.path.dirname(_o.path.abspath(__file__))))
    import notify as _n
    # Declared actionable: every push from this engine is market-timed by construction,
    # but titles like "thesis-vs-price · ARI" miss the policy's actionable regex and were
    # held for the 23:00 rollup as digest (proven in the ledger, 2026-08-31 — 152/152 held).
    _n.push(title, msg, channel="stocks", tier="actionable", kind=nkind)


# winddown (mode.py, David 2026-09-29): the book only exits, so a PM session is worth launching
# only for an event that can move an exit. The underwriting reminders (re-underwrite,
# thesis-vs-price, buy-below, concentration, price level) still ALERT; they stop launching.
WINDDOWN_ACTION_KINDS = frozenset({"filing", "price move", "kpi breach", "earnings", "13D stake",
                                   "order guard", "drawdown"})


def _lab_mode():
    try:
        sys.path.insert(0, str(ENGINE))
        import mode as _labmode
        return _labmode.lab()
    except Exception:
        return "build"


def alert(state, c, key, kind, symbol, msg, action=False, book=""):
    """Dedup by key (per day); record, push, and optionally launch a decision session.
    Held-names-only policy (David, 2026-07-30): every alert names the BOOK it hits
    (BROKERA / Agent / both) and quantifies portfolio impact in the message."""
    today = dt.date.today().isoformat()
    seen = state.setdefault("seen", {})
    if seen.get(key) == today:
        return False
    seen[key] = today
    if action and kind not in WINDDOWN_ACTION_KINDS and _lab_mode() == "winddown":
        action = False   # recorded and pushed as an alert; no session (see WINDDOWN_ACTION_KINDS)
    if _DRY:
        print(f"  [dry] would {'ACT' if action else 'alert'}: {book or 'Stocks'} · {kind} · {symbol} — {msg[:200]}")
        return True
    alerts = _j(ALERTS_F, [])
    alerts.append({"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   "kind": kind, "symbol": symbol, "msg": msg, "action": bool(action), "book": book})
    _write_json(ALERTS_F, alerts[-200:])
    # an ACTION trip is the one alert class that must reach the phone in every lab mode
    # (mode.PHONE: hibernate allows only "blocking") — a held name gapping on a Wednesday.
    push(c["ntfy_topic"], f"{book or 'Stocks'} · {kind}" + (f" · {symbol}" if symbol and symbol != "AGENT" else ""), msg,
         nkind="blocking" if action else None)
    if action:
        n = state.setdefault("trade_sessions", {})
        if n.get(today, 0) < c["max_auto_trade_sessions_per_day"]:
            pf = _j(DATA / "portfolio.json", {})
            if (pf.get("cash") or 0) > 0 or (pf.get("total_value") or 0) > 0:
                r = loop.launch("trade", event=True)   # job pm_event: allowed in every mode
                if r.get("ok") and not r.get("skipped"):   # a live PM refuses with ok+skipped
                    n[today] = n.get(today, 0) + 1
                    push(c["ntfy_topic"], "Stocks · agent", f"Decision session launched: {msg}")
    return True


def run(dry=False):
    global _DRY
    _DRY = bool(dry)
    c = cfg()
    state = _j(STATE_F, {})

    # --- position context: who holds what, in which book, at what weight ---
    jpm_pos = {t: m for t, m in _j(CONF / "positions.json", {}).items() if (m.get("shares") or 0) > 0}
    jpm_total = _j(CONF / "account.json", {}).get("total_value") or 0
    ag_pf = _j(DATA / "portfolio.json", {})
    ag_pos = {p["symbol"]: p for p in ag_pf.get("positions", []) if p.get("symbol")}
    ag_total = ag_pf.get("total_value") or 0
    held = list(dict.fromkeys(list(jpm_pos) + list(ag_pos)))
    fired = 0

    def impact(tk, price, prev):
        """One line, both books: '<book> <value> (<share of total>), day <change>' each."""
        parts, books = [], []
        if tk in jpm_pos:
            sh = jpm_pos[tk].get("shares") or 0
            v = sh * price
            day = sh * (price - prev)
            w = f" ({v / jpm_total * 100:.1f}% of book)" if jpm_total else ""
            parts.append(f"BROKERA ${v / 1000:,.1f}k{w}, day {'-' if day < 0 else '+'}${abs(day):,.0f}")
            books.append("BROKERA")
        if tk in ag_pos:
            qty = ag_pos[tk].get("qty") or 0
            v = qty * price
            day = qty * (price - prev)
            w = f" ({v / ag_total * 100:.1f}% of book)" if ag_total else ""
            parts.append(f"Agent ${v / 1000:,.1f}k{w}, day {'-' if day < 0 else '+'}${abs(day):,.0f}")
            books.append("Agent")
        return " · ".join(parts), "+".join(books)

    # The event sleeve's symbols (mode.event_sleeve_symbols, 2026-10-26) are traded by
    # event_trader.py's own stop/take/reaction rules and refused to the PM (EVENT_SLEEVE_OWNED):
    # a price move still ALERTS but never launches a PM session (rule 1), rule 6's re-underwrite
    # skips them (the sleeve's stop owns its drawdown), and rule 8 alerts without an action.
    # Rule 4's book drawdown counts them and alerts as before; it launches nothing.
    try:
        sys.path.insert(0, str(ENGINE))
        import mode as _m
        sleeve = _m.event_sleeve_symbols()
    except Exception:
        sleeve = set()

    # --- 1: price moves on HELD names only (watchlist noise removed 2026-07-30) ---
    for tk in held:
        q = feeds.fh_get("quote", symbol=tk) or {}
        price, prev = q.get("c"), q.get("pc")
        if not price or not prev:
            continue
        # Before Finnhub rolls the session (pre-open / market closed), q['c'] is still the
        # PRIOR session's close and q['pc'] the one before that -- the move computed from a
        # stale quote is yesterday's already-alerted move, re-priced. The per-day dedup key
        # doesn't catch this because a new calendar day is exactly what lets it back in
        # (triggers.py-074, the TLS +8.6% re-fire 30 min before the 2026-08-28 open).
        if stale_quote(q):
            continue
        # Finnhub's pc (prior close) predates today's distribution; price doesn't. Add today's
        # distribution back before measuring the move, else a scheduled cash-out reads as a drop.
        pct = (price + today_distribution(c, tk) - prev) / prev * 100
        is_agent = tk in ag_pos
        thr = c["agent_action_move_pct"] if is_agent else c["price_move_pct_holdings"]
        if abs(pct) >= thr:
            ctx, book = impact(tk, price, prev)
            mv = move_context(tk)
            msg = f"{tk} {pct:+.1f}% (${price:,.2f}) — {ctx}"
            if mv:
                msg += f" — {mv}"
            fired += alert(state, c, f"move:{tk}", "price move", tk, msg,
                           action=is_agent and tk not in sleeve, book=book)

    # --- 1b: named price levels (sell/entry plans) — config "price_levels" ---
    for tk, lv in level_plans(c).items():
        q = feeds.fh_get("quote", symbol=tk) or {}
        price, prev = q.get("c"), q.get("pc")
        # Same prior-session trap rule 1 guards above: pre-open, `c` is yesterday's close,
        # and a fire here burns seen["level:<tk>:<side>"] for the whole calendar day.
        if not price or stale_quote(q):
            continue
        hit = None
        if lv.get("above") and price >= lv["above"]:
            hit = f"crossed ABOVE ${lv['above']:,.2f}"
        elif lv.get("below") and price <= lv["below"]:
            hit = f"crossed BELOW ${lv['below']:,.2f}"
        if hit:
            ctx, book = impact(tk, price, prev or price)
            note = f" — {lv['note']}" if lv.get("note") else ""
            fired += alert(state, c, f"level:{tk}:{hit.split()[1]}", "price level", tk,
                           f"{tk} {hit} (now ${price:,.2f}) — {ctx or 'not held'}{note}", book=book or "Level")

    # --- 2: fresh material filings by held names ---
    m = feeds.cik_map()
    today_s = dt.date.today().isoformat()
    for tk in held:
        cik = m.get(tk)
        if not cik:
            continue
        try:
            rec = requests.get(f"https://data.sec.gov/submissions/CIK{cik}.json",
                               headers=feeds.UA, timeout=20).json()["filings"]["recent"]
        except Exception:
            continue
        form4_today = []
        for form, date, acc, doc in zip(rec["form"], rec["filingDate"], rec["accessionNumber"],
                                        rec["primaryDocument"]):
            if date != today_s or form not in feeds.INTERESTING:
                continue
            if form == "4":
                form4_today.append((acc, doc))
                continue
            q = feeds.fh_get("quote", symbol=tk) or {}
            ctx, book = impact(tk, q.get("c") or 0, q.get("pc") or q.get("c") or 0)
            fired += alert(state, c, f"filing:{acc}", "filing", tk,
                           f"{tk} filed {form} today — holding: {ctx}",
                           action=(tk in ag_pos and form == "8-K"), book=book)
        if form4_today:
            # feeds.py-124: a spin-off/annual-grant day can file the SAME fact (an RSU
            # grant) once per insider -- MBGL filed 8 identical code-A $0 grants on
            # 2026-09-02 and the desk saw 8 copies of "filed 4 today". Classify and roll
            # the whole day into one line instead.
            entries = feeds.form4_day_details(cik, form4_today)
            buckets = feeds.classify_form4_entries(entries)
            # `g`, not `m`: `m` is the ticker->CIK map the enclosing loop reads next
            # (2026-09-09 20:55Z: AMZN's Form 4 rebound it to an int and the next held
            # name crashed on m.get — stages 2b/3 skipped, Sentinel paged David).
            n, k, g = len(form4_today), len(buckets["open_market"]), len(buckets["grants"])
            q = feeds.fh_get("quote", symbol=tk) or {}
            ctx, book = impact(tk, q.get("c") or 0, q.get("pc") or q.get("c") or 0)
            if k:
                verb = "net bought" if buckets["net_dollars"] >= 0 else "net sold"
                detail = f"{k} open-market (${abs(buckets['net_dollars']):,.0f} {verb})" + \
                    (f", {g} grants" if g else "")
            else:
                detail = f"all {g} grants/tax" if g == n else f"{g} grants/tax, {n - g} other"
            fired += alert(state, c, f"filing4:{tk}:{today_s}", "filing", tk,
                           f"{tk} filed {n} Form 4{'s' if n > 1 else ''} today: {detail}"
                           f" — holding: {ctx}",
                           action=False, book=book)

    # --- 3: radar 13Ds + earnings, HELD names only ---
    feed = _j(DATA / "feed.json", {})
    for r in (feed.get("situations") or {}).get("sc13d", []):
        tk = r.get("ticker")
        if tk in set(held):
            q = feeds.fh_get("quote", symbol=tk) or {}
            ctx, book = impact(tk, q.get("c") or 0, q.get("pc") or q.get("c") or 0)
            fired += alert(state, c, f"13d:{r['url']}", "13D stake", tk,
                           f"New 13D on {tk} ({r.get('company', '')[:40]}) — holding: {ctx}", book=book)
    # feed.json is agent-universe only since 2026-08-12 (book independence) — BROKERA
    # held names get a direct calendar query so David's earnings alerts survive.
    earn_rows = list(feed.get("earnings", []))
    feed_syms = {e.get("symbol") for e in earn_rows}
    for tk in jpm_pos:
        if tk in feed_syms:
            continue
        resp = feeds.fh_get("calendar/earnings", symbol=tk,
                            **{"from": today_s, "to": today_s})
        earn_rows += (resp or {}).get("earningsCalendar", [])
    for e in earn_rows:
        tk = e.get("symbol")
        if e.get("date") == today_s and tk in set(held):
            q = feeds.fh_get("quote", symbol=tk) or {}
            ctx, book = impact(tk, q.get("c") or 0, q.get("pc") or q.get("c") or 0)
            fired += alert(state, c, f"earn:{tk}:{today_s}", "earnings", tk,
                           f"{tk} reports today ({e.get('hour') or 'time n/a'}) — holding: {ctx}", book=book)

    # --- 4: agent-book drawdown ---
    if ag_total > 0 and (BASELINE - ag_total) / BASELINE * 100 >= c["agent_drawdown_alert_pct"]:
        fired += alert(state, c, f"dd:{int((BASELINE - ag_total) / BASELINE * 20)}", "drawdown", "AGENT",
                       f"Agent book at ${ag_total:,.0f} "
                f"({(ag_total - BASELINE) / BASELINE * 100:+.1f}% vs ${BASELINE:,.0f} baseline)",
                       book="Agent")

    today_s = dt.date.today().isoformat()
    week_s = dt.date.today().strftime("%G-W%V")

    # --- 5: thesis-vs-price contradiction (added 2026-08-12) ---
    # Anchors come from data/thesis.json, maintained by the agent per position:
    #   {"SYM": {"implied_value": N, "deadline": "YYYY-MM-DD", "theme": "...", "note": "..."}}
    # If the market sits >=X% below the memo's own implied value for N consecutive
    # market days, that is the market persistently disagreeing with the thesis —
    # evidence, not noise (LBRDP sat 13% below a believed 11-month par for 2 weeks
    # and nothing fired). Alert says: verify the premise in the DOCUMENTS.
    thesis = _j(DATA / "thesis.json", {})
    tstate = state.setdefault("thesis_gap", {})
    for tk, th in thesis.items():
        if tk not in ag_pos or not th.get("implied_value"):
            continue
        q = feeds.fh_get("quote", symbol=tk) or {}
        price = q.get("c")
        if not price:
            continue
        # Cash already distributed has left both the price and the residual thesis value —
        # net it out of implied_value before comparing, else a paid-out distribution reads
        # as the market disagreeing with the thesis (triggers.py-040).
        paid = cum_distributions(c, tk)
        implied = th["implied_value"] - paid
        if implied <= 0:
            continue
        gap = (implied - price) / implied * 100
        # triggers.py-211 (pm, 2026-09-14): the count must be anchored to THIS thesis, not
        # to whichever thesis started it. th['updated'] is the memo's own re-underwrite
        # stamp; a change there (new implied_value, or just a documents-first re-read that
        # reaffirmed the number) means a fresh anchor and the day-count restarts, or an
        # alert reading "N market days" silently blends days accrued against a superseded
        # anchor into the current one's count.
        anchor = th.get("updated") or ""
        rec = tstate.setdefault(tk, {"days": 0, "last": "", "anchor": anchor})
        if rec.get("anchor") != anchor:
            rec["days"], rec["last"], rec["anchor"] = 0, "", anchor
        if gap >= c["thesis_gap_alert_pct"]:
            if rec["last"] != today_s:      # count each market day once
                rec["days"] += 1
                rec["last"] = today_s
            n = c["thesis_gap_persist_days"]
            if rec["days"] >= n and (rec["days"] - n) % 5 == 0:
                dl = th.get("deadline", "no deadline set")
                dist_note = f" (implied ${th['implied_value']:,.2f} less ${paid:,.2f}/sh already distributed)" if paid else ""
                fired += alert(state, c, f"thesisgap:{tk}:{rec['days']}", "thesis-vs-price", tk,
                               f"{tk} ${price:,.2f} has sat >={c['thesis_gap_alert_pct']:.0f}% below your "
                               f"implied ${implied:,.2f}{dist_note} for {rec['days']} market days "
                               f"(deadline {dl}). The market is persistently disagreeing with your thesis — "
                               f"that is evidence, not noise. Re-verify the premise in the PRIMARY DOCUMENTS "
                               f"(dossier terms.json + filings), not in your own memos.", book="Agent")
        else:
            tstate[tk] = {"days": 0, "last": "", "anchor": anchor}

    # --- 6: position drawdown vs cost -> forced re-underwrite (added 2026-08-12) ---
    # Professional practice: a position down >=15% from cost gets a formal fresh-look
    # review. Fires an ACTION session at most once per ISO week per name; the session
    # must re-derive the thesis from documents FIRST, then read its own memos.
    for tk, p in ag_pos.items():
        pnl_pct = p.get("pnl_pct")
        if pnl_pct is None or tk in sleeve:     # the sleeve's stop owns its drawdown
            continue
        # pnl_pct (from portfolio.json, via mcp_sync) is price-vs-cost only — it doesn't know
        # about cash already paid out. Add distributions received back as a % of cost so a
        # liquidating position's own cash-out doesn't read as a loss (triggers.py-040).
        avg_cost = p.get("avg_cost") or 0
        paid = cum_distributions(c, tk)
        dist_pct = (paid / avg_cost * 100) if avg_cost else 0
        adj_pct = pnl_pct + dist_pct
        if adj_pct > -c["reunderwrite_drawdown_pct"]:
            continue
        dist_note = f" (${paid:,.2f}/sh distributions added back; raw price-vs-cost {pnl_pct:+.1f}%)" if paid else ""
        fired += alert(state, c, f"reunder:{tk}:{week_s}", "re-underwrite", tk,
                       f"{tk} {adj_pct:+.1f}% vs cost ${avg_cost:,.2f}{dist_note} — forced fresh-look: "
                       f"re-derive the thesis from the dossier/filings FIRST (do not start from your own "
                       f"memos), then decide add/hold/exit against your pre-committed triggers.",
                       action=True, book="Agent")

    # --- 7: book concentration by theme/industry (added 2026-08-12) ---
    # Correlated names are a book-level risk no per-position rule sees (LYFT+TRIP =
    # travel ~20% discovered only when oil hit both). Group = thesis.json "theme"
    # if set, else Finnhub industry (cached 30d).
    if ag_total > 0:
        icache = _j(DATA / "industry_cache.json", {})
        groups = {}
        for tk, p in ag_pos.items():
            g = (thesis.get(tk) or {}).get("theme")
            if not g:
                if tk not in icache:
                    prof = feeds.fh_get("stock/profile2", symbol=tk) or {}
                    icache[tk] = prof.get("finnhubIndustry") or "unknown"
                g = icache[tk]
            groups.setdefault(g, []).append((tk, p.get("value") or 0))
        if not _DRY:
            (DATA / "industry_cache.json").write_text(json.dumps(icache, indent=1))
        for g, members in groups.items():
            if g == "unknown" or len(members) < 2:
                continue
            w = sum(v for _, v in members) / ag_total * 100
            if w >= c["concentration_alert_pct"]:
                fired += alert(state, c, f"conc:{g}:{week_s}", "concentration", "AGENT",
                               f"Agent book: {', '.join(t for t, _ in members)} are all '{g}' — "
                               f"{w:.0f}% of book moves together. One macro headline hits all of them.",
                               book="Agent")

    # --- 8: KPI breach (triggers.py-095) — the number a thesis actually lives on, checked
    # every run instead of waiting for the Friday learning brief. learn.py owns reading the
    # source (fincard:<field> etc.) and judging hit/miss; this rule only turns a miss on a
    # HELD name into a same-day alert (reflect.ev_kpi already turns it into a PM finding
    # after the fact — this makes it same-day). ACTION only when the name is agent-held.
    for b in learn.kpi_breaches():
        tk = b["symbol"]
        if tk not in set(held):
            continue
        books = [n for n, pos in (("BROKERA", jpm_pos), ("Agent", ag_pos)) if tk in pos]
        book = "+".join(books)
        val = b["value"]
        vs = f"{val:,.0f}" if isinstance(val, (int, float)) and abs(val) >= 1000 else f"{val}"
        # triggers.py-099: a KPI the PM itself set less than one trading day ago is that
        # PM's own number to judge, not a fresh event — ALERT still fires, ACTION does not.
        fresh = _trading_days_since(_kpi_set_ts(tk, b["kpi"])) < 1
        fired += alert(state, c, f"kpi:{tk}:{b['kpi']}", "kpi breach", tk,
                       f"{tk} {b['kpi']} {vs} vs expect {b['expect']} — {b['why']}",
                       action=(tk in ag_pos and not fresh and tk not in sleeve), book=book)

    # --- 9: buy_below price alert from every researched name's lenses.json (added
    # 2026-09-08, pm-167) — STRATEGY-PROPOSAL-v3 §7 stage 6 turns a verdict >=25% from
    # price into a Follow with a price alert; nothing watched buy_below at all before
    # this (grep buy_below triggers.py -> nothing), so KT sat 2.8% above its level for
    # two sessions unseen. Deliberately NOT held-names-only (rule 1's docstring policy,
    # and alert()'s): a Follow name has no position for "held" to mean anything about,
    # and a Buy-below name trading back near its own level is exactly the re-buy signal
    # this exists to catch, held or not. Alert only — no ACTION, no launch; the PM/David
    # still decides.
    # ask signals-203 (2026-09-12, hunt -> signals, COO option A adopted 2026-09-15): the
    # original per-day dedupe re-fired an IDENTICAL alert every session a name stayed
    # inside the band (KT fired 4 sessions running, VSNT joined) -- a name that halves
    # would alert daily forever, which is the "signal nobody acts on" failure mode
    # (SOUL.md). The desk's priced-verdict table (ask desk.py-180) now carries the
    # standing distance-to-level state every session, so this alert's only remaining job
    # is to mark the MOMENT of crossing: fire once when price first enters the band, then
    # go silent (state["buybelow_armed"]) until price closes back OUT of the band
    # (> buy_below*1.02), which re-arms it for the next crossing.
    armed = state.setdefault("buybelow_armed", {})
    for tk, verdict, buy_below, ov in priced_follow_names():
        q = feeds.fh_get("quote", symbol=tk) or {}
        price = q.get("c")
        # Pre-open, `c` is the prior close; alerting on it consumes seen["buybelow:<tk>"]
        # and silences the real intraday touch of the level (2026-09-11T06:57:21Z KT).
        if not price or stale_quote(q):
            continue
        if price > buy_below * 1.02:
            armed[tk] = True   # closed back out of the band -- ready for the next crossing
            continue
        if not armed.get(tk, True):
            continue   # already fired on this crossing; silent until it re-arms
        ctx, book = impact(tk, price, q.get("pc") or price)
        if alert(state, c, f"buybelow:{tk}", "buy-below alert", tk,
                 f"{tk} ${price:,.2f} crossed within 2% of (or below) your buy_below "
                 f"${buy_below:,.2f} ({verdict}, lenses.json as of {ov.get('as_of', '?')})"
                 + (f" — {ctx}" if ctx else " — not currently held"), book=book):
            armed[tk] = False
            fired += 1

    # --- 10: the resting-order guard (David 2026-09-16) — a standing limit is cancelled BY
    # CODE the moment an event lands on its name (filing, news, 13D, a big move, or its own
    # expiry); the PM is woken to re-decide, never asked to react in time. guard.py owns the
    # event sources and the cancel; this rule only turns each cancel into an alert + ACTION.
    # Runs every tick this engine runs, so the 13:00Z run sees overnight news before the open.
    try:
        import guard
        for rec in (guard.run(dry=True, persist=False) if _DRY else guard.run()):
            if not rec["reasons"]:
                continue
            line = guard.describe(rec)
            fired += alert(state, c, f"guard:{rec['intent_id']}", "order guard", rec["symbol"],
                           f"Resting order {line} — re-decide at the next session (intent {rec['intent_id'][:8]})",
                           action=rec["canceled"], book="Agent")
            if not rec["canceled"] and not rec.get("dry"):
                push(c["ntfy_topic"], "Stocks · agent · GUARD CANCEL FAILED",
                     f"{line} · {json.dumps(rec.get('cancel_result'), default=str)[:160]}")
    except Exception as e:
        print(f"  ! guard failed: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)

    if not _DRY:
        _write_json(STATE_F, state)
    print(f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} triggers: {fired} "
          f"{'would fire (dry: nothing written, pushed, launched or cancelled)' if _DRY else 'fired'} "
          f"({len(jpm_pos)} brokera, {len(ag_pos)} agent holdings watched)")


if __name__ == "__main__":
    sys.path.insert(0, str(ENGINE))
    from argvguard import check_argv   # an unknown argument is exit 2, never the live run
    sys.argv[1:] = check_argv(sys.argv[1:], {"run": {"--dry": 0}, "test": {}, "test-push": {}},
                              prog="triggers.py")
    if sys.argv[1:2] == ["test-push"]:
        push(cfg()["ntfy_topic"], "Stocks · test", "Trigger engine connected — this is what alerts will look like.")
        print("test push sent to topic:", cfg()["ntfy_topic"])
    elif sys.argv[1:2] == ["run"]:
        run(dry="--dry" in sys.argv[2:])
    elif sys.argv[1:2] == ["test"]:
        run(dry=True)
    else:
        sys.exit("usage: triggers.py run [--dry] | triggers.py test | triggers.py test-push")
