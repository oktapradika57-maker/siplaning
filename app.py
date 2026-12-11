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

# Ambil dari st.secrets jika tersedia, fallback ke default
USERNAME = st.secrets.get("ENOM_USER", "enom")
PASSWORD = st.secrets.get("ENOM_PASS", "Huawei2026@")
CUSTOM_COOKIE = st.secrets.get("ENOM_COOKIE", "")  # Opsional jika pakai session cookie manual


# ==========================================
# 2. FUNGSI PENYIMPANAN REMARK (PERSISTENT)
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
# 3. FUNGSI AUTO-FETCH DATA.JSON
# ==========================================
@st.cache_data(ttl=300, show_spinner=False)  # Auto-update setiap 5 menit (300 detik)
def fetch_enom_data():
    session = requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{BASE_URL}/"
    }
    if CUSTOM_COOKIE:
        headers["Cookie"] = CUSTOM_COOKIE

    # Metode 1: HTTP Basic Auth (paling umum pada arsitektur whoami.json + data.json)
    resp = session.get(DATA_URL, auth=HTTPBasicAuth(USERNAME, PASSWORD), headers=headers, timeout=20)

    # Metode 2: Jika Basic Auth ditolak (401/403) atau mengembalikan HTML login, coba POST login form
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


def normalize_json_to_df(raw_json) -> pd.DataFrame:
    """
    Menyesuaikan struktur JSON (list of dicts atau nested dict) menjadi DataFrame standar.
    """
    records = []
    if isinstance(raw_json, list):
        records = raw_json
    elif isinstance(raw_json, dict):
        # Cari key yang berisi list data site/mbp
        for candidate_key in ["sites", "data", "site_down", "items", "records", "features"]:
            if candidate_key in raw_json and isinstance(raw_json[candidate_key], list):
                records = raw_json[candidate_key]
                break
        if not records:
            # Jika dict keyed by site_id: {"PLK001": {...}, "PLK002": {...}}
            if all(isinstance(v, dict) for v in raw_json.values()):
                for k, v in raw_json.items():
                    row = {"site_id": k}
                    row.update(v)
                    records.append(row)

    if not records:
        return pd.DataFrame()

    # Flatten jika format GeoJSON (properties)
    if isinstance(records[0], dict) and "properties" in records[0]:
        records = [r["properties"] for r in records]

    df = pd.DataFrame(records)

    # Standarisasi nama kolom penting agar fleksibel terhadap variasi key JSON
    col_map = {}
    for col in df.columns:
        c_low = col.lower().strip()
        if c_low in ["site_id", "siteid", "id_site", "kode_site"]:
            col_map[col] = "Site ID"
        elif c_low in ["site_name", "sitename", "nama_site", "name"]:
            col_map[col] = "Site Name"
        elif c_low in ["nop", "nop_name", "nama_nop", "area", "cluster"]:
            col_map[col] = "NOP"
        elif c_low in ["status_mbp", "mbp_status", "status", "remark_mbp", "kategori", "category"]:
            col_map[col] = "Status MBP"
        elif c_low in ["mbp_id", "mbp", "genset", "kode_mbp"]:
            col_map[col] = "MBP ID"
        elif c_low in ["aging", "durasi", "down_time", "downtime", "start_time"]:
            col_map[col] = "Aging / Down Time"

    df = df.rename(columns=col_map)

    # Pastikan kolom wajib tersedia agar UI tidak error
    for req_col in ["Site ID", "Site Name", "NOP", "Status MBP"]:
        if req_col not in df.columns:
            df[req_col] = "-"

    df["Site ID"] = df["Site ID"].astype(str).str.strip()
    df["NOP"] = df["NOP"].astype(str).str.strip().str.upper()
    df["Status MBP"] = df["Status MBP"].astype(str).str.strip()
    return df


# ==========================================
# 4. FUNGSI EXPORT KE EXCEL (.XLSX)
# ==========================================
def generate_excel_report(df_rekap_nop: pd.DataFrame, df_terdampak: pd.DataFrame, df_all: pd.DataFrame) -> bytes:
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df_rekap_nop.to_excel(writer, sheet_name="Rekap_Per_NOP", index=False)
        df_terdampak.to_excel(writer, sheet_name="MBP_Terdampak_Remark", index=False)
        df_all.to_excel(writer, sheet_name="All_Site_Down", index=False)

        # Styling otomatis header & lebar kolom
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
                max_len = 0
                col_letter = col[0].column_letter
                for cell in col:
                    val = str(cell.value or "")
                    if len(val) > max_len:
                        max_len = len(val)
                ws.column_dimensions[col_letter].width = min(max_len + 4, 45)

    return output.getvalue()


# ==========================================
# 5. UI DASHBOARD STREAMLIT
# ==========================================
st.title("⚡ Live Site Down & MBP Terdampak Control")

col_top1, col_top2 = st.columns([3, 1])
with col_top2:
    if st.button("🔄 Sync Data Web Sekarang", use_container_width=True):
        fetch_enom_data.clear()
        st.rerun()

try:
    raw_json, last_sync = fetch_enom_data()
    with col_top1:
        st.caption(f"Sumber: `{DATA_URL}` | Auto-refresh: **Setiap 5 Menit** | Terakhir Sync: **{last_sync} WITA**")
