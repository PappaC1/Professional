import streamlit as st
import pandas as pd
import requests
import re
from io import StringIO
from datetime import date, datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

st.set_page_config(
    page_title="Pro Racecard Contender Scorer",
    page_icon="🏇",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown("""
    <style>
    .block-container { padding-top: 1.2rem; padding-bottom: 2rem; }
    div[data-testid="stMetricValue"] { font-size: 1.3rem; }
    </style>
""", unsafe_allow_html=True)

DOMAIN = "hk" + "jc.com"
HKJC_GRAPHQL_URL = f"https://info.cld.{DOMAIN}/graphql/base/"

HKJC_QUERY = """
query racing($date: String, $venueCode: String, $raceNo: Int, $oddsTypes: [OddsType]) {
  raceMeetings(date: $date, venueCode: $venueCode) {
    id
    status
    venueCode
    date
    pmPools(oddsTypes: $oddsTypes, raceNo: $raceNo) {
      id
      status
      oddsType
      oddsNodes {
        combString
        oddsValue
        hotFavourite
      }
    }
  }
}
"""

TOP_SA_JOCKEYS = [
    "Fourie", "Lerena", "Khumalo", "Zackey", "De Melo", "Venniker",
    "Yeni", "Habib", "Mxothwa", "V'd Merwe", "van der Merwe", "Munger",
    "Domeyer", "Veale", "Moodley", "Matsunyane", "Schwarz"
]

TOP_SA_TRAINERS = [
    "Snaith", "Tarry", "de Kock", "De Kock", "Peter", "Greeff",
    "Bass-Robinson", "Crawford", "Kannemeyer", "Nel", "Houdalakis",
    "Azzie", "Luck", "Smith", "Kotzen", "Marshall"
]

def parse_float(val, default=0.0):
    try:
        return float(val)
    except (TypeError, ValueError):
        return default

def clean_jockey_and_claim(jockey_raw: str) -> tuple[str, float]:
    """Extracts jockey name and any apprentice weight claim (e.g. *2.5, *1.5, or (-5))."""
    text = str(jockey_raw).strip()
    claim = 0.0
    m = re.search(r"[\*\-\(]\s*(\d+(?:\.\d+)?)\)?", text)
    if m:
        raw_claim = float(m.group(1))
        claim = round(raw_claim * 0.4536, 1) if raw_claim >= 2 and raw_claim in [3, 5, 7, 10] else raw_claim
        text = re.sub(r"[\*\-\(]\s*\d+(?:\.\d+)?\)?", "", text).strip()
    return text or "-", claim

def parse_hkjc_form_to_lbh(form_str: str) -> float:
    """Converts HKJC 'Last 6 Runs' (most recent on right, e.g. 5/3/2/1) into an estimated LBH proxy."""
    runs = [x.strip() for x in re.split(r"[/\-\s]+", str(form_str)) if x.strip().isdigit()]
    if not runs:
        return 4.0
    last_pos = int(runs[-1])
    if last_pos == 1:
        return 0.0
    elif last_pos == 2:
        return 0.8
    elif last_pos == 3:
        return 1.5
    elif last_pos == 4:
        return 2.4
    elif last_pos <= 6:
        return 3.8
    return 6.0

@st.cache_data(ttl=25, show_spinner=False)
def fetch_hkjc_racecard(race_date: str, venue: str, race_no: int):
    """Fetches live HKJC racecard HTML table and live WIN/PLA odds via GraphQL."""
    slash_date = race_date.replace("-", "/")
    card_url = (
        f"https://racing.{DOMAIN}/en-us/local/information/racecard"
        f"?racedate={slash_date}&Racecourse={venue}&RaceNo={race_no}"
    )

    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"
    }
    res = requests.get(card_url, headers=headers, timeout=15)
    res.raise_for_status()

    tables = pd.read_html(StringIO(res.text))
    card_df = None
    for tbl in tables:
        cols = [str(c).strip() for c in tbl.columns]
        if any("Horse No" in c for c in cols) and any("Jockey" in c for c in cols):
            card_df = tbl.copy()
            card_df.columns = cols
            break

    if card_df is None or card_df.empty:
        return None, f"No HKJC racecard published for {venue} R{race_no} on {race_date}."

    win_map, pla_map = {}, {}
    try:
        payload = {
            "operationName": "racing",
            "variables": {
                "date": race_date,
                "venueCode": venue,
                "raceNo": race_no,
                "oddsTypes": ["WIN", "PLA"],
            },
            "query": HKJC_QUERY,
        }
        gql_headers = {
            "Content-Type": "application/json",
            "Origin": f"https://bet.{DOMAIN}",
            "Referer": f"https://bet.{DOMAIN}/",
            "User-Agent": headers["User-Agent"],
        }
        g_res = requests.post(HKJC_GRAPHQL_URL, json=payload, headers=gql_headers, timeout=10)
        if g_res.ok:
            meetings = g_res.json().get("data", {}).get("raceMeetings", [])
            if meetings:
                pools = {p["oddsType"]: p["oddsNodes"] for p in meetings[0].get("pmPools", [])}
                win_map = {str(n["combString"]): n for n in pools.get("WIN", [])}
                pla_map = {str(n["combString"]): n["oddsValue"] for n in pools.get("PLA", [])}
    except Exception:
        pass

    def get_col(row, keys, default="-", exclude=None):
        exclude = [e.lower() for e in (exclude or [])]
        for k in keys:
            for col_name in row.index:
                c_low = str(col_name).strip().lower()
                if any(ex in c_low for ex in exclude):
                    continue
                if k.lower() in c_low:
                    val = str(row[col_name]).strip()
                    if val and val.lower() != "nan":
                        return val
        return default

    rows = []
    for _, r in card_df.iterrows():
        raw_no = get_col(r, ["Horse No", "No."], "")
        m_no = re.match(r"^(\d+)", raw_no.strip())
        if not m_no:
            continue
        no_int = int(m_no.group(1))
        no_str = str(no_int)

        horse_name = get_col(r, ["Horse"], "-", exclude=["no"])
        if "SCR" in horse_name.upper() or "WITHDRAWN" in horse_name.upper():
            continue

        raw_wgt = get_col(r, ["Wt", "Wgt"], "125")
        wgt_num = parse_float(re.sub(r"[^\d\.]", "", raw_wgt), 125.0)
        wgt_kg = round(wgt_num * 0.4536, 1) if wgt_num > 90 else wgt_num

        raw_jockey = get_col(r, ["Jockey"], "-")
        jockey_clean, claim_kg = clean_jockey_and_claim(raw_jockey)

        draw_str = get_col(r, ["Draw", "Dr"], "6")
        draw_int = int(re.sub(r"\D", "", draw_str)) if re.search(r"\d", draw_str) else 6

        trainer = get_col(r, ["Trainer"], "-")
        rtg_str = get_col(r, ["Rtg", "Rating"], "60")
        rtg_int = int(re.sub(r"\D", "", rtg_str)) if re.search(r"\d", rtg_str) else 60
        rtg_chg = get_col(r, ["Rtg.+/-", "+/-"], "0")
        last_win_rtg = rtg_int + 2 if "-" in rtg_chg else rtg_int

        form_str = get_col(r, ["Last 6", "Runs"], "-")
        gear_str = get_col(r, ["Gear"], "-")
        days_str = get_col(r, ["Days", "Rest"], "21")
        days_int = int(re.sub(r"\D", "", days_str)) if re.search(r"\d", days_str) else 21

        win_node = win_map.get(no_str, {})
        win_odds = parse_float(win_node.get("oddsValue"), 0.0)
        pla_odds = parse_float(pla_map.get(no_str), 0.0)

        top_hk_riders = ["Purton", "McDonald", "Bowman", "Teetan", "Avdulla", "Badal", "Hewitson"]
        is_top_combo = any(rider.lower() in jockey_clean.lower() for rider in top_hk_riders)

        rows.append({
            "Race": race_no,
            "No": no_int,
            "Horse": horse_name,
            "Draw": draw_int,
            "MR": rtg_int,
            "LastWinMR": last_win_rtg,
            "Wgt": wgt_kg,
            "Claim": claim_kg,
            "Days": days_int,
            "LastLBH": parse_hkjc_form_to_lbh(form_str),
            "Form": form_str,
            "WIN": win_odds if win_odds > 0 else None,
            "PLA": pla_odds if pla_odds > 0 else None,
            "CD_Proven": False,
            "GearChange": gear_str not in ["-", "", "--"],
            "TopJockeyTrainer": is_top_combo,
            "Jockey": jockey_clean,
            "Trainer": trainer,
        })

    if not rows:
        return None, f"Could not parse active runners for {venue} R{race_no} on {race_date}."

    return pd.DataFrame(rows).sort_values("No").reset_index(drop=True), f"{venue} R{race_no} ({race_date})"
