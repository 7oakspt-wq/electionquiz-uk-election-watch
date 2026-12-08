#!/usr/bin/env python3
"""
Election Quiz UK — Automated Snap Election Watch Collector (v1.2)
Fetches free, keyless public feeds every 4 hours with strict fail-safe carry-forward:
1. Polymarket Gamma /public-search API + Kalshi Public API (KXSNAPUK & KXUKGEYEAR)
2. Wikimedia Commons UK Polling .tab (auto-fallback: ElectaMeter API) — scored on rolling average
3. GDELT DOC 2.0 API (auto-fallback: Google News UK RSS) — ratio + 20-story weekly ceiling
4. UK Parliament What's On API + GOV.UK Bank Holidays (25 working-day cutoffs)
"""

import datetime
import email.utils
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = "ElectionQuizUKBot/1.0 (https://electionquiz.co.uk; info@electionquiz.co.uk)"
DATA_DIR = "data"
LATEST_PATH = os.path.join(DATA_DIR, "latest.json")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")
STATUTORY_LIMIT = datetime.date(2029, 8, 15)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso_utc(dt=None):
    return (dt or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_text(url, timeout=20, accept="*/*"):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ct = (resp.headers.get("Content-Type") or "").lower()
        body = resp.read().decode("utf-8", errors="replace").strip()
        return body, ct


def fetch_json(url, timeout=20, require_json_ct=False):
    raw, ct = fetch_text(url, timeout=timeout, accept="application/json")
    if require_json_ct and "json" not in ct:
        raise ValueError(f"Non-JSON Content-Type: {ct}")
    if not raw or raw.startswith("<"):
        raise ValueError("Empty or HTML response body")
    return json.loads(raw)


def load_json_file(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def parse_iso_date(val):
    if not val:
        return None
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(val))
    if not m:
        return None
    try:
        return datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def safe_float(val):
    try:
        if val is None or val == "":
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# PILLAR 1: PREDICTION MARKETS (POLYMARKET /public-search + KALSHI)
# ---------------------------------------------------------------------------
def fetch_polymarket_snap(today):
    queries = [
        "UK election called",
        "UK general election",
        "UK snap election",
    ]
    seen_ids = set()
    events = []

    for q in queries:
        url = (
            "https://gamma-api.polymarket.com/public-search?"
            + urllib.parse.urlencode({"q": q, "limit_per_type": 25})
        )
        try:
            data = fetch_json(url, timeout=20)
            batch = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for ev in batch:
                if not isinstance(ev, dict):
                    continue
                eid = ev.get("id") or ev.get("slug")
                if eid and eid not in seen_ids:
                    seen_ids.add(eid)
                    events.append(ev)
        except Exception as e:
            print(f"[WARN] Polymarket search '{q}' failed: {e}")

    exclude_terms = [
        "local", "mayor", "london", "scotland", "scottish", "wales", "welsh",
        "senedd", "by-election", "byelection", "council", "most seats",
        "prime minister", "next pm", "majority", "leader", "chancellor",
        "no confidence", "out by", "resign", "seat", "coalition",
    ]

    candidates = []
    for ev in events:
        if ev.get("closed"):
            continue
        ev_title = (ev.get("title") or "").lower()
        if any(bad in ev_title for bad in exclude_terms):
            continue

        for m in ev.get("markets") or []:
            if m.get("closed") or m.get("active") is False:
                continue
            q_text = (m.get("question") or ev.get("title") or "").lower()
            combined = f"{ev_title} {q_text}"

            if not any(k in combined for k in ("uk", "u.k.", "united kingdom", "british")):
                continue
            if not any(k in combined for k in ("election called", "snap election", "general election", "election by", "election before")):
                continue
            if any(bad in combined for bad in exclude_terms):
                continue

            end_dt = parse_iso_date(m.get("endDate") or m.get("endDateIso") or ev.get("endDate"))
            if not end_dt:
                continue
            days_out = (end_dt - today).days
            if days_out < 30 or days_out > 450:
                continue

            vol = safe_float(m.get("volumeNum") or m.get("volume")) or 0.0
            if vol < 1000:
                continue

            best_bid = safe_float(m.get("bestBid"))
            best_ask = safe_float(m.get("bestAsk"))
            prob = None
            if (
                best_bid is not None
                and best_ask is not None
                and 0 < best_bid < 1
                and 0 < best_ask < 1
                and (best_ask - best_bid) <= 0.25
            ):
                prob = ((best_bid + best_ask) / 2.0) * 100.0
            else:
                op = m.get("outcomePrices")
                if isinstance(op, str):
                    try:
                        op = json.loads(op)
                    except Exception:
                        op = None
                if isinstance(op, list) and len(op) >= 1:
                    p0 = safe_float(op[0])
                    if p0 is not None and 0.0 <= p0 <= 1.0:
                        prob = p0 * 100.0

            if prob is not None:
                candidates.append(
                    {
                        "source": "Polymarket",
                        "title": m.get("question") or ev.get("title"),
                        "slug": ev.get("slug"),
                        "end_date": end_dt.isoformat(),
                        "days_out": days_out,
                        "prob_pct": round(prob, 1),
                        "volume_usd": round(vol, 0),
                    }
                )

    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x["volume_usd"], x["days_out"]))
    return candidates[0]


