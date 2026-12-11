#!/usr/bin/env python3
"""
Election Quiz UK - Check My MP & Local Seat Forecast Collector (v1.0)
Builds 3 compact JSON feeds from official UK Parliament APIs + local GE2024 CSV:
  1. data/mp_seats_index.json     (650 seats, live MPs, rebellions, 8 key votes, local petitions)
  2. data/mp_interests_latest.json (lazy-loaded Register of Financial Interests, no £ summing)
  3. data/mp_summary_ssr.json     (tiny ~12 KB Watchlist for fast WordPress SSR & Googlebot)
Plus incremental vote cache: data/divisions_cache.json
Standard library only. Zero-overwrite safety guards on every external feed.
"""

import csv
import json
import math
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT_DIR, "data")

CSV_CANDIDATES = [
    os.path.join(DATA_DIR, "HoC-GE2024-results-by-constituency.csv"),
    os.path.join(ROOT_DIR, "HoC-GE2024-results-by-constituency.csv"),
]
SEATS_LATEST_PATH = os.path.join(DATA_DIR, "seats_latest.json")
INDEX_OUT_PATH = os.path.join(DATA_DIR, "mp_seats_index.json")
INTERESTS_OUT_PATH = os.path.join(DATA_DIR, "mp_interests_latest.json")
SUMMARY_OUT_PATH = os.path.join(DATA_DIR, "mp_summary_ssr.json")
DIVISIONS_CACHE_PATH = os.path.join(DATA_DIR, "divisions_cache.json")

USER_AGENT = "ElectionQuizUK-WatchBot/1.0 (https://electionquiz.co.uk; info@electionquiz.co.uk)"

GB_PARTIES = ["lab", "con", "ref", "ld", "grn", "snp", "pc", "oth"]
NAMED_GB = ["lab", "con", "ref", "ld", "grn", "snp", "pc"]

PROCEDURAL_RE = re.compile(
    r"(programme|deferred division|closure|business of the house|allocation of time|"
    r"sittings of the house|adjournment|ways and means|money resolution|carry-over|"
    r"suspension of|sit in private|business motion|order of business|select committee)",
    re.IGNORECASE,
)

MAJOR_STAGE_RE = re.compile(
    r"(second reading|third reading|opposition day|budget|finance|king.?s speech|"
    r"amendment|new clause|welfare|immigration|border|nhs|health|planning|housing|"
    r"renters|employment|crime|policing|energy|climate|defence|education|pension|"
    r"winter fuel|assisted dying|national insurance|tax|rail|water)",
    re.IGNORECASE,
)

BIG_BEAST_TITLE_RE = re.compile(
    r"(prime minister|chancellor of the exchequer|secretary of state|"
    r"leader of the opposition|shadow chancellor|shadow secretary|"
    r"leader of the house|attorney general|chief secretary|minister for the cabinet office)",
    re.IGNORECASE,
)


def now_utc_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json_safe(path, default=None):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {} if default is None else default