def parse_sa_multi_race_paste(raw_text: str) -> pd.DataFrame:
    """
    Parses single-race OR multi-race South African Formgrids copy-pastes.
    Detects 'Race X' headers or automatically splits into a new race whenever saddlecloth numbers reset.
    """
    cleaned_text = raw_text.strip()
    if not cleaned_text:
        return pd.DataFrame()

    race_header_re = re.compile(r"(?:^|\n|\s)(?:RACE|Race)\s*(\d{1,2})\b")
    matches = list(race_header_re.finditer(cleaned_text))

    blocks = []
    if matches:
        for idx, m in enumerate(matches):
            r_num = int(m.group(1))
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned_text)
            blocks.append((r_num, cleaned_text[start:end]))
    else:
        blocks.append((None, cleaned_text))

    fg_re = re.compile(
        r"\b(?P<no>\d{1,2})\s+"
        r"(?P<horse>[A-Z][A-Z0-9\'\-\(\)]{2,}(?:\s+[A-Z0-9\'\-\(\)]{2,}){0,3})\s+"
        r"(?P<days>\d{1,3})\s+"
        r"(?:(?P<mr>\d{2,3})(?:\s*\((?P<hfm>\d{2,3})\))?\s+)?"
        r"(?P<age_sex>\d{1,2}\s*[fcgshmFCGSHM])\s+"
        r"(?:(?P<equip>[A-Z]{1,3}(?:\s+[A-Z]{1,3})?)\s+)?"
        r"(?P<wgt>\d{2}(?:\.\d)?)\s+"
        r"(?P<draw>\d{1,2})\s+"
        r"(?P<trainer>[A-Z][a-zA-Z\.\'\-]+(?:\s+[A-Z][a-zA-Z\.\'\-]+){0,2})\s+"
        r"(?P<jockey>[A-Z][a-zA-Z\.\'\-\*0-9]+(?:\s+[A-Z][a-zA-Z\.\'\-\*0-9]+){0,2}|Scratched)"
    )

    all_rows = []
    auto_race_counter = 1
    prev_no = 0

    for explicit_race, chunk in blocks:
        flat_blob = re.sub(r"\s+", " ", chunk)
        seen_in_block = set()

        for m in fg_re.finditer(flat_blob):
            no = int(m.group("no"))
            if not (1 <= no <= 24):
                continue

            if explicit_race is None:
                if prev_no > 0 and no < prev_no and no <= 3:
                    auto_race_counter += 1
                current_race = auto_race_counter
            else:
                current_race = explicit_race

            if (current_race, no) in seen_in_block:
                continue
            seen_in_block.add((current_race, no))
            prev_no = no

            jockey_clean, claim = clean_jockey_and_claim(m.group("jockey"))
            if "SCRATCHED" in jockey_clean.upper():
                continue

            trainer_clean = m.group("trainer").strip()
            mr_val = int(m.group("mr")) if m.group("mr") else 70
            hfm_val = int(m.group("hfm")) if m.group("hfm") else mr_val
            base_wgt = parse_float(m.group("wgt"), 58.0)

            tail_snippet = flat_blob[m.end(): min(m.end() + 45, len(flat_blob))]
            cd_flag = bool(re.search(r"\b(?:CD|C&D)\b", tail_snippet))

            odds_m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", tail_snippet)
            win_price = None
            if odds_m:
                num, den = float(odds_m.group(1)), float(odds_m.group(2))
                if den > 0:
                    win_price = round((num / den) + 1.0, 2)

            is_top_jt = (
                any(j.lower() in jockey_clean.lower() for j in TOP_SA_JOCKEYS)
                or any(t.lower() in trainer_clean.lower() for t in TOP_SA_TRAINERS)
            )

            all_rows.append({
                "Race": current_race,
                "No": no,
                "Horse": m.group("horse").strip(),
                "Draw": int(m.group("draw")),
                "MR": mr_val,
                "LastWinMR": hfm_val,
                "Wgt": base_wgt,
                "Claim": claim,
                "Days": int(m.group("days")),
                "LastLBH": 2.5,
                "Form": "-",
                "WIN": win_price,
                "PLA": None,
                "CD_Proven": cd_flag,
                "GearChange": bool(m.group("equip")),
                "TopJockeyTrainer": is_top_jt,
                "Jockey": jockey_clean,
                "Trainer": trainer_clean,
            })

    if not all_rows:
        return pd.DataFrame()

    return pd.DataFrame(all_rows).sort_values(["Race", "No"]).reset_index(drop=True)

