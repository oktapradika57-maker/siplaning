"""
Monitoring Kalimantan: MBP Tracking + Site Down Realtime + Trend Down
=====================================================================
Sumber data (diambil paralel, di-cache bersama, ada fallback data terakhir yang berhasil):
  1. MBP        : https://mbpkalimantan.enomarea4.com/data.json   (Basic Auth)
  2. Site Down  : https://sitedown-kalimantan.vercel.app/api/noc-data
                  -> key: sites[], trend_history[{ts, down_sites[]}], lastUpdated, kml_files[]

Zona waktu:
  - Sumber Site Down menulis jam dalam WIB (UTC+7). Sudah dicocokkan: ts epoch UTC 03:24:49
    = lastUpdated "10:24:49".
  - Semua jam di aplikasi ini dikonversi ke satu zona pilihan (default WIB) lewat sidebar.

Credential: JANGAN ditulis di kode. Isi di .streamlit/secrets.toml (atau Secrets di Streamlit Cloud):
    ENOM_USER   = "..."
    ENOM_PASS   = "..."
    ENOM_COOKIE = ""            # opsional
    ENOM_SOURCE_TZ = "WIB"      # opsional, zona jam di data.json MBP bila berupa jam tanpa zona

Butuh: streamlit>=1.37, pandas, numpy, requests, altair, openpyxl
"""

import hashlib
import html
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO

import altair as alt
import numpy as np
import pandas as pd
import requests
import streamlit as st
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth
from urllib3.util.retry import Retry

try:
    import pydeck as pdk
except Exception:  # pydeck ikut terpasang bersama streamlit, jaga-jaga saja
    pdk = None

# ==========================================
# 1. KONFIGURASI HALAMAN & TAMPILAN
# ==========================================
st.set_page_config(
    page_title="Monitoring Site Down & MBP Kalimantan",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="collapsed",
)

CSS = """
<style>
.block-container {padding-top: 3.6rem; padding-bottom: 3rem; max-width: 1600px;}
.hero {background: linear-gradient(120deg,#0f172a 0%,#1e3a8a 55%,#2563eb 100%);
       border-radius: 16px; padding: 16px 22px; color: #fff; margin-bottom: 12px;}
.hero h1 {font-size: 1.5rem; margin: 0; padding: 0; line-height: 1.25; color: #fff;}
.hero .sub {opacity: .85; font-size: .85rem; margin-top: 4px;}
.chips {display: flex; flex-wrap: wrap; gap: 8px; margin: 2px 0 10px;}
.chip {border: 1px solid rgba(128,128,128,.35); background: rgba(128,128,128,.10);
       padding: 4px 11px; border-radius: 14px; font-size: .78rem; max-width: 100%;}
.chip .dot {display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px;}
.kpi-grid {display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 10px; margin: 4px 0 12px;}
@media (max-width: 1000px) {.kpi-grid {grid-template-columns: repeat(2, minmax(0, 1fr));}
                             .hero {padding: 12px 16px;} .hero h1 {font-size: 1.15rem;}
                             .hero .sub {display: none;} .chip {font-size: .72rem; padding: 3px 9px;}
                             .kpi .v {font-size: 1.6rem;}}
.kpi {border-radius: 14px; padding: 11px 14px; border: 1px solid rgba(128,128,128,.25);
      background: rgba(128,128,128,.08); border-left: 5px solid var(--c, #64748b);}
.kpi .l {font-size: .72rem; opacity: .75; text-transform: uppercase; letter-spacing: .05em;}
.kpi .v {font-size: 1.85rem; font-weight: 700; line-height: 1.15; color: var(--c, inherit);}
.kpi .s {font-size: .72rem; opacity: .65;}
div[data-testid="stTabs"] button[role="tab"] {font-weight: 600;}
</style>
"""

COLOR_DOWN, COLOR_POT, COLOR_UP, COLOR_BLUE = "#ef4444", "#f59e0b", "#22c55e", "#3b82f6"

# ==========================================
# 2. KONFIGURASI SUMBER DATA
# ==========================================
ENOM_BASE_URL = "https://mbpkalimantan.enomarea4.com"
ENOM_DATA_URL = f"{ENOM_BASE_URL}/data.json"
ENOM_WHOAMI_URL = f"{ENOM_BASE_URL}/whoami.json"
SITEDOWN_URL = "https://sitedown-kalimantan.vercel.app/api/noc-data"
REMARKS_FILE = "remarks_mbp_db.json"

# Zona waktu Indonesia: tanpa DST, jadi cukup offset tetap (tidak butuh paket tzdata).
TZ_HOURS = {"WIB": 7, "WITA": 8, "WIT": 9}
SITEDOWN_SOURCE_TZ = "WIB"  # terverifikasi: lastUpdated 10:24:49 == ts UTC 03:24:49

# TTL cache (detik) per sumber. Auto-refresh memakai TTL ini sehingga tidak membebani server sumber.
SOURCE_TTL = {"sitedown": 30, "enom": 60}


def _secret(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name)
    except Exception:
        value = None
    return str(value) if value else os.environ.get(name, default)


# ==========================================
# 3. UTIL WAKTU (SATU ZONA UNTUK SEMUA JAM)
# ==========================================
MONTHS_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]
MONTHS_EN = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


def tzinfo_of(label: str) -> timezone:
    return timezone(timedelta(hours=TZ_HOURS.get(label, 7)), label)


def to_local(dt, tz_label: str):
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert(tzinfo_of(tz_label))


def fmt_dt(dt, tz_label: str, seconds: bool = True) -> str:
    if dt is None or pd.isna(dt):
        return "-"
    d = to_local(dt, tz_label)
    out = f"{d.day:02d} {MONTHS_ID[d.month - 1]} {d.year} {d.hour:02d}:{d.minute:02d}"
    if seconds:
        out += f":{d.second:02d}"
    return f"{out} {tz_label}"


def fmt_short(dt, tz_label: str) -> str:
    if dt is None or pd.isna(dt):
        return "-"
    d = to_local(dt, tz_label)
    return f"{d.day:02d} {MONTHS_ID[d.month - 1]} {d.hour:02d}:{d.minute:02d}"


def age_text(seconds: float) -> str:
    s = max(int(seconds), 0)
    if s < 60:
        return f"{s} dtk lalu"
    if s < 3600:
        return f"{s // 60} mnt lalu"
    if s < 86400:
        return f"{s // 3600} j {(s % 3600) // 60} mnt lalu"
    return f"{s // 86400} h {(s % 86400) // 3600} j lalu"


_LU_RE = re.compile(r"(\d{1,2})[-/ ]([A-Za-z]{3,})[-/ ](\d{4})[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?")


def parse_last_updated(text, source_tz_label: str):
    """'13-DEC-2026, 10:24:49' (jam WIB) -> Timestamp UTC."""
    if not isinstance(text, str):
        return None
    m = _LU_RE.search(text)
    if not m:
        return None
    d, mon, y, hh, mm, ss = m.groups()
    mon_n = MONTHS_EN.get(mon[:3].upper())
    if not mon_n:
        return None
    try:
        local = datetime(int(y), mon_n, int(d), int(hh), int(mm), int(ss or 0),
                         tzinfo=tzinfo_of(source_tz_label))
    except ValueError:
        return None
    return pd.Timestamp(local).tz_convert("UTC")


def to_utc_series(s: pd.Series, source_tz_label: str) -> pd.Series:
    """Ubah kolom waktu apa pun (epoch / teks) menjadi UTC. Teks tanpa zona dianggap jam source_tz."""
    try:
        num = pd.to_numeric(s, errors="coerce")
        if num.notna().mean() > 0.8:  # epoch detik / milidetik
            unit = "ms" if num.dropna().median() > 1e11 else "s"
            return pd.to_datetime(num, unit=unit, utc=True, errors="coerce")
        txt = s.astype(str)
        if txt.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", regex=True).any():
            return pd.to_datetime(txt, utc=True, errors="coerce")
        dt = pd.to_datetime(txt, errors="coerce")
        dt = dt.dt.tz_localize(tzinfo_of(source_tz_label), ambiguous="NaT", nonexistent="NaT")
        return dt.dt.tz_convert("UTC")
    except Exception:
        return pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns, UTC]")


_TIME_TOKENS = {"time", "waktu", "update", "updated", "tanggal", "tgl", "date", "timestamp", "ts", "datetime", "jam"}