def kalshi_midpoint_pct(m):
    yb_d = safe_float(m.get("yes_bid_dollars"))
    ya_d = safe_float(m.get("yes_ask_dollars"))
    if yb_d is not None and ya_d is not None and (yb_d > 0 or ya_d > 0):
        return round(((yb_d + ya_d) / 2.0) * 100.0, 1)

    yb = safe_float(m.get("yes_bid"))
    ya = safe_float(m.get("yes_ask"))
    if yb is not None and ya is not None and (yb > 0 or ya > 0):
        return round((yb + ya) / 2.0, 1)

    lp_d = safe_float(m.get("last_price_dollars"))
    if lp_d is not None:
        return round(lp_d * 100.0, 1)

    lp = safe_float(m.get("last_price"))
    if lp is not None:
        return round(lp, 1)
    return None


def fetch_kalshi_markets(today):
    snap_candidates = []
    year_breakdown = {}

    snap_data = fetch_json(
        "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXSNAPUK&status=open&limit=50",
        timeout=20,
    )
    for m in snap_data.get("markets") or []:
        exp = parse_iso_date(m.get("close_time") or m.get("expiration_time"))
        if not exp:
            continue
        days_out = (exp - today).days
        if days_out < 30 or days_out > 450:
            continue
        prob = kalshi_midpoint_pct(m)
        if prob is None:
            continue
        vol = safe_float(m.get("volume") or m.get("volume_fp")) or 0.0
        snap_candidates.append(
            {
                "source": "Kalshi",
                "ticker": m.get("ticker"),
                "title": m.get("title") or m.get("subtitle") or m.get("ticker"),
                "end_date": exp.isoformat(),
                "days_out": days_out,
                "prob_pct": prob,
                "volume_contracts": round(vol, 0),
            }
        )

    try:
        yr_data = fetch_json(
            "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXUKGEYEAR&status=open&limit=50",
            timeout=20,
        )
        for m in yr_data.get("markets") or []:
            txt = f"{m.get('ticker', '')} {m.get('subtitle', '')} {m.get('title', '')}"
            ym = re.search(r"\b(202[6-9]|2030)\b", txt)
            prob = kalshi_midpoint_pct(m)
            if ym and prob is not None:
                year_breakdown[ym.group(1)] = prob
    except Exception:
        pass

    snap_best = None
    if snap_candidates:
        snap_candidates.sort(key=lambda x: (x["days_out"], -x["volume_contracts"]))
        snap_best = snap_candidates[0]

    return snap_best, year_breakdown


