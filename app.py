import streamlit as st
import pandas as pd
import requests
from requests.auth import HTTPBasicAuth
import json
import os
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
# 3. AUTO-FETCH WHOAMI & DATA.JSON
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

    # Panggil whoami.json terlebih dahulu untuk menginisiasi sesi jika dibutuhkan server
    whoami_info = {}
    try:
        w_resp = session.get(WHOAMI_URL, auth=auth, headers=headers, timeout=15)
        if w_resp.status_code == 200 and "application/json" in w_resp.headers.get("Content-Type", ""):
            whoami_info = w_resp.json()
    except Exception:
        pass

    # Ambil data.json
    resp = session.get(DATA_URL, auth=auth, headers=headers, timeout=20)

    # Fallback jika server memakai form login POST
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
    return raw_json, whoami_info, fetch_time


# ==========================================
# 4. SMART JSON PARSER & FLATTENER (MBP + SITE)
# ==========================================
def extract_all_lists(obj, parent_key="root", found=None):
    """Mencari semua array (list of dicts) di dalam struktur JSON sedalam apa pun."""
    if found is None:
        found = {}
    if isinstance(obj, list) and len(obj) > 0 and isinstance(obj[0], dict):
        found[parent_key] = obj
    elif isinstance(obj, dict):
        # Cek jika dict berisi pasangan { "ID": {detail...} }
        dict_values = [v for v in obj.values() if isinstance(v, dict)]
        if len(dict_values) >= 2 and len(dict_values) == len(obj):
            rows = []
            for k, v in obj.items():
                item = {"_key_id": k}
                item.update(v)
                rows.append(item)
            found[parent_key] = rows
        else:
            for k, v in obj.items():
                extract_all_lists(v, parent_key=k, found=found)
    return found


def flatten_mbp_and_sites(records: list) -> pd.DataFrame:
    """
    Jika 1 record MBP memuat nested list site (misal: sites / site_terdampak / affected_sites),
    pecah menjadi 1 baris per site agar Nama MBP & Site Terdampak terlihat berdampingan.
    """
    flattened_rows = []
    for rec in records:
        # GeoJSON support
        base_rec = rec.get("properties", rec) if isinstance(rec, dict) else {}
        if not isinstance(base_rec, dict):
            continue

        # Cari apakah ada sub-list site di dalam record MBP ini
        nested_list_key = None
        for k, v in base_rec.items():
            if isinstance(v, list) and len(v) > 0 and isinstance(v[0], dict):
                nested_list_key = k
                break

        if nested_list_key:
            parent_info = {k: v for k, v in base_rec.items() if k != nested_list_key}
            for child in base_rec[nested_list_key]:
                merged = {}
                # Beri prefix mbp_ jika key parent bentrok dengan key child
                for pk, pv in parent_info.items():
                    if pk in child and pk.lower() not in ["nop", "area", "cluster"]:
                        merged[f"mbp_{pk}"] = pv
                    else:
                        merged[pk] = pv
                merged.update(child)
                flattened_rows.append(merged)
        else:
            flattened_rows.append(base_rec)

    if not flattened_rows:
        return pd.DataFrame()

    df = pd.DataFrame(flattened_rows)

    # Standarisasi nama kolom (termasuk Nama MBP & Site Terdampak)
    col_map = {}
    used_targets = set()

    priority_rules = [
        ("Site ID", ["site_id", "siteid", "id_site", "kode_site", "site_code", "ne_id"]),
        ("Site Name", ["site_name", "sitename", "nama_site", "ne_name", "site"]),
        ("Nama MBP", ["nama_mbp", "mbp_name", "mbp_id", "mbp", "unit_mbp", "genset", "kode_mbp", "mbp_code", "mbp_nama"]),
        ("NOP", ["nop", "nop_name", "nama_nop", "area", "cluster", "region", "kabupaten"]),
        ("Status MBP", ["status_mbp", "mbp_status", "status", "remark_mbp", "kategori", "category", "kondisi", "state"]),
        ("Aging / Down Time", ["aging", "durasi", "down_time", "downtime", "start_time", "alarm_time", "duration"]),
    ]

    for target_name, aliases in priority_rules:
        for col in df.columns:
            if col in col_map:
                continue
            if col.lower().strip() in aliases and target_name not in used_targets:
                col_map[col] = target_name
                used_targets.add(target_name)
                break

    df = df.rename(columns=col_map)

    for req_col in ["NOP", "Nama MBP", "Site ID", "Site Name", "Status MBP"]:
        if req_col not in df.columns:
            df[req_col] = "-"

    for clean_col in ["NOP", "Nama MBP", "Site ID", "Site Name", "Status MBP"]:
        df[clean_col] = df[clean_col].fillna("-").astype(str).str.strip()

    df["NOP"] = df["NOP"].str.upper()
    return df