def write_json_atomic(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def fetch_json(url, timeout=20, retries=3):
    last_err = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (400, 404):
                raise
            time.sleep(0.8 * (attempt + 1))
        except Exception as e:
            last_err = e
            time.sleep(0.8 * (attempt + 1))
    raise last_err


def norm_key(text):
    if not text:
        return ""
    s = unicodedata.normalize("NFKD", str(text))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("&", " and ").lower()
    return re.sub(r"[^a-z0-9]+", "", s)


def slugify(text):
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("&", " and ").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def parse_int(val):
    if val is None:
        return 0
    s = str(val).replace(",", "").strip()
    if not s:
        return 0
    try:
        return int(float(s))
    except Exception:
        return 0


def map_party_code(raw_name, raw_abbr=""):
    s = f"{raw_abbr} {raw_name}".lower().strip()
    if "speaker" in s:
        return "spk"
    if "labour" in s or raw_abbr.lower() == "lab":
        return "lab"
    if "conservative" in s or raw_abbr.lower() == "con":
        return "con"
    if "reform" in s or raw_abbr.lower() in ("ruk", "ref"):
        return "ref"
    if "liberal democrat" in s or raw_abbr.lower() in ("ld", "lib dem"):
        return "ld"
    if "green" in s or raw_abbr.lower() == "grn":
        return "grn"
    if "scottish national" in s or raw_abbr.lower() == "snp":
        return "snp"
    if "plaid cymru" in s or raw_abbr.lower() == "pc":
        return "pc"
    if "sinn" in s or raw_abbr.lower() == "sf":
        return "sf"
    if "democratic unionist" in s or raw_abbr.lower() == "dup":
        return "dup"
    if "social democratic & labour" in s or "social democratic and labour" in s or raw_abbr.lower() == "sdlp":
        return "sdlp"
    if "ulster unionist" in s or raw_abbr.lower() == "uup":
        return "uup"
    if "alliance" in s or raw_abbr.lower() == "apni":
        return "apni"
    if "traditional unionist" in s or raw_abbr.lower() == "tuv":
        return "tuv"
    if "independent" in s or raw_abbr.lower() == "ind":
        return "ind"
    return "oth"


def load_ge2024_csv():
    csv_path = next((p for p in CSV_CANDIDATES if os.path.exists(p)), None)
    if not csv_path:
        raise FileNotFoundError(
            "Missing data/HoC-GE2024-results-by-constituency.csv in repository."
        )

    seats = []
    regions_map = {}
    regions = []
    country_map = {"England": 0, "Scotland": 1, "Wales": 2, "Northern Ireland": 3}
    country_totals = {
        "england": {p: 0 for p in GB_PARTIES},
        "scotland": {p: 0 for p in GB_PARTIES},
        "wales": {p: 0 for p in GB_PARTIES},
    }
    country_valid = {"england": 0, "scotland": 0, "wales": 0}

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ons = (row.get("ONS ID") or "").strip()
            name = (row.get("Constituency name") or "").strip()
            reg_name = (row.get("Region name") or "").strip()
            ctry_name = (row.get("Country name") or "").strip()
            if not ons or not name:
                continue

            if reg_name not in regions_map:
                regions_map[reg_name] = len(regions)
                regions.append(reg_name)
            reg_idx = regions_map[reg_name]
            ctry_idx = country_map.get(ctry_name, 0)

            electorate = parse_int(row.get("Electorate"))
            valid = parse_int(row.get("Valid votes"))
            majority = parse_int(row.get("Majority"))
            non_voters = max(0, electorate - valid)
            first_raw = (row.get("First party") or "").strip()
            w24 = map_party_code(first_raw, first_raw)

            all_oth = parse_int(row.get("All other candidates"))
            oth_win = parse_int(row.get("Of which other winner"))

            if ctry_idx == 3:
                # Northern Ireland seat
                ni_votes = {}
                for col, code in [
                    ("SF", "sf"),
                    ("DUP", "dup"),
                    ("SDLP", "sdlp"),
                    ("UUP", "uup"),
                    ("APNI", "apni"),
                ]:
                    val = parse_int(row.get(col))
                    if val > 0:
                        ni_votes[code] = val

                rem_oth = all_oth
                if w24 in ("tuv", "ind") and oth_win > 0:
                    ni_votes[w24] = oth_win
                    rem_oth = max(0, all_oth - oth_win)
                if rem_oth > 0:
                    ni_votes["oth"] = rem_oth

                seats.append(
                    {
                        "o": ons,
                        "s": slugify(name),
                        "n": name,
                        "r": reg_idx,
                        "c": 3,
                        "el": electorate,
                        "vv": valid,
                        "nv": non_voters,
                        "mj": majority,
                        "w24": w24,
                        "f": 3,
                        "v": ni_votes,
                    }
                )
            else:
                lab = parse_int(row.get("Lab"))
                con = parse_int(row.get("Con"))
                ref = parse_int(row.get("RUK"))
                ld = parse_int(row.get("LD"))
                grn = parse_int(row.get("Green"))
                snp = parse_int(row.get("SNP"))
                pc = parse_int(row.get("PC"))

                flags = 0
                ind_win = 0
                oth_clean = all_oth
                if w24 == "spk":
                    flags = 1
                elif w24 == "ind" and oth_win > 0:
                    flags = 2
                    ind_win = oth_win
                    oth_clean = max(0, all_oth - oth_win)

                ck = ["england", "scotland", "wales"][ctry_idx]
                country_valid[ck] += valid
                country_totals[ck]["lab"] += lab
                country_totals[ck]["con"] += con
                country_totals[ck]["ref"] += ref
                country_totals[ck]["ld"] += ld
                country_totals[ck]["grn"] += grn
                country_totals[ck]["snp"] += snp
                country_totals[ck]["pc"] += pc
                country_totals[ck]["oth"] += all_oth

                seats.append(
                    {
                        "o": ons,
                        "s": slugify(name),
                        "n": name,
                        "r": reg_idx,
                        "c": ctry_idx,
                        "el": electorate,
                        "vv": valid,
                        "nv": non_voters,
                        "mj": majority,
                        "w24": w24,
                        "f": flags,
                        "v": [lab, con, ref, ld, grn, snp, pc, oth_clean, ind_win],
                    }
                )

    base_by_country = {}
    for ck in ("england", "scotland", "wales"):
        tot = max(1, country_valid[ck])
        base_by_country[ck] = {
            p: round((country_totals[ck][p] / tot) * 100.0, 4) for p in GB_PARTIES
        }

    print(f"[CSV] Loaded {len(seats)} UK constituencies across {len(regions)} regions.")
    if len(seats) != 650:
        raise RuntimeError(f"Expected 650 seats in CSV, found {len(seats)}")
    return seats, regions, base_by_country


def fetch_current_mps():
    base_url = "https://members-api.parliament.uk/api/Members/Search?House=1&IsCurrentMember=true&take=20&skip="
    first = fetch_json(base_url + "0")
    total = int(first.get("totalResults") or 0)
    items = list(first.get("items") or [])
    page_size = max(1, len(items))

    skips = list(range(page_size, total, page_size))
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(fetch_json, base_url + str(sk)): sk for sk in skips}
        for fut in as_completed(futs):
            page = fut.result()
            items.extend(page.get("items") or [])

    by_seat_norm = {}
    by_member_id = {}
    for item in items:
        v = item.get("value") or item
        mid = v.get("id")
        if not mid:
            continue
        mship = v.get("latestHouseMembership") or {}
        seat_from = (mship.get("membershipFrom") or "").strip()
        if not seat_from:
            continue
        party = v.get("latestParty") or {}
        p_name = (party.get("name") or "Independent").strip()
        p_abbr = (party.get("abbreviation") or "").strip()
        start_raw = (mship.get("membershipStartDate") or "")[:10]
        rec = {
            "id": int(mid),
            "name": (v.get("nameDisplayAs") or "").strip(),
            "party": map_party_code(p_name, p_abbr),
            "partyName": p_name,
            "seatFrom": seat_from,
            "start": start_raw,
            "img": 1 if v.get("thumbnailUrl") else 0,
            "role": "",
            "roleType": "",
        }
        by_seat_norm[norm_key(seat_from)] = rec
        by_member_id[int(mid)] = rec

    print(f"[MP] Fetched {len(by_member_id)} current Commons MPs (API totalResults={total}).")
    return by_seat_norm, by_member_id