except Exception as e:
    st.error(f"Gagal menarik `data.json` dari server: {e}")
    st.info("Pastikan username/password benar atau tambahkan `ENOM_COOKIE` di Streamlit Secrets jika server menggunakan session cookie.")
    st.stop()

df_all = normalize_json_to_df(raw_json)

if df_all.empty:
    st.warning("Data JSON berhasil diambil, tetapi struktur array kosong atau belum terpetakan.")
    with st.expander("🔍 Lihat Raw JSON dari Server"):
        st.json(raw_json)
    st.stop()

# Gabungkan data live dengan database Remark tersimpan
remarks_db = load_remarks()
df_all["Status Backup"] = df_all["Site ID"].map(lambda x: remarks_db.get(x, {}).get("status_backup", "Belum Dicek"))
df_all["Problem / Kendala"] = df_all["Site ID"].map(lambda x: remarks_db.get(x, {}).get("problem", ""))
df_all["Last Remark Update"] = df_all["Site ID"].map(lambda x: remarks_db.get(x, {}).get("updated_at", "-"))

# Identifikasi baris yang berstatus "Terdampak"
mask_terdampak = df_all["Status MBP"].str.contains("terdampak", case=False, na=False)
df_terdampak = df_all[mask_terdampak].copy()

# Filter NOP di bagian atas
list_nop = ["SEMUA NOP"] + sorted(df_all["NOP"].unique().tolist())
selected_nop = st.selectbox("Filter Wilayah NOP:", list_nop)

if selected_nop != "SEMUA NOP":
    df_view_all = df_all[df_all["NOP"] == selected_nop].copy()
    df_view_terdampak = df_terdampak[df_terdampak["NOP"] == selected_nop].copy()
else:
    df_view_all = df_all.copy()
    df_view_terdampak = df_terdampak.copy()

# ==========================================
# 6. KPI CARDS & TOMBOL DRILL-DOWN TERDAMPAK
# ==========================================
if "show_terdampak_panel" not in st.session_state:
    st.session_state.show_terdampak_panel = True

m1, m2, m3, m4 = st.columns(4)
m1.metric("Total Site Down", len(df_view_all))
m2.metric("🚨 MBP Terdampak", len(df_view_terdampak))
m3.metric("✅ Bisa Dibackup", int((df_view_terdampak["Status Backup"] == "Bisa Dibackup").sum()))
m4.metric("❌ Tidak Bisa Dibackup", int((df_view_terdampak["Status Backup"] == "Tidak Bisa Dibackup").sum()))

if st.button(
    f"🚨 Klik untuk Lihat & Isi Remark MBP Terdampak ({len(df_view_terdampak)} Site)",
    type="primary",
    use_container_width=True
):
    st.session_state.show_terdampak_panel = not st.session_state.show_terdampak_panel

# ==========================================
# 7. PANEL INTERAKTIF: MBP TERDAMPAK + REMARK
# ==========================================
if st.session_state.show_terdampak_panel:
    st.subheader(f"📋 Daftar Site MBP Terdampak ({selected_nop})")
    if df_view_terdampak.empty:
        st.success("Tidak ada site dengan status MBP Terdampak pada filter ini.")
    else:
        # Tentukan kolom yang ditampilkan di editor
        base_cols = [c for c in ["NOP", "Site ID", "Site Name", "Status MBP", "MBP ID", "Aging / Down Time"] if c in df_view_terdampak.columns]
        edit_cols = base_cols + ["Status Backup", "Problem / Kendala", "Last Remark Update"]

        edited_df = st.data_editor(
            df_view_terdampak[edit_cols],
            use_container_width=True,
            hide_index=True,
            disabled=base_cols + ["Last Remark Update"],  # Data dari web dikunci agar tetap sinkron
            column_config={
                "Status Backup": st.column_config.SelectboxColumn(
                    "Status Backup",
                    options=["Belum Dicek", "Bisa Dibackup", "Tidak Bisa Dibackup", "Proses Mobilisasi"],
                    required=True,
                    width="medium"
                ),
                "Problem / Kendala": st.column_config.TextColumn(
                    "Problem / Kendala Lapangan",
                    help="Contoh: Akses banjir, Genset rusak, BBM habis, Jarak jauh",
                    width="large"
                )
            },
            key="editor_mbp_terdampak"
        )

        if st.button("💾 Simpan Remark & Status Backup", type="secondary"):
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            for _, row in edited_df.iterrows():
                sid = str(row["Site ID"])
                remarks_db[sid] = {
                    "status_backup": row["Status Backup"],
                    "problem": str(row["Problem / Kendala"]).strip(),
                    "updated_at": now_str
                }
            save_remarks(remarks_db)
            st.success("✅ Remark berhasil disimpan! Data tidak akan hilang saat auto-refresh berikutnya.")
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
        MBP_Terdampak=("Status MBP", lambda s: s.str.contains("terdampak", case=False, na=False).sum()),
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
    excel_bytes = generate_excel_report(rekap_nop, df_terdampak, df_all)
    file_name = f"Report_SiteDown_MBP_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    st.download_button(
        label="📥 Download File Excel (.xlsx)",
        data=excel_bytes,
        file_name=file_name,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True
    )

with st.expander("🛠️ Debug: Cek Struktur Key Mentah dari `data.json`"):
    st.write("Kolom terdeteksi:", list(df_all.columns))
    st.json(raw_json[:2] if isinstance(raw_json, list) else raw_json)