# ==========================================
# 5. EXPORT EXCEL (.XLSX)
# ==========================================
def generate_excel_report(df_rekap_nop: pd.DataFrame, df_terdampak: pd.DataFrame, df_all: pd.DataFrame) -> bytes:
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df_rekap_nop.to_excel(writer, sheet_name="Rekap_Per_NOP", index=False)
        df_terdampak.to_excel(writer, sheet_name="MBP_Terdampak_Remark", index=False)
        df_all.to_excel(writer, sheet_name="Semua_Data_Web", index=False)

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
                ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 45)

    return output.getvalue()


# ==========================================
# 6. UI DASHBOARD STREAMLIT
# ==========================================
st.title("⚡ Live Site Down & MBP Terdampak Control")

col_top1, col_top2 = st.columns([3, 1])
with col_top2:
    if st.button("🔄 Sync Data Web Sekarang", use_container_width=True):
        fetch_enom_data.clear()
        st.rerun()

try:
    raw_json, whoami_info, last_sync = fetch_enom_data()
    with col_top1:
        st.caption(f"Sumber: `{DATA_URL}` | Auto-refresh: **5 Menit** | Terakhir Sync: **{last_sync}**")
except Exception as e:
    st.error(f"Gagal mengambil `data.json`: {e}")
    st.stop()

# Ekstrak semua daftar array yang ditemukan dalam data.json
detected_lists = extract_all_lists(raw_json)

if not detected_lists:
    st.error("`data.json` berhasil diakses, tetapi tidak ditemukan array data di dalamnya (kemungkinan JSON kosong `{}` atau sesi belum terautentikasi).")
    st.subheader("🔍 Isi Mentah `data.json` & `whoami.json` dari Server:")
    c1, c2 = st.columns(2)
    with c1:
        st.write("**Isi `whoami.json`:**")
        st.json(whoami_info)
    with c2:
        st.write("**Isi `data.json`:**")
        st.json(raw_json)
    st.stop()

# Jika data.json memiliki lebih dari 1 tabel/array (misal: 'site_down' dan 'mbp'), user bisa memilih atau otomatis digabung
list_keys = list(detected_lists.keys())
if len(list_keys) > 1:
    selected_dataset = st.selectbox(
        "Sumber Dataset dalam `data.json`:",
        list_keys,
        format_func=lambda k: f"{k} ({len(detected_lists[k])} baris)"
    )
else:
    selected_dataset = list_keys[0]

df_all = flatten_mbp_and_sites(detected_lists[selected_dataset])

# Kunci unik gabungan (Nama MBP + Site ID) agar remark akurat per kombinasi MBP & Site
df_all["_record_key"] = df_all["Nama MBP"] + " | " + df_all["Site ID"]

remarks_db = load_remarks()
df_all["Status Backup"] = df_all["_record_key"].map(lambda x: remarks_db.get(x, {}).get("status_backup", "Belum Dicek"))
df_all["Problem / Kendala"] = df_all["_record_key"].map(lambda x: remarks_db.get(x, {}).get("problem", ""))
df_all["Last Remark Update"] = df_all["_record_key"].map(lambda x: remarks_db.get(x, {}).get("updated_at", "-"))

# Filter MBP Terdampak
mask_terdampak = df_all["Status MBP"].str.contains("terdampak|impact|down|alarm|off", case=False, na=False)
# Jika tidak ada kata kunci status khusus, tampilkan semua baris yang memiliki Nama MBP aktif
if mask_terdampak.sum() == 0 and (df_all["Nama MBP"] != "-").sum() > 0:
    mask_terdampak = df_all["Nama MBP"] != "-"

df_terdampak = df_all[mask_terdampak].copy()

# Filter NOP
list_nop = ["SEMUA NOP"] + sorted(df_all["NOP"].unique().tolist())
selected_nop = st.selectbox("Filter Wilayah NOP:", list_nop)

if selected_nop != "SEMUA NOP":
    df_view_all = df_all[df_all["NOP"] == selected_nop].copy()
    df_view_terdampak = df_terdampak[df_terdampak["NOP"] == selected_nop].copy()
else:
    df_view_all = df_all.copy()
    df_view_terdampak = df_terdampak.copy()

# ==========================================
# 7. KPI CARDS & DRILL-DOWN MBP TERDAMPAK
# ==========================================
if "show_terdampak_panel" not in st.session_state:
    st.session_state.show_terdampak_panel = True

m1, m2, m3, m4 = st.columns(4)
m1.metric("Total Site Down", len(df_view_all))
m2.metric("🚨 MBP Terdampak", len(df_view_terdampak))
m3.metric("✅ Bisa Dibackup", int((df_view_terdampak["Status Backup"] == "Bisa Dibackup").sum()))
m4.metric("❌ Tidak Bisa Dibackup", int((df_view_terdampak["Status Backup"] == "Tidak Bisa Dibackup").sum()))