def collect_markets(today, prev):
    try:
        poly = None
        kalshi_snap = None
        year_breakdown = {}

        try:
            poly = fetch_polymarket_snap(today)
        except Exception as e:
            print(f"[WARN] Polymarket fetch error: {e}")

        try:
            kalshi_snap, year_breakdown = fetch_kalshi_markets(today)
        except Exception as e:
            print(f"[WARN] Kalshi fetch error: {e}")

        probs = [x["prob_pct"] for x in (poly, kalshi_snap) if x is not None]
        if not probs:
            raise RuntimeError("No active Polymarket or Kalshi snap contracts found")

        blended = round(sum(probs) / len(probs), 1)
        if blended >= 50.0:
            light = "red"
        elif blended >= 25.0:
            light = "amber"
        else:
            light = "green"

        return {
            "light": light,
            "blended_prob_pct": blended,
            "polymarket": poly,
            "kalshi_snap": kalshi_snap,
            "kalshi_years": year_breakdown or (prev.get("kalshi_years") if prev else {}),
            "fetched_utc": iso_utc(),
            "stale": False,
        }
    except Exception as e:
        print(f"[WARN] Markets pillar carry-forward: {e}")
        if prev:
            out = dict(prev)
            out["stale"] = True
            return out
        return {
            "light": "green",
            "blended_prob_pct": None,
            "polymarket": None,
            "kalshi_snap": None,
            "kalshi_years": {},
            "fetched_utc": iso_utc(),
            "stale": True,
        }


# ---------------------------------------------------------------------------
# PILLAR 2: NATIONAL POLLING (WIKIMEDIA COMMONS -> ELECTAMETER FALLBACK)
# ---------------------------------------------------------------------------
def parse_wikimedia_polls():
    title = "Data:Opinion_polling_for_the_next_United_Kingdom_general_election_(post-2024).tab"
    url = (
        "https://commons.wikimedia.org/w/api.php?action=query"
        f"&titles={urllib.parse.quote(title)}"
        "&prop=revisions&rvprop=content&rvslots=main&format=json&formatversion=2"
    )
    payload = fetch_json(url, timeout=25)
    pages = payload.get("query", {}).get("pages", [])
    if not pages or "revisions" not in pages[0]:
        raise ValueError("Wikimedia .tab revision missing")
    content_str = pages[0]["revisions"][0]["slots"]["main"]["content"]
    tab = json.loads(content_str)

    fields = [f.get("name", "").lower() for f in tab.get("schema", {}).get("fields", [])]
    rows = tab.get("data") or []

    def find_col(patterns):
        for idx, name in enumerate(fields):
            if any(p == name or p in name for p in patterns):
                return idx
        return None

    c_date = find_col(["date", "fieldwork"])
    c_poll = find_col(["pollster", "firm", "company"])
    c_lab = find_col(["lab"])
    c_con = find_col(["con"])
    c_ref = find_col(["ref"])
    c_ld = find_col(["lib", "ld"])
    c_grn = find_col(["grn", "green"])

    if c_date is None or c_lab is None:
        raise ValueError(f"Unexpected Wikimedia schema fields: {fields}")

    polls = []
    for r in rows:
        dt = parse_iso_date(r[c_date]) if c_date < len(r) else None
        lab = safe_float(r[c_lab]) if c_lab < len(r) else None
        if not dt or lab is None:
            continue
        scale = 100.0 if lab <= 1.0 else 1.0
        polls.append(
            {
                "date": dt,
                "pollster": str(r[c_poll]) if (c_poll is not None and c_poll < len(r) and r[c_poll]) else "UK Pollster",
                "labour": round(lab * scale, 1),
                "conservative": round((safe_float(r[c_con]) or 0.0) * scale, 1) if c_con is not None and c_con < len(r) else 0.0,
                "reform": round((safe_float(r[c_ref]) or 0.0) * scale, 1) if c_ref is not None and c_ref < len(r) else 0.0,
                "libdem": round((safe_float(r[c_ld]) or 0.0) * scale, 1) if c_ld is not None and c_ld < len(r) else 0.0,
                "green": round((safe_float(r[c_grn]) or 0.0) * scale, 1) if c_grn is not None and c_grn < len(r) else 0.0,
            }
        )
    if len(polls) < 3:
        raise ValueError("Too few valid Wikimedia polls parsed")
    return polls, "Wikimedia Commons (CC BY-SA 4.0)"


def parse_electameter_polls():
    payload = fetch_json("https://electameter.co.uk/api/polls", timeout=20)
    raw_polls = payload.get("polls") or []
    polls = []
    for p in raw_polls:
        dt = parse_iso_date(p.get("date"))
        lab = safe_float(p.get("labour"))
        if not dt or lab is None:
            continue
        polls.append(
            {
                "date": dt,
                "pollster": p.get("pollster") or "UK Pollster",
                "labour": round(lab, 1),
                "conservative": round(safe_float(p.get("conservative")) or 0.0, 1),
                "reform": round(safe_float(p.get("reform")) or 0.0, 1),
                "libdem": round(safe_float(p.get("libdem")) or 0.0, 1),
                "green": round(safe_float(p.get("green")) or 0.0, 1),
            }
        )
    if len(polls) < 3:
        raise ValueError("Too few valid ElectaMeter polls parsed")
    return polls, "ElectaMeter Public API"


