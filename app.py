import streamlit as st
import pandas as pd
import requests
from requests.auth import HTTPBasicAuth
import json
import os
import math
from io import BytesIO
from datetime import datetime

# ==========================================
# 1. KONFIGURASI HALAMAN & CREDENTIALS
# ==========================================
st.set_page_config(
    page_title="Monitoring Site Down & MBP Terdampak",
    page_icon="⚡",
    layout="wide"
)

BASE_URL = "https://mbpkalimantan.enomarea4.com"
DATA_URL = f"{BASE_URL}/data.json"
WHOAMI_URL = f"{BASE_URL}/whoami.json"
REMARKS_FILE = "remarks_mbp_db.json"

USERNAME = st.secrets.get("ENOM_USER", "enom")
PASSWORD = st.secrets.get("ENOM_PASS", "Huawei2026@")
CUSTOM_COOKIE = st.secrets.get("ENOM_COOKIE", "")


# ==========================================
# 2. PENYIMPANAN REMARK (PERSISTENT JSON)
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
# 3. AUTO-FETCH DATA.JSON
# ==========================================
@st.cache_data(ttl=300, show_spinner=False)
def fetch_enom_data():
    session = requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{BASE_URL}/"
    }
    if CUSTOM_COOKIE:
        headers["Cookie"] = CUSTOM_COOKIE

    auth = HTTPBasicAuth(USERNAME, PASSWORD)
    try:
        session.get(WHOAMI_URL, auth=auth, headers=headers, timeout=15)
    except Exception:
        pass

    resp = session.get(DATA_URL, auth=auth, headers=headers, timeout=20)
    if resp.status_code in [401, 403] or "application/json" not in resp.headers.get("Content-Type", ""):
        for login_endpoint in [f"{BASE_URL}/login", f"{BASE_URL}/api/login", f"{BASE_URL}/auth"]:
            try:
                session.post(
                    login_endpoint,
                    data={"username": USERNAME, "password": PASSWORD},
                    headers=headers,
                    timeout=15
                )
                resp = session.get(DATA_URL, headers=headers, timeout=20)
                if resp.status_code == 200 and "application/json" in resp.headers.get("Content-Type", ""):
                    break
            except Exception:
                continue

    resp.raise_for_status()
    raw_json = resp.json()
    fetch_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return raw_json, fetch_time


# ==========================================
# 4. EKSTRAKSI & RELASI MBP <-> SITE DOWN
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