def fetch_frontbench_posts(by_member_id):
    endpoints = [
        ("gov", "https://members-api.parliament.uk/api/Posts/GovernmentPosts"),
        ("opp", "https://members-api.parliament.uk/api/Posts/OppositionPosts"),
    ]
    assigned = 0
    for rtype, url in endpoints:
        try:
            data = fetch_json(url)
            if not isinstance(data, list):
                data = data.get("items") or []
        except Exception as e:
            print(f"[POSTS] Warning fetching {rtype} posts: {e}")
            continue

        for entry in data:
            v = entry.get("value") or entry
            post_name = (v.get("name") or "").strip()
            if not post_name:
                continue
            holders = v.get("postHolders") or []
            for h in holders:
                if h.get("endDate"):
                    continue
                mem = (h.get("member") or {}).get("value") or (h.get("member") or {})
                mid = mem.get("id")
                if not mid or int(mid) not in by_member_id:
                    continue
                mp = by_member_id[int(mid)]
                # Keep the most senior title if an MP holds multiple posts
                if not mp["role"] or (
                    BIG_BEAST_TITLE_RE.search(post_name)
                    and not BIG_BEAST_TITLE_RE.search(mp["role"])
                ):
                    mp["role"] = post_name
                    mp["roleType"] = rtype
                    assigned += 1

    print(f"[POSTS] Mapped {assigned} active Government & Opposition frontbench posts.")