def collect_polls(today, prev):
    try:
        try:
            polls, source_name = parse_wikimedia_polls()
        except Exception as e:
            print(f"[WARN] Wikimedia polls failed ({e}); trying ElectaMeter fallback")
            polls, source_name = parse_electameter_polls()

        polls.sort(key=lambda x: x["date"], reverse=True)
        cutoff = today - datetime.timedelta(days=14)
        recent = [p for p in polls if p["date"] >= cutoff]
        if len(recent) < 5:
            recent = polls[:6]

        lab_vals = [p["labour"] for p in recent]
        con_vals = [p["conservative"] for p in recent]
        ref_vals = [p["reform"] for p in recent]

        lab_floor = round(min(lab_vals), 1)
        lab_ceil = round(max(lab_vals), 1)
        lab_avg = round(sum(lab_vals) / len(lab_vals), 1)
        con_avg = round(sum(con_vals) / len(con_vals), 1)
        ref_avg = round(sum(ref_vals) / len(ref_vals), 1)

        if con_avg >= ref_avg:
            runner_up_name, runner_up_avg = "Conservative", con_avg
        else:
            runner_up_name, runner_up_avg = "Reform UK", ref_avg

        lab_lead = round(lab_avg - runner_up_avg, 1)

        # Scored on rolling 14-day Labour average + lead over runner-up
        if lab_avg >= 33.0 and lab_lead >= 8.0:
            light = "red"
        elif lab_avg >= 30.0 and lab_lead >= 6.0:
            light = "amber"
        else:
            light = "green"

        return {
            "light": light,
            "labour_floor": lab_floor,
            "labour_ceiling": lab_ceil,
            "labour_avg": lab_avg,
            "con_avg": con_avg,
            "reform_avg": ref_avg,
            "runner_up_name": runner_up_name,
            "runner_up_avg": runner_up_avg,
            "labour_lead": lab_lead,
            "poll_count": len(recent),
            "latest_poll_date": recent[0]["date"].isoformat(),
            "source": source_name,
            "fetched_utc": iso_utc(),
            "stale": False,
        }
    except Exception as e:
        print(f"[WARN] Polls pillar carry-forward: {e}")
        if prev:
            out = dict(prev)
            out["stale"] = True
            return out
        return {
            "light": "green",
            "labour_floor": None,
            "labour_ceiling": None,
            "labour_avg": None,
            "con_avg": None,
            "reform_avg": None,
            "runner_up_name": "Conservative",
            "runner_up_avg": None,
            "labour_lead": None,
            "poll_count": 0,
            "latest_poll_date": None,
            "source": "Pending",
            "fetched_utc": iso_utc(),
            "stale": True,
        }


# ---------------------------------------------------------------------------
# PILLAR 3: WESTMINSTER PRESS SPECULATION (GDELT -> GOOGLE NEWS UK RSS FALLBACK)
# ---------------------------------------------------------------------------
def fetch_gdelt_press():
    query = 'sourcecountry:UK ("snap election" OR "early general election") (Westminster OR "Downing Street" OR "Prime Minister" OR Commons)'
    params = urllib.parse.urlencode(
        {
            "query": query,
            "mode": "TimelineVolRaw",
            "timespan": "30d",
            "format": "json",
        }
    )
    url = f"https://api.gdeltproject.org/api/v2/doc/doc?{params}"
    data = fetch_json(url, timeout=14, require_json_ct=True)

    series = (data.get("timeline") or [{}])[0].get("data") or []
    daily_counts = []
    for point in series:
        val = safe_float(point.get("value"))
        if val is not None:
            daily_counts.append(val)

    if not daily_counts:
        raise ValueError("Empty GDELT timeline series")

    last_7 = daily_counts[-7:] if len(daily_counts) >= 7 else daily_counts
    articles_7d = int(round(sum(last_7)))
    articles_30d = int(round(sum(daily_counts)))
    avg_7d = sum(last_7) / max(len(last_7), 1)
    avg_30d = sum(daily_counts) / max(len(daily_counts), 1)
    ratio = round(avg_7d / max(avg_30d, 0.5), 2)
    return ratio, articles_7d, articles_30d, "GDELT DOC 2.0 (UK Press)"


