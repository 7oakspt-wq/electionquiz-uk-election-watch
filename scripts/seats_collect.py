#!/usr/bin/env python3
"""
Election Quiz UK - Automated Live Seat & Coalition Collector (v1.1)
Writes standalone data/seats_latest.json on the existing 4-hourly schedule
without touching Snap Election Watch or Odds & Polls files.

Polling fallback chain:
1. Wikipedia MediaWiki API (CC BY-SA 4.0) - National GB (30d dedup),
   dedicated Scotland Westminster page (90d dedup), and Wales table (90d dedup)
2. ElectaMeter /api/polls/history (30d dedup fallback)
3. Local data/odds_polls_latest.json (emergency local fallback)
4. Last-known-good data/seats_latest.json carry-forward (flagged stale=true)
"""

import datetime
from html.parser import HTMLParser
import json
import os
import re
import urllib.parse
import urllib.request

USER_AGENT = "ElectionQuizUKBot/1.0 (https://electionquiz.co.uk; info@electionquiz.co.uk)"
DATA_DIR = "data"
BASELINE_PATH = os.path.join(DATA_DIR, "ge2024_baseline.json")
ODDS_POLLS_PATH = os.path.join(DATA_DIR, "odds_polls_latest.json")
OUT_PATH = os.path.join(DATA_DIR, "seats_latest.json")

WIKI_PAGE = "Opinion_polling_for_the_next_United_Kingdom_general_election"
WIKI_SCOTLAND_PAGE = "Opinion_polling_in_Scotland_for_the_next_United_Kingdom_general_election"
ELECTAMETER_HISTORY_URL = "https://electameter.co.uk/api/polls/history"

GB_PARTIES = ("lab", "con", "ref", "ld", "grn", "snp", "pc", "oth")
NAMED_PARTIES = ("lab", "con", "ref", "ld", "grn", "snp", "pc")
FIVE_PARTIES = ("lab", "con", "ref", "ld", "grn")

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img",
    "input", "link", "meta", "param", "source", "track", "wbr",
}

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}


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
        raise ValueError(f"Empty or HTML response from {url}")
    return json.loads(raw)


def load_json_file(path, default=None):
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


def safe_float(val):
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s in ("-", "–", "—", "N/A", "n/a", "TBA", "TBD", "?"):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        v = float(m.group(1))
        return v if 0.0 <= v <= 100.0 else None
    except ValueError:
        return None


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


def clean_pollster_display(raw):
    s = re.sub(r"\[[^\]]*\]", "", str(raw or "")).strip()
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s or "UK Pollster"


def normalize_pollster_key(name):
    s = clean_pollster_display(name).lower()
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s or "unknown"


def is_excluded_poll_row(pollster, area_or_notes, require_gb=True):
    combo = f"{pollster} {area_or_notes}".lower()
    bad_markers = (
        "mrp", "election", "result", "constituenc", "sub-sample",
        "subsample", "london", "manchester", "midlands", "rural",
        "northern ireland", "by-election", "hypothetical",
    )
    if any(b in combo for b in bad_markers):
        return True
    if require_gb:
        area_clean = re.sub(r"[^a-z]", "", str(area_or_notes or "").lower())
        if area_clean and area_clean not in ("gb", "uk", "greatbritain", "unitedkingdom"):
            return True
    return False


def parse_wiki_date(text, default_year, today):
    s = re.sub(r"\[[^\]]*\]", "", str(text or "")).strip()
    if not s:
        return None

    iso = parse_iso_date(s)
    if iso:
        return iso

    years = [int(y) for y in re.findall(r"\b(20\d{2})\b", s)]
    explicit_year = years[-1] if years else None

    matches = list(re.finditer(
        r"(\d{1,2})\s*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*",
        s,
        re.I,
    ))
    if matches:
        day = int(matches[-1].group(1))
        m_raw = matches[-1].group(2).lower()
        month = MONTH_MAP["sept" if m_raw.startswith("sept") else m_raw[:3]]
    else:
        m2 = list(re.finditer(
            r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s*(\d{1,2})\b",
            s,
            re.I,
        ))
        if not m2:
            return None
        month_raw = m2[-1].group(1).lower()
        month = MONTH_MAP["sept" if month_raw.startswith("sept") else month_raw[:3]]
        day = int(m2[-1].group(2))

    yr = explicit_year or default_year or today.year
    try:
        dt = datetime.date(yr, month, day)
    except ValueError:
        return None

    if explicit_year is None and dt > today + datetime.timedelta(days=14):
        try:
            dt = datetime.date(yr - 1, month, day)
        except ValueError:
            return None
    return dt