def detect_time_col(df: pd.DataFrame):
    cands = []
    for col in df.columns:
        name = str(col).lower()
        tokens = set(re.split(r"[^a-z0-9]+", name))
        if tokens & _TIME_TOKENS or name.endswith("_at"):
            cands.append(col)
    if not cands:
        return None
    for col in cands:  # utamakan kolom yang namanya memuat 'update'
        if "update" in str(col).lower():
            return col
    return cands[0]


# ==========================================
# 4. PENYIMPANAN REMARK (PERSISTENT JSON)
# ==========================================
def load_remarks() -> dict:
    if os.path.exists(REMARKS_FILE):
        try:
            with open(REMARKS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_remarks(remarks_dict: dict):
    with open(REMARKS_FILE, "w", encoding="utf-8") as f:
        json.dump(remarks_dict, f, indent=2, ensure_ascii=False)


# ==========================================
# 5. AMBIL DATA (HTTP) - fungsi murni, aman dijalankan di thread
# ==========================================
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


def _new_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=2, connect=2, read=1, backoff_factor=0.5,
                  status_forcelist=(500, 502, 503, 504), allowed_methods=frozenset(["GET"]))
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def fetch_enom_raw(user: str, password: str, cookie: str):
    if not user or not password:
        raise RuntimeError("ENOM_USER / ENOM_PASS belum diisi di st.secrets (atau environment variable).")
    session = _new_session()
    headers = {"User-Agent": UA, "Accept": "application/json, text/plain, */*", "Referer": f"{ENOM_BASE_URL}/"}
    if cookie:
        headers["Cookie"] = cookie

    auth = HTTPBasicAuth(user, password)
    try:
        session.get(ENOM_WHOAMI_URL, auth=auth, headers=headers, timeout=(6, 15))
    except Exception:
        pass

    resp = session.get(ENOM_DATA_URL, auth=auth, headers=headers, timeout=(6, 25))
    if resp.status_code in [401, 403] or "application/json" not in resp.headers.get("Content-Type", ""):
        for login_endpoint in [f"{ENOM_BASE_URL}/login", f"{ENOM_BASE_URL}/api/login", f"{ENOM_BASE_URL}/auth"]:
            try:
                session.post(login_endpoint, data={"username": user, "password": password},
                             headers=headers, timeout=(6, 15))
                resp = session.get(ENOM_DATA_URL, headers=headers, timeout=(6, 25))
                if resp.status_code == 200 and "application/json" in resp.headers.get("Content-Type", ""):
                    break
            except Exception:
                continue
    resp.raise_for_status()
    return resp.json()


def fetch_sitedown_raw():
    session = _new_session()
    headers = {"User-Agent": UA, "Accept": "application/json", "Cache-Control": "no-cache", "Pragma": "no-cache"}
    resp = session.get(SITEDOWN_URL, headers=headers, params={"_": int(time.time())}, timeout=(6, 30))
    resp.raise_for_status()
    return resp.json()


# ==========================================
# 6. PARSER SITE DOWN (/api/noc-data)
# ==========================================
SITE_TEXT_COLS = ["site_id", "site_name", "site_class", "departemen", "kabupaten", "kecamatan", "tower_owner",
                  "power_type", "grid", "b2b", "hub_status", "simpul_4g", "simpul_telkom", "status", "durasi",
                  "alarm_name", "rca"]


def _norm_status(v) -> str:
    t = str(v or "").strip().lower()
    if t == "down":
        return "Down"
    if t.startswith("potential"):
        return "Potential Down"
    if t == "up":
        return "Up"
    return str(v or "-").strip() or "-"


def parse_duration_minutes(txt):
    """'2d 4h 51m' -> menit."""
    if not isinstance(txt, str):
        return np.nan
    parts = re.findall(r"(\d+)\s*([dhm])", txt.lower())
    if not parts:
        return np.nan
    mult = {"d": 1440, "h": 60, "m": 1}
    return float(sum(int(n) * mult[u] for n, u in parts))


def parse_sitedown(payload) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("sites"), list):
        raise ValueError("Format /api/noc-data tidak dikenali: key 'sites' tidak ditemukan.")

    df = pd.DataFrame(payload["sites"])
    for c in SITE_TEXT_COLS:
        if c not in df.columns:
            df[c] = "-"
        df[c] = df[c].fillna("-").astype(str).str.strip().replace({"": "-", "None": "-", "nan": "-"})
    df["status"] = df["status"].map(_norm_status)
    df["latitude"] = pd.to_numeric(df["latitude"], errors="coerce") if "latitude" in df.columns else np.nan
    df["longitude"] = pd.to_numeric(df["longitude"], errors="coerce") if "longitude" in df.columns else np.nan
    df["durasi_menit"] = df["durasi"].map(parse_duration_minutes)
    df["hub_label"] = np.where(df["hub_status"].str.lower().str.startswith("hub"), "Hub", "Non Hub")
    df["nop"] = df["departemen"]

    if "alarm_list" in df.columns:
        def _names(v):
            if not isinstance(v, list):
                return []
            seen = []
            for it in v:
                n = it.get("alarm_name") if isinstance(it, dict) else str(it)
                if n and n not in seen:
                    seen.append(n)
            return seen
        names = df["alarm_list"].map(_names)
        df["alarm_count"] = names.map(len)
        df["alarm_all"] = names.map(lambda x: "; ".join(x[:5]))
    else:
        df["alarm_count"], df["alarm_all"] = 0, ""

    # buang kolom bertipe list/dict (tidak bisa ditampilkan Arrow)
    for c in list(df.columns):
        if df[c].dtype == object and df[c].head(200).map(lambda v: isinstance(v, (list, dict))).any():
            df = df.drop(columns=[c])
    df = df.drop_duplicates("site_id", keep="first").reset_index(drop=True)

    # ---- trend_history: [{ts (epoch ms, UTC), down_sites: [site_id, ...]}] ----
    snap_rows, pair_rows = [], []
    for snap in payload.get("trend_history") or []:
        if not isinstance(snap, dict):
            continue
        try:
            ts = int(snap.get("ts"))
        except (TypeError, ValueError):
            continue
        ids = [str(x).strip() for x in (snap.get("down_sites") or [])]
        snap_rows.append((ts, len(ids)))
        pair_rows.extend((ts, i) for i in ids)

    snaps = pd.DataFrame(snap_rows, columns=["ts_ms", "n_total"]).drop_duplicates("ts_ms").sort_values("ts_ms")
    snaps["ts"] = pd.to_datetime(snaps["ts_ms"], unit="ms", utc=True)
    snaps = snaps.reset_index(drop=True)

    pairs = pd.DataFrame(pair_rows, columns=["ts_ms", "site_id"])
    attr_cols = ["site_id", "nop", "kabupaten", "kecamatan", "site_class", "hub_label",
                 "simpul_telkom", "grid", "b2b"]
    long = pairs.merge(df[attr_cols], on="site_id", how="left")
    mapped = long["nop"].notna()
    unmapped_ids = sorted(set(long.loc[~mapped, "site_id"]))
    long = long[mapped].copy()
    long["ts"] = pd.to_datetime(long["ts_ms"], unit="ms", utc=True)
    n_map = long.groupby("ts_ms").size().reindex(snaps["ts_ms"]).fillna(0).astype(int)
    snaps["n_mapped"] = n_map.values

    lu_raw = payload.get("lastUpdated")
    lu_utc = parse_last_updated(lu_raw, SITEDOWN_SOURCE_TZ)
    if lu_utc is None and len(snaps):
        lu_utc = snaps["ts"].max()

    return {
        "sites": df,
        "snaps": snaps,
        "trend_long": long,
        "unmapped_ids": unmapped_ids,
        "last_updated_raw": lu_raw,
        "last_updated_utc": lu_utc,
        "kml_files": len(payload.get("kml_files") or []),
        "n_sites": len(df),
    }


def load_sitedown() -> dict:
    return parse_sitedown(fetch_sitedown_raw())


# ==========================================
# 7. EKSTRAKSI & RELASI MBP <-> SITE DOWN (logika lama dipertahankan)
# ==========================================
def haversine_km(lat1, lon1, lat2, lon2):
    try:
        lat1, lon1, lat2, lon2 = map(float, [lat1, lon1, lat2, lon2])
        r = 6371.0
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
        return 2 * r * math.asin(math.sqrt(a))
    except Exception:
        return None


def find_all_record_lists(obj, path="root", found=None):
    if found is None:
        found = {}
    if isinstance(obj, list) and len(obj) > 0 and isinstance(obj[0], dict):
        found[path] = obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            find_all_record_lists(v, path=f"{path}.{k}" if path != "root" else k, found=found)
    return found