def score_runners(df: pd.DataFrame, track_profile: str, weights: dict) -> pd.DataFrame:
    """Calculates a 0-100 Contender Score based on the 6 professional racecard factors."""
    if df.empty:
        return df

    scored = df.copy()
    max_mr = scored["MR"].max() if scored["MR"].max() > 0 else 100
    field_size = max(len(scored), 1)

    scores = []
    signals_list = []
    is_overlay = []

    for _, r in scored.iterrows():
        pts = 0.0
        tags = []

        # 1. Recent Form & LBH
        lbh = parse_float(r.get("LastLBH", 5.0), 5.0)
        if lbh <= 0.5:
            pts += weights["form"] * 1.0
            tags.append("🔥 Top Form")
        elif lbh <= 2.5:
            pts += weights["form"] * 0.75
            tags.append("⚡ Close Fin")
        elif lbh <= 5.0:
            pts += weights["form"] * 0.40

        # 2. Rating & Net Weight
        mr = parse_float(r.get("MR", 0))
        win_mr = parse_float(r.get("LastWinMR", mr))
        net_wgt = parse_float(r.get("Wgt", 58.0)) - parse_float(r.get("Claim", 0.0))

        mr_edge = 0.0
        if mr > 0 and win_mr > 0 and mr <= win_mr:
            mr_edge += 0.5
            tags.append("⚖️ Well-Wgt")
        if mr == max_mr and mr > 0:
            mr_edge += 0.3
            tags.append("⭐ Top Rtg")
        if net_wgt <= 54.5 or parse_float(r.get("Claim", 0.0)) >= 1.5:
            mr_edge += 0.2
            tags.append("🪶 Light")
        pts += weights["rating_wgt"] * min(mr_edge, 1.0)

        # 3. Course & Distance
        if bool(r.get("CD_Proven", False)):
            pts += weights["cd"] * 1.0
            tags.append("🏟️ C&D")

        # 4. Draw Bias
        draw = int(parse_float(r.get("Draw", 8), 8))
        if track_profile == "Turning Track (Low Draw Bias)":
            if draw <= 4:
                pts += weights["draw"] * 1.0
                tags.append("🎯 Low Draw")
            elif draw <= 7:
                pts += weights["draw"] * 0.5
        elif track_profile == "Straight Course (High Draw Bias)":
            if draw >= max(field_size - 4, 8):
                pts += weights["draw"] * 1.0
                tags.append("🎯 High Draw")
            elif draw >= field_size // 2:
                pts += weights["draw"] * 0.5
        else:
            if draw <= 6:
                pts += weights["draw"] * 0.75

        # 5. Fitness
        days = int(parse_float(r.get("Days", 28), 28))
        if 14 <= days <= 35:
            pts += weights["fitness"] * 1.0
            tags.append("💪 Peak Fit")
        elif 7 <= days <= 60:
            pts += weights["fitness"] * 0.65
        elif days > 120:
            tags.append("⚠️ Layoff")

        # 6. Jockey/Trainer & Gear
        intent_score = 0.0
        if bool(r.get("TopJockeyTrainer", False)):
            intent_score += 0.65
            tags.append("🏇 Top J/T")
        if bool(r.get("GearChange", False)):
            intent_score += 0.35
            tags.append("👓 Gear")
        pts += weights["intent"] * min(intent_score, 1.0)

        final_score = round(pts, 1)
        win_odds = parse_float(r.get("WIN"), 0.0)
        overlay = (final_score >= 60.0 and win_odds >= 6.0)
        if overlay:
            tags.append("💰 Value Overlay")

        scores.append(final_score)
        signals_list.append(" | ".join(tags) if tags else "-")
        is_overlay.append(overlay)

    scored["NetWgt"] = (scored["Wgt"] - scored["Claim"]).round(1)
    scored["Score"] = scores
    scored["Signals"] = signals_list
    scored["IsOverlay"] = is_overlay
    return scored.sort_values(by=["Score", "MR"], ascending=[False, False]).reset_index(drop=True)

