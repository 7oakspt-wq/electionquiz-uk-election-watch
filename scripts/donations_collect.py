#!/usr/bin/env python3
"""
Election Quiz UK — Automated UK Political Party Donations Collector (v1.0)

Pulls official political party donation filings from the Electoral Commission CSV API
(Open Government Licence v3.0) and writes a lean, pre-aggregated JSON feed:
  - data/donations_latest.json

Key safeguards:
  - 6-day freshness guard so it runs safely inside the 4-hourly update-watch.yml
    pipeline (exits cleanly in <0.1s between weekly syncs; pass --force to override).
  - Strict AcceptedDate windowing (latest completed published quarter, rolling 4-quarter
    12-month window, and full post-GE2024 Parliament from 2024-07-05).
  - Excludes Returned, Deferred, Impermissible, and Unidentified rows.
  - Separates Private Donations from Public Funds (Short Money, Cranborne Money, PDGs)
    and keeps the Co-operative Party transparently separate from Labour.
  - Zero private Postcode PII stored; Cap Simulator uses anonymous numeric buckets
    grouped by official Electoral Commission DonorId.
"""

import collections
import csv
import datetime
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://search.electoralcommission.org.uk/api/csv/Donations"
BOT_UA = "ElectionQuizUKBot/1.0 (https://electionquiz.co.uk; info@electionquiz.co.uk)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DATA_DIR = "data"
OUTPUT_PATH = os.path.join(DATA_DIR, "donations_latest.json")
FRESHNESS_DAYS = 6.0
PAGE_SIZE = 15000
MAX_PAGES = 10
GE2024_POST_START = datetime.date(2024, 7, 5)
CAP_MIN_THRESHOLD = 10000.0

OPT_COLS = [
    "CampaigningName",
    "AccountingUnitsAsCentralParty",
    "IsSponsorship",
    "IsIrishSource",
    "IsBequest",
    "IsAggregation",
    "ReportingPeriodName",
    "RegulatedDoneeType",
    "NatureOfDonation",
    "DonationAction",
    "ReceivedDate",
    "ReportedDate",
    "AcceptedDate",
    "IsReportedPrePoll",
    "ReportingPeriodId",
    "DonorId",
]

ACTION_REJECT_TERMS = ("return", "forfeit", "reject", "defer", "impermissible", "unidentif")

# Exact statutory Electoral Commission RegulatedEntityName -> canonical party code
STATUTORY_PARTY_MAP = {
    "reform uk": "ref",
    "labour party": "lab",
    "conservative and unionist party": "con",
    "liberal democrats": "lib",
    "green party": "grn",
    "restore britain": "rb",
    "co-operative party": "coop",
    "scottish national party (snp)": "snp",
    "scottish green party": "sgrn",
    "plaid cymru - the party of wales": "plaid",
    "sinn féin": "sf",
    "sinn fein": "sf",
    "democratic unionist party - d.u.p.": "dup",
    "alliance - alliance party of northern ireland": "all",
    "sdlp (social democratic & labour party)": "sdlp",
    "ulster unionist party": "uup",
    "traditional unionist voice - tuv": "tuv",
}

