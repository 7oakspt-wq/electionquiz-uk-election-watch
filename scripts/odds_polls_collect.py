#!/usr/bin/env python3
"""
Election Quiz UK - Automated Polls, Most Seats Odds & Next PM Collector (v1.1)

Writes standalone JSON feeds inside electionquiz-uk-election-watch without
touching the Snap Election Tracker files:
- data/odds_polls_latest.json
- data/odds_polls_history.json

Feeds:
1. National GB Polls: Wikimedia Commons .tab (CC BY-SA 4.0) with automatic
   ElectaMeter API fallback. Deduplicated to latest poll per firm (30-day
   rolling window, with quiet-period fallback).
2. Most Seats Odds: Kalshi Public API (KXUKPARTY-29, bid-ask midpoint,
   overround-normalised if total > 103%).
3. Next UK Prime Minister (Auto-Wired Liquidity Gate): Scans Kalshi
   (KXNEXTUKPRIMEMIN / KXNEXTUKPM) and Polymarket (/public-search). Stays
   in 'monitoring' mode until total market volume reaches $20,000+.
"""

import datetime
import json
import os
import re
import urllib.parse
import urllib.request

USER_AGENT = "ElectionQuizUKBot/1.0 (https://electionquiz.co.uk; info@electionquiz.co.uk)"
DATA_DIR = "data"
LATEST_PATH = os.path.join(DATA_DIR, "odds_polls_latest.json")
HISTORY_PATH = os.path.join(DATA_DIR, "odds_polls_history.json")