def score_multi_race_df(raw_df: pd.DataFrame, track_profile: str, weights: dict) -> pd.DataFrame:
    """Scores a multi-race DataFrame race-by-race and calculates RankInRace and EdgeOver2nd."""
    if raw_df.empty:
        return pd.DataFrame()

    scored_races = []
    for race_num, group in raw_df.groupby("Race", sort=True):
        scored = score_runners(group.copy(), track_profile, weights)
        scored["RankInRace"] = range(1, len(scored) + 1)
        top_score = scored.iloc[0]["Score"]
        second_score = scored.iloc[1]["Score"] if len(scored) > 1 else 0.0
        scored["EdgeOver2nd"] = round(top_score - second_score, 1)
        scored_races.append(scored)

    if not scored_races:
        return pd.DataFrame()

    return pd.concat(scored_races, ignore_index=True).sort_values(by=["Race", "RankInRace"]).reset_index(drop=True)

def scan_full_hkjc_card(race_date: str, venue: str, max_races: int, weights: dict) -> pd.DataFrame:
    """Fetches and scores all races on an HKJC meeting in parallel."""
    hk_bias = "Turning Track (Low Draw Bias)"
    all_raw = []

    def worker(r_no: int):
        df, _ = fetch_hkjc_racecard(race_date, venue, r_no)
        return df

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(worker, r): r for r in range(1, max_races + 1)}
        for fut in as_completed(futures):
            res_df = fut.result()
            if res_df is not None and not res_df.empty:
                all_raw.append(res_df)

    if not all_raw:
        return pd.DataFrame()

    return score_multi_race_df(pd.concat(all_raw, ignore_index=True), hk_bias, weights)