def fetch_commons_votes(by_member_id):
    cache = load_json_safe(DIVISIONS_CACHE_PATH, {"divisions": {}})
    cached_divs = cache.get("divisions") or {}

    search_list = []
    # Fetch up to 150 most recent divisions since 2024-07-05
    for skip in range(0, 150, 25):
        url = (
            "https://commonsvotes-api.parliament.uk/data/divisions.json/search"
            f"?queryParameters.startDate=2024-07-05&queryParameters.skip={skip}&queryParameters.take=25"
        )
        try:
            batch = fetch_json(url)
            if not isinstance(batch, list) or not batch:
                break
            search_list.extend(batch)
            if len(batch) < 25:
                break
        except Exception as e:
            print(f"[VOTES] Warning searching divisions at skip={skip}: {e}")
            break

    substantive = []
    for d in search_list:
        did = d.get("DivisionId")
        title = (d.get("Title") or "").strip()
        date_s = (d.get("Date") or "")[:10]
        if not did or not title or PROCEDURAL_RE.search(title):
            continue
        substantive.append(
            {
                "id": int(did),
                "title": title,
                "date": date_s,
                "aye": int(d.get("AyeCount") or 0),
                "no": int(d.get("NoCount") or 0),
            }
        )

    # Keep the latest 60 substantive divisions for whipped rebellion accuracy
    target_divs = substantive[:60]
    to_fetch = [d["id"] for d in target_divs if str(d["id"]) not in cached_divs]

    if to_fetch:
        print(f"[VOTES] Fetching {len(to_fetch)} new division details (cached={len(cached_divs)})...")

        def get_div(div_id):
            u = f"https://commonsvotes-api.parliament.uk/data/division/{div_id}.json"
            return div_id, fetch_json(u)

        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = [ex.submit(get_div, did) for did in to_fetch]
            for fut in as_completed(futs):
                try:
                    did, detail = fut.result()
                    ayes_ids = []
                    noes_ids = []
                    p_ayes = {}
                    p_noes = {}
                    for m in detail.get("Ayes") or []:
                        mid = m.get("MemberId")
                        p = map_party_code(m.get("Party") or "", m.get("PartyAbbreviation") or "")
                        if mid:
                            ayes_ids.append(int(mid))
                            p_ayes[p] = p_ayes.get(p, 0) + 1
                    for m in detail.get("Noes") or []:
                        mid = m.get("MemberId")
                        p = map_party_code(m.get("Party") or "", m.get("PartyAbbreviation") or "")
                        if mid:
                            noes_ids.append(int(mid))
                            p_noes[p] = p_noes.get(p, 0) + 1
                    cached_divs[str(did)] = {
                        "id": int(did),
                        "title": (detail.get("Title") or "").strip(),
                        "date": (detail.get("Date") or "")[:10],
                        "aye": int(detail.get("AyeCount") or len(ayes_ids)),
                        "no": int(detail.get("NoCount") or len(noes_ids)),
                        "ayes": ayes_ids,
                        "noes": noes_ids,
                        "p_ayes": p_ayes,
                        "p_noes": p_noes,
                    }
                except Exception as e:
                    print(f"[VOTES] Warning fetching division detail: {e}")

    # Prune cache to latest 80 divisions to keep repo lean
    all_cached_sorted = sorted(
        cached_divs.values(), key=lambda x: (x.get("date", ""), x.get("id", 0)), reverse=True
    )[:80]
    pruned_cache = {str(d["id"]): d for d in all_cached_sorted}
    if pruned_cache:
        write_json_atomic(
            DIVISIONS_CACHE_PATH,
            {"updated_utc": now_utc_iso(), "divisions": pruned_cache},
        )

    # Calculate whipped party rebellions (>= 80% majority of voting colleagues, min 5 voting)
    rebellions = {mid: 0 for mid in by_member_id}
    whipped_count = 0
    for d in all_cached_sorted[:60]:
        p_ayes = d.get("p_ayes") or {}
        p_noes = d.get("p_noes") or {}
        aye_set = set(d.get("ayes") or [])
        no_set = set(d.get("noes") or [])
        parties_seen = set(p_ayes.keys()) | set(p_noes.keys())
        whip_line = {}
        for p in parties_seen:
            if p in ("ind", "spk", "sf", "oth"):
                continue
            a = p_ayes.get(p, 0)
            n = p_noes.get(p, 0)
            t = a + n
            if t >= 5 and (max(a, n) / t) >= 0.80:
                whip_line[p] = "A" if a > n else "N"
        if whip_line:
            whipped_count += 1
        for mid, mp in by_member_id.items():
            p = mp["party"]
            if p not in whip_line:
                continue
            expected = whip_line[p]
            if expected == "A" and mid in no_set:
                rebellions[mid] += 1
            elif expected == "N" and mid in aye_set:
                rebellions[mid] += 1

    # Pick 8 recent recognisable votes for the Voting Record tab
    preferred = [
        d for d in all_cached_sorted if MAJOR_STAGE_RE.search(d.get("title") or "")
    ]
    chosen = preferred[:8]
    if len(chosen) < 8:
        seen_ids = {d["id"] for d in chosen}
        for d in all_cached_sorted:
            if d["id"] not in seen_ids:
                chosen.append(d)
                seen_ids.add(d["id"])
            if len(chosen) >= 8:
                break

    display_divs = [
        {
            "id": d["id"],
            "title": d["title"],
            "date": d["date"],
            "aye": d["aye"],
            "no": d["no"],
        }
        for d in chosen
    ]

    div_sets = [(set(d.get("ayes") or []), set(d.get("noes") or [])) for d in chosen]
    votes_by_member = {}
    for mid in by_member_id:
        chars = []
        for a_set, n_set in div_sets:
            if mid in a_set:
                chars.append("A")
            elif mid in n_set:
                chars.append("N")
            else:
                chars.append("-")
        votes_by_member[mid] = "".join(chars)

    print(
        f"[VOTES] Cached={len(pruned_cache)} substantive divisions, "
        f"whipped={whipped_count}, display={len(display_divs)}."
    )
    return display_divs, votes_by_member, rebellions


