#!/usr/bin/env python3
"""
Election Quiz UK - One-Time GE2024 Constituency Baseline Builder (v1.2)
Reads the official House of Commons Library GE2024 constituency CSV
(CBP-10009, Open Parliament Licence v3.0) from local repo storage (or URL
fallback), validates exact 650-seat reproduction using the Baxter symmetric
proportional swing model, and writes data/ge2024_baseline.json.
"""

import csv
import datetime
import io
import json
import os
import urllib.request

CSV_URL = "https://researchbriefings.files.parliament.uk/documents/CBP-10009/HoC-GE2024-results-by-constituency.csv"
LOCAL_CSV_PATHS = (
    os.path.join("data", "HoC-GE2024-results-by-constituency.csv"),
    "HoC-GE2024-results-by-constituency.csv",
)
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
OUT_PATH = os.path.join("data", "ge2024_baseline.json")

GB_PARTIES = ("lab", "con", "ref", "ld", "grn", "snp", "pc", "oth")
NAMED_PARTIES = ("lab", "con", "ref", "ld", "grn", "snp", "pc")
COUNTRY_NAMES = ("England", "Scotland", "Wales")


def load_csv_text():
    for path in LOCAL_CSV_PATHS:
        if os.path.exists(path):
            print(f"[INFO] Reading local HoC CSV: {path}")
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                return f.read()

    print(f"[INFO] Local CSV not found; downloading {CSV_URL}")
    req = urllib.request.Request(
        CSV_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/csv,text/plain,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw_bytes = resp.read()
    return raw_bytes.decode("utf-8-sig", errors="replace")


def find_col(fieldnames, exact_list, contains_list=None):
    norm = {f.strip().lower(): f for f in fieldnames if f}
    for cand in exact_list:
        key = cand.strip().lower()
        if key in norm:
            return norm[key]
    if contains_list:
        for low, orig in norm.items():
            if any(sub in low for sub in contains_list):
                return orig
    return None


def parse_int(val):
    if val is None:
        return 0
    s = str(val).strip().replace(",", "")
    if not s or s == "-":
        return 0
    try:
        return int(round(float(s)))
    except ValueError:
        return 0


def norm_party_code(raw):
    s = str(raw or "").strip().lower()
    mapping = {
        "lab": "lab",
        "lab co-op": "lab",
        "labour": "lab",
        "con": "con",
        "conservative": "con",
        "ld": "ld",
        "lib dem": "ld",
        "libdem": "ld",
        "ruk": "ref",
        "ref": "ref",
        "reform": "ref",
        "reform uk": "ref",
        "green": "grn",
        "grn": "grn",
        "snp": "snp",
        "pc": "pc",
        "plaid": "pc",
        "plaid cymru": "pc",
        "spk": "spk",
        "speaker": "spk",
        "ind": "ind",
        "independent": "ind",
        "sf": "sf",
        "dup": "dup",
        "sdlp": "sdlp",
        "apni": "apni",
        "alliance": "apni",
        "uup": "uup",
        "tuv": "tuv",
    }
    return mapping.get(s, s)


def compute_vote_shares(rows):
    totals = {p: 0 for p in GB_PARTIES}
    total_valid = 0
    for r in rows:
        valid = r[2]
        total_valid += valid
        totals["lab"] += r[4]
        totals["con"] += r[5]
        totals["ref"] += r[6]
        totals["ld"] += r[7]
        totals["grn"] += r[8]
        totals["snp"] += r[9]
        totals["pc"] += r[10]
        totals["oth"] += r[11] + r[12]

    if total_valid <= 0:
        return {p: 0.0 for p in GB_PARTIES}, 0

    shares = {p: round((totals[p] / total_valid) * 100.0, 4) for p in GB_PARTIES}
    return shares, total_valid


def baxter_swing_share(v_seat, n_base, n_target, non_standing_dampener=0.65):
    if n_target <= 0.0:
        return 0.0
    if abs(n_target - n_base) < 1e-9:
        return v_seat
    if n_target < n_base:
        if n_base <= 0.0:
            return 0.0
        return v_seat * (n_target / n_base)
    denom = max(1e-6, 100.0 - n_base)
    gained = 100.0 - (100.0 - v_seat) * ((100.0 - n_target) / denom)
    if v_seat <= 0.0:
        return gained * non_standing_dampener
    return gained


def simulate_gb_seats(gb_seats, regions, base_by_country, target_by_country, pr_threshold=0.0):
    fptp = {p: 0 for p in ("lab", "con", "ref", "ld", "grn", "snp", "pc", "ind", "spk", "oth")}
    reg_votes = [{p: 0.0 for p in NAMED_PARTIES} for _ in range(len(regions))]

    for row in gb_seats:
        reg_idx, ctry_idx, valid, flags = row[0], row[1], row[2], row[3]
        ctry_key = ("england", "scotland", "wales")[ctry_idx]
        n_base = base_by_country[ctry_key]
        n_targ = target_by_country[ctry_key]

        seat_votes = {
            "lab": row[4],
            "con": row[5],
            "ref": row[6],
            "ld": row[7],
            "grn": row[8],
            "snp": row[9],
            "pc": row[10],
            "oth": row[11],
        }
        ind_win_votes = row[12]

        proj = {}
        for p in GB_PARTIES:
            if p == "snp" and ctry_idx != 1:
                proj[p] = 0.0
                continue
            if p == "pc" and ctry_idx != 2:
                proj[p] = 0.0
                continue
            v_pct = (seat_votes[p] / valid) * 100.0 if valid > 0 else 0.0
            proj[p] = max(0.0, baxter_swing_share(v_pct, n_base[p], n_targ[p]))

        ind_pct = (ind_win_votes / valid) * 100.0 if (flags == 2 and valid > 0) else 0.0
        total_pct = sum(proj.values()) + ind_pct
        if total_pct > 0.0:
            scale = 100.0 / total_pct
            for p in GB_PARTIES:
                proj[p] *= scale
            ind_pct *= scale

        for p in NAMED_PARTIES:
            reg_votes[reg_idx][p] += (proj[p] / 100.0) * valid

        if flags == 1:
            fptp["spk"] += 1
            continue

        # Only individual named parties (or a verified 2024 winning independent) can win an FPTP seat;
        # the combined 'oth' bucket of multiple minor losing candidates is never treated as one candidate.
        best_party = "lab"
        best_val = -1.0
        for p in NAMED_PARTIES:
            if proj[p] > best_val:
                best_val = proj[p]
                best_party = p
        if flags == 2 and ind_pct > best_val:
            best_party = "ind"
        fptp[best_party] += 1

    pr = {p: 0 for p in NAMED_PARTIES}
    for r_idx, reg_info in enumerate(regions):
        r_seats = reg_info["seats"]
        r_v = reg_votes[r_idx]
        r_tot = sum(r_v.values())
        if r_tot <= 0.0:
            continue

        eligible = []
        for p in NAMED_PARTIES:
            share_pct = (r_v[p] / r_tot) * 100.0
            if r_v[p] > 0.0 and share_pct >= pr_threshold:
                eligible.append(p)
        if not eligible:
            eligible = [max(NAMED_PARTIES, key=lambda p: r_v[p])]

        won = {p: 0 for p in eligible}
        for _ in range(r_seats):
            best_p = max(eligible, key=lambda p: r_v[p] / (won[p] + 1))
            won[best_p] += 1
        for p, cnt in won.items():
            pr[p] += cnt

    return fptp, pr


def main():
    csv_text = load_csv_text()
    reader = csv.DictReader(io.StringIO(csv_text))
    fieldnames = reader.fieldnames or []
    print(f"[INFO] Detected {len(fieldnames)} CSV columns: {fieldnames}")

    c_const = find_col(fieldnames, ["Constituency name"], ["constituency name"])
    c_reg = find_col(fieldnames, ["Region name"], ["region name"])
    c_ctry = find_col(fieldnames, ["Country name"], ["country name"])
    c_first = find_col(fieldnames, ["First party"], ["first party"])
    c_valid = find_col(fieldnames, ["Valid votes"], ["valid votes"])
    c_lab = find_col(fieldnames, ["Lab"])
    c_con = find_col(fieldnames, ["Con"])
    c_ref = find_col(fieldnames, ["RUK", "Ref", "Reform"])
    c_ld = find_col(fieldnames, ["LD", "Lib Dem"])
    c_grn = find_col(fieldnames, ["Green", "Grn"])
    c_snp = find_col(fieldnames, ["SNP"])
    c_pc = find_col(fieldnames, ["PC", "Plaid"])
    c_other = find_col(fieldnames, ["All other candidates"], ["all other"])
    c_other_win = find_col(fieldnames, ["Of which other winner"], ["other winner"])

    required = {
        "constituency": c_const,
        "region": c_reg,
        "country": c_ctry,
        "first_party": c_first,
        "valid_votes": c_valid,
        "lab": c_lab,
        "con": c_con,
        "ref": c_ref,
        "ld": c_ld,
        "grn": c_grn,
        "snp": c_snp,
        "pc": c_pc,
        "other": c_other,
        "other_winner": c_other_win,
    }
    missing = [k for k, v in required.items() if v is None]
    if missing:
        raise RuntimeError(f"Missing expected HoC CSV columns: {missing}")

    raw_gb = []
    ni_counts = {}
    official_gb_counts = {p: 0 for p in ("lab", "con", "ref", "ld", "grn", "snp", "pc", "ind", "spk", "oth")}
    total_rows = 0

    for row in reader:
        name = (row.get(c_const) or "").strip()
        if not name:
            continue
        total_rows += 1
        country = (row.get(c_ctry) or "").strip()
        region = (row.get(c_reg) or "").strip()
        winner = norm_party_code(row.get(c_first))

        if country.lower() == "northern ireland":
            ni_counts[winner] = ni_counts.get(winner, 0) + 1
            continue

        if country not in COUNTRY_NAMES:
            raise RuntimeError(f"Unexpected country name '{country}' for {name}")

        ctry_idx = COUNTRY_NAMES.index(country)
        valid = parse_int(row.get(c_valid))
        lab = parse_int(row.get(c_lab))
        con = parse_int(row.get(c_con))
        ref = parse_int(row.get(c_ref))
        ld = parse_int(row.get(c_ld))
        grn = parse_int(row.get(c_grn))
        snp = parse_int(row.get(c_snp))
        pc = parse_int(row.get(c_pc))
        all_other = parse_int(row.get(c_other))
        other_win = parse_int(row.get(c_other_win))

        if winner == "spk" or name.lower() == "chorley":
            flags = 1
            ind_win = 0
            oth = all_other
            official_gb_counts["spk"] += 1
        elif winner == "ind":
            flags = 2
            ind_win = other_win if other_win > 0 else all_other
            oth = max(0, all_other - ind_win)
            official_gb_counts["ind"] += 1
        else:
            flags = 0
            ind_win = 0
            oth = all_other
            if winner in official_gb_counts:
                official_gb_counts[winner] += 1
            else:
                official_gb_counts["oth"] += 1

        party_sum = lab + con + ref + ld + grn + snp + pc + oth + ind_win
        if valid <= 0:
            valid = party_sum
        elif abs(party_sum - valid) > 5:
            print(f"[WARN] Vote sum mismatch in {name}: sum={party_sum} vs valid={valid}")
            valid = party_sum

        raw_gb.append(
            {
                "name": name,
                "region": region,
                "ctry_idx": ctry_idx,
                "valid": valid,
                "flags": flags,
                "votes": (lab, con, ref, ld, grn, snp, pc, oth, ind_win),
            }
        )

    assert total_rows == 650, f"Expected 650 UK seats, found {total_rows}"
    assert len(raw_gb) == 632, f"Expected 632 GB seats, found {len(raw_gb)}"
    assert sum(ni_counts.values()) == 18, f"Expected 18 NI seats, found {sum(ni_counts.values())}"

    eng_regions = sorted({r["region"] for r in raw_gb if r["ctry_idx"] == 0})
    region_order = eng_regions + ["Scotland", "Wales"]
    assert len(region_order) == 11, f"Expected 11 GB regions/nations, got {region_order}"
    reg_index_map = {rname: i for i, rname in enumerate(region_order)}

    regions_meta = []
    for rname in region_order:
        r_rows = [r for r in raw_gb if r["region"] == rname]
        c_idx = r_rows[0]["ctry_idx"]
        regions_meta.append(
            {
                "name": rname,
                "country": COUNTRY_NAMES[c_idx],
                "seats": len(r_rows),
                "valid_votes": sum(r["valid"] for r in r_rows),
            }
        )

    gb_seats = []
    for r in raw_gb:
        r_idx = reg_index_map[r["region"]]
        v = r["votes"]
        gb_seats.append([r_idx, r["ctry_idx"], r["valid"], r["flags"], v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], v[8]])

    base_gb, tot_gb = compute_vote_shares(gb_seats)
    base_eng, tot_eng = compute_vote_shares([r for r in gb_seats if r[1] == 0])
    base_sco, tot_sco = compute_vote_shares([r for r in gb_seats if r[1] == 1])
    base_wal, tot_wal = compute_vote_shares([r for r in gb_seats if r[1] == 2])

    country_weights = {
        "england": round(tot_eng / tot_gb, 6),
        "scotland": round(tot_sco / tot_gb, 6),
        "wales": round(tot_wal / tot_gb, 6),
    }

    base_by_country = {
        "england": base_eng,
        "scotland": base_sco,
        "wales": base_wal,
    }

    # SELF-TEST 1: Exact 2024 General Election reproduction check
    sim_2024_fptp, sim_2024_pr0 = simulate_gb_seats(gb_seats, regions_meta, base_by_country, base_by_country, pr_threshold=0.0)
    print(f"[CHECK] Official 2024 GB seats: {official_gb_counts}")
    print(f"[CHECK] Simulated 2024 GB seats: {sim_2024_fptp}")
    assert sim_2024_fptp == official_gb_counts, (
        f"2024 self-test failed! official={official_gb_counts} vs simulated={sim_2024_fptp}"
    )
    assert sum(sim_2024_pr0.values()) == 632, f"PR sum != 632: {sim_2024_pr0}"
    print("[PASS] Exact 632-seat 2024 GB reproduction verified (0 seat error)!")
    print(f"[CHECK] Official 2024 NI seats ({sum(ni_counts.values())}): {ni_counts}")
    print(f"[CHECK] 2024 under 11-Region D'Hondt PR (0% threshold): {sim_2024_pr0}")

    # SELF-TEST 2: Smoke test at illustrative Dec 2026 GB polling
    smoke_gb = {"lab": 29.0, "con": 21.9, "ref": 21.1, "ld": 9.8, "grn": 9.2, "snp": 3.0, "pc": 1.0, "oth": 5.0}
    smoke_by_c = {}
    for ck, cb in base_by_country.items():
        adj = {}
        for p in GB_PARTIES:
            if p == "snp":
                adj[p] = round((smoke_gb["snp"] / country_weights["scotland"]), 2) if ck == "scotland" else 0.0
            elif p == "pc":
                adj[p] = round((smoke_gb["pc"] / country_weights["wales"]), 2) if ck == "wales" else 0.0
            else:
                ratio = (smoke_gb[p] / base_gb[p]) if base_gb[p] > 0 else 1.0
                adj[p] = round(cb[p] * ratio, 2)
        s_tot = sum(adj.values())
        smoke_by_c[ck] = {p: round((adj[p] / s_tot) * 100.0, 4) for p in GB_PARTIES}

    smoke_fptp, smoke_pr0 = simulate_gb_seats(gb_seats, regions_meta, base_by_country, smoke_by_c, pr_threshold=0.0)
    _, smoke_pr5 = simulate_gb_seats(gb_seats, regions_meta, base_by_country, smoke_by_c, pr_threshold=5.0)
    print(f"[SMOKE] Illustrative Dec 2026 FPTP (GB 632): {smoke_fptp}")
    print(f"[SMOKE] Illustrative Dec 2026 PR 0% (GB 632): {smoke_pr0}")
    print(f"[SMOKE] Illustrative Dec 2026 PR 5% (GB 632): {smoke_pr5}")

    ni_labels = {
        "sf": ("Sinn Fein", True),
        "dup": ("DUP", False),
        "sdlp": ("SDLP", False),
        "apni": ("Alliance", False),
        "uup": ("UUP", False),
        "tuv": ("TUV", False),
        "ind": ("Independent (NI)", False),
    }
    ni_baseline = []
    for code, cnt in sorted(ni_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        label, abstains = ni_labels.get(code, (code.upper(), False))
        ni_baseline.append(
            {
                "code": code,
                "name": label,
                "seats": cnt,
                "abstentionist": abstains,
            }
        )

    payload = {
        "schema_version": "1.0",
        "built_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "House of Commons Library GE2024 Results by Constituency (CBP-10009)",
        "licence": "Open Parliament Licence v3.0",
        "election_date": "2024-07-04",
        "gb_total_seats": 632,
        "ni_total_seats": 18,
        "uk_total_seats": 650,
        "country_weights": country_weights,
        "base_gb": base_gb,
        "base_by_country": base_by_country,
        "official_2024_gb_seats": official_gb_counts,
        "regions": regions_meta,
        "ni_baseline": ni_baseline,
        "row_format": ["region_idx", "country_idx", "valid_votes", "flags", "lab", "con", "ref", "ld", "grn", "snp", "pc", "oth", "ind_win"],
        "gb_seats": gb_seats,
    }

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")

    size_kb = os.path.getsize(OUT_PATH) / 1024.0
    print(f"[OK] Saved {OUT_PATH} ({size_kb:.1f} KB)")
    print(f"[OK] 2024 GB Baseline %: {base_gb}")
    print(f"[OK] Country Weights: {country_weights}")


if __name__ == "__main__":
    main()