PARTY_META = {
    "ref":   {"name": "Reform UK", "short": "Ref", "color": "#12B6CF", "text": "#0F172A", "group": "GB"},
    "lab":   {"name": "Labour", "short": "Lab", "color": "#E4003B", "text": "#FFFFFF", "group": "GB"},
    "con":   {"name": "Conservatives", "short": "Con", "color": "#006BB3", "text": "#FFFFFF", "group": "GB"},
    "lib":   {"name": "Liberal Democrats", "short": "LD", "color": "#FAA61A", "text": "#0F172A", "group": "GB"},
    "grn":   {"name": "Green Party", "short": "Grn", "color": "#047857", "text": "#FFFFFF", "group": "GB"},
    "rb":    {"name": "Restore Britain", "short": "RB", "color": "#2563EB", "text": "#FFFFFF", "group": "GB"},
    "coop":  {"name": "Co-operative Party", "short": "Co-op", "color": "#7C3AED", "text": "#FFFFFF", "group": "GB"},
    "snp":   {"name": "SNP", "short": "SNP", "color": "#FDF38E", "text": "#0F172A", "group": "Scotland"},
    "sgrn":  {"name": "Scottish Greens", "short": "SGrn", "color": "#047857", "text": "#FFFFFF", "group": "Scotland"},
    "plaid": {"name": "Plaid Cymru", "short": "PC", "color": "#005B54", "text": "#FFFFFF", "group": "Wales"},
    "sf":    {"name": "Sinn Féin", "short": "SF", "color": "#326760", "text": "#FFFFFF", "group": "NI"},
    "dup":   {"name": "DUP", "short": "DUP", "color": "#B94A2F", "text": "#FFFFFF", "group": "NI"},
    "all":   {"name": "Alliance", "short": "APNI", "color": "#F6CB2F", "text": "#0F172A", "group": "NI"},
    "sdlp":  {"name": "SDLP", "short": "SDLP", "color": "#1E7A20", "text": "#FFFFFF", "group": "NI"},
    "uup":   {"name": "UUP", "short": "UUP", "color": "#48A5EE", "text": "#0F172A", "group": "NI"},
    "tuv":   {"name": "TUV", "short": "TUV", "color": "#1D4ED8", "text": "#FFFFFF", "group": "NI"},
    "other": {"name": "Other Parties", "short": "Other", "color": "#64748B", "text": "#FFFFFF", "group": "Other"},
}