def normalize_interest_category(raw_cat):
    s = (raw_cat or "").lower()
    if "employment" in s or "earning" in s or "ad hoc" in s or "remunerated" in s:
        return "Outside Earnings"
    if "donation" in s or "support" in s:
        return "Donations & Support"
    if "gift" in s or "benefit" in s or "hospitality" in s:
        return "Gifts & Hospitality"
    if "visit" in s:
        return "Overseas Visits"
    if "land" in s or "property" in s:
        return "Land & Property"
    if "share" in s:
        return "Shareholdings"
    if "family" in s:
        return "Family Members"
    return "Miscellaneous"


def fetch_declared_interests(by_member_id):
    base = "https://interests-api.parliament.uk/api/v1/Interests"
    first = None
    page_size = 20
    for try_take in (100, 20):
        try:
            first = fetch_json(f"{base}?Take={try_take}&Skip=0&ExpandChildInterests=false")
            items = first.get("items") or []
            if items:
                page_size = len(items)
                break
        except Exception:
            continue

    if not first or not first.get("items"):
        print("[INTERESTS] API unavailable or empty; preserving existing file.")
        return None

    total = int(first.get("totalResults") or len(first.get("items") or []))
    all_items = list(first.get("items") or [])
    max_records = min(total, 12000)
    skips = list(range(page_size, max_records, page_size))

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {
            ex.submit(
                fetch_json, f"{base}?Take={page_size}&Skip={sk}&ExpandChildInterests=false"
            ): sk
            for sk in skips
        }
        for fut in as_completed(futs):
            try:
                page = fut.result()
                all_items.extend(page.get("items") or [])
            except Exception:
                pass

    if len(all_items) < 100:
        print(f"[INTERESTS] Suspiciously low count ({len(all_items)}); preserving existing file.")
        return None

    grouped = {}
    for item in all_items:
        mem = item.get("member") or {}
        mid = mem.get("id")
        if not mid or int(mid) not in by_member_id:
            continue
        mid_key = str(int(mid))
        cat_raw = (item.get("category") or {}).get("name") or ""
        cat_label = normalize_interest_category(cat_raw)
        summary = (item.get("summary") or "").strip()
        if len(summary) > 240:
            summary = summary[:237].rstrip() + "..."
        dt = (
            item.get("registeredDate")
            or item.get("lastAmendedWhen")
            or item.get("createdWhen")
            or ""
        )[:10]

        rec = grouped.setdefault(mid_key, {"total": 0, "cats": {}, "entries": []})
        rec["total"] += 1
        rec["cats"][cat_label] = rec["cats"].get(cat_label, 0) + 1
        if summary:
            rec["entries"].append({"cat": cat_label, "sum": summary, "date": dt})

    by_member_out = {}
    for mid_key, rec in grouped.items():
        entries = sorted(rec["entries"], key=lambda x: x.get("date") or "", reverse=True)[:3]
        by_member_out[mid_key] = {
            "total": rec["total"],
            "cats": rec["cats"],
            "latest": entries,
        }

    print(
        f"[INTERESTS] Parsed {len(all_items)} total entries across {len(by_member_out)} current MPs."
    )
    return {"updated_utc": now_utc_iso(), "by_member": by_member_out}