def parse_enom_datasets(raw_json):
    """
    Memisahkan dataset Site Down Reguler (133 site) dan dataset Unit MBP,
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
        # Deteksi array MBP (mengandung MBP-xxx atau key bernama mbp)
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
    mbp_site_details = {}  # { "MBP-098": [ {Site ID, Site Name, Jarak_KM, Aging}, ... ] }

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

        # Cek apakah ada kolom bertipe list (nested sites terdampak) di dalam record MBP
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

        # Radius default dari raw_json jika tersedia (misal radius_km), default 15 km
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

            # 3. Jika belum ada list detail site, cari dari df_sites berdasarkan koordinat terdekat (dalam radius / jumlah dampak)
            if len(affected_list) == 0 and not df_sites.empty and c_mlat and c_mlon:
                mlat, mlon = row.get(c_mlat), row.get(c_mlon)
                if pd.notna(mlat) and pd.notna(mlon):
                    # Filter site down di NOP yang sama (jika NOP cocok)
                    cand_sites = df_sites[df_sites["NOP"] == nop_val].copy() if nop_val != "-" else df_sites.copy()
                    if cand_sites.empty:
                        cand_sites = df_sites.copy()

                    dists = []
                    for _, srow in cand_sites.iterrows():
                        d = haversine_km(mlat, mlon, srow["_lat"], srow["_lon"])
                        if d is not None:
                            dists.append((d, srow["Site ID"], srow["Site Name"], srow["Aging"]))
                    dists.sort(key=lambda x: x[0])

                    # Jika JSON menyebut angka dampak (misal 2, 3, 11), ambil sejumlah itu; jika tidak, ambil dalam radius_km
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

            # Tentukan label Dampak & apakah MBP ini tergolong Terdampak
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

            # Ringkasan teks Site ID terdampak agar langsung terbaca di tabel utama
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
                "_is_terdampak": is_terdampak
            })

        df_mbp_clean = pd.DataFrame(processed_rows)
    else:
        df_mbp_clean = pd.DataFrame()

    debug_meta = {
        "mbp_source_key": mbp_key_name,
        "site_source_key": site_key_name,
        "all_keys_found": {k: len(v) for k, v in all_lists.items()}
    }
    return df_sites, df_mbp_clean, mbp_site_details, debug_meta


# ==========================================
# 5. EXPORT EXCEL (.XLSX)
# ==========================================
def generate_excel_report(df_rekap: pd.DataFrame, df_terdampak: pd.DataFrame, df_sites: pd.DataFrame) -> bytes:
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df_rekap.to_excel(writer, sheet_name="Rekap_Per_NOP", index=False)
        df_terdampak.to_excel(writer, sheet_name="MBP_Terdampak_Remark", index=False)
        if not df_sites.empty:
            cols_s = [c for c in df_sites.columns if not c.startswith("_")]
            df_sites[cols_s].to_excel(writer, sheet_name="Detail_Site_Down", index=False)

        from openpyxl.styles import Font, PatternFill, Alignment
        header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)

        for sheet_name in writer.sheets:
            ws = writer.sheets[sheet_name]
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            for col in ws.columns:
                max_len = max((len(str(cell.value or "")) for cell in col), default=10)
                ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 55)

    return output.getvalue()


# ==========================================
# 6. UI DASHBOARD STREAMLIT
# ==========================================
st.title("⚡ Live Monitoring Site Down & MBP Terdampak")

col_t1, col_t2 = st.columns([3, 1])
with col_t2:
    if st.button("🔄 Sync Data Web Sekarang", use_container_width=True):
        fetch_enom_data.clear()
        st.rerun()

try:
    raw_json, last_sync = fetch_enom_data()
    with col_t1:
        st.caption(f"Sumber: `{DATA_URL}` | Auto-refresh: **5 Menit** | Terakhir Sync: **{last_sync} WITA**")
except Exception as e:
    st.error(f"Gagal mengambil `data.json`: {e}")
    st.stop()

df_sites, df_mbp, mbp_site_details, debug_meta = parse_enom_datasets(raw_json)

if df_sites.empty and df_mbp.empty:
    st.warning("Data JSON belum terbaca. Periksa bagian Debug di bawah.")
    st.json(raw_json)
    st.stop()

# Gabungkan database Remark tersimpan berdasarkan ID MBP
remarks_db = load_remarks()
if not df_mbp.empty:
    df_mbp["Status Backup"] = df_mbp["ID MBP"].map(lambda x: remarks_db.get(x, {}).get("status_backup", "Belum Dicek"))
    df_mbp["Problem / Kendala"] = df_mbp["ID MBP"].map(lambda x: remarks_db.get(x, {}).get("problem", ""))
    df_mbp["Last Update"] = df_mbp["ID MBP"].map(lambda x: remarks_db.get(x, {}).get("updated_at", "-"))
    df_mbp_terdampak = df_mbp[df_mbp["_is_terdampak"]].copy()
else:
    df_mbp_terdampak = pd.DataFrame()

# Filter Wilayah NOP
nop_set = set()
if not df_sites.empty:
    nop_set.update(df_sites["NOP"].unique())
if not df_mbp.empty:
    nop_set.update(df_mbp["NOP"].unique())
nop_set.discard("-")

list_nop = ["SEMUA NOP"] + sorted(list(nop_set))
selected_nop = st.selectbox("Pilih Wilayah NOP:", list_nop, index=list_nop.index("NOP PALANGKARAYA") if "NOP PALANGKARAYA" in list_nop else 0)

if selected_nop != "SEMUA NOP":
    df_sites_view = df_sites[df_sites["NOP"] == selected_nop].copy() if not df_sites.empty else pd.DataFrame()
    df_terdampak_view = df_mbp_terdampak[df_mbp_terdampak["NOP"] == selected_nop].copy() if not df_mbp_terdampak.empty else pd.DataFrame()
else:
    df_sites_view = df_sites.copy()
    df_terdampak_view = df_mbp_terdampak.copy()

# ==========================================
# 7. KPI CARDS & DRILL-DOWN MBP TERDAMPAK
# ==========================================
if "show_terdampak_panel" not in st.session_state:
    st.session_state.show_terdampak_panel = True

m1, m2, m3, m4 = st.columns(4)
m1.metric("Total Site Down", len(df_sites_view))
m2.metric("🚨 MBP Terdampak", len(df_terdampak_view))
m3.metric("✅ Bisa Dibackup", int((df_terdampak_view["Status Backup"] == "Bisa Dibackup").sum()) if not df_terdampak_view.empty else 0)
m4.metric("❌ Tidak Bisa Dibackup", int((df_terdampak_view["Status Backup"] == "Tidak Bisa Dibackup").sum()) if not df_terdampak_view.empty else 0)

if st.button(
    f"🚨 Klik untuk Lihat Siapa MBP-nya, Site ID Terdampak & Isi Remark ({len(df_terdampak_view)} MBP)",
    type="primary",
    use_container_width=True
):
    st.session_state.show_terdampak_panel = not st.session_state.show_terdampak_panel

if st.session_state.show_terdampak_panel:
    st.subheader(f"📋 Daftar MBP Terdampak & Site ID Terdampak ({selected_nop})")
    if df_terdampak_view.empty:
        st.info("Tidak ada MBP terdampak pada wilayah NOP yang dipilih.")
    else:
        display_cols = [
            "ID MBP", "Nama PIC", "NOP", "Status MBP", "Dampak",
            "Daftar Site ID Terdampak", "Status Backup", "Problem / Kendala", "Last Update"
        ]
        locked_cols = ["ID MBP", "Nama PIC", "NOP", "Status MBP", "Dampak", "Daftar Site ID Terdampak", "Last Update"]

        edited_df = st.data_editor(
            df_terdampak_view[display_cols],
            use_container_width=True,
            hide_index=True,
            disabled=locked_cols,
            column_config={
                "ID MBP": st.column_config.TextColumn("ID MBP", width="small"),
                "Nama PIC": st.column_config.TextColumn("Nama PIC MBP", width="medium"),
                "Daftar Site ID Terdampak": st.column_config.TextColumn("Site ID & Nama Site Terdampak", width="large"),
                "Status Backup": st.column_config.SelectboxColumn(
                    "Status Backup",
                    options=["Belum Dicek", "Bisa Dibackup", "Tidak Bisa Dibackup", "Sedang Backup"],
                    required=True,
                    width="medium"
                ),
                "Problem / Kendala": st.column_config.TextColumn(
                    "Problem / Kendala Lapangan",
                    help="Contoh: Akses banjir, Genset rusak, Jarak jauh, BBM habis",
                    width="large"
                )
            },
            key="editor_mbp_terdampak"
        )

        if st.button("💾 Simpan Remark & Status Backup", type="secondary"):
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            for _, row in edited_df.iterrows():
                mid = str(row["ID MBP"])
                remarks_db[mid] = {
                    "status_backup": row["Status Backup"],
                    "problem": str(row["Problem / Kendala"]).strip(),
                    "updated_at": now_str
                }
            save_remarks(remarks_db)
            st.success("✅ Remark berhasil disimpan!")
            st.rerun()

        # Drill-down per MBP untuk melihat detail tabel site-site di dalamnya (misal MBP-098 dengan 11 site)
        with st.expander("🔎 Rincian Daftar Site Down per Unit MBP (Klik untuk buka detail per MBP)"):
            pilih_mbp = st.selectbox(
                "Pilih Unit MBP:",
                df_terdampak_view["ID MBP"].tolist(),
                format_func=lambda x: f"{x} — {df_terdampak_view.loc[df_terdampak_view['ID MBP']==x, 'Nama PIC'].values[0]} ({df_terdampak_view.loc[df_terdampak_view['ID MBP']==x, 'Dampak'].values[0]})"
            )
            detail_list = mbp_site_details.get(pilih_mbp, [])
            if detail_list:
                st.dataframe(pd.DataFrame(detail_list), use_container_width=True, hide_index=True)
            else:
                st.write("Belum ada rincian koordinat/site ID untuk MBP ini.")

st.divider()

# ==========================================
# 8. REKAP SITE DOWN & MBP TERDAMPAK PER NOP
# ==========================================
st.subheader("📊 Rekap Site Down & MBP Terdampak per NOP (Auto-Update)")

rekap_rows = []
for nop_name in sorted(list(nop_set)):
    cnt_down = int((df_sites["NOP"] == nop_name).sum()) if not df_sites.empty else 0
    sub_mbp = df_mbp_terdampak[df_mbp_terdampak["NOP"] == nop_name] if not df_mbp_terdampak.empty else pd.DataFrame()
    cnt_terdampak = len(sub_mbp)
    cnt_bisa = int((sub_mbp["Status Backup"] == "Bisa Dibackup").sum()) if not sub_mbp.empty else 0
    cnt_tidak = int((sub_mbp["Status Backup"] == "Tidak Bisa Dibackup").sum()) if not sub_mbp.empty else 0
    cnt_belum = int((sub_mbp["Status Backup"] == "Belum Dicek").sum()) if not sub_mbp.empty else 0

    rekap_rows.append({
        "NOP": nop_name,
        "Total_Site_Down": cnt_down,
        "MBP_Terdampak": cnt_terdampak,
        "Bisa_Dibackup": cnt_bisa,
        "Tidak_Bisa_Dibackup": cnt_tidak,
        "Belum_Dicek": cnt_belum
    })

rekap_nop = pd.DataFrame(rekap_rows).sort_values(by="Total_Site_Down", ascending=False)

col_tbl, col_dl = st.columns([3, 1])
with col_tbl:
    st.dataframe(rekap_nop, use_container_width=True, hide_index=True)

with col_dl:
    export_mbp = df_mbp_terdampak[[c for c in df_mbp_terdampak.columns if not c.startswith("_")]] if not df_mbp_terdampak.empty else pd.DataFrame()
    excel_bytes = generate_excel_report(rekap_nop, export_mbp, df_sites)
    file_name = f"Report_SiteDown_MBP_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    st.download_button(
        label="📥 Download File Excel (.xlsx)",
        data=excel_bytes,
        file_name=file_name,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True
    )

with st.expander("🛠️ Debug: Struktur Array & Contoh Record `data.json`"):
    st.write("Info Deteksi Dataset:", debug_meta)
    c1, c2 = st.columns(2)
    with c1:
        st.write("**Sample 1 Data MBP:**")
        if not df_mbp.empty:
            st.json(df_mbp.iloc[0].to_dict())
    with c2:
        st.write("**Sample 1 Data Site Down:**")
        if not df_sites.empty:
            st.json(df_sites.iloc[0].to_dict())