# --- UI HEADER ---
st.title("🏇 Live Racecard Contender Scorer")
st.caption("South Africa Formgrids Multi-Race Scanner • Live HKJC Scraper • Android Ready")

with st.expander("⚙️ Customize Factor Weights (Total = 100 pts)", expanded=False):
    w1, w2, w3 = st.columns(3)
    with w1:
        w_form = st.slider("1. Recent Form & LBH", 5, 40, 25)
        w_rating = st.slider("2. Rating & Weight", 5, 40, 20)
    with w2:
        w_cd = st.slider("3. Course & Distance", 5, 30, 15)
        w_draw = st.slider("4. Draw Bias", 5, 30, 15)
    with w3:
        w_fit = st.slider("5. Fitness (Days)", 5, 25, 15)
        w_intent = st.slider("6. Jockey/Trainer & Gear", 5, 25, 10)
    scale = 100.0 / max(w_form + w_rating + w_cd + w_draw + w_fit + w_intent, 1)
    weights_dict = {
        "form": w_form * scale,
        "rating_wgt": w_rating * scale,
        "cd": w_cd * scale,
        "draw": w_draw * scale,
        "fitness": w_fit * scale,
        "intent": w_intent * scale,
    }

tab_sa_scan, tab_hk_scan, tab_hk_single = st.tabs([
    "🇿🇦 SA Formgrids Multi-Race Scanner",
    "🚀 HKJC Full-Card Scanner",
    "🇭🇰 HKJC Single Race"
])