def fetch_local_petitions():
    open_list = []
    for page in (1, 2):
        url = f"https://petition.parliament.uk/petitions.json?state=open&page={page}"
        try:
            res = fetch_json(url)
            batch = res.get("data") or []
            if not batch:
                break
            open_list.extend(batch)
        except Exception as e:
            print(f"[PETITIONS] Warning fetching open list page {page}: {e}")
            break

    if len(open_list) < 5:
        print("[PETITIONS] Too few open petitions returned; will fallback to prior data.")
        return None, None

    open_list.sort(
        key=lambda x: int((x.get("attributes") or {}).get("signature_count") or 0),
        reverse=True,
    )
    top30 = open_list[:30]

    petitions_lookup = []
    by_ons = {}

    def get_pet(item):
        pid = int(item.get("id"))
        detail = fetch_json(f"https://petition.parliament.uk/petitions/{pid}.json")
        return pid, detail

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(get_pet, it) for it in top30]
        results = []
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                pass

    results.sort(
        key=lambda pair: int(((pair[1].get("data") or {}).get("attributes") or {}).get("signature_count") or 0),
        reverse=True,
    )

    for idx, (pid, detail) in enumerate(results):
        attrs = (detail.get("data") or {}).get("attributes") or {}
        action = (attrs.get("action") or "").strip()
        sig_total = int(attrs.get("signature_count") or 0)
        petitions_lookup.append({"id": pid, "action": action, "total": sig_total})
        for row in attrs.get("signatures_by_constituency") or []:
            ons = (row.get("ons_code") or "").strip()
            cnt = int(row.get("signature_count") or 0)
            if ons and cnt > 0:
                by_ons.setdefault(ons, []).append([idx, cnt])

    for ons in by_ons:
        by_ons[ons].sort(key=lambda pair: pair[1], reverse=True)
        by_ons[ons] = by_ons[ons][:3]

    print(
        f"[PETITIONS] Loaded top {len(petitions_lookup)} open petitions mapped to {len(by_ons)} constituencies."
    )
    return petitions_lookup, by_ons


def baxter_swing(v_seat, n_base, n_target):
    if n_target <= 0:
        return 0.0
    if abs(n_target - n_base) < 1e-9:
        return v_seat
    if n_target < n_base:
        return 0.0 if n_base <= 0 else v_seat * (n_target / n_base)
    denom = max(1e-6, 100.0 - n_base)
    gained = 100.0 - (100.0 - v_seat) * ((100.0 - n_target) / denom)
    return gained * 0.65 if v_seat <= 0 else gained


def project_gb_seat(seat, base_by_country, target_by_country):
    if seat["f"] == 1:
        return {"winner": "spk", "runner": "lab", "margin_pct": 100.0, "shares": {}}
    ck = ["england", "scotland", "wales"][seat["c"]]
    nb = base_by_country[ck]
    nt = target_by_country.get(ck) or nb
    valid = max(1, seat["vv"])
    v_arr = seat["v"]
    seat_v = {
        "lab": v_arr[0],
        "con": v_arr[1],
        "ref": v_arr[2],
        "ld": v_arr[3],
        "grn": v_arr[4],
        "snp": v_arr[5],
        "pc": v_arr[6],
        "oth": v_arr[7],
    }
    ind_win = v_arr[8]

    proj = {}
    tot = 0.0
    for p in GB_PARTIES:
        if (p == "snp" and seat["c"] != 1) or (p == "pc" and seat["c"] != 2):
            proj[p] = 0.0
            continue
        v_pct = (seat_v[p] / valid) * 100.0
        val = max(0.0, baxter_swing(v_pct, nb[p], nt[p]))
        proj[p] = val
        tot += val

    ind_pct = (ind_win / valid) * 100.0 if seat["f"] == 2 else 0.0
    tot += ind_pct
    if tot > 0:
        sc = 100.0 / tot
        for p in GB_PARTIES:
            proj[p] *= sc
        ind_pct *= sc

    candidates = [(p, proj[p]) for p in NAMED_GB if proj[p] > 0]
    if seat["f"] == 2 and ind_pct > 0:
        candidates.append(("ind", ind_pct))
    candidates.sort(key=lambda x: x[1], reverse=True)

    win_p, win_v = candidates[0] if candidates else ("lab", 0.0)
    run_p, run_v = candidates[1] if len(candidates) > 1 else ("con", 0.0)
    return {
        "winner": win_p,
        "runner": run_p,
        "margin_pct": round(max(0.0, win_v - run_v), 1),
        "win_pct": round(win_v, 1),
        "run_pct": round(run_v, 1),
    }