def pick_col(df: pd.DataFrame, candidates: list):
    lower_map = {c.lower().strip(): c for c in df.columns}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    return None


def parse_enom_datasets(raw_json, source_tz_label="WIB"):
    """
    Memisahkan dataset Site Down Reguler dan dataset Unit MBP,
    lalu memetakan setiap MBP dengan daftar Site ID yang terdampak.
    """
    all_lists = find_all_record_lists(raw_json)
    if not all_lists:
        return pd.DataFrame(), pd.DataFrame(), {}, {}

    mbp_records = None
    site_records = None
    mbp_key_name = ""
    site_key_name = ""

    for key_name, records in all_lists.items():
        sample_str = json.dumps(records[:5], default=str).lower()
        k_low = key_name.lower()
        if "mbp-" in sample_str or "id_mbp" in sample_str or "mbp_id" in sample_str or ("mbp" in k_low and "site" not in k_low):
            mbp_records = records
            mbp_key_name = key_name
        else:
            if site_records is None or len(records) > len(site_records):
                site_records = records
                site_key_name = key_name

    # --- A. NORMALISASI DATA SITE DOWN REGULER ---
    df_sites = pd.DataFrame(site_records) if site_records else pd.DataFrame()
    if not df_sites.empty:
        if "properties" in df_sites.columns and isinstance(df_sites["properties"].iloc[0], dict):
            df_sites = pd.DataFrame(df_sites["properties"].tolist())

        c_sid = pick_col(df_sites, ["site_id", "siteid", "id_site", "kode_site", "site", "id"])
        c_sname = pick_col(df_sites, ["site_name", "sitename", "nama_site", "name"])
        c_nop = pick_col(df_sites, ["nop", "nop_name", "nama_nop", "area"])
        c_to = pick_col(df_sites, ["to", "cluster", "sub_area", "kecamatan"])
        c_aging = pick_col(df_sites, ["aging", "durasi", "down_time", "downtime", "duration", "start_time"])
        c_lat = pick_col(df_sites, ["lat", "latitude", "y"])
        c_lon = pick_col(df_sites, ["lon", "lng", "longitude", "x"])

        df_sites["Site ID"] = df_sites[c_sid].fillna("-").astype(str).str.strip() if c_sid else "-"
        df_sites["Site Name"] = df_sites[c_sname].fillna("-").astype(str).str.strip() if c_sname else "-"
        df_sites["NOP"] = df_sites[c_nop].fillna("-").astype(str).str.strip().str.upper() if c_nop else "-"
        df_sites["TO"] = df_sites[c_to].fillna("-").astype(str).str.strip() if c_to else "-"
        df_sites["Aging"] = df_sites[c_aging].fillna("-").astype(str).str.strip() if c_aging else "-"
        df_sites["_lat"] = pd.to_numeric(df_sites[c_lat], errors="coerce") if c_lat else None
        df_sites["_lon"] = pd.to_numeric(df_sites[c_lon], errors="coerce") if c_lon else None

    site_name_lookup = {}
    if not df_sites.empty:
        site_name_lookup = dict(zip(df_sites["Site ID"], df_sites["Site Name"]))

    # --- B. NORMALISASI DATA MBP & RELASI SITE TERDAMPAK ---
    df_mbp = pd.DataFrame(mbp_records) if mbp_records else pd.DataFrame()
    mbp_site_details = {}
    c_mtime = None

    if not df_mbp.empty:
        if "properties" in df_mbp.columns and isinstance(df_mbp["properties"].iloc[0], dict):
            df_mbp = pd.DataFrame(df_mbp["properties"].tolist())

        c_mid = pick_col(df_mbp, ["id_mbp", "mbp_id", "id", "kode_mbp", "mbp"])
        c_mnama = pick_col(df_mbp, ["nama", "name", "pic", "nama_pic", "operator", "nama_mbp"])
        c_mnop = pick_col(df_mbp, ["nop", "nop_name", "nama_nop", "area"])
        c_mto = pick_col(df_mbp, ["to", "cluster", "sub_area"])
        c_mstatus = pick_col(df_mbp, ["status", "status_mbp", "kondisi", "state"])
        c_msite = pick_col(df_mbp, ["site_id", "siteid", "backup_site", "current_site", "site"])
        c_mdampak = pick_col(df_mbp, ["dampak", "terdampak", "impact", "jumlah_terdampak", "affected_count", "count"])
        c_mlat = pick_col(df_mbp, ["lat", "latitude", "y"])
        c_mlon = pick_col(df_mbp, ["lon", "lng", "longitude", "x"])

        # jam update dari sumber MBP (bila ada) -> UTC, supaya bisa disamakan zonanya
        c_mtime = detect_time_col(df_mbp)
        mbp_time_utc = to_utc_series(df_mbp[c_mtime], source_tz_label) if c_mtime else None

        nested_site_col = None
        for col in df_mbp.columns:
            if col.lower() in ["terdampak_sites", "affected_sites", "sites_terdampak", "sites", "nearby_sites", "site_list", "list_site"]:
                nested_site_col = col
                break
        if not nested_site_col:
            for col in df_mbp.columns:
                sample_vals = df_mbp[col].dropna().tolist()
                if sample_vals and isinstance(sample_vals[0], list):
                    nested_site_col = col
                    break

        radius_km = 15.0
        if isinstance(raw_json, dict):
            for rk in ["radius", "radius_km", "max_radius", "jarak_max"]:
                if rk in raw_json:
                    try:
                        radius_km = float(raw_json[rk])
                    except Exception:
                        pass

        processed_rows = []
        for idx, row in df_mbp.iterrows():
            mbp_id = str(row[c_mid]).strip() if c_mid and pd.notna(row[c_mid]) else f"MBP-{idx+1}"
            pic_name = str(row[c_mnama]).strip() if c_mnama and pd.notna(row[c_mnama]) else "-"
            nop_val = str(row[c_mnop]).strip().upper() if c_mnop and pd.notna(row[c_mnop]) else "-"
            to_val = str(row[c_mto]).strip() if c_mto and pd.notna(row[c_mto]) else "-"
            status_val = str(row[c_mstatus]).strip() if c_mstatus and pd.notna(row[c_mstatus]) else "-"
            active_site = str(row[c_msite]).strip() if c_msite and pd.notna(row[c_msite]) and str(row[c_msite]).strip() not in ["", "None", "null", "nan"] else "-"
            raw_dampak = row[c_mdampak] if c_mdampak else None

            affected_list = []

            # 1. Jika ada list nested site langsung di JSON MBP
            if nested_site_col and isinstance(row.get(nested_site_col), list):
                for item in row[nested_site_col]:
                    if isinstance(item, dict):
                        s_id = str(item.get("site_id") or item.get("siteid") or item.get("id") or "-").strip()
                        s_nm = str(item.get("site_name") or item.get("name") or site_name_lookup.get(s_id, "-")).strip()
                        dist = item.get("distance") or item.get("jarak") or "-"
                        affected_list.append({"Site ID": s_id, "Site Name": s_nm, "Jarak (KM)": dist})
                    else:
                        s_id = str(item).strip()
                        affected_list.append({"Site ID": s_id, "Site Name": site_name_lookup.get(s_id, "-"), "Jarak (KM)": "-"})

            # 2. Jika sedang Backup Start / On the way dengan Site ID aktif
            if active_site != "-" and not any(x["Site ID"] == active_site for x in affected_list):
                affected_list.insert(0, {
                    "Site ID": active_site,
                    "Site Name": site_name_lookup.get(active_site, "(Site Tujuan Backup)"),
                    "Jarak (KM)": "Target Backup"
                })

            # 3. Jika belum ada list detail site, cari dari df_sites berdasarkan koordinat terdekat
            mlat = row.get(c_mlat) if c_mlat else None
            mlon = row.get(c_mlon) if c_mlon else None
            if len(affected_list) == 0 and not df_sites.empty and c_mlat and c_mlon:
                if pd.notna(mlat) and pd.notna(mlon):
                    cand_sites = df_sites[df_sites["NOP"] == nop_val].copy() if nop_val != "-" else df_sites.copy()
                    if cand_sites.empty:
                        cand_sites = df_sites.copy()

                    dists = []
                    for _, srow in cand_sites.iterrows():
                        d = haversine_km(mlat, mlon, srow["_lat"], srow["_lon"])
                        if d is not None:
                            dists.append((d, srow["Site ID"], srow["Site Name"], srow["Aging"]))
                    dists.sort(key=lambda x: x[0])

                    target_n = None
                    if raw_dampak is not None:
                        digits = "".join(ch for ch in str(raw_dampak) if ch.isdigit())
                        if digits:
                            target_n = int(digits)

                    if target_n is not None and target_n > 0:
                        selected_dists = dists[:target_n]
                    else:
                        selected_dists = [x for x in dists if x[0] <= radius_km]

                    for d_km, s_id, s_nm, s_ag in selected_dists:
                        affected_list.append({
                            "Site ID": s_id,
                            "Site Name": s_nm,
                            "Jarak (KM)": round(d_km, 2),
                            "Aging": s_ag
                        })

            is_terdampak = False
            if "backup" in status_val.lower() or "on the way" in status_val.lower():
                is_terdampak = True
                dampak_label = f"Terdampak ({len(affected_list)})" if "on the way" in status_val.lower() and len(affected_list) > 0 else "Terdampak (Backup)"
            elif len(affected_list) > 0:
                is_terdampak = True
                dampak_label = f"Terdampak ({len(affected_list)})"
            elif raw_dampak is not None and ("terdampak" in str(raw_dampak).lower() or (str(raw_dampak).isdigit() and int(raw_dampak) > 0)):
                is_terdampak = True
                dampak_label = f"Terdampak ({raw_dampak})"
            else:
                dampak_label = "Tidak Terdampak (0)"

            if affected_list:
                site_summary = ", ".join([f"{x['Site ID']} ({x['Site Name']})" if x["Site Name"] != "-" else x["Site ID"] for x in affected_list])
            else:
                site_summary = "-"

            mbp_site_details[mbp_id] = affected_list
            processed_rows.append({
                "NOP": nop_val,
                "TO": to_val,
                "ID MBP": mbp_id,
                "Nama PIC": pic_name,
                "Status MBP": status_val,
                "Site Aktif": active_site,
                "Dampak": dampak_label,
                "Jml Site Terdampak": len(affected_list),
                "Daftar Site ID Terdampak": site_summary,
                "_is_terdampak": is_terdampak,
                "_lat": pd.to_numeric(mlat, errors="coerce") if mlat is not None else np.nan,
                "_lon": pd.to_numeric(mlon, errors="coerce") if mlon is not None else np.nan,
                "_updated_utc": mbp_time_utc.get(idx, pd.NaT) if mbp_time_utc is not None else pd.NaT,
            })

        df_mbp_clean = pd.DataFrame(processed_rows)
    else:
        df_mbp_clean = pd.DataFrame()

    debug_meta = {
        "mbp_source_key": mbp_key_name,
        "site_source_key": site_key_name,
        "mbp_time_column": c_mtime,
        "all_keys_found": {k: len(v) for k, v in all_lists.items()}
    }
    return df_sites, df_mbp_clean, mbp_site_details, debug_meta