class WikiPollingHTMLParser(HTMLParser):
    def __init__(self, page_mode="uk_main"):
        super().__init__(convert_charrefs=True)
        self.page_mode = page_mode
        self.tables = []
        self.section = "ignore"
        self.section_year = None
        self.in_heading = False
        self.heading_buf = []
        self.table_depth = 0
        self.skip_depth = 0
        self.cur_table_rows = []
        self.pending_spans = {}
        self.cur_row = []
        self.col_idx = 0
        self.in_cell = False
        self.cell_is_hdr = False
        self.cell_colspan = 1
        self.cell_rowspan = 1
        self.cell_buf = []

    def _fill_pending_spans(self):
        while self.col_idx in self.pending_spans:
            rem, txt, is_h = self.pending_spans[self.col_idx]
            self.cur_row.append((txt, is_h))
            if rem <= 1:
                del self.pending_spans[self.col_idx]
            else:
                self.pending_spans[self.col_idx] = (rem - 1, txt, is_h)
            self.col_idx += 1

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        cls = (attr_map.get("class") or "").lower()

        if self.skip_depth > 0:
            if tag not in VOID_TAGS:
                self.skip_depth += 1
            return

        if tag in ("style", "script") or (tag == "sup" and "reference" in cls) or ("mw-collapsible-content" in cls):
            if tag not in VOID_TAGS:
                self.skip_depth = 1
            return

        if tag in ("h2", "h3", "h4") and self.table_depth == 0:
            self.in_heading = True
            self.heading_buf = []
            return

        if tag == "table":
            self.table_depth += 1
            if self.table_depth == 1:
                self.cur_table_rows = []
                self.pending_spans = {}
            return

        if self.table_depth != 1:
            return

        if tag == "tr":
            self.cur_row = []
            self.col_idx = 0
        elif tag in ("th", "td"):
            self._fill_pending_spans()
            self.in_cell = True
            self.cell_is_hdr = (tag == "th")
            try:
                self.cell_colspan = min(25, max(1, int(attr_map.get("colspan") or 1)))
            except ValueError:
                self.cell_colspan = 1
            try:
                self.cell_rowspan = min(25, max(1, int(attr_map.get("rowspan") or 1)))
            except ValueError:
                self.cell_rowspan = 1
            self.cell_buf = []
        elif tag == "br" and self.in_cell:
            self.cell_buf.append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()

        if self.skip_depth > 0:
            if tag not in VOID_TAGS:
                self.skip_depth -= 1
            return

        if tag in ("h2", "h3", "h4") and self.in_heading:
            self.in_heading = False
            h_txt = re.sub(r"\[edit\]", "", "".join(self.heading_buf), flags=re.I)
            h_txt = re.sub(r"\s+", " ", h_txt).strip()
            h_low = h_txt.lower()

            if self.page_mode == "scotland_dedicated":
                if h_low == "polls":
                    self.section = "scotland"
                    self.section_year = None
                else:
                    self.section = "ignore"
                    self.section_year = None
            else:
                if re.fullmatch(r"20\d{2}", h_txt):
                    self.section = "national"
                    self.section_year = int(h_txt)
                elif h_low == "national poll results":
                    self.section = "national"
                    self.section_year = None
                elif h_low == "scotland":
                    self.section = "scotland"
                    self.section_year = None
                elif h_low == "wales":
                    self.section = "wales"
                    self.section_year = None
                elif h_low in ("england", "northern ireland", "see also", "notes", "references", "graphical summary", "guide to tables", "london", "greater manchester"):
                    self.section = "ignore"
                    self.section_year = None
            return

        if tag == "table":
            if self.table_depth == 1:
                if self.cur_table_rows and self.section in ("national", "scotland", "wales"):
                    self.tables.append((self.section, self.section_year, self.cur_table_rows))
                self.cur_table_rows = []
                self.pending_spans = {}
            if self.table_depth > 0:
                self.table_depth -= 1
            return

        if self.table_depth != 1:
            return

        if tag in ("th", "td") and self.in_cell:
            self.in_cell = False
            txt = re.sub(r"\s+", " ", "".join(self.cell_buf)).strip()
            for _ in range(self.cell_colspan):
                self.cur_row.append((txt, self.cell_is_hdr))
                if self.cell_rowspan > 1:
                    self.pending_spans[self.col_idx] = (self.cell_rowspan - 1, txt, self.cell_is_hdr)
                self.col_idx += 1
        elif tag == "tr":
            self._fill_pending_spans()
            if self.cur_row:
                self.cur_table_rows.append(self.cur_row)
            self.cur_row = []

    def handle_data(self, data):
        if self.skip_depth > 0:
            return
        if self.in_heading:
            self.heading_buf.append(data)
        elif self.in_cell and self.table_depth == 1:
            self.cell_buf.append(data)


