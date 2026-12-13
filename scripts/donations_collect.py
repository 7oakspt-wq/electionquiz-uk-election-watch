#!/usr/bin/env python3
"""
Election Quiz UK — Electoral Commission Donations CSV Diagnostic Probe (v0.2)

Read-only test collector (Python 3.11 stdlib only, zero external packages).
Logs aggregate counts and column metadata only (no individual donor names or postcodes).
Verifies:
  1. Direct reachability of search.electoralcommission.org.uk/api/csv/Donations from GitHub Actions
  2. Exact CSV headers (with optCols requested + clean fallback), DonorId coverage, and enum values
  3. Exact statutory RegulatedEntityName spellings & Central vs Accounting Unit split
  4. Chronologically matched Q3 2026 reconciliation (by ReportingPeriodName + AcceptedDate fallback)
"""

import collections
import csv
import datetime
import gzip
import io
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

OPT_COLS = [
    "Register",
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

TODAY_ISO = datetime.date.today().isoformat()
BASE_PP_PARAMS = {
    "start": "0",
    "rows": "25000",
    "query": "",
    "sort": "AcceptedDate",
    "order": "desc",
    "et": "pp",
    "register": ["gb", "ni", "none"],
    "prePoll": "true",
    "postPoll": "true",
    "date": "Reported",
    "from": "2024-07-01",
    "to": TODAY_ISO,
}

QUERY_ATTEMPTS = [
    ("full_pp_optcols", {**BASE_PP_PARAMS, "optCols": OPT_COLS}),
    ("full_pp_default_cols", dict(BASE_PP_PARAMS)),
    (
        "minimal_pp_5000",
        {
            "start": "0",
            "rows": "5000",
            "sort": "AcceptedDate",
            "order": "desc",
            "et": "pp",
        },
    ),
    ("bare_1000", {"start": "0", "rows": "1000"}),
]

ACTION_REJECT_TERMS = ("return", "forfeit", "reject", "impermissible", "unidentified")

TARGET_PATTERNS = (
    "labour",
    "conservative",
    "reform",
    "liberal democrat",
    "green",
    "scottish national",
    "snp",
    "plaid",
    "restore",
    "co-operative",
    "sinn",
    "democratic unionist",
    "d.u.p",
    "alliance",
    "social democratic and labour",
    "sdlp",
    "ulster unionist",
    "traditional unionist",
    "tuv",
)


def parse_gbp(raw_val):
    if raw_val is None:
        return 0.0
    s = str(raw_val).strip()
    if not s:
        return 0.0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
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
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        try:
            return datetime.date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    m_uk = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m_uk:
        try:
            return datetime.date(int(m_uk.group(3)), int(m_uk.group(2)), int(m_uk.group(1)))
        except ValueError:
            return None
    return None


def parse_quarter_key(period_name):
    m = re.search(r"(?:Q|Quarter\s*)([1-4])\D+(20\d{2})", period_name or "", re.I)
    if m:
        return (int(m.group(2)), int(m.group(1)))
    return None


def fetch_csv_text(params, user_agent, timeout=90):
    url = f"{BASE_URL}?{urllib.parse.urlencode(params, doseq=True)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "text/csv,application/csv,text/plain,*/*",
            "Accept-Encoding": "gzip",
        },
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = resp.status
        ct = resp.headers.get("Content-Type", "")
        ce = (resp.headers.get("Content-Encoding") or "").lower()
        raw = resp.read()
    elapsed = time.monotonic() - t0
    if "gzip" in ce or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8-sig", errors="replace")
    return status, ct, len(raw), elapsed, text


def probe_fetch():
    last_err = None
    for label, params in QUERY_ATTEMPTS:
        req_limit = int(params.get("rows", "0") or 0)
        for ua_label, ua in (("bot_ua", BOT_UA), ("browser_ua", BROWSER_UA)):
            try:
                status, ct, nbytes, elapsed, text = fetch_csv_text(params, ua)
                snippet = text.lstrip()[:160].replace("\n", " ")
                if text.lstrip().startswith("<"):
                    print(
                        f"[TRY:{label}/{ua_label}] HTTP {status} ct={ct!r} "
                        f"returned HTML instead of CSV: {snippet!r}"
                    )
                    last_err = f"HTML response on {label}/{ua_label}"
                    continue
                reader = csv.DictReader(io.StringIO(text))
                headers = reader.fieldnames or []
                rows = list(reader)
                print(
                    f"[TRY:{label}/{ua_label}] HTTP {status} | {nbytes/1024:.1f} KB "
                    f"in {elapsed:.1f}s | cols={len(headers)} | rows={len(rows)}"
                )
                if len(headers) >= 5 and len(rows) > 0:
                    if req_limit and len(rows) >= req_limit:
                        print(f"[WARN] Returned rows ({len(rows)}) hit requested limit ({req_limit}) — pagination needed!")
                    return label, ua_label, headers, rows
                last_err = f"Too few cols/rows on {label}/{ua_label} (cols={len(headers)}, rows={len(rows)})"
            except urllib.error.HTTPError as e:
                body_preview = ""
                try:
                    body_preview = e.read(160).decode("utf-8", errors="replace").replace("\n", " ")
                except Exception:
                    pass
                print(f"[TRY:{label}/{ua_label}] HTTPError {e.code}: {e.reason} | {body_preview!r}")
                last_err = f"HTTPError {e.code} on {label}/{ua_label}"
                if e.code not in (403, 406, 429):
                    break
            except Exception as e:
                print(f"[TRY:{label}/{ua_label}] Error: {type(e).__name__}: {e}")
                last_err = f"{type(e).__name__}: {e}"
                break
    raise RuntimeError(f"All Electoral Commission CSV fetch attempts failed. Last error: {last_err}")


def classify_row(row):
    action = (row.get("DonationAction") or "").strip().lower()
    dtype = (row.get("DonationType") or "").strip().lower()
    dstatus = (row.get("DonorStatus") or "").strip().lower()

    if any(t in action for t in ACTION_REJECT_TERMS) or "impermissible" in dtype or "unidentified" in dtype:
        return "actioned"
    if "public fund" in dtype or "public fund" in dstatus:
        return "public"
    return "private"


def print_reconciliation(title, subset_rows):
    by_ent = collections.defaultdict(lambda: {"rows": 0, "private": 0.0, "public": 0.0, "actioned": 0.0})
    for r in subset_rows:
        ent = (r.get("RegulatedEntityName") or "<blank>").strip()
        val = parse_gbp(r.get("Value"))
        bucket = classify_row(r)
        by_ent[ent]["rows"] += 1
        by_ent[ent][bucket] += val

    print(f"\n--- RECONCILIATION: {title} (TOP 20 BY PRIVATE + PUBLIC) ---")
    for ent, st in sorted(by_ent.items(), key=lambda kv: kv[1]["private"] + kv[1]["public"], reverse=True)[:20]:
        print(
            f"[Q_CHECK] {ent:44s} | rows={st['rows']:3d} | "
            f"priv=£{st['private']:>13,.2f} | pub=£{st['public']:>11,.2f} | act=£{st['actioned']:>10,.2f}"
        )
    all_priv = sum(st["private"] for st in by_ent.values())
    all_pub = sum(st["public"] for st in by_ent.values())
    all_act = sum(st["actioned"] for st in by_ent.values())
    print(
        f"[Q_TOTAL] {title} ALL ENTITIES ({len(by_ent)}): "
        f"priv=£{all_priv:,.2f} | pub=£{all_pub:,.2f} | combined=£{all_priv + all_pub:,.2f} | act=£{all_act:,.2f}"
    )


def main():
    label, ua_label, headers, rows = probe_fetch()
    print(f"\n[OK] Active feed: {label} ({ua_label}) | Total rows: {len(rows)}")
    print(f"[COLUMNS] ({len(headers)}): {', '.join(headers)}")

    # 1. Enum distributions
    enum_cols = (
        "RegulatedEntityType",
        "RegulatedDoneeType",
        "DonationType",
        "NatureOfDonation",
        "DonorStatus",
        "DonationAction",
        "IsSponsorship",
        "IsBequest",
        "IsAggregation",
        "IsIrishSource",
        "RegisterName",
        "Register",
    )
    print("\n--- ENUM DISTRIBUTIONS ---")
    for col in enum_cols:
        if col not in headers:
            print(f"[ENUM] {col}: <MISSING COLUMN>")
            continue
        cnt = collections.Counter((r.get(col) or "<blank>").strip() or "<blank>" for r in rows)
        top_str = ", ".join(f"{k}={v}" for k, v in cnt.most_common(12))
        print(f"[ENUM] {col}: {top_str}")

    # 2. Central Party vs Accounting Units & DonorId coverage
    if "AccountingUnitName" in headers:
        central_n = sum(1 for r in rows if (r.get("AccountingUnitName") or "").strip().lower() in ("", "central party"))
        print(f"\n[ACCOUNTING_UNITS] Central/Blank={central_n} | Local Units={len(rows) - central_n}")
    if "DonorId" in headers:
        has_id = sum(1 for r in rows if (r.get("DonorId") or "").strip())
        uniq_ids = len({(r.get("DonorId") or "").strip() for r in rows if (r.get("DonorId") or "").strip()})
        print(f"[DONOR_ID] Populated: {has_id}/{len(rows)} ({(has_id/len(rows))*100:.1f}%) | Unique IDs: {uniq_ids}")
    else:
        print("[DONOR_ID] <MISSING COLUMN>")

    # 3. Date format samples & min/max AcceptedDate
    sample_dates = {
        c: next(((r.get(c) or "").strip() for r in rows if (r.get(c) or "").strip()), "<none>")
        for c in ("AcceptedDate", "ReceivedDate", "ReportedDate")
        if c in headers
    }
    parsed_acc = [d for d in (parse_ec_date(r.get("AcceptedDate")) for r in rows) if d]
    acc_range = f"{min(parsed_acc)} to {max(parsed_acc)}" if parsed_acc else "<none>"
    print(f"[DATE_SAMPLES] {sample_dates} | AcceptedDate range: {acc_range}")

    # 4. Reporting periods summary
    period_stats = collections.defaultdict(lambda: {"rows": 0, "private": 0.0, "public": 0.0, "actioned": 0.0})
    for r in rows:
        rp = (r.get("ReportingPeriodName") or "<blank>").strip() or "<blank>"
        val = parse_gbp(r.get("Value"))
        bucket = classify_row(r)
        period_stats[rp]["rows"] += 1
        period_stats[rp][bucket] += val

    print("\n--- REPORTING PERIODS (TOP 12 BY ROW COUNT) ---")
    for rp, st in sorted(period_stats.items(), key=lambda kv: kv[1]["rows"], reverse=True)[:12]:
        print(
            f"[PERIOD] {rp:26s} | rows={st['rows']:4d} | "
            f"private=£{st['private']:>13,.2f} | public=£{st['public']:>11,.2f} | actioned=£{st['actioned']:>10,.2f}"
        )

    # 5. Reconcile Q3 2026 by ReportingPeriodName (chronologically sorted), plus AcceptedDate fallback
    q_map = {rp: parse_quarter_key(rp) for rp in period_stats if parse_quarter_key(rp)}
    target_period = next((rp for rp, key in q_map.items() if key == (2026, 3)), None)
    if not target_period and q_map:
        target_period = max(q_map.items(), key=lambda kv: kv[1])[0]

    if target_period:
        period_rows = [r for r in rows if (r.get("ReportingPeriodName") or "").strip() == target_period]
        print_reconciliation(f"ReportingPeriodName='{target_period}'", period_rows)

    q3_acc_rows = [
        r for r in rows
        if (d := parse_ec_date(r.get("AcceptedDate"))) and datetime.date(2026, 7, 1) <= d <= datetime.date(2026, 9, 30)
    ]
    if q3_acc_rows:
        print_reconciliation("AcceptedDate 2026-07-01..2026-09-30", q3_acc_rows)

    # 6. Exact statutory spellings for all UK & devolved parties
    ent_totals = collections.defaultdict(lambda: {"rows": 0, "private": 0.0, "public": 0.0})
    for r in rows:
        ent = (r.get("RegulatedEntityName") or "<blank>").strip()
        val = parse_gbp(r.get("Value"))
        bucket = classify_row(r)
        ent_totals[ent]["rows"] += 1
        if bucket in ("private", "public"):
            ent_totals[ent][bucket] += val

    print("\n--- EXACT STATUTORY PARTY SPELLINGS (ALL FETCHED ROWS) ---")
    for ent, st in sorted(ent_totals.items(), key=lambda kv: kv[1]["private"] + kv[1]["public"], reverse=True):
        low = ent.lower()
        if any(pat in low for pat in TARGET_PATTERNS):
            print(
                f"[PARTY] {ent:48s} | rows={st['rows']:4d} | "
                f"priv=£{st['private']:>13,.2f} | pub=£{st['public']:>12,.2f}"
            )

    print("\n[PROBE COMPLETE]")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[FATAL] {exc}", file=sys.stderr)
        sys.exit(1)