ALL_PARTY_CODES = list(PARTY_META.keys())
TREND_PARTIES = ("ref", "lab", "con", "lib", "grn", "coop", "snp", "plaid", "rb", "other")


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso_utc(dt=None):
    return (dt or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_output_fresh(path, max_days):
    if not os.path.exists(path):
        return False, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            existing = json.load(f)
        ts = existing.get("updated_utc")
        if not ts:
            return False, None
        dt = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        age_days = (utc_now() - dt).total_seconds() / 86400.0
        return age_days < max_days, age_days
    except Exception:
        return False, None


def parse_gbp(raw_val):
    if raw_val is None:
        return 0.0
    s = str(raw_val).strip()
    if not s:
        return 0.0
    neg = s.startswith("(") and s.endswith(")")
    if neg:
        s = s[1:-1]
    s = re.sub(r"[^0-9.-]", "", s)
    if not s or s in ("-", "."):
        return 0.0
    try:
        val = float(s)
        return -abs(val) if neg else val
    except ValueError:
        return 0.0


def parse_ec_date(raw_val):
    s = (raw_val or "").strip()
    if not s:
        return None
    m_uk = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m_uk:
        try:
            return datetime.date(int(m_uk.group(3)), int(m_uk.group(2)), int(m_uk.group(1)))
        except ValueError:
            return None
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        try:
            return datetime.date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    return None


def parse_bool(raw_val):
    return str(raw_val or "").strip().lower() in ("true", "1", "yes")


def parse_quarter_key(period_name):
    m = re.search(r"(?:Q|Quarter\s*)([1-4])\D+(20\d{2})", period_name or "", re.I)
    if m:
        return (int(m.group(2)), int(m.group(1)))
    return None


def shift_quarter(year, q, delta):
    idx = year * 4 + (q - 1) + delta
    return idx // 4, (idx % 4) + 1


def quarter_bounds(year, q):
    start_month = (q - 1) * 3 + 1
    start = datetime.date(year, start_month, 1)
    if q == 4:
        end = datetime.date(year, 12, 31)
    else:
        end = datetime.date(year, start_month + 3, 1) - datetime.timedelta(days=1)
    return start, end


def date_to_quarter(d):
    return (d.year, (d.month - 1) // 3 + 1)


def quarter_label(year, q):
    return f"Q{q} {year}"


def map_source_bucket(donor_status):
    s = (donor_status or "").strip().lower()
    if s == "individual":
        return "ind"
    if "company" in s or "limited liability partnership" in s:
        return "com"
    if "trade union" in s:
        return "uni"
    if "unincorporated association" in s:
        return "ua"
    return "oth"


def fetch_csv_page(start, rows_limit, from_iso, to_iso):
    params = {
        "start": str(start),
        "rows": str(rows_limit),
        "query": "",
        "sort": "AcceptedDate",
        "order": "desc",
        "et": "pp",
        "register": ["gb", "ni", "none"],
        "prePoll": "true",
        "postPoll": "true",
        "date": "Reported",
        "from": from_iso,
        "to": to_iso,
        "optCols": OPT_COLS,
    }
    url = f"{BASE_URL}?{urllib.parse.urlencode(params, doseq=True)}"
    last_err = None
    for ua in (BOT_UA, BROWSER_UA):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": ua,
                    "Accept": "text/csv,application/csv,text/plain,*/*",
                    "Accept-Encoding": "gzip",
                },
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                ce = (resp.headers.get("Content-Encoding") or "").lower()
                raw = resp.read()
            if "gzip" in ce or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            text = raw.decode("utf-8-sig", errors="replace")
            if text.lstrip().startswith("<"):
                last_err = "HTML response received instead of CSV"
                continue
            reader = csv.DictReader(io.StringIO(text))
            return list(reader)
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Electoral Commission CSV fetch failed at start={start}: {last_err}")


def fetch_all_rows():
    today_iso = utc_now().date().isoformat()
    all_rows = []
    seen_refs = set()
    t0 = time.monotonic()

    for page in range(MAX_PAGES):
        start = page * PAGE_SIZE
        batch = fetch_csv_page(start, PAGE_SIZE, "2024-07-01", today_iso)
        for r in batch:
            ref = (r.get("ECRef") or "").strip()
            if ref:
                if ref in seen_refs:
                    continue
                seen_refs.add(ref)
            all_rows.append(r)
        print(f"[FETCH] Page {page + 1}: start={start} got={len(batch)} unique_total={len(all_rows)}")
        if len(batch) < PAGE_SIZE:
            break

    print(f"[FETCH] Completed in {time.monotonic() - t0:.1f}s | total_unique_rows={len(all_rows)}")
    return all_rows


def parse_records(raw_rows):
    q_period_counts = collections.Counter()
    accepted_records = []
    excluded_actioned = 0
    excluded_no_date = 0

    for r in raw_rows:
        ent_type = (r.get("RegulatedEntityType") or "").strip().lower()
        if ent_type and ent_type != "political party":
            continue

        rp_key = parse_quarter_key(r.get("ReportingPeriodName"))
        if rp_key:
            q_period_counts[rp_key] += 1

        action = (r.get("DonationAction") or "").strip().lower()
        dtype = (r.get("DonationType") or "").strip()
        dtype_low = dtype.lower()
        dstatus = (r.get("DonorStatus") or "").strip()
        dstatus_low = dstatus.lower()

        if (
            any(t in action for t in ACTION_REJECT_TERMS)
            or any(t in dtype_low for t in ("impermissible", "unidentif"))
            or any(t in dstatus_low for t in ("impermissible", "unidentif"))
        ):
            excluded_actioned += 1
            continue

        acc_date = parse_ec_date(r.get("AcceptedDate"))
        val = parse_gbp(r.get("Value"))
        if not acc_date or val <= 0:
            excluded_no_date += 1
            continue

        ent_name = (r.get("RegulatedEntityName") or "").strip()
        p_code = STATUTORY_PARTY_MAP.get(ent_name.lower(), "other")
        is_public = ("public fund" in dtype_low) or ("public fund" in dstatus_low)
        is_non_cash = ("non cash" in dtype_low) or ("visit" in dtype_low)

        donor_name = (r.get("DonorName") or "").strip() or "Unnamed Donor"
        donor_id = (r.get("DonorId") or "").strip()
        if not donor_id:
            donor_id = "name:" + re.sub(r"\s+", " ", donor_name.lower())

        unit_raw = (r.get("AccountingUnitName") or "").strip()
        is_local = bool(unit_raw and unit_raw.lower() != "central party")

        accepted_records.append(
            {
                "ref": (r.get("ECRef") or "").strip(),
                "p": p_code,
                "ent": ent_name,
                "val": val,
                "date": acc_date,
                "date_iso": acc_date.isoformat(),
                "q": date_to_quarter(acc_date),
                "is_public": is_public,
                "src": "pub" if is_public else map_source_bucket(dstatus),
                "is_non_cash": is_non_cash,
                "dtype": dtype or "Cash",
                "nature": (r.get("NatureOfDonation") or "").strip(),
                "donor": donor_name,
                "donor_id": donor_id,
                "dstatus": dstatus or "Other",
                "spon": parse_bool(r.get("IsSponsorship")),
                "beq": parse_bool(r.get("IsBequest")),
                "irish": parse_bool(r.get("IsIrishSource")),
                "local": is_local,
                "reg": "NI" if "northern ireland" in (r.get("RegisterName") or "").lower() else "GB",
            }
        )

    if not q_period_counts:
        raise RuntimeError("No quarterly ReportingPeriodName detected in Electoral Commission CSV.")

    # Pick latest published quarterly filing period with substantive party filings (>= 50 rows)
    substantive_qs = [k for k, cnt in q_period_counts.items() if cnt >= 50]
    latest_q = max(substantive_qs) if substantive_qs else max(q_period_counts.keys())
    print(
        f"[PARSE] Accepted={len(accepted_records)} | Excluded actioned/impermissible={excluded_actioned} "
        f"| Excluded blank-date/zero={excluded_no_date} | Latest published quarter={quarter_label(*latest_q)}"
    )
    return accepted_records, latest_q


def build_window_summary(records, start_date, end_date, label, annual_cap_mode):
    """
    annual_cap_mode:
      - 'window': window is <= 12 months, so each DonorId is aggregated once across the window
      - 'per_year': multi-year window, so each DonorId is aggregated per calendar year
    """
    w_rows = [rec for rec in records if start_date <= rec["date"] <= end_date]

    parties_out = {}
    uk_priv_total = 0.0
    uk_pub_total = 0.0
    uk_non_cash_total = 0.0
    uk_100k_total = 0.0
    uk_1m_total = 0.0
    uk_sources = collections.Counter()

    # Pre-group by party
    by_party = collections.defaultdict(list)
    for rec in w_rows:
        by_party[rec["p"]].append(rec)

    for code in ALL_PARTY_CODES:
        prows = by_party.get(code, [])
        priv = 0.0
        pub = 0.0
        non_cash = 0.0
        spon_val = 0.0
        beq_val = 0.0
        central_priv = 0.0
        local_priv = 0.0
        priv_cnt = 0
        pub_cnt = 0
        sources = {"ind": 0.0, "com": 0.0, "uni": 0.0, "ua": 0.0, "oth": 0.0}

        # Aggregate private donations by donor (for top donors & concentration)
        donor_totals = {}
        # Aggregate private donations for Cap Simulator (grouped by donor_id or donor_id+year)
        cap_non_union_map = collections.defaultdict(float)
        cap_union_map = collections.defaultdict(float)

        for rec in prows:
            v = rec["val"]
            if rec["is_public"]:
                pub += v
                pub_cnt += 1
                continue

            priv += v
            priv_cnt += 1
            sources[rec["src"]] = sources.get(rec["src"], 0.0) + v
            if rec["is_non_cash"]:
                non_cash += v
            if rec["spon"]:
                spon_val += v
            if rec["beq"]:
                beq_val += v
            if rec["local"]:
                local_priv += v
            else:
                central_priv += v

            # Donor summary across this window
            dk = rec["donor_id"]
            if dk not in donor_totals:
                donor_totals[dk] = {
                    "name": rec["donor"],
                    "status": rec["dstatus"],
                    "src": rec["src"],
                    "total": 0.0,
                    "count": 0,
                    "ref": rec["ref"],
                    "latest": rec["date_iso"],
                }
            dt = donor_totals[dk]
            dt["total"] += v
            dt["count"] += 1
            if rec["date_iso"] > dt["latest"]:
                dt["latest"] = rec["date_iso"]
                dt["ref"] = rec["ref"]

            # Cap Simulator bucket key
            cap_key = (dk, rec["date"].year) if annual_cap_mode == "per_year" else dk
            if rec["src"] == "uni":
                cap_union_map[cap_key] += v
            else:
                cap_non_union_map[cap_key] += v

        # Concentration metrics based on cap buckets (annualised on multi-year, window total on <=12m)
        all_bucket_vals = list(cap_non_union_map.values()) + list(cap_union_map.values())
        mega_100k = sum(v for v in all_bucket_vals if v >= 100000.0)
        mega_1m = sum(v for v in all_bucket_vals if v >= 1000000.0)

        # Compact Cap Simulator representation (exact for any cap >= £10,000)
        nu_over = sorted((int(round(v)) for v in cap_non_union_map.values() if v > CAP_MIN_THRESHOLD), reverse=True)
        nu_base = int(round(sum(v for v in cap_non_union_map.values() if v <= CAP_MIN_THRESHOLD)))
        u_over = sorted((int(round(v)) for v in cap_union_map.values() if v > CAP_MIN_THRESHOLD), reverse=True)
        u_base = int(round(sum(v for v in cap_union_map.values() if v <= CAP_MIN_THRESHOLD)))

        # Top 5 private donors for this party in this window
        top_donors = []
        for dt in sorted(donor_totals.values(), key=lambda x: x["total"], reverse=True)[:5]:
            top_donors.append(
                {
                    "n": dt["name"],
                    "s": dt["status"],
                    "v": round(dt["total"], 2),
                    "c": dt["count"],
                    "r": dt["ref"],
                }
            )

        parties_out[code] = {
            "priv": round(priv, 2),
            "pub": round(pub, 2),
            "comb": round(priv + pub, 2),
            "non_cash": round(non_cash, 2),
            "spon": round(spon_val, 2),
            "beq": round(beq_val, 2),
            "central_priv": round(central_priv, 2),
            "local_priv": round(local_priv, 2),
            "priv_n": priv_cnt,
            "pub_n": pub_cnt,
            "donors_n": len(donor_totals),
            "pct_100k": round((mega_100k / priv) * 100, 1) if priv > 0 else 0.0,
            "pct_1m": round((mega_1m / priv) * 100, 1) if priv > 0 else 0.0,
            "src": {k: round(v, 2) for k, v in sources.items()},
            "cap": {
                "nu_base": nu_base,
                "nu_over": nu_over,
                "u_base": u_base,
                "u_over": u_over,
            },
            "top_donors": top_donors,
        }

        uk_priv_total += priv
        uk_pub_total += pub
        uk_non_cash_total += non_cash
        uk_100k_total += mega_100k
        uk_1m_total += mega_1m
        for sk, sv in sources.items():
            uk_sources[sk] += sv

    return {
        "label": label,
        "from": start_date.isoformat(),
        "to": end_date.isoformat(),
        "cap_mode": annual_cap_mode,
        "totals": {
            "priv": round(uk_priv_total, 2),
            "pub": round(uk_pub_total, 2),
            "comb": round(uk_priv_total + uk_pub_total, 2),
            "non_cash": round(uk_non_cash_total, 2),
            "pct_100k": round((uk_100k_total / uk_priv_total) * 100, 1) if uk_priv_total > 0 else 0.0,
            "pct_1m": round((uk_1m_total / uk_priv_total) * 100, 1) if uk_priv_total > 0 else 0.0,
            "rows": len(w_rows),
            "src": {k: round(uk_sources.get(k, 0.0), 2) for k in ("ind", "com", "uni", "ua", "oth")},
        },
        "parties": parties_out,
    }


def build_quarterly_trends(records, latest_q):
    # Track from Q3 2024 (first full post-GE2024 quarter) through latest_q, max 12 quarters
    q_list = []
    cur = latest_q
    while cur >= (2024, 3) and len(q_list) < 12:
        q_list.append(cur)
        cur = shift_quarter(cur[0], cur[1], -1)
    q_list.reverse()

    out = []
    for y, q in q_list:
        qs, qe = quarter_bounds(y, q)
        p_priv = collections.defaultdict(float)
        tot_priv = 0.0
        tot_pub = 0.0
        for rec in records:
            if qs <= rec["date"] <= qe:
                if rec["is_public"]:
                    tot_pub += rec["val"]
                else:
                    tot_priv += rec["val"]
                    pk = rec["p"] if rec["p"] in TREND_PARTIES else "other"
                    p_priv[pk] += rec["val"]
        out.append(
            {
                "q": quarter_label(y, q),
                "priv": round(tot_priv, 2),
                "pub": round(tot_pub, 2),
                "p": {pk: round(p_priv.get(pk, 0.0), 2) for pk in TREND_PARTIES},
            }
        )
    return out


def build_searchable_register(records, m12_start, q_end):
    """
    Build a compact (~180-200 row) verbatim register list for client-side search & filtering:
      - Top 120 largest accepted private donations in Last 12 Months
      - Ensure at least top 5 private donations for every tracked party in since_ge24
      - Top 40 largest private donations across since_ge24 not already included
    Zero postcodes stored.
    """
    post_ge_priv = [
        rec for rec in records
        if not rec["is_public"] and GE2024_POST_START <= rec["date"] <= q_end
    ]
    m12_priv = [rec for rec in post_ge_priv if rec["date"] >= m12_start]

    selected = {}

    def add_rec(rec):
        key = rec["ref"] or f"{rec['p']}|{rec['donor_id']}|{rec['date_iso']}|{rec['val']}"
        if key not in selected:
            selected[key] = rec

    for rec in sorted(m12_priv, key=lambda r: (r["val"], r["date_iso"]), reverse=True)[:120]:
        add_rec(rec)

    by_party = collections.defaultdict(list)
    for rec in post_ge_priv:
        by_party[rec["p"]].append(rec)

    for code in ALL_PARTY_CODES:
        if code == "other":
            continue
        for rec in sorted(by_party.get(code, []), key=lambda r: (r["val"], r["date_iso"]), reverse=True)[:5]:
            add_rec(rec)

    for rec in sorted(post_ge_priv, key=lambda r: (r["val"], r["date_iso"]), reverse=True)[:40]:
        add_rec(rec)

    rows = sorted(selected.values(), key=lambda r: (r["val"], r["date_iso"]), reverse=True)[:200]
    return [
        {
            "r": rec["ref"],
            "p": rec["p"],
            "d": rec["donor"],
            "s": rec["dstatus"],
            "v": round(rec["val"], 2),
            "dt": rec["date_iso"],
            "q": quarter_label(*rec["q"]),
            "t": "Non-Cash" if rec["is_non_cash"] else "Cash",
            "nat": rec["nature"],
            "sp": rec["spon"],
            "bq": rec["beq"],
            "ir": rec["irish"],
            "loc": rec["local"],
        }
        for rec in rows
    ]


def simulate_cap_preview(party_obj, cap_val, include_unions=True):
    c = party_obj["cap"]
    nu = c["nu_base"] + sum(min(x, cap_val) for x in c["nu_over"])
    if include_unions:
        u = c["u_base"] + sum(min(x, cap_val) for x in c["u_over"])
    else:
        u = c["u_base"] + sum(c["u_over"])
    return nu + u


def main():
    force = ("--force" in sys.argv) or (os.environ.get("FORCE_DONATIONS_REFRESH") == "1")
    if not force:
        fresh, age_days = is_output_fresh(OUTPUT_PATH, FRESHNESS_DAYS)
        if fresh:
            print(f"[SKIP] {OUTPUT_PATH} is {age_days:.2f} days old (< {FRESHNESS_DAYS:.0f}d). Nothing to fetch.")
            return

    raw_rows = fetch_all_rows()
    if len(raw_rows) < 1000:
        raise RuntimeError(f"Suspiciously small CSV payload ({len(raw_rows)} rows). Aborting overwrite.")

    records, latest_q = parse_records(raw_rows)
    if len(records) < 1000:
        raise RuntimeError(f"Too few accepted donation records ({len(records)}). Aborting overwrite.")

    q_start, q_end = quarter_bounds(*latest_q)
    m12_q_start = shift_quarter(latest_q[0], latest_q[1], -3)
    m12_start, _ = quarter_bounds(*m12_q_start)

    latest_q_lbl = quarter_label(*latest_q)
    m12_lbl = f"Last 12 Months ({quarter_label(*m12_q_start)}–{latest_q_lbl})"
    ge24_lbl = f"Since 2024 Election (Jul 2024–{latest_q_lbl})"

    win_latest = build_window_summary(records, q_start, q_end, latest_q_lbl, "window")
    win_12m = build_window_summary(records, m12_start, q_end, m12_lbl, "window")
    win_ge24 = build_window_summary(records, GE2024_POST_START, q_end, ge24_lbl, "per_year")

    trends = build_quarterly_trends(records, latest_q)
    register = build_searchable_register(records, m12_start, q_end)

    payload = {
        "schema_version": "1.0",
        "updated_utc": iso_utc(),
        "source": {
            "name": "Electoral Commission Political Finance Register",
            "url": "https://search.electoralcommission.org.uk/",
            "licence": "Open Government Licence v3.0",
            "latest_quarter": latest_q_lbl,
            "latest_quarter_end": q_end.isoformat(),
            "accepted_rows_parsed": len(records),
        },
        "parties_meta": PARTY_META,
        "windows": {
            "latest_q": win_latest,
            "last_12m": win_12m,
            "since_ge24": win_ge24,
        },
        "quarterly_trends": trends,
        "register": register,
    }

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)
        f.write("\n")

    size_kb = os.path.getsize(OUTPUT_PATH) / 1024.0
    print(f"\n[SMOKE] Latest Quarter ({latest_q_lbl}): priv=£{win_latest['totals']['priv']:,.2f} | pub=£{win_latest['totals']['pub']:,.2f} | >=100k={win_latest['totals']['pct_100k']}% | >=1m={win_latest['totals']['pct_1m']}%")
    print(f"[SMOKE] Last 12 Months ({m12_lbl}): priv=£{win_12m['totals']['priv']:,.2f} | pub=£{win_12m['totals']['pub']:,.2f} | >=100k={win_12m['totals']['pct_100k']}% | >=1m={win_12m['totals']['pct_1m']}%")
    print(f"[SMOKE] Since 2024 Election: priv=£{win_ge24['totals']['priv']:,.2f} | pub=£{win_ge24['totals']['pub']:,.2f}")

    print("\n--- LAST 12 MONTHS TOP PARTIES + £50K CAP SIMULATOR PREVIEW ---")
    for code in ("ref", "lab", "con", "lib", "coop", "grn", "snp", "plaid", "rb"):
        po = win_12m["parties"][code]
        cap_all = simulate_cap_preview(po, 50000, include_unions=True)
        cap_ex_u = simulate_cap_preview(po, 50000, include_unions=False)
        print(
            f"[12M] {PARTY_META[code]['name']:18s} | priv=£{po['priv']:>13,.2f} | pub=£{po['pub']:>10,.2f} | "
            f"100k+={po['pct_100k']:5.1f}% | £50k(all)=£{cap_all:>10,} | £50k(ex-union)=£{cap_ex_u:>10,}"
        )

    print(f"\n[OK] Wrote {OUTPUT_PATH} ({size_kb:.1f} KB) | trends={len(trends)} quarters | register={len(register)} rows")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[FATAL] {exc}", file=sys.stderr)
        sys.exit(1)