def load_enom(user, password, cookie, source_tz_label) -> dict:
    raw = fetch_enom_raw(user, password, cookie)
    df_sites, df_mbp, details, meta = parse_enom_datasets(raw, source_tz_label)
    return {"raw": raw, "df_sites": df_sites, "df_mbp": df_mbp, "details": details, "meta": meta}


# ==========================================
# 8. MANAJER DATA: PARALEL + CACHE BERSAMA + FALLBACK
# ==========================================
@st.cache_resource
def _shared_state() -> dict:
    """Dipakai bersama semua sesi/pengunjung: satu fetch melayani semua orang."""
    return {k: {"lock": threading.Lock(), "value": None, "ok_at": None,
                "next_try": 0.0, "error": None, "error_at": None, "took": None}
            for k in SOURCE_TTL}


def _refresh_one(state: dict, ttl: int, loader, force: bool):
    if not force and time.time() < state["next_try"]:
        return
    with state["lock"]:
        if not force and time.time() < state["next_try"]:
            return  # sesi lain baru saja memperbarui
        t0 = time.time()
        try:
            state["value"] = loader()
            state["ok_at"] = time.time()
            state["error"] = None
            state["next_try"] = time.time() + ttl
        except Exception as exc:  # data lama tetap dipakai, error ditampilkan di header
            state["error"] = f"{type(exc).__name__}: {exc}"
            state["error_at"] = time.time()
            state["next_try"] = time.time() + min(ttl, 15)
        finally:
            state["took"] = time.time() - t0


def refresh_all(force: bool = False):
    states = _shared_state()
    user, password, cookie = _secret("ENOM_USER"), _secret("ENOM_PASS"), _secret("ENOM_COOKIE")
    mbp_tz = _secret("ENOM_SOURCE_TZ", "WIB")
    if mbp_tz not in TZ_HOURS:
        mbp_tz = "WIB"
    loaders = {
        "sitedown": load_sitedown,
        "enom": lambda: load_enom(user, password, cookie, mbp_tz),
    }
    now = time.time()
    due = [k for k in loaders if force or now >= states[k]["next_try"]]
    if not due:
        return
    with ThreadPoolExecutor(max_workers=len(due)) as pool:  # kedua web diambil bersamaan
        futures = [pool.submit(_refresh_one, states[k], SOURCE_TTL[k], loaders[k], force) for k in due]
        for f in futures:
            f.result()


def get_source(key: str) -> dict:
    s = _shared_state()[key]
    return {"value": s["value"], "ok_at": s["ok_at"], "error": s["error"],
            "error_at": s["error_at"], "took": s["took"]}


# ==========================================
# 9. KOMPONEN UI
# ==========================================
def _st_version() -> tuple:
    try:
        return tuple(int(x) for x in re.findall(r"\d+", st.__version__)[:2])
    except Exception:
        return (0, 0)


# Streamlit >= 1.50 memakai width="stretch"; versi lama memakai use_container_width=True.
USE_WIDTH_STRETCH = _st_version() >= (1, 50)


def stretch(fn, *args, **kwargs):
    """Lebarkan elemen penuh. Kompatibel dengan Streamlit lama maupun baru."""
    if USE_WIDTH_STRETCH:
        try:
            return fn(*args, width="stretch", **kwargs)
        except TypeError:  # elemen ini belum punya parameter width
            pass
    return fn(*args, use_container_width=True, **kwargs)


def kpi_card(label, value, sub="", color="#64748b"):
    return (f'<div class="kpi" style="--c:{color}"><div class="l">{html.escape(str(label))}</div>'
            f'<div class="v">{value}</div><div class="s">{html.escape(str(sub))}</div></div>')


def chip(text, color):
    return f'<span class="chip"><span class="dot" style="background:{color}"></span>{html.escape(text)}</span>'


def render_pydeck(data: pd.DataFrame, tooltip: str, radius: int = 900, height: int = 460):
    """data wajib punya kolom: lat, lon, color ([r,g,b,a])."""
    if data.empty:
        st.info("Tidak ada koordinat yang bisa ditampilkan.")
        return
    if pdk is None:
        stretch(st.map, data.rename(columns={"lat": "latitude", "lon": "longitude"})[["latitude", "longitude"]])
        return
    layer = pdk.Layer("ScatterplotLayer", data=data, get_position="[lon, lat]", get_fill_color="color",
                      get_radius=radius, radius_min_pixels=3, radius_max_pixels=14, pickable=True)
    view = pdk.ViewState(latitude=float(data["lat"].mean()), longitude=float(data["lon"].mean()), zoom=5.3)
    deck = pdk.Deck(layers=[layer], initial_view_state=view, tooltip={"text": tooltip}, height=height)
    stretch(st.pydeck_chart, deck)


def to_excel_bytes(sheets: dict) -> bytes:
    from openpyxl.styles import Alignment, Font, PatternFill
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        wrote = False
        for name, frame in sheets.items():
            if frame is None or frame.empty:
                continue
            frame.to_excel(writer, sheet_name=name[:31], index=False)
            wrote = True
        if not wrote:
            pd.DataFrame({"Info": ["Tidak ada data"]}).to_excel(writer, sheet_name="Kosong", index=False)
        header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)
        for ws in writer.sheets.values():
            for cell in ws[1]:
                cell.fill, cell.font = header_fill, header_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            for col in ws.columns:
                max_len = max((len(str(c.value or "")) for c in col[:300]), default=10)
                ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 55)
            ws.freeze_panes = "A2"
    return output.getvalue()