def fetch_google_news_uk_rss(now):
    q = '("snap election" OR "early general election") (Westminster OR "No 10" OR "Downing Street" OR "Prime Minister" OR Commons OR Burnham) when:30d'
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode({"q": q, "hl": "en-GB", "gl": "GB", "ceid": "GB:en"})
    )
    xml_body, _ = fetch_text(url, timeout=15, accept="application/rss+xml, application/xml, text/xml")
    root = ET.fromstring(xml_body)
    items = root.findall(".//item")

    cutoff_7d = now - datetime.timedelta(days=7)
    cutoff_30d = now - datetime.timedelta(days=30)
    articles_7d = 0
    articles_30d = 0

    for item in items:
        pub_el = item.find("pubDate")
        if pub_el is None or not pub_el.text:
            continue
        try:
            dt = email.utils.parsedate_to_datetime(pub_el.text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            continue
        if dt >= cutoff_30d:
            articles_30d += 1
            if dt >= cutoff_7d:
                articles_7d += 1

    avg_7d = articles_7d / 7.0
    avg_30d = articles_30d / 30.0
    ratio = round(avg_7d / max(avg_30d, 0.3), 2) if articles_30d > 0 else 1.0
    return ratio, articles_7d, articles_30d, "Google News UK RSS"


def collect_press_smoke(now, prev):
    try:
        try:
            ratio, articles_7d, articles_30d, src = fetch_gdelt_press()
        except Exception as e:
            print(f"[WARN] GDELT failed ({e}); using Google News UK RSS fallback")
            ratio, articles_7d, articles_30d, src = fetch_google_news_uk_rss(now)

        # Press chatter is intentionally CAPPED AT AMBER (never Red).
        # Absolute ceiling (>= 20 stories/7d) prevents sustained chatter from normalising the 30d baseline.
        light = "amber" if ((ratio >= 1.8 and articles_7d >= 5) or articles_7d >= 20) else "green"

        return {
            "light": light,
            "ratio_7d_vs_30d": ratio,
            "articles_7d": articles_7d,
            "articles_30d": articles_30d,
            "source": src,
            "capped_at_amber": True,
            "fetched_utc": iso_utc(),
            "stale": False,
        }
    except Exception as e:
        print(f"[WARN] Press pillar carry-forward: {e}")
        if prev:
            out = dict(prev)
            out["stale"] = True
            return out
        return {
            "light": "green",
            "ratio_7d_vs_30d": 1.0,
            "articles_7d": 0,
            "articles_30d": 0,
            "source": "Pending",
            "capped_at_amber": True,
            "fetched_utc": iso_utc(),
            "stale": True,
        }


# ---------------------------------------------------------------------------
# PILLAR 4: UK PARLIAMENT STATUS + STATUTORY 25-WORKING-DAY CUTOFFS
# ---------------------------------------------------------------------------
def collect_parliament_status(today, prev):
    try:
        end_str = (today + datetime.timedelta(days=14)).isoformat()
        url = (
            "https://whatson-api.parliament.uk/calendar/events/nonsitting.json"
            f"?house=Commons&startDate={today.isoformat()}&endDate={end_str}"
        )
        events = fetch_json(url, timeout=20)
        if not isinstance(events, list):
            events = []

        codes_now = set()
        codes_upcoming = set()
        for ev in events:
            code = (ev.get("CategoryCode") or "").upper().strip()
            s_dt = parse_iso_date(ev.get("StartDate"))
            e_dt = parse_iso_date(ev.get("EndDate")) or s_dt
            if not code or not s_dt:
                continue
            if s_dt <= today <= e_dt:
                codes_now.add(code)
            elif s_dt <= today + datetime.timedelta(days=14):
                codes_upcoming.add(code)

        if "DIS" in codes_now or "DIS" in codes_upcoming:
            status_label, light, detail = "Dissolved", "red", "Parliamentary dissolution active or scheduled"
        elif "POR" in codes_now:
            status_label, light, detail = "Prorogued", "amber", "Parliament currently prorogued"
        elif "REC" in codes_now:
            status_label, light, detail = "In Recess", "green", "Scheduled Commons recess"
        elif "NSD" in codes_now:
            status_label, light, detail = "Non-Sitting Day", "green", "Scheduled non-sitting day"
        else:
            status_label, light, detail = "In Session", "green", "Normal Commons parliamentary business"

        return {
            "light": light,
            "status_label": status_label,
            "detail": detail,
            "fetched_utc": iso_utc(),
            "stale": False,
        }
    except Exception as e:
        print(f"[WARN] Parliament pillar carry-forward: {e}")
        if prev:
            out = dict(prev)
            out["stale"] = True
            return out
        return {
            "light": "green",
            "status_label": "In Session",
            "detail": "Default status (API temporarily unreachable)",
            "fetched_utc": iso_utc(),
            "stale": True,
        }


def fetch_uk_bank_holidays():
    try:
        data = fetch_json("https://www.gov.uk/bank-holidays.json", timeout=15)
        ew = data.get("england-and-wales", {}).get("events", [])
        return {ev["date"] for ev in ew if ev.get("date")}
    except Exception:
        return {
            "2027-01-01", "2027-03-26", "2027-03-29", "2027-05-03", "2027-05-31", "2027-08-30",
            "2028-01-03", "2028-04-14", "2028-04-17", "2028-05-01", "2028-05-29", "2028-08-28",
            "2029-01-01", "2029-03-30", "2029-04-02", "2029-05-07", "2029-05-28",
        }


def subtract_working_days(target_date, working_days, bank_holidays):
    d = target_date
    remaining = working_days
    while remaining > 0:
        d -= datetime.timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in bank_holidays:
            remaining -= 1
    return d


def build_statutory_windows(today, bank_holidays):
    candidate_windows = [
        ("May 2027 Local Election Day", datetime.date(2027, 5, 6)),
        ("June 2027 Spring Snap Window", datetime.date(2027, 6, 24)),
        ("Autumn 2027 Post-Pledge Window", datetime.date(2027, 11, 4)),
        ("May 2028 London & Local Elections", datetime.date(2028, 5, 4)),
        ("May 2029 Final-Year Local Day", datetime.date(2029, 5, 3)),
        ("Statutory Legal Deadline", STATUTORY_LIMIT),
    ]

    upcoming = []
    for label, poll_dt in candidate_windows:
        if poll_dt < today:
            continue
        cutoff_dt = subtract_working_days(poll_dt, 25, bank_holidays)
        days_to_cutoff = (cutoff_dt - today).days
        status = "PASSED" if days_to_cutoff < 0 else ("CRITICAL" if days_to_cutoff <= 21 else "OPEN")
        upcoming.append(
            {
                "label": label,
                "polling_date": poll_dt.isoformat(),
                "dissolution_cutoff": cutoff_dt.isoformat(),
                "days_to_cutoff": days_to_cutoff,
                "status": status,
            }
        )

    statutory_entry = [w for w in upcoming if w["polling_date"] == STATUTORY_LIMIT.isoformat()]
    other_entries = [w for w in upcoming if w["polling_date"] != STATUTORY_LIMIT.isoformat()][:2]
    return {
        "statutory_deadline": STATUTORY_LIMIT.isoformat(),
        "days_until_statutory_limit": max((STATUTORY_LIMIT - today).days, 0),
        "windows": other_entries + statutory_entry,
    }


# ---------------------------------------------------------------------------
# MASTER 5-TIER EVALUATION ENGINE
# ---------------------------------------------------------------------------
TIERS = {
    1: {"code": "LOW", "label": "LOW", "colour": "green", "summary": "All four automated indicators sit within routine mid-term baselines."},
    2: {"code": "MURMURS", "label": "MURMURS", "colour": "amber", "summary": "Early Westminster chatter or isolated movement detected, without broad confirmation."},
    3: {"code": "ELEVATED", "label": "ELEVATED", "colour": "amber", "summary": "Prediction markets and at least one corroborating signal are active; option remains live."},
    4: {"code": "HIGH", "label": "HIGH", "colour": "red", "summary": "Markets price a snap election at 50%+ or multiple primary indicators have crossed Red thresholds."},
    5: {"code": "CALLED", "label": "CALLED", "colour": "red", "summary": "Parliamentary dissolution triggered or markets price an imminent announcement at 90%+."},
}


def compute_master_tier(markets, polls, press, parliament):
    m_prob = markets.get("blended_prob_pct") or 0.0
    lights = [markets["light"], polls["light"], press["light"], parliament["light"]]
    amber_or_red = sum(1 for x in lights if x in ("amber", "red"))
    red_count = sum(1 for x in lights if x == "red")

    if parliament["light"] == "red" or m_prob >= 90.0:
        tier_num = 5
    elif markets["light"] == "red" or red_count >= 2:
        tier_num = 4
    elif (markets["light"] == "amber" and amber_or_red >= 2) or (red_count == 1 and markets["light"] != "red"):
        tier_num = 3
    elif amber_or_red >= 1:
        tier_num = 2
    else:
        tier_num = 1

    info = dict(TIERS[tier_num])
    info["tier_num"] = tier_num
    info["active_indicators"] = amber_or_red
    return info


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    now = utc_now()
    today = now.date()

    prev_latest = load_json_file(LATEST_PATH, {})
    prev_pillars = prev_latest.get("pillars", {})
    history = load_json_file(HISTORY_PATH, [])

    markets = collect_markets(today, prev_pillars.get("markets"))
    polls = collect_polls(today, prev_pillars.get("polls"))
    press = collect_press_smoke(now, prev_pillars.get("press"))
    parliament = collect_parliament_status(today, prev_pillars.get("parliament"))
    bank_holidays = fetch_uk_bank_holidays()
    statutory = build_statutory_windows(today, bank_holidays)

    master = compute_master_tier(markets, polls, press, parliament)

    today_str = today.isoformat()
    today_snap = {
        "date": today_str,
        "tier_num": master["tier_num"],
        "tier_code": master["code"],
        "market_prob_pct": markets.get("blended_prob_pct"),
        "labour_avg": polls.get("labour_avg"),
        "labour_floor": polls.get("labour_floor"),
        "press_ratio": press.get("ratio_7d_vs_30d"),
    }
    history = [h for h in history if h.get("date") != today_str]
    history.append(today_snap)
    history.sort(key=lambda x: x["date"])
    history = history[-180:]

    target_7d = (today - datetime.timedelta(days=7)).isoformat()
    ref_7d = None
    for h in history:
        if h["date"] <= target_7d:
            ref_7d = h
    if ref_7d is None and len(history) >= 2:
        ref_7d = history[0]

    market_delta_7d = None
    tier_delta_7d = 0
    if ref_7d:
        if markets.get("blended_prob_pct") is not None and ref_7d.get("market_prob_pct") is not None:
            market_delta_7d = round(markets["blended_prob_pct"] - ref_7d["market_prob_pct"], 1)
        tier_delta_7d = master["tier_num"] - int(ref_7d.get("tier_num", master["tier_num"]))

    divergence_alert = bool(
        market_delta_7d is not None
        and market_delta_7d >= 8.0
        and (polls.get("labour_avg") or 0) < 30.0
    )

    output = {
        "schema_version": "1.2",
        "updated_utc": iso_utc(now),
        "master": master,
        "shifts": {
            "market_delta_7d": market_delta_7d,
            "tier_delta_7d": tier_delta_7d,
            "divergence_alert": divergence_alert,
        },
        "pillars": {
            "markets": markets,
            "polls": polls,
            "press": press,
            "parliament": parliament,
        },
        "statutory": statutory,
    }

    with open(LATEST_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)

    lead_val = polls.get("labour_lead")
    lead_str = f"{lead_val:+.1f}" if isinstance(lead_val, (int, float)) else "n/a"
    print(
        f"[OK] Tier {master['tier_num']} ({master['code']}) | "
        f"Markets: {markets.get('blended_prob_pct')}% ({markets['light']}) | "
        f"Lab Avg: {polls.get('labour_avg')}% ({lead_str} lead, {polls['light']}) | "
        f"Press: {press.get('articles_7d')}w / {press.get('ratio_7d_vs_30d')}x [{press.get('source')}] ({press['light']}) | "
        f"Parliament: {parliament.get('status_label')} ({parliament['light']})"
    )


if __name__ == "__main__":
    main()