# ==========================================
# TAB 1: SOUTH AFRICA MULTI-RACE SCANNER
# ==========================================
with tab_sa_scan:
    sa_c1, sa_c2, sa_c3 = st.columns([2, 2, 1])
    with sa_c1:
        sa_track = st.selectbox(
            "SA Track",
            ["Turffontein", "Vaal", "Greyville", "Scottsville", "Kenilworth", "Durbanville", "Fairview"],
            key="sa_scan_track"
        )
    with sa_c2:
        default_bias_idx = 1 if sa_track in ["Vaal", "Scottsville"] else 0
        sa_bias = st.selectbox(
            "Track Bias",
            ["Turning Track (Low Draw Bias)", "Straight Course (High Draw Bias)", "Neutral / Fair Track"],
            index=default_bias_idx,
            key="sa_scan_bias"
        )
    with sa_c3:
        sa_date = st.date_input("Date", value=date.today(), key="sa_scan_date")

    sa_paste_box = st.text_area(
        "📋 Paste Full Meeting or Multiple Races from Formgrids:",
        height=150,
        placeholder="Select all & copy from Formgrids (Race 1 through Race 8/9) and paste here. The scanner automatically splits races and scores every runner...",
    )

    b_col1, b_col2 = st.columns([3, 1])
    with b_col1:
        scan_sa_btn = st.button("🔍 Scan Full SA Meeting", type="primary", use_container_width=True)
    with b_col2:
        if st.button("🧹 Clear", use_container_width=True):
            st.session_state.pop("sa_multi_raw_df", None)
            st.rerun()

    if scan_sa_btn:
        if sa_paste_box.strip():
            parsed_multi = parse_sa_multi_race_paste(sa_paste_box)
            if parsed_multi.empty:
                st.error("Could not detect Formgrids runner rows. Make sure you copied the runner lines cleanly.")
            else:
                st.session_state.sa_multi_raw_df = parsed_multi
                num_r = parsed_multi["Race"].nunique()
                st.success(f"Detected **{len(parsed_multi)} runners** across **{num_r} race(s)** at {sa_track}!")
        else:
            st.warning("Paste Formgrids racecard text into the box above first.")

    if "sa_multi_raw_df" in st.session_state and not st.session_state.sa_multi_raw_df.empty:
        with st.expander("✏️ Tap to Edit Runners / Set C&D or LastLBH Across Any Race", expanded=False):
            st.session_state.sa_multi_raw_df = st.data_editor(
                st.session_state.sa_multi_raw_df,
                num_rows="dynamic",
                use_container_width=True,
                hide_index=True,
                key="sa_multi_editor",
                column_config={
                    "Race": st.column_config.NumberColumn("R#", width="small", min_value=1, max_value=14),
                    "No": st.column_config.NumberColumn("#", width="small"),
                    "CD_Proven": st.column_config.CheckboxColumn("C&D"),
                    "TopJockeyTrainer": st.column_config.CheckboxColumn("Top J/T"),
                    "GearChange": st.column_config.CheckboxColumn("Gear"),
                    "LastLBH": st.column_config.NumberColumn("LBH", format="%.1f"),
                },
            )

        sa_scored_all = score_multi_race_df(st.session_state.sa_multi_raw_df, sa_bias, weights_dict)

        sa_min_score = st.slider("Min Contender Score (SA Meeting)", 35, 85, 55, step=5, key="sa_min_sc")

        st.subheader(f"🔥 Highest-Scoring Plays — {sa_track}")
        sa_top_plays = sa_scored_all[sa_scored_all["Score"] >= sa_min_score].sort_values(
            by=["Score", "EdgeOver2nd", "MR"], ascending=[False, False, False]
        )

        if sa_top_plays.empty:
            st.info("No runners met the minimum score threshold. Lower the slider above to view more contenders.")
        else:
            best_sa3 = sa_top_plays.head(3)
            m_cols = st.columns(len(best_sa3))
            for idx, (_, r) in enumerate(best_sa3.iterrows()):
                with m_cols[idx]:
                    st.metric(
                        label=f"R{int(r['Race'])} • #{int(r['No'])} {r['Horse']}",
                        value=f"{r['Score']} pts",
                        delta=f"Dr {int(r['Draw'])} | Net {r['NetWgt']}kg",
                    )
                    st.caption(r["Signals"])

            sa_disp_cols = ["Race", "No", "Horse", "Score", "Signals", "Draw", "MR", "NetWgt", "Days", "Jockey", "Trainer"]
            st.dataframe(
                sa_top_plays[sa_disp_cols],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Race": st.column_config.NumberColumn("R#", width="small"),
                    "No": st.column_config.NumberColumn("#", width="small"),
                    "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.1f"),
                },
            )

        st.divider()
        st.subheader(f"📋 {sa_track} Race-by-Race Top Pick Cheat Sheet")
        sa_winners = sa_scored_all[sa_scored_all["RankInRace"] == 1].sort_values("Race")
        sa_rw_cols = ["Race", "No", "Horse", "Score", "EdgeOver2nd", "Draw", "MR", "NetWgt", "Jockey", "Signals"]
        st.dataframe(
            sa_winners[sa_rw_cols],
            use_container_width=True,
            hide_index=True,
            column_config={
                "Race": st.column_config.NumberColumn("R#", width="small"),
                "No": st.column_config.NumberColumn("#", width="small"),
                "EdgeOver2nd": st.column_config.NumberColumn("+Edge", help="Point lead over 2nd-ranked horse", format="%.1f"),
                "Score": st.column_config.NumberColumn("Score", format="%.1f"),
            },
        )

        race_options = sorted(sa_scored_all["Race"].unique().tolist())
        sel_sa_race = st.selectbox("🔎 Inspect Full Field for Race #:", race_options, key="sa_inspect_r")
        single_r_df = sa_scored_all[sa_scored_all["Race"] == sel_sa_race].sort_values("RankInRace")
        st.dataframe(
            single_r_df[["RankInRace", "No", "Horse", "Score", "Signals", "Draw", "MR", "NetWgt", "Days", "Jockey"]],
            use_container_width=True,
            hide_index=True,
            column_config={
                "RankInRace": st.column_config.NumberColumn("Rank", width="small"),
                "No": st.column_config.NumberColumn("#", width="small"),
                "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.1f"),
            },
        )

        sa_sheet = [f"🏇 {sa_track} Full Card Top Picks ({sa_date.strftime('%Y-%m-%d')})"]
        for _, r in sa_winners.iterrows():
            sa_sheet.append(
                f"R{int(r['Race'])}: #{int(r['No'])} {r['Horse']} ({r['Score']} pts | Dr {int(r['Draw'])} | {r['Jockey']})"
            )
        st.code("\n".join(sa_sheet), language="text")