def identify_columns(rows):
    hdr_rows = []
    data_start = 0
    for idx, r in enumerate(rows[:4]):
        th_count = sum(1 for _, is_h in r if is_h)
        non_empty = [t for t, _ in r if t]
        if th_count >= max(2, len(r) // 2) or not non_empty:
            hdr_rows.append(r)
            data_start = idx + 1
        else:
            break

    if not hdr_rows:
        return None, 0

    max_cols = max(len(r) for r in hdr_rows)
    headers = []
    for c in range(max_cols):
        parts = []
        for hr in hdr_rows:
            if c < len(hr) and hr[c][0]:
                parts.append(hr[c][0])
        h = re.sub(r"\[[^\]]*\]", "", " ".join(parts)).strip().lower()
        headers.append(h)

    cols = {
        "date": None, "pollster": None, "area": None,
        "lab": None, "con": None, "ref": None, "ld": None,
        "grn": None, "snp": None, "pc": None, "oth": None,
    }

    for i, h in enumerate(headers):
        tokens = set(re.findall(r"[a-z]+", h))
        if cols["date"] is None and ("date" in h or "fieldwork" in h):
            cols["date"] = i
        elif cols["pollster"] is None and ("pollster" in h or "firm" in h):
            cols["pollster"] = i
        elif cols["area"] is None and ("area" in h or "region" in h):
            cols["area"] = i
        elif cols["lab"] is None and ("lab" in tokens or "labour" in h):
            cols["lab"] = i
        elif cols["con"] is None and ("con" in tokens or "conservative" in h):
            cols["con"] = i
        elif cols["ref"] is None and ("ref" in tokens or "reform" in h or "ruk" in tokens):
            cols["ref"] = i
        elif cols["ld"] is None and ("ld" in tokens or "lib" in tokens or "liberal" in h):
            cols["ld"] = i
        elif cols["grn"] is None and ("grn" in tokens or "green" in h):
            cols["grn"] = i
        elif cols["snp"] is None and ("snp" in tokens or "scottish national" in h):
            cols["snp"] = i
        elif cols["pc"] is None and ("pc" in tokens or "plaid" in h):
            cols["pc"] = i
        elif cols["oth"] is None and ("other" in h or "others" in tokens):
            cols["oth"] = i

    if cols["date"] is None or cols["lab"] is None or cols["con"] is None:
        return None, 0
    return cols, data_start


def extract_table_polls(section, year_hint, rows, today):
    cols, start_idx = identify_columns(rows)
    if not cols:
        return []

    active_year = year_hint or today.year
    prev_dt = None
    out = []

    for r in rows[start_idx:]:
        texts = [t for t, _ in r]
        if not any(texts):
            continue

        first_txt = texts[0].strip()
        if len(set(t for t in texts if t)) == 1 and re.fullmatch(r"20\d{2}", first_txt):
            active_year = int(first_txt)
            continue

        c_date = cols["date"]
        if c_date >= len(texts):
            continue
        dt = parse_wiki_date(texts[c_date], active_year, today)
        if not dt:
            continue

        if year_hint is None and prev_dt and dt > prev_dt + datetime.timedelta(days=45):
            try:
                dt = datetime.date(dt.year - 1, dt.month, dt.day)
                active_year = dt.year
            except ValueError:
                pass
        prev_dt = dt

        raw_pollster = texts[cols["pollster"]] if (cols["pollster"] is not None and cols["pollster"] < len(texts)) else ""
        raw_area = texts[cols["area"]] if (cols["area"] is not None and cols["area"] < len(texts)) else ""

        if is_excluded_poll_row(raw_pollster, raw_area, require_gb=(section == "national")):
            continue

        vals = {}
        for p in ("lab", "con", "ref", "ld", "grn", "snp", "pc", "oth"):
            idx = cols[p]
            vals[p] = safe_float(texts[idx]) if (idx is not None and idx < len(texts)) else None

        if section == "national":
            if any(vals[p] is None for p in FIVE_PARTIES):
                continue
            core_sum = sum(vals[p] for p in FIVE_PARTIES)
            if not (65.0 <= core_sum <= 105.0):
                continue
        elif section == "scotland":
            if vals["snp"] is None or vals["lab"] is None or vals["con"] is None:
                continue
        elif section == "wales":
            if vals["pc"] is None or vals["lab"] is None or vals["con"] is None:
                continue

        display_p = clean_pollster_display(raw_pollster)
        out.append({
            "date": dt,
            "pollster": display_p,
            "pollster_key": normalize_pollster_key(display_p),
            "vals": vals,
        })

    return out


def fetch_wikipedia_scotland_polls(today):
    url = (
        "https://en.wikipedia.org/w/api.php?action=parse"
        f"&page={urllib.parse.quote(WIKI_SCOTLAND_PAGE)}"
        "&prop=text&format=json&formatversion=2"
    )
    payload = fetch_json(url, timeout=25)
    html_str = (payload.get("parse") or {}).get("text") or ""
    if len(html_str) < 2000:
        raise ValueError("Wikipedia Scotland parse HTML too short")

    parser = WikiPollingHTMLParser(page_mode="scotland_dedicated")
    parser.feed(html_str)

    sco_polls = []
    for section, year_hint, rows in parser.tables:
        if section == "scotland":
            sco_polls.extend(extract_table_polls("scotland", year_hint, rows, today))
    sco_polls.sort(key=lambda x: x["date"], reverse=True)
    return sco_polls


def fetch_wikipedia_polls(today):
    url = (
        "https://en.wikipedia.org/w/api.php?action=parse"
        f"&page={urllib.parse.quote(WIKI_PAGE)}"
        "&prop=text&format=json&formatversion=2"
    )
    payload = fetch_json(url, timeout=30)
    html_str = (payload.get("parse") or {}).get("text") or ""
    if len(html_str) < 5000:
        raise ValueError("Wikipedia parse HTML too short")

    parser = WikiPollingHTMLParser(page_mode="uk_main")
    parser.feed(html_str)

    gb_polls = []
    sco_polls = []
    wal_polls = []
    valid_years = {today.year, today.year - 1}

    for section, year_hint, rows in parser.tables:
        if section == "national":
            if year_hint is not None and year_hint not in valid_years:
                continue
            gb_polls.extend(extract_table_polls("national", year_hint, rows, today))
        elif section == "scotland":
            sco_polls.extend(extract_table_polls("scotland", year_hint, rows, today))
        elif section == "wales":
            wal_polls.extend(extract_table_polls("wales", year_hint, rows, today))

    if len(sco_polls) < 2:
        try:
            ded_sco = fetch_wikipedia_scotland_polls(today)
            if ded_sco:
                sco_polls = ded_sco
        except Exception as e_sco:
            print(f"[WARN] Dedicated Wikipedia Scotland fetch failed ({e_sco}); continuing without it")

    gb_polls.sort(key=lambda x: x["date"], reverse=True)
    sco_polls.sort(key=lambda x: x["date"], reverse=True)
    wal_polls.sort(key=lambda x: x["date"], reverse=True)

    if len(gb_polls) < 3:
        raise ValueError(f"Wikipedia returned too few national GB polls ({len(gb_polls)})")
    return gb_polls, sco_polls, wal_polls


def fetch_electameter_history_polls():
    payload = fetch_json(ELECTAMETER_HISTORY_URL, timeout=25)
    raw = payload.get("polls") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        raise ValueError("Unexpected ElectaMeter history payload")

    polls = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        dt = parse_iso_date(p.get("date"))
        if not dt:
            continue
        raw_pollster = str(p.get("pollster") or "")
        if is_excluded_poll_row(raw_pollster, str(p.get("area") or ""), require_gb=True):
            continue
        vals = {
            "lab": safe_float(p.get("labour")),
            "con": safe_float(p.get("conservative")),
            "ref": safe_float(p.get("reform")),
            "ld": safe_float(p.get("libdem")),
            "grn": safe_float(p.get("green")),
            "snp": safe_float(p.get("snp")),
            "pc": safe_float(p.get("plaid") or p.get("pc")),
            "oth": safe_float(p.get("other")),
        }
        if any(vals[k] is None for k in FIVE_PARTIES):
            continue
        if not (65.0 <= sum(vals[k] for k in FIVE_PARTIES) <= 105.0):
            continue
        disp = clean_pollster_display(raw_pollster)
        polls.append({
            "date": dt,
            "pollster": disp,
            "pollster_key": normalize_pollster_key(disp),
            "vals": vals,
        })

    polls.sort(key=lambda x: x["date"], reverse=True)
    if len(polls) < 3:
        raise ValueError(f"ElectaMeter history returned too few polls ({len(polls)})")
    return polls


def dedup_window_average(polls, today, primary_days, fallback_days, min_firms, parties):
    picked = []
    window_used = primary_days
    for days in (primary_days, fallback_days):
        cutoff = today - datetime.timedelta(days=days)
        seen = set()
        cand = []
        for p in polls:
            if p["date"] < cutoff:
                continue
            k = p["pollster_key"]
            if k in seen:
                continue
            seen.add(k)
            cand.append(p)
        if len(cand) >= min_firms:
            picked = cand
            window_used = days
            break
        if len(cand) > len(picked):
            picked = cand
            window_used = days

    if not picked:
        return None

    avgs = {}
    for p in parties:
        nums = [row["vals"][p] for row in picked if row["vals"].get(p) is not None]
        avgs[p] = round(sum(nums) / len(nums), 1) if nums else None

    return {
        "avgs": avgs,
        "pollster_count": len(picked),
        "window_days": window_used,
        "latest_poll_date": picked[0]["date"].isoformat(),
        "pollsters": [{"name": row["pollster"], "date": row["date"].isoformat()} for row in picked],
    }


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


def simulate_gb_seats(baseline, target_by_country, pr_threshold=0.0):
    gb_seats = baseline["gb_seats"]
    regions = baseline["regions"]
    base_by_country = baseline["base_by_country"]

    fptp = {p: 0 for p in ("lab", "con", "ref", "ld", "grn", "snp", "pc", "ind", "spk", "oth")}
    reg_votes = [{p: 0.0 for p in NAMED_PARTIES} for _ in range(len(regions))]

    for row in gb_seats:
        reg_idx, ctry_idx, valid, flags = row[0], row[1], row[2], row[3]
        ctry_key = ("england", "scotland", "wales")[ctry_idx]
        n_base = base_by_country[ctry_key]
        n_targ = target_by_country[ctry_key]

        seat_votes = {
            "lab": row[4], "con": row[5], "ref": row[6], "ld": row[7],
            "grn": row[8], "snp": row[9], "pc": row[10], "oth": row[11],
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


def normalize_country_dict(raw_dict, allow_snp=False, allow_pc=False):
    clean = {}
    for p in GB_PARTIES:
        if p == "snp" and not allow_snp:
            clean[p] = 0.0
        elif p == "pc" and not allow_pc:
            clean[p] = 0.0
        else:
            clean[p] = max(0.0, float(raw_dict.get(p) or 0.0))
    tot = sum(clean.values())
    if tot <= 0.0:
        return clean
    return {p: round((clean[p] / tot) * 100.0, 4) for p in GB_PARTIES}


def build_country_targets(gb_shares, baseline, sco_sub=None, wal_sub=None):
    base_gb = baseline["base_gb"]
    base_by_c = baseline["base_by_country"]
    w = baseline["country_weights"]

    if sco_sub and sco_sub.get("avgs"):
        a = sco_sub["avgs"]
        sco_raw = {
            "lab": a.get("lab") if a.get("lab") is not None else base_by_c["scotland"]["lab"],
            "con": a.get("con") if a.get("con") is not None else base_by_c["scotland"]["con"],
            "ref": a.get("ref") if a.get("ref") is not None else base_by_c["scotland"]["ref"],
            "ld": a.get("ld") if a.get("ld") is not None else base_by_c["scotland"]["ld"],
            "grn": a.get("grn") if a.get("grn") is not None else base_by_c["scotland"]["grn"],
            "snp": a.get("snp") if a.get("snp") is not None else base_by_c["scotland"]["snp"],
            "pc": 0.0,
        }
        named_s = sum(sco_raw.values())
        sco_raw["oth"] = a.get("oth") if a.get("oth") is not None else max(0.0, 100.0 - named_s)
        scotland = normalize_country_dict(sco_raw, allow_snp=True, allow_pc=False)
    else:
        sco_raw = {}
        for p in GB_PARTIES:
            if p == "snp":
                sco_raw[p] = gb_shares["snp"] / w["scotland"]
            elif p == "pc":
                sco_raw[p] = 0.0
            else:
                ratio = (gb_shares[p] / base_gb[p]) if base_gb[p] > 0 else 1.0
                sco_raw[p] = base_by_c["scotland"][p] * ratio
        scotland = normalize_country_dict(sco_raw, allow_snp=True, allow_pc=False)

    if wal_sub and wal_sub.get("avgs"):
        a = wal_sub["avgs"]
        wal_raw = {
            "lab": a.get("lab") if a.get("lab") is not None else base_by_c["wales"]["lab"],
            "con": a.get("con") if a.get("con") is not None else base_by_c["wales"]["con"],
            "ref": a.get("ref") if a.get("ref") is not None else base_by_c["wales"]["ref"],
            "ld": a.get("ld") if a.get("ld") is not None else base_by_c["wales"]["ld"],
            "grn": a.get("grn") if a.get("grn") is not None else base_by_c["wales"]["grn"],
            "snp": 0.0,
            "pc": a.get("pc") if a.get("pc") is not None else base_by_c["wales"]["pc"],
        }
        named_w = sum(wal_raw.values())
        wal_raw["oth"] = a.get("oth") if a.get("oth") is not None else max(0.0, 100.0 - named_w)
        wales = normalize_country_dict(wal_raw, allow_snp=False, allow_pc=True)
    else:
        wal_raw = {}
        for p in GB_PARTIES:
            if p == "pc":
                wal_raw[p] = gb_shares["pc"] / w["wales"]
            elif p == "snp":
                wal_raw[p] = 0.0
            else:
                ratio = (gb_shares[p] / base_gb[p]) if base_gb[p] > 0 else 1.0
                wal_raw[p] = base_by_c["wales"][p] * ratio
        wales = normalize_country_dict(wal_raw, allow_snp=False, allow_pc=True)

    eng_raw = {}
    for p in GB_PARTIES:
        if p in ("snp", "pc"):
            eng_raw[p] = 0.0
        else:
            rem = gb_shares[p] - (w["scotland"] * scotland[p]) - (w["wales"] * wales[p])
            eng_raw[p] = max(0.0, rem / w["england"])
    england = normalize_country_dict(eng_raw, allow_snp=False, allow_pc=False)

    return {"england": england, "scotland": scotland, "wales": wales}


def clamp_gb_shares(raw_five, snp_val, pc_val):
    shares = {p: round(max(0.0, float(raw_five[p])), 1) for p in FIVE_PARTIES}
    snp = round(max(0.0, float(snp_val)), 1)
    pc = round(max(0.0, float(pc_val)), 1)

    five_sum = sum(shares.values())
    room_for_devolved = max(0.0, 100.0 - five_sum)
    dev_total = snp + pc
    if dev_total > room_for_devolved and dev_total > 0:
        scale = room_for_devolved / dev_total
        snp = round(snp * scale, 1)
        pc = round(pc * scale, 1)

    shares["snp"] = snp
    shares["pc"] = pc
    named_sum = round(sum(shares.values()), 1)
    if named_sum > 100.0:
        scale = 100.0 / named_sum
        for k in list(shares.keys()):
            shares[k] = round(shares[k] * scale, 1)
        named_sum = round(sum(shares.values()), 1)

    shares["oth"] = round(max(0.0, 100.0 - named_sum), 1)
    return shares


def main():
    today = utc_now().date()
    baseline = load_json_file(BASELINE_PATH)
    if not baseline or "gb_seats" not in baseline:
        raise RuntimeError(f"Missing verified baseline file at {BASELINE_PATH}")

    prev = load_json_file(OUT_PATH, {}) or {}
    w = baseline["country_weights"]
    base_gb = baseline["base_gb"]

    gb_summary = None
    sco_summary = None
    wal_summary = None
    source_name = None
    stale = False
    error_note = None

    try:
        gb_raw, sco_raw, wal_raw = fetch_wikipedia_polls(today)
        gb_summary = dedup_window_average(gb_raw, today, 30, 60, 3, GB_PARTIES)
        sco_summary = dedup_window_average(sco_raw, today, 90, 180, 2, ("lab", "con", "ref", "ld", "grn", "snp", "oth"))
        wal_summary = dedup_window_average(wal_raw, today, 90, 180, 2, ("lab", "con", "ref", "ld", "grn", "pc", "oth"))
        if not gb_summary:
            raise ValueError("Wikipedia GB deduplication returned empty result")
        source_name = "Wikipedia Opinion Polling (CC BY-SA 4.0)"
    except Exception as e_wiki:
        print(f"[WARN] Wikipedia polling parse failed ({e_wiki}); trying ElectaMeter history fallback")
        error_note = f"Wikipedia fallback: {e_wiki}"

        try:
            em_raw = fetch_electameter_history_polls()
            gb_summary = dedup_window_average(em_raw, today, 30, 60, 3, ("lab", "con", "ref", "ld", "grn", "snp", "pc", "oth"))
            if not gb_summary:
                raise ValueError("ElectaMeter deduplication returned empty result")
            source_name = "ElectaMeter Public API (/api/polls/history)"
            prev_sub = prev.get("subnational") or {}
            if prev_sub.get("scotland") and prev_sub["scotland"].get("avgs"):
                sco_summary = prev_sub["scotland"]
            if prev_sub.get("wales") and prev_sub["wales"].get("avgs"):
                wal_summary = prev_sub["wales"]
        except Exception as e_em:
            print(f"[WARN] ElectaMeter history failed ({e_em}); checking local odds_polls_latest.json")
            error_note = f"Wiki + ElectaMeter failed: {e_em}"

            op = load_json_file(ODDS_POLLS_PATH, {}) or {}
            op_polls = op.get("polls") or {}
            op_p = op_polls.get("parties") or {}
            if all(op_p.get(k) is not None for k in ("labour", "conservative", "reform", "libdem", "green")):
                gb_summary = {
                    "avgs": {
                        "lab": op_p["labour"], "con": op_p["conservative"], "ref": op_p["reform"],
                        "ld": op_p["libdem"], "grn": op_p["green"], "snp": None, "pc": None, "oth": None,
                    },
                    "pollster_count": op_polls.get("pollster_count") or 0,
                    "window_days": op_polls.get("window_days") or 30,
                    "latest_poll_date": op_polls.get("latest_poll_date"),
                    "pollsters": op_polls.get("pollsters") or [],
                }
                source_name = f"{op_polls.get('source') or 'Local Odds Feed'} (Local Fallback)"
                stale = bool(op_polls.get("stale"))
            elif prev.get("polls") and prev["polls"].get("gb_shares"):
                prev["updated_utc"] = iso_utc()
                prev["polls"]["stale"] = True
                prev["polls"]["error"] = error_note
                save_json_file(OUT_PATH, prev)
                print("[WARN] Carried forward previous seats_latest.json with stale=true")
                return
            else:
                raise RuntimeError(f"All polling sources failed and no carry-forward exists: {error_note}")

    if sco_summary and sco_summary["avgs"].get("snp") is not None:
        snp_gb = round(sco_summary["avgs"]["snp"] * w["scotland"], 1)
        snp_source = "subnational_scotland"
    elif gb_summary["avgs"].get("snp") is not None:
        snp_gb = gb_summary["avgs"]["snp"]
        snp_source = "national_gb_polls"
    else:
        snp_gb = round(base_gb["snp"], 1)
        snp_source = "ge2024_baseline"

    if wal_summary and wal_summary["avgs"].get("pc") is not None:
        pc_gb = round(wal_summary["avgs"]["pc"] * w["wales"], 1)
        pc_source = "subnational_wales"
    elif gb_summary["avgs"].get("pc") is not None:
        pc_gb = gb_summary["avgs"]["pc"]
        pc_source = "national_gb_polls"
    else:
        pc_gb = round(base_gb["pc"], 1)
        pc_source = "ge2024_baseline"

    gb_shares = clamp_gb_shares(gb_summary["avgs"], snp_gb, pc_gb)
    target_by_country = build_country_targets(gb_shares, baseline, sco_sub=sco_summary, wal_sub=wal_summary)

    fptp_gb, pr0_gb = simulate_gb_seats(baseline, target_by_country, pr_threshold=0.0)
    _, pr5_gb = simulate_gb_seats(baseline, target_by_country, pr_threshold=5.0)

    ni_total = baseline["ni_total_seats"]
    assert sum(fptp_gb.values()) + ni_total == 650, f"FPTP sum != 650: {fptp_gb}"
    assert sum(pr0_gb.values()) + ni_total == 650, f"PR0 sum != 650: {pr0_gb}"
    assert sum(pr5_gb.values()) + ni_total == 650, f"PR5 sum != 650: {pr5_gb}"

    fptp_named = {k: fptp_gb[k] for k in ("lab", "con", "ref", "ld", "grn", "snp", "pc")}
    leader_code = max(fptp_named, key=lambda k: fptp_named[k])
    leader_seats = fptp_named[leader_code]

    payload = {
        "schema_version": "1.0",
        "updated_utc": iso_utc(),
        "polls": {
            "source": source_name,
            "fetched_utc": iso_utc(),
            "stale": stale,
            "error": error_note,
            "window_days": gb_summary["window_days"],
            "pollster_count": gb_summary["pollster_count"],
            "latest_poll_date": gb_summary["latest_poll_date"],
            "pollsters": gb_summary["pollsters"],
            "gb_shares": gb_shares,
            "snp_source": snp_source,
            "pc_source": pc_source,
        },
        "subnational": {
            "scotland": {
                "active": bool(sco_summary),
                "avgs": sco_summary["avgs"] if sco_summary else None,
                "pollster_count": sco_summary["pollster_count"] if sco_summary else 0,
                "window_days": sco_summary["window_days"] if sco_summary else 0,
                "latest_poll_date": sco_summary["latest_poll_date"] if sco_summary else None,
            },
            "wales": {
                "active": bool(wal_summary),
                "avgs": wal_summary["avgs"] if wal_summary else None,
                "pollster_count": wal_summary["pollster_count"] if wal_summary else 0,
                "window_days": wal_summary["window_days"] if wal_summary else 0,
                "latest_poll_date": wal_summary["latest_poll_date"] if wal_summary else None,
            },
        },
        "target_by_country": target_by_country,
        "seats": {
            "majority_working": 322,
            "majority_nominal": 326,
            "majority_division": 320,
            "ni_total": ni_total,
            "fptp_leader": leader_code,
            "fptp_leader_seats": leader_seats,
            "fptp_gb": fptp_gb,
            "pr_0_gb": pr0_gb,
            "pr_5_gb": pr5_gb,
        },
    }

    save_json_file(OUT_PATH, payload)
    print(f"[OK] Saved {OUT_PATH} via {source_name}")
    print(f"[OK] Live GB Shares ({gb_summary['pollster_count']} pollsters, latest {gb_summary['latest_poll_date']}): {gb_shares}")
    print(f"[OK] Sub-national active -> Scotland: {bool(sco_summary)} ({payload['subnational']['scotland']['pollster_count']} firms) | Wales: {bool(wal_summary)} ({payload['subnational']['wales']['pollster_count']} firms)")
    print(f"[OK] Live FPTP GB (632): {fptp_gb}")
    print(f"[OK] Live PR 0% GB (632): {pr0_gb}")
    print(f"[OK] Live PR 5% GB (632): {pr5_gb}")


if __name__ == "__main__":
    main()