def enrich_mbp(df_mbp: pd.DataFrame, remarks_db: dict, tz_label: str) -> pd.DataFrame:
    if df_mbp is None or df_mbp.empty:
        return pd.DataFrame()
    df = df_mbp.copy()
    df["Status Backup"] = df["ID MBP"].map(lambda x: remarks_db.get(x, {}).get("status_backup", "Belum Dicek"))
    df["Problem / Kendala"] = df["ID MBP"].map(lambda x: remarks_db.get(x, {}).get("problem", ""))
    df["Last Update"] = df["ID MBP"].map(lambda x: remarks_db.get(x, {}).get("updated_at", "-"))
    if "_updated_utc" in df.columns and df["_updated_utc"].notna().any():
        df["Update Sumber"] = df["_updated_utc"].map(lambda t: fmt_short(t, tz_label))
    return df


# ==========================================
# 10. TAB 1: MBP TRACKING
# ==========================================
def render_mbp_tab(enom: dict, enriched: pd.DataFrame, nop: str, tz_label: str, compact: bool):
    if enom["value"] is None:
        st.error(f"Data MBP belum bisa diambil. {enom['error'] or ''}")
        st.caption("Pastikan ENOM_USER dan ENOM_PASS sudah diisi di st.secrets.")
        return
    val = enom["value"]
    df_sites, df_mbp, details = val["df_sites"], enriched, val["details"]
    if df_mbp.empty and df_sites.empty:
        st.warning("Data JSON MBP belum terbaca. Periksa bagian Debug di bawah.")
        with st.expander("Isi data.json"):
            st.json(val["raw"])
        return

    if df_mbp.empty:
        st.info("Belum ada data unit MBP pada data.json.")
        return

    view_all = df_mbp if nop == "SEMUA NOP" else df_mbp[df_mbp["NOP"] == nop]
    view = view_all[view_all["_is_terdampak"]].copy()
    n_site_mbp = 0
    if not df_sites.empty:
        n_site_mbp = len(df_sites) if nop == "SEMUA NOP" else int((df_sites["NOP"] == nop).sum())

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Unit MBP", len(view_all))
    m2.metric("🚨 MBP Terdampak", len(view))
    m3.metric("✅ Bisa Dibackup", int((view["Status Backup"] == "Bisa Dibackup").sum()))
    m4.metric("❌ Tidak Bisa", int((view["Status Backup"] == "Tidak Bisa Dibackup").sum()))
    m5.metric("Site Down (data MBP)", n_site_mbp)

    # ---- Peta posisi MBP ----
    pts = view_all.dropna(subset=["_lat", "_lon"])
    pts = pts[(pts["_lat"].abs() > 0.01) & (pts["_lon"].abs() > 0.01)]
    if not pts.empty:
        with st.expander(f"🗺️ Posisi MBP ({len(pts)} unit)", expanded=not compact):
            m = pd.DataFrame({
                "lat": pts["_lat"], "lon": pts["_lon"],
                "color": [[239, 68, 68, 210] if t else [59, 130, 246, 200] for t in pts["_is_terdampak"]],
                "info": pts["ID MBP"] + " · " + pts["Nama PIC"] + " · " + pts["Status MBP"],
            })
            render_pydeck(m, "{info}", radius=1200, height=420 if not compact else 320)
            st.caption("🔴 MBP terdampak · 🔵 MBP lainnya")

    # ---- Daftar MBP terdampak + remark ----
    st.subheader(f"📋 MBP Terdampak & Site ID Terdampak · {nop}")
    if view.empty:
        st.info("Tidak ada MBP terdampak pada wilayah NOP yang dipilih.")
    else:
        view = view.sort_values("ID MBP")
        display_cols = ["ID MBP", "Nama PIC", "NOP", "Status MBP", "Dampak", "Daftar Site ID Terdampak",
                        "Status Backup", "Problem / Kendala", "Last Update"]
        if "Update Sumber" in view.columns:
            display_cols.insert(5, "Update Sumber")
        locked = [c for c in display_cols if c not in ("Status Backup", "Problem / Kendala")]

        # key ikut daftar ID: bila anggota daftar berubah saat auto-refresh, editan lama tidak salah baris
        sig = hashlib.md5("|".join(view["ID MBP"]).encode()).hexdigest()[:8]
        edited_df = stretch(
            st.data_editor,
            view[display_cols], hide_index=True, disabled=locked,
            column_config={
                "ID MBP": st.column_config.TextColumn("ID MBP", width="small"),
                "Nama PIC": st.column_config.TextColumn("Nama PIC MBP", width="medium"),
                "Daftar Site ID Terdampak": st.column_config.TextColumn("Site ID & Nama Site Terdampak", width="large"),
                "Status Backup": st.column_config.SelectboxColumn(
                    "Status Backup", options=["Belum Dicek", "Bisa Dibackup", "Tidak Bisa Dibackup", "Sedang Backup"],
                    required=True, width="medium"),
                "Problem / Kendala": st.column_config.TextColumn(
                    "Problem / Kendala Lapangan", width="large",
                    help="Contoh: Akses banjir, Genset rusak, Jarak jauh, BBM habis"),
            },
            key=f"editor_mbp_{sig}",
        )
        if stretch(st.button, "💾 Simpan Remark & Status Backup", key="btn_save_remark"):
            remarks_db = load_remarks()
            now_str = datetime.now(tzinfo_of(tz_label)).strftime("%Y-%m-%d %H:%M") + f" {tz_label}"
            for _, row in edited_df.iterrows():
                remarks_db[str(row["ID MBP"])] = {
                    "status_backup": row["Status Backup"],
                    "problem": str(row["Problem / Kendala"]).strip(),
                    "updated_at": now_str,
                }
            save_remarks(remarks_db)
            st.success("✅ Remark berhasil disimpan!")
            st.rerun()

        with st.expander("🔎 Rincian Daftar Site Down per Unit MBP"):
            ids = view["ID MBP"].tolist()
            names = dict(zip(view["ID MBP"], view["Nama PIC"] + " (" + view["Dampak"] + ")"))
            pilih = st.selectbox("Pilih Unit MBP:", ids, format_func=lambda x: f"{x} — {names.get(x, '')}",
                                 key="sel_mbp_detail")
            detail_list = details.get(pilih, [])
            if detail_list:
                stretch(st.dataframe, pd.DataFrame(detail_list), hide_index=True)
            else:
                st.write("Belum ada rincian koordinat/site ID untuk MBP ini.")

    with st.expander(f"Semua unit MBP · {nop} ({len(view_all)})"):
        cols = [c for c in ["ID MBP", "Nama PIC", "NOP", "Status MBP", "Site Aktif", "Dampak", "Update Sumber"]
                if c in view_all.columns]
        stretch(st.dataframe, view_all[cols].sort_values("ID MBP"), hide_index=True)


# ==========================================
# 11. TAB 2: SITE DOWN REALTIME
# ==========================================
STATUS_LABEL = {"Down": "🔴 Down", "Potential Down": "🟠 Potential", "Up": "🟢 Up"}
STATUS_FILTERS = {
    "Down + Potential": ["Down", "Potential Down"],
    "Down": ["Down"],
    "Potential": ["Potential Down"],
    "Up": ["Up"],
    "Semua": ["Down", "Potential Down", "Up"],
}