# ==========================================
# TAB 2: HKJC FULL-CARD SCANNER
# ==========================================
with tab_hk_scan:
    sc_c1, sc_c2, sc_c3, sc_c4 = st.columns([2, 1, 1, 2])
    with sc_c1:
        scan_date = st.date_input("Meeting Date", value=date.today(), key="scan_date")
    with sc_c2:
        scan_venue = st.selectbox("Venue", ["ST", "HV"], key="scan_venue")
    with sc_c3:
        scan_races = st.number_input("Races to Scan", min_value=6, max_value=12, value=11, step=1, key="scan_max")
    with sc_c4:
        st.write("")
        run_scan = st.button("🔍 Scan Full HKJC Meeting", type="primary", use_container_width=True)

    if run_scan or "hk_scan_df" in st.session_state:
        if run_scan:
            st.cache_data.clear()
            with st.spinner(f"Scanning Races 1–{scan_races} at {scan_venue}..."):
                st.session_state.hk_scan_df = scan_full_hkjc_card(
                    scan_date.strftime("%Y-%m-%d"), scan_venue, int(scan_races), weights_dict
                )
                st.session_state.hk_scan_meta = f"{scan_venue} ({scan_date.strftime('%Y-%m-%d')}) • {datetime.now().strftime('%H:%M:%S')}"

        scan_df = st.session_state.get("hk_scan_df", pd.DataFrame())
        if scan_df.empty:
            st.warning(f"No HKJC racecards published yet for {scan_venue} on {scan_date.strftime('%Y-%m-%d')}.")
        else:
            st.caption(f"Scanned: **{st.session_state.get('hk_scan_meta', '')}**")

            f1, f2 = st.columns(2)
            with f1:
                min_score_filter = st.slider("Min Contender Score", 40, 85, 65, step=5, key="hk_min_sc")
            with f2:
                only_overlays = st.toggle("Show Only 💰 Value Overlays (Score ≥60 & WIN ≥6.0)", value=False)

            st.subheader("🔥 Highest-Scoring Plays of the Meeting")
            top_meeting = scan_df[scan_df["Score"] >= min_score_filter].copy()
            if only_overlays:
                top_meeting = scan_df[scan_df["IsOverlay"]].copy()


            top_meeting = top_meeting.sort_values(by=["Score", "EdgeOver2nd"], ascending=[False, False])

            if top_meeting.empty:
                st.info("No runners matched your current score/overlay filter.")
            else:
                best3 = top_meeting.head(3)
                b_cols = st.columns(len(best3))
                for i, (_, r) in enumerate(best3.iterrows()):
                    w_str = f"WIN {r['WIN']}" if pd.notna(r["WIN"]) else "No Odds"
                    with b_cols[i]:
                        st.metric(
                            label=f"R{int(r['Race'])} • #{int(r['No'])} {r['Horse']}",
                            value=f"{r['Score']} pts",
                            delta=f"Dr {int(r['Draw'])} | {w_str}",
                        )
                        st.caption(r["Signals"])

                disp_cols = ["Race", "No", "Horse", "Score", "WIN", "PLA", "Signals", "Draw", "Form", "Jockey"]
                st.dataframe(
                    top_meeting[disp_cols],
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Race": st.column_config.NumberColumn("R#", width="small"),
                        "No": st.column_config.NumberColumn("#", width="small"),
                        "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.1f"),
                        "WIN": st.column_config.NumberColumn("WIN", format="%.1f"),
                        "PLA": st.column_config.NumberColumn("PLA", format="%.1f"),
                    },
                )

            st.divider()
            st.subheader("📋 HKJC Race-by-Race Top Pick Cheat Sheet")
            race_winners = scan_df[scan_df["RankInRace"] == 1].sort_values("Race")
            rw_cols = ["Race", "No", "Horse", "Score", "EdgeOver2nd", "WIN", "PLA", "Draw", "Jockey", "Signals"]
            st.dataframe(
                race_winners[rw_cols],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Race": st.column_config.NumberColumn("R#", width="small"),
                    "No": st.column_config.NumberColumn("#", width="small"),
                    "EdgeOver2nd": st.column_config.NumberColumn("+Edge", format="%.1f"),
                    "Score": st.column_config.NumberColumn("Score", format="%.1f"),
                    "WIN": st.column_config.NumberColumn("WIN", format="%.1f"),
                    "PLA": st.column_config.NumberColumn("PLA", format="%.1f"),
                },
            )