def vote_power_score(margin_pct):
    return round(max(0.5, min(10.0, 10.0 * math.exp(-margin_pct / 16.0))), 1)


def build_watchlist(seats, regions, base_by_country, target_by_country):
    big_beasts = []
    closest = []
    flips = []

    for s in seats:
        if s["c"] == 3 or s["f"] == 1:
            continue
        proj = project_gb_seat(s, base_by_country, target_by_country)
        mp = s.get("mp")
        if not mp:
            continue

        is_flip = proj["winner"] != s["w24"]
        vp = vote_power_score(proj["margin_pct"])
        card = {
            "s": s["s"],
            "n": s["n"],
            "reg": regions[s["r"]],
            "mpId": mp["id"],
            "mpName": mp["name"],
            "mpParty": mp["party"],
            "role": mp["role"],
            "img": mp["img"],
            "w24": s["w24"],
            "projWin": proj["winner"],
            "projRun": proj["runner"],
            "margin": proj["margin_pct"],
            "vp": vp,
            "flip": is_flip,
            "maj24": s["mj"],
        }

        closest.append(card)
        if is_flip:
            flips.append(card)

        is_senior = bool(mp["role"] and BIG_BEAST_TITLE_RE.search(mp["role"]))
        if is_senior or mp["role"]:
            # Sort key: projected losses of senior frontbenchers first, then tightest margins
            losing_self = proj["winner"] != mp["party"]
            priority = (
                0 if (is_senior and losing_self) else
                1 if is_senior else
                2 if losing_self else 3
            )
            big_beasts.append((priority, proj["margin_pct"], card))

    big_beasts.sort(key=lambda x: (x[0], x[1]))
    closest.sort(key=lambda x: x["margin"])
    flips.sort(key=lambda x: x["maj24"], reverse=True)

    return {
        "big_beasts": [x[2] for x in big_beasts[:12]],
        "closest_races": closest[:12],
        "headline_flips": flips[:12],
    }