def render_sitedown_tab(sdst: dict, nop: str, tz_label: str, compact: bool):
    if sdst["value"] is None:
        st.error(f"Data Site Down belum bisa diambil. {sdst['error'] or ''}")
        return
    sd = sdst["value"]
    df = sd["sites"]
    scope = df if nop == "SEMUA NOP" else df[df["nop"] == nop]

    # ---- Rekap per NOP ----
    piv = (df.pivot_table(index="nop", columns="status", values="site_id", aggfunc="count", fill_value=0)
           .reindex(columns=["Down", "Potential Down", "Up"], fill_value=0))
    piv["Total"] = piv.sum(axis=1)
    piv["% Down"] = (piv["Down"] / piv["Total"].replace(0, np.nan) * 100).round(1).fillna(0)
    piv = piv.reset_index().rename(columns={"nop": "NOP"}).sort_values("Down", ascending=False)

    with st.expander("📊 Rekap per NOP", expanded=nop == "SEMUA NOP"):
        c1, c2 = st.columns([3, 2])
        with c1:
            melt = piv.melt(id_vars="NOP", value_vars=["Down", "Potential Down"], var_name="Status", value_name="Site")
            chart = alt.Chart(melt).mark_bar(cornerRadiusEnd=3).encode(
                y=alt.Y("NOP:N", sort="-x", title=None),
                x=alt.X("Site:Q", title="Jumlah site", axis=alt.Axis(tickMinStep=1)),
                color=alt.Color("Status:N", scale=alt.Scale(domain=["Down", "Potential Down"],
                                                            range=[COLOR_DOWN, COLOR_POT]),
                                legend=alt.Legend(orient="bottom", title=None)),
                tooltip=["NOP", "Status", "Site"],
            ).properties(height=max(180, 34 * len(piv)))
            stretch(st.altair_chart, chart)
        with c2:
            stretch(st.dataframe, piv, hide_index=True)

    # ---- Filter ----
    f1, f2 = st.columns([3, 2])
    status_choice = f1.radio("Status", list(STATUS_FILTERS), horizontal=True, key="sd_status")
    query = f2.text_input("Cari Site ID / nama / RCA", key="sd_query", placeholder="mis. KKP104 atau banjir")
    with st.expander("Filter lanjutan"):
        g1, g2, g3 = st.columns(3)
        f_kab = g1.multiselect("Kabupaten", sorted(scope["kabupaten"].unique()), key="sd_kab")
        f_cls = g2.multiselect("Site Class", sorted(scope["site_class"].unique()), key="sd_cls")
        f_hub = g3.multiselect("Hub / Non Hub", sorted(scope["hub_label"].unique()), key="sd_hub")
        g4, g5, g6 = st.columns(3)
        f_own = g4.multiselect("Tower Owner", sorted(scope["tower_owner"].unique()), key="sd_own")
        f_pwr = g5.multiselect("Tipe Power", sorted(scope["power_type"].unique()), key="sd_pwr")
        f_grd = g6.multiselect("Grid", sorted(scope["grid"].unique()), key="sd_grd")

    view = scope[scope["status"].isin(STATUS_FILTERS[status_choice])]
    for col, sel in (("kabupaten", f_kab), ("site_class", f_cls), ("hub_label", f_hub),
                     ("tower_owner", f_own), ("power_type", f_pwr), ("grid", f_grd)):
        if sel:
            view = view[view[col].isin(sel)]
    if query.strip():
        q = query.strip()
        hay = (view["site_id"] + " " + view["site_name"] + " " + view["rca"] + " " + view["kabupaten"]
               + " " + view["kecamatan"] + " " + view["alarm_all"])
        view = view[hay.str.contains(re.escape(q), case=False, na=False)]
    view = view.sort_values("durasi_menit", ascending=False, na_position="last")

    n_down = int((view["status"] == "Down").sum())
    n_pot = int((view["status"] == "Potential Down").sum())
    st.caption(f"Menampilkan **{len(view):,}** site · 🔴 {n_down} Down · 🟠 {n_pot} Potential · wilayah: {nop}")

    # ---- Peta ----
    show_map = st.toggle("🗺️ Tampilkan peta", value=not compact, key="sd_map")
    if show_map:
        pts = view.dropna(subset=["latitude", "longitude"])
        pts = pts[(pts["latitude"].abs() > 0.01) & (pts["longitude"].abs() > 0.01)]
        palette = {"Down": [239, 68, 68, 220], "Potential Down": [245, 158, 11, 210], "Up": [34, 197, 94, 150]}
        m = pd.DataFrame({
            "lat": pts["latitude"], "lon": pts["longitude"],
            "color": pts["status"].map(palette),
            "info": pts["site_id"] + " · " + pts["site_name"] + "\n" + pts["status"] + " · " + pts["durasi"],
        })
        render_pydeck(m, "{info}", radius=1000, height=320 if compact else 460)

    # ---- Tabel ----
    out = view.copy()
    out["Status"] = out["status"].map(STATUS_LABEL).fillna(out["status"])
    if compact:
        cols = {"Status": "Status", "site_id": "Site ID", "site_name": "Site Name", "durasi": "Down Time", "rca": "RCA"}
    else:
        cols = {"Status": "Status", "site_id": "Site ID", "site_name": "Site Name", "nop": "NOP",
                "site_class": "Site Class", "kabupaten": "Kabupaten", "kecamatan": "Kecamatan",
                "tower_owner": "Tower Owner", "power_type": "Tipe Power", "grid": "Grid",
                "hub_label": "Hub/Non Hub", "simpul_4g": "Simpul 4G", "durasi": "Down Time",
                "alarm_all": "Alarm", "rca": "RCA"}
    table = out[list(cols)].rename(columns=cols)
    stretch(st.dataframe, table, hide_index=True, height=min(38 * (len(table) + 1) + 3, 560),
            column_config={"RCA": st.column_config.TextColumn("RCA", width="large"),
                           "Site Name": st.column_config.TextColumn("Site Name", width="medium")})

    # ---- Ringkasan alarm ----
    act = view[view["status"] != "Up"]
    if not act.empty:
        with st.expander("Ringkasan alarm utama (Down + Potential)"):
            top = (act[act["alarm_name"] != "-"].groupby("alarm_name").size().sort_values(ascending=False)
                   .head(10).reset_index(name="Site").rename(columns={"alarm_name": "Alarm"}))
            if not top.empty:
                bar = alt.Chart(top).mark_bar(cornerRadiusEnd=3, color=COLOR_BLUE).encode(
                    y=alt.Y("Alarm:N", sort="-x", title=None), x=alt.X("Site:Q", axis=alt.Axis(tickMinStep=1)),
                    tooltip=["Alarm", "Site"]).properties(height=max(120, 28 * len(top)))
                stretch(st.altair_chart, bar)

    # ---- Unduh ----
    stamp = datetime.now(tzinfo_of(tz_label)).strftime("%Y%m%d_%H%M")
    if len(table) <= 3000:
        stretch(st.download_button, "📥 Unduh tabel (.xlsx)", data=to_excel_bytes({"Site_Down": table}),
                file_name=f"SiteDown_{stamp}{tz_label}.xlsx", key="dl_sd",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    else:
        stretch(st.download_button, "📥 Unduh tabel (.csv)", data=table.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"SiteDown_{stamp}{tz_label}.csv", key="dl_sd_csv", mime="text/csv")


# ==========================================
# 12. TAB 3: TREND DOWN
# ==========================================
TREND_GROUPS = {
    "Total": None, "Kabupaten": "kabupaten", "Kecamatan": "kecamatan", "Site Class": "site_class",
    "Hub / Non Hub": "hub_label", "Simpul Telkom": "simpul_telkom", "Grid": "grid", "B2B": "b2b", "NOP": "nop",
}
TREND_WINDOWS = {"6 Jam": 6, "24 Jam": 24, "7 Hari": 168, "Semua": None}


def compute_trend(sd: dict, nop: str, group_label: str, mode: str, window_label: str):
    """Hitung jumlah site Down per snapshot. Status 'Down' saja (sama seperti grafik dashboard sumber)."""
    snaps, long, sites = sd["snaps"], sd["trend_long"], sd["sites"]
    if snaps.empty:
        return None
    hours = TREND_WINDOWS[window_label]
    anchored = False
    if hours is None:
        win = snaps
    else:
        win = snaps[snaps["ts"] >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=hours)]
        if win.empty:  # sumber belum update dalam rentang itu: ikat ke snapshot terakhir
            win = snaps[snaps["ts"] >= snaps["ts"].max() - pd.Timedelta(hours=hours)]
            anchored = True
    idx = pd.DatetimeIndex(win["ts"])
    sub = long[long["ts"].isin(idx)]
    scope_sites = sites if nop == "SEMUA NOP" else sites[sites["nop"] == nop]
    if nop != "SEMUA NOP":
        sub = sub[sub["nop"] == nop]

    gcol = TREND_GROUPS[group_label]
    if gcol is None:
        wide = sub.groupby("ts").size().reindex(idx, fill_value=0).to_frame("Total")
    else:
        wide = sub.groupby(["ts", gcol]).size().unstack(fill_value=0).reindex(idx, fill_value=0)
        wide = wide.reindex(columns=sorted(set(wide.columns) | set(scope_sites[gcol].unique())), fill_value=0)
    wide.index.name = "ts"

    if mode == "Broadcast 3 jam":  # nilai terakhir di tiap blok 3 jam (blok mengikuti jam bulat UTC)
        wide = wide.groupby(wide.index.floor(pd.offsets.Hour(3))).last()
        wide.index.name = "ts"
    return wide, anchored