# ==========================================
# TAB 3: SINGLE RACE DEEP-DIVE (LIVE HKJC)
# ==========================================
with tab_hk_single:
    hk_c1, hk_c2, hk_c3, hk_c4 = st.columns([2, 1, 1, 1])
    with hk_c1:
        hk_date = st.date_input("HKJC Date", value=date.today(), key="hk_date")
    with hk_c2:
        hk_venue = st.selectbox("Venue", ["ST", "HV"], key="hk_venue")
    with hk_c3:
        hk_race = st.number_input("Race #", min_value=1, max_value=12, value=1, step=1, key="hk_race")
    with hk_c4:
        st.write("")
        if st.button("🔄 Refresh Odds", use_container_width=True):
            st.cache_data.clear()

    hk_bias = "Turning Track (Low Draw Bias)"

    try:
        d_str = hk_date.strftime("%Y-%m-%d")
        hk_df, hk_meta = fetch_hkjc_racecard(d_str, hk_venue, int(hk_race))

        if hk_df is None:
            st.warning(hk_meta)
        else:
            st.caption(f"Live feed: **{hk_meta}** • Updated `{datetime.now().strftime('%H:%M:%S')}`")

            with st.expander("✏️ Tap to Toggle C&D or Fine-Tune Scraped Runners", expanded=False):
                hk_df = st.data_editor(
                    hk_df,
                    use_container_width=True,
                    hide_index=True,
                    key=f"hk_editor_{d_str}_{hk_venue}_{hk_race}",
                    column_config={
                        "CD_Proven": st.column_config.CheckboxColumn("C&D"),
                        "TopJockeyTrainer": st.column_config.CheckboxColumn("Top J/T"),
                        "GearChange": st.column_config.CheckboxColumn("Gear"),
                        "LastLBH": st.column_config.NumberColumn("LBH", format="%.1f"),
                    },
                )

            ranked_hk = score_runners(hk_df, hk_bias, weights_dict)

            top3 = ranked_hk.head(3)
            p_cols = st.columns(len(top3))
            medals = ["🥇 Top Pick", "🥈 Main Danger", "🥉 Value / Trio"]
            for idx, (_, row) in enumerate(top3.iterrows()):
                win_txt = f"WIN {row['WIN']}" if pd.notna(row["WIN"]) else "No Odds"
                with p_cols[idx]:
                    st.metric(
                        label=f"{medals[idx]} • #{int(row['No'])} {row['Horse']}",
                        value=f"{row['Score']} pts",
                        delta=f"Dr {int(row['Draw'])} | {win_txt}",
                    )
                    st.caption(row["Signals"])

            st.markdown("#### 📊 Live HKJC Contender Rankings")
            hk_cols = ["No", "Horse", "Score", "WIN", "PLA", "Signals", "Draw", "MR", "NetWgt", "Form", "Jockey"]
            st.dataframe(
                ranked_hk[hk_cols],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.1f"),
                    "WIN": st.column_config.NumberColumn("WIN", format="%.1f"),
                    "PLA": st.column_config.NumberColumn("PLA", format="%.1f"),
                },
            )
    except Exception as e:
        st.error(f"Error connecting to HKJC live feed: {e}")