if st.button(
    f"🚨 Klik untuk Lihat Nama MBP & Site Terdampak ({len(df_view_terdampak)} Data)",
    type="primary",
    use_container_width=True
):
    st.session_state.show_terdampak_panel = not st.session_state.show_terdampak_panel

if st.session_state.show_terdampak_panel:
    st.subheader(f"📋 Identifikasi Nama MBP & Site Terdampak ({selected_nop})")
    if df_view_terdampak.empty:
        st.info("Tidak ada data MBP terdampak pada filter NOP ini.")
    else:
        # Urutan kolom fokus pada identifikasi: NOP -> Nama MBP -> Site ID -> Site Name -> Status -> Remark
        preferred_cols = ["NOP", "Nama MBP", "Site ID", "Site Name", "Status MBP", "Aging / Down Time"]
        base_cols = [c for c in preferred_cols if c in df_view_terdampak.columns]
        edit_cols = base_cols + ["Status Backup", "Problem / Kendala", "Last Remark Update"]

        edited_df = st.data_editor(
            df_view_terdampak[edit_cols],
            use_container_width=True,
            hide_index=True,
            disabled=base_cols + ["Last Remark Update"],
            column_config={
                "Nama MBP": st.column_config.TextColumn("Nama MBP / Unit", width="medium"),
                "Site ID": st.column_config.TextColumn("Site ID Terdampak", width="small"),
                "Site Name": st.column_config.TextColumn("Nama Site Terdampak", width="medium"),
                "Status Backup": st.column_config.SelectboxColumn(
                    "Status Backup",
                    options=["Belum Dicek", "Bisa Dibackup", "Tidak Bisa Dibackup", "Proses Mobilisasi"],
                    required=True,
                    width="medium"
                ),
                "Problem / Kendala": st.column_config.TextColumn(
                    "Problem / Kendala Lapangan",
                    help="Isi kendala lapangan (misal: Akses banjir, Genset rusak, BBM habis, Jarak jauh)",
                    width="large"
                )
            },
            key="editor_mbp_terdampak"
        )

        if st.button("💾 Simpan Remark & Status Backup", type="secondary"):
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            for _, row in edited_df.iterrows():
                rec_key = f"{row['Nama MBP']} | {row['Site ID']}"
                remarks_db[rec_key] = {
                    "status_backup": row["Status Backup"],
                    "problem": str(row["Problem / Kendala"]).strip(),
                    "updated_at": now_str
                }
            save_remarks(remarks_db)
            st.success("✅ Remark berhasil disimpan!")
            st.rerun()

st.divider()

# ==========================================
# 8. REKAP SITE DOWN PER NOP & DOWNLOAD EXCEL
# ==========================================
st.subheader("📊 Rekap Site Down per NOP (Auto-Update)")

rekap_nop = (
    df_all.groupby("NOP", as_index=False)
    .agg(
        Total_Site_Down=("Site ID", "count"),
        MBP_Terdampak=("_record_key", lambda s: s.isin(df_terdampak["_record_key"]).sum()),
        Bisa_Dibackup=("Status Backup", lambda s: (s == "Bisa Dibackup").sum()),
        Tidak_Bisa_Dibackup=("Status Backup", lambda s: (s == "Tidak Bisa Dibackup").sum()),
        Belum_Dicek=("Status Backup", lambda s: (s == "Belum Dicek").sum()),
    )
    .sort_values(by="Total_Site_Down", ascending=False)
)

col_tbl, col_dl = st.columns([3, 1])
with col_tbl:
    st.dataframe(rekap_nop, use_container_width=True, hide_index=True)

with col_dl:
    export_cols_terdampak = [c for c in df_terdampak.columns if not c.startswith("_")]
    export_cols_all = [c for c in df_all.columns if not c.startswith("_")]
    excel_bytes = generate_excel_report(
        rekap_nop,
        df_terdampak[export_cols_terdampak],
        df_all[export_cols_all]
    )
    file_name = f"Report_SiteDown_MBP_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    st.download_button(
        label="📥 Download File Excel (.xlsx)",
        data=excel_bytes,
        file_name=file_name,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True
    )

with st.expander("🛠️ Debug: Lihat Struktur Key Asli dari `data.json`"):
    st.write("Array yang terdeteksi:", {k: len(v) for k, v in detected_lists.items()})
    st.write("Kolom hasil mapping:", [c for c in df_all.columns if not c.startswith("_")])
    sample_key = selected_dataset
    st.json(detected_lists[sample_key][:2])