def render_trend_tab(sdst: dict, nop: str, tz_label: str, compact: bool):
    if sdst["value"] is None:
        st.error(f"Data Site Down belum bisa diambil. {sdst['error'] or ''}")
        return
    sd = sdst["value"]
    if sd["snaps"].empty:
        st.info("Sumber belum punya riwayat trend (trend_history kosong).")
        return

    c1, c2, c3 = st.columns([2, 2, 2])
    group_label = c1.selectbox("Kelompokkan per", list(TREND_GROUPS), index=1, key="tr_group")
    mode = c2.radio("Mode", ["Per Update", "Broadcast 3 jam"], horizontal=True, key="tr_mode")
    window_label = c3.radio("Rentang", list(TREND_WINDOWS), index=1, horizontal=True, key="tr_win")

    res = compute_trend(sd, nop, group_label, mode, window_label)
    if res is None:
        st.info("Belum ada snapshot trend.")
        return
    wide, anchored = res
    total = wide.sum(axis=1)
    last_n = int(total.iloc[-1])
    prev_n = int(total.iloc[-2]) if len(total) > 1 else None

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Down (snapshot terakhir)", last_n,
              delta=None if prev_n is None else last_n - prev_n, delta_color="inverse")
    k2.metric("Puncak", int(total.max()))
    k3.metric("Rata-rata", f"{total.mean():.1f}")
    k4.metric("Snapshot", len(wide))

    # top-N seri
    if group_label == "Total" or wide.shape[1] <= 3:
        max_series = wide.shape[1]
    else:
        max_series = st.slider("Jumlah seri ditampilkan", 3, min(20, wide.shape[1]),
                               min(8 if compact else 10, wide.shape[1]), key="tr_topn")
    order = sorted(wide.columns, key=lambda c: (-int(wide[c].iloc[-1]), -int(wide[c].max()), str(c)))
    shown = order[:max(int(max_series), 1)]
    if len(order) > len(shown):
        st.caption(f"Menampilkan {len(shown)} dari {len(order)} grup (urut: terbanyak saat ini).")

    tz = tzinfo_of(tz_label)
    disp = wide[shown].copy()
    disp.index = disp.index.tz_convert(tz).tz_localize(None)  # jam dinding pada zona terpilih
    disp.index.name = "waktu"
    long_df = disp.reset_index().melt(id_vars="waktu", var_name="Grup", value_name="Site Down")
    long_df["Grup"] = long_df["Grup"].astype(str)

    span_h = (disp.index.max() - disp.index.min()).total_seconds() / 3600 if len(disp) > 1 else 0
    tfmt = "%H:%M" if span_h <= 30 else "%d/%m %H:%M"
    base = alt.Chart(long_df).encode(
        x=alt.X("waktu:T", title=f"Waktu ({tz_label})", axis=alt.Axis(format=tfmt, labelAngle=0, labelOverlap=True)),
        y=alt.Y("Site Down:Q", title="Site Down", scale=alt.Scale(zero=True), axis=alt.Axis(tickMinStep=1)),
        color=alt.Color("Grup:N", legend=alt.Legend(orient="bottom", title=None, columns=2 if compact else 4)),
        tooltip=[alt.Tooltip("waktu:T", title=f"Waktu ({tz_label})", format="%d %b %H:%M"),
                 alt.Tooltip("Grup:N"), alt.Tooltip("Site Down:Q")],
    )
    chart = (base.mark_line(strokeWidth=2) + base.mark_point(filled=True, size=45)).properties(
        height=300 if compact else 380)
    stretch(st.altair_chart, chart)

    last_ts = sd["snaps"]["ts"].max()
    snap_row = sd["snaps"].iloc[-1]
    st.caption(
        f"Snapshot terakhir: **{fmt_dt(last_ts, tz_label)}** · {int(snap_row['n_total'])} site Down di sumber"
        + (f" ({len(sd['unmapped_ids'])} ID tidak ada di daftar site saat ini, tidak dihitung per wilayah)"
           if sd["unmapped_ids"] else "")
        + (" · ⚠️ rentang diikat ke snapshot terakhir karena sumber belum update dalam rentang ini." if anchored else ""))

    # tabel ringkas saat ini vs sebelumnya
    cur = wide.iloc[-1]
    prv = wide.iloc[-2] if len(wide) > 1 else cur * 0
    tbl = pd.DataFrame({"Grup": [str(c) for c in wide.columns], "Sekarang": cur.values.astype(int),
                        "Sebelumnya": prv.values.astype(int)})
    tbl["Δ"] = tbl["Sekarang"] - tbl["Sebelumnya"]
    tbl["Tren"] = np.where(tbl["Δ"] > 0, "▲ naik", np.where(tbl["Δ"] < 0, "▼ turun", "• tetap"))
    tbl = tbl.sort_values(["Sekarang", "Grup"], ascending=[False, True])
    with st.expander("Tabel perubahan terakhir", expanded=not compact):
        stretch(st.dataframe, tbl, hide_index=True)

    export = wide.copy()
    export.index = export.index.tz_convert(tz).tz_localize(None).strftime("%Y-%m-%d %H:%M:%S")
    export.index.name = f"Waktu ({tz_label})"
    stretch(st.download_button, "📥 Unduh data trend (.csv)", data=export.reset_index().to_csv(index=False).encode("utf-8-sig"),
            file_name=f"TrendDown_{group_label.replace(' ', '')}_{tz_label}.csv", mime="text/csv", key="dl_trend")


# ==========================================
# 13. HALAMAN LIVE (auto-refresh)
# ==========================================
def render_live(tz_label: str, nop: str, compact: bool):
    refresh_all(False)  # no-op bila cache masih segar
    enom, sdst = get_source("enom"), get_source("sitedown")
    tz = tzinfo_of(tz_label)
    now_utc = datetime.now(timezone.utc)
    now = time.time()

    # ---- chip status sumber ----
    chips = [chip(f"Sekarang {fmt_dt(now_utc, tz_label)}", COLOR_BLUE)]
    if sdst["value"] is not None:
        lu = sdst["value"]["last_updated_utc"]
        age = (now_utc - lu.to_pydatetime()).total_seconds() if lu is not None else 0
        color = COLOR_UP if not sdst["error"] else COLOR_POT
        chips.append(chip(f"Site Down: data sumber {fmt_dt(lu, tz_label)} ({age_text(age)})", color))
        chips.append(chip(f"Sync web {age_text(now - sdst['ok_at'])}", color))
    else:
        chips.append(chip("Site Down: belum ada data", COLOR_DOWN))
    if enom["value"] is not None:
        chips.append(chip(f"MBP: sync {age_text(now - enom['ok_at'])}", COLOR_UP if not enom["error"] else COLOR_POT))
    else:
        chips.append(chip("MBP: belum ada data", COLOR_DOWN))
    st.markdown(f'<div class="chips">{"".join(chips)}</div>', unsafe_allow_html=True)
    for name, src in (("Site Down", sdst), ("MBP", enom)):
        if src["error"]:
            tail = "memakai data terakhir yang berhasil." if src["value"] is not None else "belum ada data tersimpan."
            st.warning(f"{name}: gagal memperbarui ({src['error']}). Aplikasi {tail}")

    if sdst["value"] is None and enom["value"] is None:
        return

    # ---- KPI ----
    remarks_db = load_remarks()
    enriched = enrich_mbp(enom["value"]["df_mbp"], remarks_db, tz_label) if enom["value"] is not None else pd.DataFrame()
    cards = []
    if sdst["value"] is not None:
        df = sdst["value"]["sites"]
        scope = df if nop == "SEMUA NOP" else df[df["nop"] == nop]
        n_down = int((scope["status"] == "Down").sum())
        n_pot = int((scope["status"] == "Potential Down").sum())
        n_up = int((scope["status"] == "Up").sum())
        cards += [kpi_card("Site Down", f"{n_down:,}", nop, COLOR_DOWN),
                  kpi_card("Potential Down", f"{n_pot:,}", "< 12 jam", COLOR_POT),
                  kpi_card("Site Up", f"{n_up:,}", nop, COLOR_UP),
                  kpi_card("Total Site", f"{len(scope):,}", "ZTE", "#64748b")]
    else:
        cards += [kpi_card(t, "–", "", "#64748b") for t in ("Site Down", "Potential Down", "Site Up", "Total Site")]
    if not enriched.empty:
        e = enriched if nop == "SEMUA NOP" else enriched[enriched["NOP"] == nop]
        e = e[e["_is_terdampak"]]
        cards += [kpi_card("MBP Terdampak", len(e), nop, COLOR_BLUE),
                  kpi_card("Bisa Dibackup", int((e["Status Backup"] == "Bisa Dibackup").sum()),
                           f"Belum dicek: {int((e['Status Backup'] == 'Belum Dicek').sum())}", COLOR_UP)]
    else:
        cards += [kpi_card("MBP Terdampak", "–", "", COLOR_BLUE), kpi_card("Bisa Dibackup", "–", "", COLOR_UP)]
    st.markdown(f'<div class="kpi-grid">{"".join(cards)}</div>', unsafe_allow_html=True)

    tab_mbp, tab_sd, tab_tr = st.tabs(["🚛 MBP Tracking", "📡 Site Down Realtime", "📈 Trend Down"])
    with tab_mbp:
        render_mbp_tab(enom, enriched, nop, tz_label, compact)
        render_rekap_unduh(enom, sdst, enriched, tz_label)
    with tab_sd:
        render_sitedown_tab(sdst, nop, tz_label, compact)
    with tab_tr:
        render_trend_tab(sdst, nop, tz_label, compact)

    render_debug(enom, sdst, tz_label)