def main():
    updated_utc = now_utc_iso()
    prior_index = load_json_safe(INDEX_OUT_PATH, {})
    prior_interests = load_json_safe(INTERESTS_OUT_PATH, {})
    seats_latest = load_json_safe(SEATS_LATEST_PATH, {})

    seats, regions, base_by_country = load_ge2024_csv()

    # 1. Live Sitting MPs + Frontbench Roles
    try:
        by_seat_norm, by_member_id = fetch_current_mps()
        if len(by_member_id) < 600:
            raise RuntimeError(f"Only {len(by_member_id)} MPs returned; aborting MP overwrite.")
        fetch_frontbench_posts(by_member_id)
    except Exception as e:
        print(f"[ERROR] Members API failed ({e}). Keeping existing files intact.")
        raise

    # 2. Commons Votes + Whipped Rebellions (incremental cache)
    display_divs, votes_by_member, rebellions = fetch_commons_votes(by_member_id)
    if not display_divs and prior_index.get("divisions"):
        display_divs = prior_index["divisions"]

    # 3. Declared Financial Interests (lazy-loaded separate JSON)
    interests_payload = fetch_declared_interests(by_member_id)
    if interests_payload is None:
        interests_payload = prior_interests or {"updated_utc": updated_utc, "by_member": {}}
    else:
        write_json_atomic(INTERESTS_OUT_PATH, interests_payload)
    interests_map = interests_payload.get("by_member") or {}

    # 4. Top 30 Open UK Petitions mapped to Constituencies
    petitions_lookup, pet_by_ons = fetch_local_petitions()
    if petitions_lookup is None and prior_index.get("petitions"):
        petitions_lookup = prior_index["petitions"]
        pet_by_ons = {
            s["o"]: s.get("pet", []) for s in (prior_index.get("seats") or [])
        }
    petitions_lookup = petitions_lookup or []
    pet_by_ons = pet_by_ons or {}

    # 5. Assemble 650-seat master index
    matched_mps = 0
    vacant_count = 0
    changed_count = 0
    byel_count = 0

    for seat in seats:
        mp = by_seat_norm.get(norm_key(seat["n"]))
        if mp:
            matched_mps += 1
            mid = mp["id"]
            is_non_whipped = mp["party"] in ("spk", "ind", "sf", "oth")
            changed = mp["party"] != seat["w24"]
            byel = bool(mp["start"] and mp["start"] > "2024-07-10")
            if changed:
                changed_count += 1
            if byel:
                byel_count += 1

            ic = int((interests_map.get(str(mid)) or {}).get("total") or 0)
            seat["mp"] = {
                "id": mid,
                "name": mp["name"],
                "party": mp["party"],
                "partyName": mp["partyName"],
                "role": mp["role"],
                "roleType": mp["roleType"],
                "start": mp["start"],
                "changed": changed,
                "byel": byel,
                "img": mp["img"],
                "reb": -1 if is_non_whipped else int(rebellions.get(mid, 0)),
                "votes": votes_by_member.get(mid, "-" * len(display_divs)),
                "ic": ic,
            }
        else:
            vacant_count += 1
            seat["mp"] = None

        seat["pet"] = pet_by_ons.get(seat["o"], [])

    target_by_country = seats_latest.get("target_by_country") or base_by_country
    watchlist = build_watchlist(seats, regions, base_by_country, target_by_country)

    index_payload = {
        "schema_version": "1.0",
        "updated_utc": updated_utc,
        "sources": {
            "ge2024": "House of Commons Library CBP-10009 (Open Parliament Licence v3.0)",
            "parliament": "UK Parliament Members, Commons Votes, Interests & Petitions APIs (OPL v3.0)",
            "portraits": "Official UK Parliament MP Portraits (CC BY 3.0)",
        },
        "regions": regions,
        "base_by_country": base_by_country,
        "divisions": display_divs,
        "petitions": petitions_lookup,
        "seats": seats,
    }

    summary_payload = {
        "schema_version": "1.0",
        "updated_utc": updated_utc,
        "polls_meta": {
            "pollster_count": (seats_latest.get("polls") or {}).get("pollster_count", 10),
            "latest_poll_date": (seats_latest.get("polls") or {}).get("latest_poll_date", ""),
            "updated_utc": seats_latest.get("updated_utc", updated_utc),
        },
        "stats": {
            "total_seats": len(seats),
            "active_mps": matched_mps,
            "vacant_seats": vacant_count,
            "changed_party": changed_count,
            "by_elections": byel_count,
            "divisions_displayed": len(display_divs),
            "open_petitions_tracked": len(petitions_lookup),
        },
        "watchlist": watchlist,
    }

    write_json_atomic(INDEX_OUT_PATH, index_payload)
    write_json_atomic(SUMMARY_OUT_PATH, summary_payload)

    idx_kb = round(os.path.getsize(INDEX_OUT_PATH) / 1024, 1)
    int_kb = round(os.path.getsize(INTERESTS_OUT_PATH) / 1024, 1) if os.path.exists(INTERESTS_OUT_PATH) else 0
    ssr_kb = round(os.path.getsize(SUMMARY_OUT_PATH) / 1024, 1)

    print(
        f"[WATCHLIST] BigBeasts={len(watchlist['big_beasts'])}, "
        f"Closest={len(watchlist['closest_races'])}, Flips={len(watchlist['headline_flips'])}"
    )
    if watchlist["big_beasts"]:
        top_b = watchlist["big_beasts"][0]
        print(
            f"[SMOKE] Top Big Beast: {top_b['mpName']} ({top_b['role']} | {top_b['n']}) -> "
            f"Proj {top_b['projWin'].upper()} (margin {top_b['margin']}%, VP {top_b['vp']}/10)"
        )
    if watchlist["closest_races"]:
        top_c = watchlist["closest_races"][0]
        print(
            f"[SMOKE] Tightest Seat: {top_c['n']} -> "
            f"{top_c['projWin'].upper()} vs {top_c['projRun'].upper()} ({top_c['margin']}% margin)"
        )
    print(
        f"[OK] Built 650 seats (MPs={matched_mps}, Vacant={vacant_count}, Changed={changed_count}, "
        f"ByEl={byel_count}) | Sizes: index={idx_kb}KB, interests={int_kb}KB, ssr={ssr_kb}KB"
    )


if __name__ == "__main__":
    main()