PARTIES = ("labour", "conservative", "reform", "libdem", "green")
NEXT_PM_LIQUIDITY_GATE_USD = 20000.0
HISTORY_MAX_DAYS = 365


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso_utc(dt=None):
    return (dt or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_json(url, timeout=25):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    if not raw or raw.startswith("<"):
        raise ValueError(f"Empty or HTML body from {url}")
    return json.loads(raw)


def load_json_file(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json_file(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")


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
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not s or s in ("-", "."):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 1. NATIONAL GB POLLING AVERAGE (POLLSTER-DEDUPLICATED)
# ---------------------------------------------------------------------------
def clean_pollster_display(raw):
    text = str(raw or "").strip()
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = re.split(r"[/|]", text)[0]
    text = re.sub(r"\([^)]*\)", "", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;:-")
    return text or "UK Pollster"


def normalize_pollster_key(display_name):
    k = re.sub(r"[^a-z0-9 ]+", " ", display_name.lower())
    k = re.sub(r"\s+", " ", k).strip()
    aliases = {
        "findoutnow": "find out now",
        "find out now": "find out now",
        "bmg research": "bmg",
        "bmg": "bmg",
        "techne uk": "techne",
        "techne": "techne",
        "ipsos mori": "ipsos",
        "ipsos uk": "ipsos",
        "ipsos": "ipsos",
        "redfield wilton": "redfield wilton",
        "redfield wilton strategies": "redfield wilton",
        "j l partners": "jl partners",
        "jl partners": "jl partners",
        "more in common uk": "more in common",
        "more in common": "more in common",
        "savanta comres": "savanta",
        "savanta": "savanta",
        "freshwater strategy": "freshwater",
        "we think": "wethink",
        "wethink": "wethink",
        "yougov": "yougov",
        "opinium": "opinium",
        "deltapoll": "deltapoll",
        "verian": "verian",
        "focaldata": "focaldata",
        "lord ashcroft polls": "lord ashcroft",
    }
    if k in aliases:
        return aliases[k]
    for prefix, canonical in aliases.items():
        if k.startswith(prefix + " "):
            return canonical
    return k or "unknown"


def is_excluded_poll_row(raw_pollster, extra_text=""):
    blob = f"{raw_pollster} {extra_text}".lower()
    excluded_terms = (
        "mrp",
        "scotland only",
        "wales only",
        "northern ireland",
        "london only",
        "constituency",
        "by-election",
    )
    return any(t in blob for t in excluded_terms)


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
    c_area = find_col(["area", "region", "scope", "notes", "type"])
    c_lab = find_col(["lab"])
    c_con = find_col(["con"])
    c_ref = find_col(["ref"])
    c_ld = find_col(["lib", "ld"])
    c_grn = find_col(["grn", "green"])

    if None in (c_date, c_lab, c_con, c_ref, c_ld, c_grn):
        raise ValueError(f"Missing expected Wikimedia columns in {fields}")

    polls = []
    for r in rows:
        dt = parse_iso_date(r[c_date]) if c_date < len(r) else None
        lab = safe_float(r[c_lab]) if c_lab < len(r) else None
        con = safe_float(r[c_con]) if c_con < len(r) else None
        ref = safe_float(r[c_ref]) if c_ref < len(r) else None
        ld = safe_float(r[c_ld]) if c_ld < len(r) else None
        grn = safe_float(r[c_grn]) if c_grn < len(r) else None

        if not dt or None in (lab, con, ref, ld, grn):
            continue

        raw_pollster = str(r[c_poll]) if (c_poll is not None and c_poll < len(r) and r[c_poll]) else ""
        extra_text = str(r[c_area]) if (c_area is not None and c_area < len(r) and r[c_area]) else ""
        if is_excluded_poll_row(raw_pollster, extra_text):
            continue

        scale = 100.0 if lab <= 1.0 else 1.0
        vals = {
            "labour": round(lab * scale, 1),
            "conservative": round(con * scale, 1),
            "reform": round(ref * scale, 1),
            "libdem": round(ld * scale, 1),
            "green": round(grn * scale, 1),
        }
        five_sum = sum(vals.values())
        if not (65.0 <= five_sum <= 105.0):
            continue

        display_pollster = clean_pollster_display(raw_pollster)
        polls.append(
            {
                "date": dt,
                "pollster": display_pollster,
                "pollster_key": normalize_pollster_key(display_pollster),
                **vals,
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
        con = safe_float(p.get("conservative"))
        ref = safe_float(p.get("reform"))
        ld = safe_float(p.get("libdem"))
        grn = safe_float(p.get("green"))
        if not dt or None in (lab, con, ref, ld, grn):
            continue
        raw_pollster = str(p.get("pollster") or "")
        if is_excluded_poll_row(raw_pollster, str(p.get("area") or "")):
            continue
        vals = {
            "labour": round(lab, 1),
            "conservative": round(con, 1),
            "reform": round(ref, 1),
            "libdem": round(ld, 1),
            "green": round(grn, 1),
        }
        if not (65.0 <= sum(vals.values()) <= 105.0):
            continue
        display_pollster = clean_pollster_display(raw_pollster)
        polls.append(
            {
                "date": dt,
                "pollster": display_pollster,
                "pollster_key": normalize_pollster_key(display_pollster),
                **vals,
            }
        )
    if len(polls) < 3:
        raise ValueError("Too few valid ElectaMeter polls parsed")
    return polls, "ElectaMeter Public API"


def deduplicate_polls(polls, cutoff_date):
    seen = set()
    picked = []
    for p in polls:
        if p["date"] < cutoff_date:
            continue
        key = p["pollster_key"]
        if key in seen:
            continue
        seen.add(key)
        picked.append(p)
    return picked


def collect_polls(today, prev_polls):
    try:
        try:
            raw_polls, source_name = parse_wikimedia_polls()
        except Exception as e:
            print(f"[WARN] Wikimedia polls failed ({e}); trying ElectaMeter fallback")
            raw_polls, source_name = parse_electameter_polls()

        raw_polls.sort(key=lambda x: x["date"], reverse=True)
        latest_date = raw_polls[0]["date"]

        window_days = 30
        picked = deduplicate_polls(raw_polls, today - datetime.timedelta(days=30))
        if len(picked) < 3:
            # Quiet polling window (e.g. holiday recess): anchor 30d to latest poll date
            picked = deduplicate_polls(raw_polls, latest_date - datetime.timedelta(days=30))
        if len(picked) < 3:
            window_days = 60
            picked = deduplicate_polls(raw_polls, latest_date - datetime.timedelta(days=60))
        if len(picked) < 3:
            raise ValueError(f"Only {len(picked)} unique pollsters found")

        averages = {}
        for party in PARTIES:
            avg_val = round(sum(p[party] for p in picked) / len(picked), 1)
            if not (0.0 <= avg_val <= 75.0):
                raise ValueError(f"Out-of-bounds poll average for {party}: {avg_val}")
            averages[party] = avg_val

        five_sum = round(sum(averages.values()), 1)
        if not (70.0 <= five_sum <= 105.0):
            raise ValueError(f"Five-party poll sum out of bounds: {five_sum}")

        other_pct = max(0.0, round(100.0 - five_sum, 1))
        return {
            "parties": averages,
            "other_pct": other_pct,
            "five_party_sum_pct": five_sum,
            "pollster_count": len(picked),
            "window_days": window_days,
            "latest_poll_date": latest_date.isoformat(),
            "pollsters": [
                {"name": p["pollster"], "date": p["date"].isoformat()}
                for p in picked
            ],
            "source": source_name,
            "fetched_utc": iso_utc(),
            "stale": False,
            "error": None,
        }
    except Exception as e:
        print(f"[ERROR] National polls failed: {e}")
        if prev_polls:
            carried = dict(prev_polls)
            carried["stale"] = True
            carried["error"] = str(e)
            return carried
        raise


# ---------------------------------------------------------------------------
# 2. MOST SEATS ODDS (KALSHI KXUKPARTY-29, MIDPOINT PRICED)
# ---------------------------------------------------------------------------
def kalshi_volume(market):
    v = safe_float(market.get("volume"))
    if v is not None and v > 0:
        return v
    v_fp = safe_float(market.get("volume_fp"))
    if v_fp is not None and v_fp > 0:
        return v_fp
    return v if v is not None else (v_fp or 0.0)


def kalshi_cent_val(market, cent_key, dollar_key):
    val = safe_float(market.get(cent_key))
    if val is not None:
        return val
    d_val = safe_float(market.get(dollar_key))
    if d_val is not None:
        return round(d_val * 100.0, 2)
    return None


def kalshi_midpoint_pct(market):
    yes_bid = kalshi_cent_val(market, "yes_bid", "yes_bid_dollars")
    yes_ask = kalshi_cent_val(market, "yes_ask", "yes_ask_dollars")
    no_bid = kalshi_cent_val(market, "no_bid", "no_bid_dollars")
    no_ask = kalshi_cent_val(market, "no_ask", "no_ask_dollars")
    last_px = kalshi_cent_val(market, "last_price", "last_price_dollars")

    if (yes_bid is None or yes_bid <= 0) and no_ask is not None and 0 < no_ask <= 100:
        yes_bid = round(100.0 - no_ask, 2)
    if (yes_ask is None or yes_ask <= 0) and no_bid is not None and 0 <= no_bid < 100:
        yes_ask = round(100.0 - no_bid, 2)

    if (
        yes_bid is not None
        and yes_ask is not None
        and 0.0 <= yes_bid <= yes_ask <= 100.0
        and (yes_ask - yes_bid) <= 30.0
        and yes_ask > 0.0
    ):
        return round((yes_bid + yes_ask) / 2.0, 2), yes_bid, yes_ask, "midpoint"

    if last_px is not None and 0.0 <= last_px <= 100.0:
        return round(last_px, 2), yes_bid, yes_ask, "last_price"

    return 0.0, yes_bid, yes_ask, "fallback_zero"


def map_kalshi_party(market):
    ticker = str(market.get("ticker") or "").upper()
    suffix = ticker.rsplit("-", 1)[-1] if "-" in ticker else ""
    label = " ".join(
        str(market.get(k) or "")
        for k in ("yes_sub_title", "subtitle", "title")
    ).lower()

    suffix_map = {
        "L": "labour",
        "LAB": "labour",
        "C": "conservative",
        "CON": "conservative",
        "R": "reform",
        "REF": "reform",
        "LD": "libdem",
        "LIB": "libdem",
        "G": "green",
        "GRN": "green",
        "REST": "restore",
    }
    if suffix in suffix_map:
        return suffix_map[suffix]

    if "restore britain" in label:
        return "restore"
    if "liberal democrat" in label or "lib dem" in label:
        return "libdem"
    if "reform" in label:
        return "reform"
    if "conservative" in label or "tory" in label:
        return "conservative"
    if "labour" in label:
        return "labour"
    if "green" in label:
        return "green"
    return None


def collect_most_seats_odds(prev_odds):
    try:
        url = "https://api.elections.kalshi.com/trade-api/v2/markets?event_ticker=KXUKPARTY-29&limit=100"
        data = fetch_json(url, timeout=20)
        markets = [
            m for m in (data.get("markets") or [])
            if str(m.get("status") or "").lower() in ("active", "open")
        ]

        if not markets:
            fallback_url = "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXUKPARTY&status=open&limit=100"
            data = fetch_json(fallback_url, timeout=20)
            all_open = [
                m for m in (data.get("markets") or [])
                if str(m.get("status") or "").lower() in ("active", "open")
            ]
            by_event = {}
            for m in all_open:
                ev = m.get("event_ticker") or "UNKNOWN"
                by_event.setdefault(ev, []).append(m)
            if not by_event:
                raise ValueError("No open Kalshi KXUKPARTY markets found")
            best_ev = max(
                by_event.keys(),
                key=lambda ev: sum(kalshi_volume(x) for x in by_event[ev]),
            )
            markets = by_event[best_ev]

        event_ticker = markets[0].get("event_ticker") or "KXUKPARTY-29"
        close_time = markets[0].get("close_time") or markets[0].get("expiration_time")

        parsed_rows = []
        mapped_raw = {}
        other_notable = {}
        total_volume = 0.0

        for m in markets:
            mid, bid, ask, method = kalshi_midpoint_pct(m)
            vol = kalshi_volume(m)
            total_volume += vol
            party_key = map_kalshi_party(m)
            parsed_rows.append(
                {
                    "ticker": m.get("ticker"),
                    "label": m.get("yes_sub_title") or m.get("subtitle") or m.get("title"),
                    "party_key": party_key,
                    "raw_pct": mid,
                    "yes_bid": bid,
                    "yes_ask": ask,
                    "pricing_method": method,
                    "volume_contracts": int(round(vol)),
                }
            )
            if party_key in PARTIES:
                mapped_raw[party_key] = mid
            elif party_key == "restore":
                other_notable["restore_britain"] = {
                    "ticker": m.get("ticker"),
                    "raw_pct": mid,
                    "volume_contracts": int(round(vol)),
                }

        for req_party in ("labour", "conservative", "reform"):
            if req_party not in mapped_raw:
                raise ValueError(f"Missing core party '{req_party}' in {event_ticker}")

        raw_sum = round(sum(r["raw_pct"] for r in parsed_rows), 2)
        if not (60.0 <= raw_sum <= 140.0):
            raise ValueError(f"Kalshi raw midpoint sum out of bounds: {raw_sum}")

        normalized = raw_sum > 103.0
        factor = (100.0 / raw_sum) if normalized else 1.0

        parties_out = {}
        for party in PARTIES:
            val = round((mapped_raw.get(party, 0.0)) * factor, 1)
            parties_out[party] = val

        if "restore_britain" in other_notable:
            other_notable["restore_britain"]["pct"] = round(
                other_notable["restore_britain"]["raw_pct"] * factor, 1
            )

        other_pct = max(0.0, round(100.0 - sum(parties_out.values()), 1))
        return {
            "contract": "Most Seats at Next UK General Election",
            "source": "Kalshi",
            "event_ticker": event_ticker,
            "close_time": close_time,
            "parties": parties_out,
            "other_pct": other_pct,
            "raw_sum_pct": raw_sum,
            "normalized": normalized,
            "total_volume_contracts": int(round(total_volume)),
            "other_notable": other_notable,
            "fetched_utc": iso_utc(),
            "stale": False,
            "error": None,
        }
    except Exception as e:
        print(f"[ERROR] Most Seats odds failed: {e}")
        if prev_odds:
            carried = dict(prev_odds)
            carried["stale"] = True
            carried["error"] = str(e)
            return carried
        raise


# ---------------------------------------------------------------------------
# 3. AUTO-WIRED NEXT UK PRIME MINISTER (LIQUIDITY GATE: $20,000+)
# ---------------------------------------------------------------------------
def scan_kalshi_next_pm(today):
    best = None
    for series in ("KXNEXTUKPRIMEMIN", "KXNEXTUKPM"):
        try:
            url = f"https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker={series}&status=open&limit=100"
            data = fetch_json(url, timeout=15)
            markets = [
                m for m in (data.get("markets") or [])
                if str(m.get("status") or "").lower() in ("active", "open")
            ]
            if not markets:
                continue

            by_event = {}
            for m in markets:
                ev = m.get("event_ticker") or series
                by_event.setdefault(ev, []).append(m)

            for ev, ev_markets in by_event.items():
                close_dt = parse_iso_date(ev_markets[0].get("close_time") or ev_markets[0].get("expiration_time"))
                if close_dt and (close_dt - today).days < 30:
                    continue
                vol_usd = sum(kalshi_volume(m) for m in ev_markets)
                candidates = []
                for m in ev_markets:
                    mid, _, _, _ = kalshi_midpoint_pct(m)
                    name = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
                    if not name:
                        name = str(m.get("title") or "").strip()
                    if name and mid > 0:
                        candidates.append({"name": name, "pct": round(mid, 1)})
                candidates.sort(key=lambda x: x["pct"], reverse=True)
                cand_obj = {
                    "source": "Kalshi",
                    "contract_id": ev,
                    "title": ev_markets[0].get("title") or "Next UK Prime Minister",
                    "close_date": close_dt.isoformat() if close_dt else None,
                    "volume_usd": round(vol_usd, 2),
                    "candidates": candidates,
                }
                if best is None or cand_obj["volume_usd"] > best["volume_usd"]:
                    best = cand_obj
        except Exception as e:
            print(f"[WARN] Kalshi Next PM scan ({series}) skipped: {e}")
    return best


def scan_polymarket_next_pm(today):
    try:
        q = urllib.parse.quote("next UK Prime Minister")
        url = f"https://gamma-api.polymarket.com/public-search?q={q}&limit_per_type=15"
        data = fetch_json(url, timeout=15)
        events = data.get("events") or []
    except Exception as e:
        print(f"[WARN] Polymarket Next PM scan skipped: {e}")
        return None

    bad_terms = (
        "canada", "australia", "israel", "india", "japan", "ireland",
        "scotland", "first minister", "mayor", "new zealand", "france",
    )
    best = None
    for ev in events:
        if ev.get("closed") or ev.get("archived") or not ev.get("active", True):
            continue
        title = str(ev.get("title") or "")
        slug = str(ev.get("slug") or "")
        blob = f"{title} {slug}".lower()
        if "prime minister" not in blob:
            continue
        if not any(t in blob for t in ("uk", "united kingdom", "britain", "british")):
            continue
        if any(b in blob for b in bad_terms):
            continue

        end_dt = parse_iso_date(ev.get("endDate"))
        if end_dt and (end_dt - today).days < 30:
            continue

        ev_markets = [
            m for m in (ev.get("markets") or [])
            if not m.get("closed") and m.get("active", True)
        ]
        if len(ev_markets) < 2:
            continue

        vol_usd = safe_float(ev.get("volumeNum") or ev.get("volume")) or sum(
            safe_float(m.get("volumeNum") or m.get("volume")) or 0.0 for m in ev_markets
        )

        candidates = []
        for m in ev_markets:
            name = (m.get("groupItemTitle") or m.get("question") or "").strip()
            bid = safe_float(m.get("bestBid"))
            ask = safe_float(m.get("bestAsk"))
            prob = None
            if bid is not None and ask is not None and 0.0 <= bid <= ask <= 1.0 and (ask - bid) <= 0.30 and ask > 0:
                prob = ((bid + ask) / 2.0) * 100.0
            else:
                prices = m.get("outcomePrices")
                if isinstance(prices, str):
                    try:
                        prices = json.loads(prices)
                    except Exception:
                        prices = []
                if isinstance(prices, list) and prices:
                    p0 = safe_float(prices[0])
                    if p0 is not None:
                        prob = p0 * 100.0 if p0 <= 1.0 else p0
            if name and prob is not None and prob > 0:
                candidates.append({"name": name, "pct": round(prob, 1)})

        candidates.sort(key=lambda x: x["pct"], reverse=True)
        cand_obj = {
            "source": "Polymarket",
            "contract_id": slug or str(ev.get("id") or ""),
            "title": title,
            "close_date": end_dt.isoformat() if end_dt else None,
            "volume_usd": round(vol_usd, 2),
            "candidates": candidates,
        }
        if best is None or cand_obj["volume_usd"] > best["volume_usd"]:
            best = cand_obj

    return best


def collect_next_pm(today, prev_pm):
    try:
        found = [
            x for x in (scan_kalshi_next_pm(today), scan_polymarket_next_pm(today))
            if x is not None
        ]
        if not found:
            return {
                "status": "monitoring",
                "unlocked": False,
                "threshold_usd": int(NEXT_PM_LIQUIDITY_GATE_USD),
                "current_volume_usd": 0.0,
                "monitored_source": None,
                "contract_id": None,
                "close_date": None,
                "top_candidates": [],
                "fetched_utc": iso_utc(),
                "stale": False,
                "error": None,
            }

        best = max(found, key=lambda x: x["volume_usd"])
        unlocked = best["volume_usd"] >= NEXT_PM_LIQUIDITY_GATE_USD and len(best["candidates"]) >= 2

        return {
            "status": "active" if unlocked else "monitoring",
            "unlocked": unlocked,
            "threshold_usd": int(NEXT_PM_LIQUIDITY_GATE_USD),
            "current_volume_usd": best["volume_usd"],
            "monitored_source": best["source"],
            "contract_id": best["contract_id"],
            "close_date": best["close_date"],
            "top_candidates": best["candidates"][:4] if unlocked else [],
            "fetched_utc": iso_utc(),
            "stale": False,
            "error": None,
        }
    except Exception as e:
        print(f"[ERROR] Next PM scan failed: {e}")
        if prev_pm:
            carried = dict(prev_pm)
            carried["stale"] = True
            carried["error"] = str(e)
            return carried
        return {
            "status": "monitoring",
            "unlocked": False,
            "threshold_usd": int(NEXT_PM_LIQUIDITY_GATE_USD),
            "current_volume_usd": 0.0,
            "monitored_source": None,
            "contract_id": None,
            "close_date": None,
            "top_candidates": [],
            "fetched_utc": iso_utc(),
            "stale": True,
            "error": str(e),
        }


# ---------------------------------------------------------------------------
# 4. HISTORY LOGGING & 7-DAY MOVEMENT (SUPPRESSED UNTIL 7 DAILY SNAPSHOTS)
# ---------------------------------------------------------------------------
def update_history_and_deltas(today, polls_block, odds_block):
    history = load_json_file(HISTORY_PATH, [])
    if not isinstance(history, list):
        history = []

    today_str = today.isoformat()
    snapshot = {
        "date": today_str,
        "polls": dict(polls_block["parties"]),
        "odds": dict(odds_block["parties"]),
    }

    by_date = {row["date"]: row for row in history if isinstance(row, dict) and row.get("date")}
    by_date[today_str] = snapshot
    sorted_dates = sorted(by_date.keys())[-HISTORY_MAX_DAYS:]
    new_history = [by_date[d] for d in sorted_dates]
    save_json_file(HISTORY_PATH, new_history)

    deltas_ready = False
    polls_delta_7d = {p: None for p in PARTIES}
    odds_delta_7d = {p: None for p in PARTIES}
    baseline_date = None

    if len(new_history) >= 7:
        target_date = today - datetime.timedelta(days=7)
        eligible = []
        for row in new_history:
            d = parse_iso_date(row["date"])
            if d and (today - d).days >= 6:
                eligible.append((abs((d - target_date).days), d, row))
        if eligible:
            eligible.sort(key=lambda x: x[0])
            _, base_dt, base_row = eligible[0]
            deltas_ready = True
            baseline_date = base_dt.isoformat()
            for p in PARTIES:
                bp = safe_float((base_row.get("polls") or {}).get(p))
                bo = safe_float((base_row.get("odds") or {}).get(p))
                if bp is not None:
                    polls_delta_7d[p] = round(polls_block["parties"][p] - bp, 1)
                if bo is not None:
                    odds_delta_7d[p] = round(odds_block["parties"][p] - bo, 1)

    return {
        "deltas_ready": deltas_ready,
        "days_logged": len(new_history),
        "baseline_date": baseline_date,
        "polls_7d": polls_delta_7d,
        "odds_7d": odds_delta_7d,
    }


def main():
    today = utc_now().date()
    prev = load_json_file(LATEST_PATH, {})

    polls_block = collect_polls(today, prev.get("polls"))
    odds_block = collect_most_seats_odds(prev.get("most_seats"))
    next_pm_block = collect_next_pm(today, prev.get("next_pm"))
    shifts_block = update_history_and_deltas(today, polls_block, odds_block)

    payload = {
        "schema_version": "1.0",
        "updated_utc": iso_utc(),
        "polls": polls_block,
        "most_seats": odds_block,
        "next_pm": next_pm_block,
        "shifts": shifts_block,
    }

    save_json_file(LATEST_PATH, payload)
    print(f"[OK] Saved {LATEST_PATH} (updated_utc={payload['updated_utc']})")


if __name__ == "__main__":
    main()