def render_rekap_unduh(enom, sdst, enriched, tz_label):
    """Rekap per NOP + unduh Excel (laporan lama, ditambah angka Site Down realtime)."""
    if enom["value"] is None:
        return
    df_sites = enom["value"]["df_sites"]
    st.divider()
    st.subheader("📊 Rekap Site Down & MBP Terdampak per NOP")
    terdampak = enriched[enriched["_is_terdampak"]] if not enriched.empty else pd.DataFrame()
    sd_df = sdst["value"]["sites"] if sdst["value"] is not None else pd.DataFrame()
    nop_set = set()
    for frame, col in ((df_sites, "NOP"), (enriched, "NOP"), (sd_df, "nop")):
        if not frame.empty:
            nop_set.update(frame[col].unique())
    nop_set.discard("-")

    rows = []
    for name in sorted(nop_set):
        sub = terdampak[terdampak["NOP"] == name] if not terdampak.empty else pd.DataFrame()
        row = {
            "NOP": name,
            "Site_Down_Realtime": int(((sd_df["nop"] == name) & (sd_df["status"] == "Down")).sum()) if not sd_df.empty else 0,
            "Potential_Realtime": int(((sd_df["nop"] == name) & (sd_df["status"] == "Potential Down")).sum()) if not sd_df.empty else 0,
            "Total_Site_Down_MBP": int((df_sites["NOP"] == name).sum()) if not df_sites.empty else 0,
            "MBP_Terdampak": len(sub),
            "Bisa_Dibackup": int((sub["Status Backup"] == "Bisa Dibackup").sum()) if not sub.empty else 0,
            "Tidak_Bisa_Dibackup": int((sub["Status Backup"] == "Tidak Bisa Dibackup").sum()) if not sub.empty else 0,
            "Belum_Dicek": int((sub["Status Backup"] == "Belum Dicek").sum()) if not sub.empty else 0,
        }
        rows.append(row)
    rekap = pd.DataFrame(rows)
    if rekap.empty:
        return
    rekap = rekap.sort_values("Site_Down_Realtime", ascending=False)
    c_tbl, c_dl = st.columns([3, 1])
    with c_tbl:
        stretch(st.dataframe, rekap, hide_index=True)
    with c_dl:
        export_mbp = terdampak[[c for c in terdampak.columns if not c.startswith("_")]] if not terdampak.empty else pd.DataFrame()
        sites_export = pd.DataFrame()
        if not df_sites.empty:
            sites_export = df_sites[[c for c in df_sites.columns if not c.startswith("_")]]
        sheets = {"Rekap_Per_NOP": rekap, "MBP_Terdampak_Remark": export_mbp, "Detail_Site_Down_MBP": sites_export}
        if not sd_df.empty:
            keep = ["site_id", "site_name", "status", "nop", "kabupaten", "kecamatan", "site_class", "durasi", "alarm_all", "rca"]
            sheets["SiteDown_Realtime"] = sd_df[sd_df["status"] != "Up"][keep].sort_values("durasi", ascending=False)
        stamp = datetime.now(tzinfo_of(tz_label)).strftime("%Y%m%d_%H%M")
        stretch(st.download_button, "📥 Unduh Excel (.xlsx)", data=to_excel_bytes(sheets),
                file_name=f"Report_SiteDown_MBP_{stamp}{tz_label}.xlsx", key="dl_report",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def render_debug(enom, sdst, tz_label):
    with st.expander("🛠️ Status sumber data & pemeriksaan akurasi"):
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**Site Down** · `" + SITEDOWN_URL + "`")
            if sdst["value"] is not None:
                sd = sdst["value"]
                df = sd["sites"]
                counts = df["status"].value_counts().to_dict()
                snap = sd["snaps"].iloc[-1] if len(sd["snaps"]) else None
                st.json({
                    "lastUpdated (asli dari sumber)": sd["last_updated_raw"],
                    f"lastUpdated ({tz_label})": fmt_dt(sd["last_updated_utc"], tz_label),
                    "jumlah site": sd["n_sites"],
                    "status saat ini": counts,
                    "snapshot trend": len(sd["snaps"]),
                    "snapshot terakhir": fmt_dt(snap["ts"], tz_label) if snap is not None else "-",
                    "down di snapshot terakhir (sumber)": int(snap["n_total"]) if snap is not None else None,
                    "Down saat ini (daftar site)": counts.get("Down", 0),
                    "ID trend yang tidak ada di daftar site": sd["unmapped_ids"][:30],
                    "ambil data (detik)": round(sdst["took"] or 0, 2),
                })
        with c2:
            st.markdown("**MBP** · `" + ENOM_DATA_URL + "`")
            if enom["value"] is not None:
                v = enom["value"]
                st.json({"deteksi dataset": v["meta"], "jumlah unit MBP": len(v["df_mbp"]),
                         "ambil data (detik)": round(enom["took"] or 0, 2)})
                if not v["df_mbp"].empty:
                    st.write("**Sample 1 data MBP:**")
                    st.json(json.loads(v["df_mbp"].iloc[0].to_json(date_format="iso", default_handler=str)))
            else:
                st.write(enom["error"] or "Belum ada data.")


# ==========================================
# 14. MAIN
# ==========================================
def make_live(func, interval_s: int):
    frag = getattr(st, "fragment", None) or getattr(st, "experimental_fragment", None)
    if frag is None:
        return func
    try:
        return frag(run_every=interval_s or None)(func)
    except TypeError:
        return func


def main():
    st.markdown(CSS, unsafe_allow_html=True)

    with st.sidebar:
        st.header("⚙️ Pengaturan")
        tz_label = st.radio("Zona waktu tampilan", list(TZ_HOURS), index=0, horizontal=True,
                            help="Semua jam di halaman ini ditampilkan dalam zona ini.")
        interval_label = st.selectbox("Auto-refresh", ["30 detik", "1 menit", "2 menit", "5 menit", "Mati"], index=1)
        compact = st.toggle("Mode HP (ringkas)", value=False,
                            help="Tabel lebih singkat dan peta disembunyikan agar ringan di HP.")
    interval = {"30 detik": 30, "1 menit": 60, "2 menit": 120, "5 menit": 300, "Mati": 0}[interval_label]

    st.markdown(
        '<div class="hero"><h1>⚡ Monitoring Site Down & MBP Kalimantan</h1>'
        '<div class="sub">MBP Tracking · Site Down Realtime · Trend Down — dua sumber data, satu zona waktu</div></div>',
        unsafe_allow_html=True)

    first_load = _shared_state()["sitedown"]["value"] is None and _shared_state()["enom"]["value"] is None
    if first_load:
        with st.spinner("Mengambil data dari 2 sumber..."):
            refresh_all(False)
    else:
        refresh_all(False)

    # ---- pilihan NOP (gabungan dua sumber) ----
    nops = set()
    sd_val, en_val = get_source("sitedown")["value"], get_source("enom")["value"]
    if sd_val is not None:
        nops.update(sd_val["sites"]["nop"].unique())
    if en_val is not None:
        for frame in (en_val["df_mbp"], en_val["df_sites"]):
            if not frame.empty:
                nops.update(frame["NOP"].unique())
    nops.discard("-")
    options = ["SEMUA NOP"] + sorted(nops)
    default_idx = options.index("NOP PALANGKARAYA") if "NOP PALANGKARAYA" in options else 0

    try:
        c1, c2 = st.columns([4, 1], vertical_alignment="bottom")
    except TypeError:  # Streamlit lama
        c1, c2 = st.columns([4, 1])
    selected_nop = c1.selectbox("Wilayah NOP", options, index=default_idx, key="nop_sel")
    if stretch(c2.button, "🔄 Sync"):
        refresh_all(True)
        st.rerun()

    live = make_live(render_live, interval)
    live(tz_label, selected_nop, compact)


main()
