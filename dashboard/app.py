"""
ROOM STUDY-COMFORT DASHBOARD
----------------------------
- "Live" tab: real-time data from the ESP32 — Wi-Fi (UDP), USB or DEMO (simulated)
- One tab per recorded room (CSV files in the veriler/ folder)
- "Comparison" tab: rooms side by side
- "Calibration" tab: learns limits from good (library) / bad (cafeteria) recordings

Run:  python -m streamlit run app.py
"""

import os
import glob
import time
import math
import random
import socket
import threading
import collections
import datetime as dt
import json

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

try:
    import serial
    import serial.tools.list_ports
except ImportError:          # pyserial yoksa sadece DEMO ve kayıtlı veriler çalışır
    serial = None

UDP_PORT = 5005
WIFI_SOURCE = f"📶 Wi-Fi (UDP {UDP_PORT})"
DEMO_SOURCE = "DEMO (simulated data)"

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "veriler")
os.makedirs(DATA_DIR, exist_ok=True)

# ESP32'nin gönderdiği @DATA satırındaki sıra (zaman Python tarafında eklenir)
FIELDS = ["sicaklik", "nem", "mq135", "hava_orani", "isik", "gurultu", "doluluk",
          "mesafe", "aktivite", "konfor",
          "p_sicaklik", "p_nem", "p_hava", "p_isik", "p_gurultu", "p_kalabalik",
          "ldr_ham"]
COLS = ["zaman"] + FIELDS
NEG_IS_MISSING = ["hava_orani", "p_sicaklik", "p_nem", "p_hava", "p_isik", "p_gurultu", "p_kalabalik"]

LABELS = {
    "konfor": "Comfort score",
    "sicaklik": "Temperature (°C)",
    "nem": "Humidity (%)",
    "hava_orani": "Air pollution (ratio to clean air)",
    "mq135": "MQ135 raw",
    "isik": "Light (%)",
    "ldr_ham": "LDR raw (higher = darker)",
    "gurultu": "Noise (microphone raw)",
    "aktivite": "Radar activity score",
    "mesafe": "Radar target distance (cm)",
}
SUB_SCORES = {
    "p_sicaklik": "Temperature", "p_nem": "Humidity", "p_hava": "Air quality",
    "p_isik": "Light", "p_gurultu": "Noise", "p_kalabalik": "Crowding",
}
TIPS = {
    "Temperature": "Adjust heating / cooling",
    "Humidity": "Use a humidifier / dehumidifier or ventilate",
    "Air quality": "Open a window and ventilate",
    "Light": "Increase lighting / use a desk lamp",
    "Noise": "Find a quieter environment",
    "Crowding": "Prefer a calmer room",
}

# =====================================================================
# KALİBRASYON / YENİDEN PUANLAMA
# =====================================================================
CALIB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kalibrasyon.json")
DEFAULT_CALIB = {
    "t": [20, 24, 15, 30],          # sıcaklık: ideal alt, ideal üst, kötü alt, kötü üst
    "h": [40, 60, 20, 80],          # nem
    "gurultu": [150, 800],          # [iyi sınır, kötü sınır]  (büyük = kötü)
    "ldr_ham": [2000, 3700],
    "mq135": [600, 1200],
    "aktivite": [30, 70],
}
WEIGHTS = {"p_sicaklik": 15, "p_nem": 5, "p_hava": 10, "p_isik": 35, "p_gurultu": 30, "p_kalabalik": 5}
# ham değişken -> (alt puan sütunu, açıklama, ESP32 sabit adları)
CAL_VARS = {
    "gurultu":  ("p_gurultu",   "Noise (microphone raw)",          ("NOISE_OK_RAW", "NOISE_BAD_RAW")),
    "ldr_ham":  ("p_isik",      "Light (LDR raw, higher = darker)", ("LDR_OK_RAW", "LDR_BAD_RAW")),
    "mq135":    ("p_hava",      "Air (MQ135 raw)",                 ("MQ_OK_RAW", "MQ_BAD_RAW")),
    "aktivite": ("p_kalabalik", "Crowding (radar activity)",       ("ACT_OK", "ACT_BAD")),
}


def load_calib():
    try:
        with open(CALIB_FILE, encoding="utf-8") as f:
            c = json.load(f)
        return {**DEFAULT_CALIB, **c}
    except Exception:
        return None


def save_calib(c):
    with open(CALIB_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=2)


def worse_score(x, ok, bad):
    """büyük = kötü: x<=ok -> 100, x>=bad -> 0"""
    if bad <= ok:
        return pd.Series(float("nan"), index=x.index)
    return (100 * (bad - x) / (bad - ok)).clip(0, 100)


def band_score(x, lo, hi, blo, bhi):
    out = pd.Series(100.0, index=x.index)
    below, above = x < lo, x > hi
    out[below] = (100 * (x - blo) / (lo - blo)).clip(0, 100)[below]
    out[above] = (100 * (bhi - x) / (bhi - hi)).clip(0, 100)[above]
    out[x.isna()] = float("nan")
    return out


def rescore(df, cal):
    """Kaydedilmiş ham değerlerden alt puanları ve konforu verilen sınırlarla yeniden hesaplar."""
    if df.empty:
        return df
    d = df.copy()
    d["p_sicaklik"] = band_score(d["sicaklik"], *cal["t"])
    d["p_nem"] = band_score(d["nem"], *cal["h"])
    for var, (pcol, _, _) in CAL_VARS.items():
        if d[var].notna().sum() == 0:
            continue                                # eski kayıtta ham değer yok: eski puan kalsın
        new = worse_score(d[var], *cal[var])
        if pcol in ("p_hava", "p_kalabalik"):       # ısınma / radar yok -> puan yok kalmalı
            new[d[pcol].isna()] = float("nan")
        d[pcol] = new
    p = d[list(WEIGHTS)]
    w = pd.Series(WEIGHTS)
    num = (p * w).sum(axis=1, skipna=True)
    den = p.notna().mul(w).sum(axis=1)
    d["konfor"] = (num / den).where(den > 0)
    return d


def active_calib():
    if st.session_state.get("use_cal", True):
        return load_calib()
    return None


def prep(df):
    cal = active_calib()
    return rescore(df, cal) if cal else df


def comfort_label(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-", "#999999"
    if v >= 85: return "EXCELLENT", "#2ecc71"
    if v >= 70: return "GOOD", "#9acd32"
    if v >= 50: return "FAIR", "#f1c40f"
    if v >= 30: return "POOR", "#e67e22"
    return "VERY POOR", "#e74c3c"


def safe_name(name):
    keep = "".join(c for c in name.strip() if c.isalnum() or c in " -_")
    return keep.strip().replace(" ", "_") or "oda"


def room_path(room):
    return os.path.join(DATA_DIR, safe_name(room) + ".csv")


# =====================================================================
# SERİ PORT OKUYUCU + KAYITÇI (arka planda çalışır)
# =====================================================================
class Recorder:
    def __init__(self):
        self.ser = None
        self.sock = None
        self.port = None
        self.sender = None
        self.thread = None
        self.running = False
        self.buffer = collections.deque(maxlen=5000)
        self.lock = threading.Lock()
        self.room = None
        self.recording = False
        self.saved_rows = 0
        self.error = None
        self.last_rx = None

    # ---- bağlantı ----
    def connect(self, port, baud=115200):
        self.disconnect()
        self.error = None
        self.port = port
        self.sender = None
        if port == WIFI_SOURCE:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("", UDP_PORT))
            self.sock.settimeout(1.0)
        elif port != DEMO_SOURCE:
            if serial is None:
                raise RuntimeError("pyserial is not installed: pip install pyserial")
            self.ser = serial.Serial(port, baud, timeout=1)
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def disconnect(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)
        for h in (self.ser, self.sock):
            if h:
                try:
                    h.close()
                except Exception:
                    pass
        self.ser, self.sock, self.thread, self.port = None, None, None, None

    @property
    def connected(self):
        return self.running

    # ---- kayıt ----
    def start_recording(self, room):
        self.room = room
        self.saved_rows = 0
        self.recording = True

    def stop_recording(self):
        self.recording = False

    def clear_live(self):
        with self.lock:
            self.buffer.clear()

    # ---- okuma döngüsü ----
    def _demo_line(self):
        time.sleep(2)
        t = time.time()
        temp = 23 + 2 * math.sin(t / 300) + random.uniform(-0.3, 0.3)
        hum = 45 + 8 * math.sin(t / 500) + random.uniform(-1, 1)
        mq = 650 + 250 * max(0, math.sin(t / 400)) + random.uniform(-15, 15)
        ldr = 2200 + 600 * math.sin(t / 250) + random.uniform(-60, 60)
        light = max(0, min(100, (4000 - ldr) / 38))
        noise = max(0, 220 + 200 * math.sin(t / 90) + random.uniform(-40, 40))
        occ = 1 if math.sin(t / 200) > -0.5 else 0
        act = max(0, 25 + 20 * math.sin(t / 120) + random.uniform(-5, 5)) if occ else 0
        base = {f: float("nan") for f in FIELDS}
        base.update({"sicaklik": temp, "nem": hum, "mq135": mq, "gurultu": noise,
                     "ldr_ham": ldr, "aktivite": act, "p_hava": 0.0, "p_kalabalik": 0.0})
        r = rescore(pd.DataFrame([base]), DEFAULT_CALIB).iloc[0]
        vals = [temp, hum, mq, mq / DEFAULT_CALIB["mq135"][0], light, noise, occ,
                random.randint(60, 300) if occ else 0, act, r["konfor"],
                r["p_sicaklik"], r["p_nem"], r["p_hava"], r["p_isik"], r["p_gurultu"], r["p_kalabalik"], ldr]
        return "@DATA," + ",".join(f"{v:.2f}" for v in vals)

    def _read_lines(self):
        if self.port == DEMO_SOURCE:
            return [self._demo_line()]
        if self.port == WIFI_SOURCE:
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                return []
            self.sender = addr[0]
            return data.decode(errors="ignore").splitlines()
        return [self.ser.readline().decode(errors="ignore")]

    def _loop(self):
        while self.running:
            try:
                lines = self._read_lines()
            except Exception as e:
                if self.running:
                    self.error = f"Connection lost: {e}"
                self.running = False
                break
            for line in lines:
                self._handle_line(line.strip())

    def _handle_line(self, line):
        if not line.startswith("@DATA,"):
            return
        parts = line[6:].split(",")
        if len(parts) == len(FIELDS) - 1:       # eski ESP32 kodu (ldr_ham yok)
            parts.append("nan")
        if len(parts) != len(FIELDS):
            return
        try:
            vals = [float(p) for p in parts]          # 'nan' da float'a çevrilir
        except ValueError:
            return

        row = {"zaman": dt.datetime.now().replace(microsecond=0)}
        row.update(zip(FIELDS, vals))
        for k in NEG_IS_MISSING:
            if row[k] < 0:
                row[k] = float("nan")

        with self.lock:
            self.buffer.append(row)
        self.last_rx = time.time()

        if self.recording and self.room:
            path = room_path(self.room)
            pd.DataFrame([row])[COLS].to_csv(
                path, mode="a", header=not os.path.exists(path), index=False)
            self.saved_rows += 1


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "?"


@st.cache_resource
def get_recorder():
    return Recorder()


# =====================================================================
# VERİ YÜKLEME
# =====================================================================
@st.cache_data(ttl=5)
def load_csv(path, mtime):
    df = pd.read_csv(path, parse_dates=["zaman"])
    for c in COLS:
        if c not in df.columns:
            df[c] = float("nan")
    return df[COLS].sort_values("zaman")


def list_rooms():
    rooms = {}
    for p in sorted(glob.glob(os.path.join(DATA_DIR, "*.csv"))):
        name = os.path.splitext(os.path.basename(p))[0].replace("_", " ")
        rooms[name] = p
    return rooms


# =====================================================================
# GRAFİK PARÇALARI
# =====================================================================
def gauge(value, title):
    label, color = comfort_label(value)
    fig = go.Figure(go.Indicator(
        mode="gauge+number",
        value=0 if value is None or math.isnan(value) else value,
        number={"suffix": " / 100", "font": {"size": 34}},
        title={"text": f"{title}<br><span style='font-size:20px;color:{color}'><b>{label}</b></span>",
               "font": {"size": 15}},
        gauge={
            "axis": {"range": [0, 100]},
            "bar": {"color": "#2c3e50", "thickness": 0.25},
            "steps": [
                {"range": [0, 30], "color": "#f5b7b1"},
                {"range": [30, 50], "color": "#fad7a0"},
                {"range": [50, 70], "color": "#f9e79f"},
                {"range": [70, 85], "color": "#d4efdf"},
                {"range": [85, 100], "color": "#a9dfbf"},
            ],
        }))
    fig.update_layout(height=290, margin=dict(l=25, r=25, t=95, b=10))
    return fig


def subscore_bar(df):
    means = {SUB_SCORES[k]: df[k].mean() for k in SUB_SCORES}
    means = {k: v for k, v in means.items() if not pd.isna(v)}
    if not means:
        return None, None
    s = pd.Series(means).sort_values()
    colors = [comfort_label(v)[1] for v in s.values]
    fig = go.Figure(go.Bar(x=s.values, y=s.index, orientation="h", marker_color=colors,
                           text=[f"{v:.0f}" for v in s.values], textposition="outside"))
    fig.update_layout(height=260, margin=dict(l=10, r=30, t=30, b=10),
                      xaxis=dict(range=[0, 110], title="Average sub-score"),
                      title="Sub-scores")
    return fig, s.index[0] if s.iloc[0] < 70 else None


def room_view(df, key, live=False):
    df = prep(df)
    if df.empty:
        st.info("No data yet.")
        return

    # --- zaman aralığı filtresi (kayıtlı odalar) ---
    if not live and df["zaman"].nunique() > 1:
        tmin, tmax = df["zaman"].min().to_pydatetime(), df["zaman"].max().to_pydatetime()
        rng = st.slider("Time range", min_value=tmin, max_value=tmax, value=(tmin, tmax),
                        format="DD.MM HH:mm", key=key + "_rng")
        df = df[(df["zaman"] >= rng[0]) & (df["zaman"] <= rng[1])]
        if df.empty:
            st.warning("No data in this range.")
            return

    last = df.iloc[-1]

    # --- üst kartlar ---
    c = st.columns(6)
    c[0].metric("Temperature", f"{last['sicaklik']:.1f} °C" if not pd.isna(last['sicaklik']) else "-")
    c[1].metric("Humidity", f"{last['nem']:.0f}%" if not pd.isna(last['nem']) else "-")
    c[2].metric("Air (ratio)", f"x{last['hava_orani']:.2f}" if not pd.isna(last['hava_orani']) else "warming up")
    c[3].metric("Light", f"{last['isik']:.0f}%")
    c[4].metric("Noise", f"{last['gurultu']:.0f}")
    act = df["aktivite"].dropna()
    act_v = act.iloc[-1] if live and len(act) else act.mean() if len(act) else float("nan")
    act_lvl = ("-" if pd.isna(act_v) else "Calm" if act_v < 10 else "Low" if act_v < 30
               else "Medium" if act_v < 55 else "Busy")
    c[5].metric("Crowding (activity)", "-" if pd.isna(act_v) else f"{act_v:.0f} · {act_lvl}",
                help="Radar activity score: how often and how strongly people move. "
                     "Average for recorded rooms, latest value when live.")

    # --- gösterge + alt puanlar ---
    g1, g2 = st.columns([1, 1.4])
    with g1:
        if live:
            st.plotly_chart(gauge(last["konfor"], "Current comfort"), width="stretch", key=key + "_g")
        else:
            st.plotly_chart(gauge(df["konfor"].mean(), "Average comfort"), width="stretch", key=key + "_g")
            st.caption(f"{len(df)} readings · {df['zaman'].min():%d.%m %H:%M} – {df['zaman'].max():%H:%M} · "
                       f"min {df['konfor'].min():.0f} / max {df['konfor'].max():.0f}")
    with g2:
        fig, worst = subscore_bar(df.tail(30) if live else df)
        if fig:
            st.plotly_chart(fig, width="stretch", key=key + "_sb")
        if worst:
            st.warning(f"**Biggest issue: {worst}** → {TIPS[worst]}")
        else:
            st.success("No significant issues.")

    # --- zaman grafikleri ---
    st.markdown("#### Time series")
    opts = list(LABELS.keys())
    a, b = st.columns([3, 1])
    sel = a.multiselect("Data to show", opts, default=["konfor", "sicaklik", "nem", "gurultu"],
                        format_func=lambda k: LABELS[k], key=key + "_sel")
    mode = b.radio("View", ["Separate charts", "Single chart"], key=key + "_mode")

    if not sel:
        return
    if mode == "Single chart":
        long = df.melt(id_vars="zaman", value_vars=sel, var_name="series", value_name="value")
        long["series"] = long["series"].map(LABELS)
        fig = px.line(long, x="zaman", y="value", color="series", height=380)
        fig.update_layout(margin=dict(l=10, r=10, t=20, b=10), legend_title="", xaxis_title="")
        st.plotly_chart(fig, width="stretch", key=key + "_one")
    else:
        cols = st.columns(2)
        for i, k in enumerate(sel):
            fig = px.line(df, x="zaman", y=k, height=240, title=LABELS[k])
            if k == "konfor":
                fig.update_yaxes(range=[0, 100])
                fig.add_hrect(y0=70, y1=100, fillcolor="green", opacity=0.07, line_width=0)
                fig.add_hrect(y0=0, y1=50, fillcolor="red", opacity=0.07, line_width=0)
            fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), xaxis_title="", yaxis_title="")
            cols[i % 2].plotly_chart(fig, width="stretch", key=f"{key}_l_{k}")

    st.download_button("Download CSV", df.to_csv(index=False).encode("utf-8"),
                       file_name=f"{key}.csv", mime="text/csv", key=key + "_dl")


# =====================================================================
# SAYFA
# =====================================================================
st.set_page_config(page_title="Room Comfort Dashboard", page_icon="🏠", layout="wide")
rec = get_recorder()

# ---------------- KENAR ÇUBUĞU ----------------
with st.sidebar:
    st.header("🔌 ESP32 connection")
    ports = [WIFI_SOURCE]
    if serial is not None:
        ports += [f"🔌 USB: {p.device}" for p in serial.tools.list_ports.comports()]
    ports.append(DEMO_SOURCE)
    choice = st.selectbox("Data source", ports,
                          help="Wi-Fi: ESP32 must be on the same network · USB: cable · DEMO: simulated data")
    port = choice.replace("🔌 USB: ", "")
    c1, c2 = st.columns(2)
    if c1.button("Connect", width="stretch", disabled=rec.connected):
        try:
            rec.connect(port)
            st.rerun()
        except Exception as e:
            st.error(f"Could not connect: {e}")
    if c2.button("Disconnect", width="stretch", disabled=not rec.connected):
        rec.stop_recording()
        rec.disconnect()
        st.rerun()

    if rec.connected:
        st.success(f"Listening: {rec.port}")
        if rec.port == WIFI_SOURCE:
            if rec.sender:
                st.caption(f"ESP32 address: `{rec.sender}`")
            st.caption(f"This computer's IP: `{local_ip()}`")
    elif rec.error:
        st.error(rec.error)
    else:
        st.caption("Not connected")

    st.divider()
    st.header("⏺️ Recording")
    room = st.text_input("Room name", value=rec.room or "", placeholder="e.g. Library 2nd floor")
    if not rec.recording:
        if st.button("Start recording", type="primary", width="stretch",
                     disabled=not (rec.connected and room.strip())):
            rec.clear_live()
            rec.start_recording(room.strip())
            st.rerun()
        st.caption("Connect first and enter a room name. Recording with an existing name appends to that file.")
    else:
        st.info(f"Recording: **{rec.room}**\n\n{rec.saved_rows} readings saved")
        if st.button("Stop recording", width="stretch"):
            rec.stop_recording()
            st.rerun()

    st.divider()
    st.header("🎯 Calibration")
    if os.path.exists(CALIB_FILE):
        st.toggle("Use calibrated limits", value=True, key="use_cal",
                  help="When on, scores in every tab are recomputed from the recorded raw values "
                       "using the calibration limits.")
    else:
        st.caption("No calibration yet. After recording the library and the cafeteria, "
                   "create one in the **🎯 Calibration** tab.")

    st.divider()
    st.header("📂 Recorded data")
    up = st.file_uploader("Upload CSV (room data)", type="csv")
    if up is not None:
        dest = os.path.join(DATA_DIR, safe_name(os.path.splitext(up.name)[0]) + ".csv")
        with open(dest, "wb") as f:
            f.write(up.getbuffer())
        st.success(f"Added: {os.path.basename(dest)}")
    st.caption(f"Folder: `{DATA_DIR}`")

# ---------------- SEKMELER ----------------
st.title("🏠 Room Study-Comfort Dashboard")

rooms = list_rooms()
tab_names = ["🔴 Live"] + [f"🏷️ {r}" for r in rooms] + ["📊 Comparison", "🎯 Calibration"]
tabs = st.tabs(tab_names)


@st.fragment(run_every="2s")
def live_tab():
    r = get_recorder()
    if not r.connected:
        st.info("For live data, choose the **Wi-Fi** source on the left and press **Connect** "
                "(pick the USB port if connected by cable, or **DEMO** without hardware).")
        return
    if r.last_rx is None or time.time() - r.last_rx > 6:
        if r.port == WIFI_SOURCE:
            st.warning("Listening on Wi-Fi but no data is arriving. Are the ESP32 and this computer on "
                       "the **same network**? Does the ESP32 Serial Monitor show 'Baglandi!'? "
                       "Does the firewall allow Python?")
        else:
            st.warning("Connected but no data is arriving. Is the sketch that prints `@DATA` lines uploaded? "
                       "Close the Arduino Serial Monitor if it is open (it keeps the port busy).")
    if r.recording:
        st.caption(f"⏺️ Recording to **{r.room}** · {r.saved_rows} readings")
    with r.lock:
        df = pd.DataFrame(list(r.buffer), columns=COLS)
    room_view(df, "canli", live=True)


with tabs[0]:
    live_tab()

for i, (name, path) in enumerate(rooms.items(), start=1):
    with tabs[i]:
        df = load_csv(path, os.path.getmtime(path))
        room_view(df, f"oda_{safe_name(name)}")

with tabs[-2]:
    if len(rooms) < 1:
        st.info("At least one recorded room is needed for comparison.")
    else:
        frames = []
        for name, path in rooms.items():
            d = prep(load_csv(path, os.path.getmtime(path))).copy()
            d["oda"] = name
            frames.append(d)
        all_df = pd.concat(frames, ignore_index=True)

        summary = all_df.groupby("oda").agg(
            konfor=("konfor", "mean"), sicaklik=("sicaklik", "mean"), nem=("nem", "mean"),
            hava_orani=("hava_orani", "mean"), isik=("isik", "mean"), gurultu=("gurultu", "mean"),
            aktivite=("aktivite", "mean"), olcum=("konfor", "size")).reset_index()
        summary = summary.sort_values("konfor", ascending=False)

        best = summary.iloc[0]
        st.success(f"🏆 Most comfortable room: **{best['oda']}** (average {best['konfor']:.0f} points)")

        a, b = st.columns(2)
        fig = px.bar(summary, x="oda", y="konfor", color="konfor", range_y=[0, 100],
                     color_continuous_scale=["#e74c3c", "#f1c40f", "#2ecc71"], range_color=[30, 90],
                     text=summary["konfor"].round(0), title="Average comfort score", height=350,
                     labels={"konfor": "Comfort", "oda": "Room"})
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), coloraxis_showscale=False, xaxis_title="")
        a.plotly_chart(fig, width="stretch")

        fig = px.box(all_df, x="oda", y="konfor", title="Comfort distribution", height=350,
                     labels={"konfor": "Comfort", "oda": "Room"})
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), xaxis_title="")
        b.plotly_chart(fig, width="stretch")

        sub = all_df.groupby("oda")[list(SUB_SCORES)].mean().rename(columns=SUB_SCORES).reset_index()
        sub_long = sub.melt(id_vars="oda", var_name="sub-score", value_name="score")
        fig = px.bar(sub_long, x="sub-score", y="score", color="oda", barmode="group",
                     range_y=[0, 105], title="Sub-scores by room", height=380,
                     labels={"oda": "Room"})
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), xaxis_title="")
        st.plotly_chart(fig, width="stretch")

        var = st.selectbox("Compare rooms over time", list(LABELS),
                           format_func=lambda k: LABELS[k], key="cmp_var")
        all_df["dakika"] = (all_df["zaman"] - all_df.groupby("oda")["zaman"].transform("min")
                            ).dt.total_seconds() / 60
        fig = px.line(all_df, x="dakika", y=var, color="oda", height=380,
                      title=f"{LABELS[var]} — from start of recording", labels={"oda": "Room"})
        fig.update_layout(margin=dict(l=10, r=10, t=40, b=10), xaxis_title="Minutes", yaxis_title="")
        st.plotly_chart(fig, width="stretch")

        st.markdown("#### Summary table")
        show = summary.rename(columns={
            "oda": "Room", "konfor": "Comfort", "sicaklik": "Temp °C", "nem": "Humidity %",
            "hava_orani": "Air ratio", "isik": "Light %", "gurultu": "Noise",
            "aktivite": "Activity", "olcum": "Readings"})
        st.dataframe(show.round(1), hide_index=True, width="stretch")


# =====================================================================
# KALİBRASYON SEKMESİ
# =====================================================================
def guess_room(names, keys, fallback):
    for n in names:
        if any(k in n.lower() for k in keys):
            return names.index(n)
    return min(fallback, len(names) - 1)


def valid_rows(df, var):
    """Isınma / radar olmayan satırları kalibrasyondan çıkar."""
    d = df[df[var].notna()]
    if var == "mq135":
        d = d[d["p_hava"].notna()]
    if var == "aktivite":
        d = d[d["p_kalabalik"].notna()]
    return d[var]


with tabs[-1]:
    st.markdown("### 🎯 Setting limits from measurements")
    st.caption("Limits for noise, light, air and crowding are suggested from the raw data of the good "
               "reference room (e.g. library) and the bad reference room (e.g. cafeteria). The test room "
               "(e.g. mezzanine) is not used to set limits; it validates the method. "
               "Temperature and humidity are scored with standard comfort ranges.")

    names = list(rooms)
    if len(names) < 2:
        st.info("Calibration needs at least two recorded rooms (good and bad reference).")
    else:
        raw = {n: load_csv(p, os.path.getmtime(p)) for n, p in rooms.items()}
        c1, c2, c3 = st.columns(3)
        good = c1.selectbox("✅ Good reference (100 points)", names,
                            index=guess_room(names, ["kutup", "kütüp", "library"], 0))
        bad = c2.selectbox("❌ Bad reference (0 points)", names,
                           index=guess_room(names, ["yemek", "kantin", "cafe", "dining"], 1))
        test_opts = ["(none)"] + names
        test = c3.selectbox("🧪 Test room (validation)", test_opts,
                            index=1 + guess_room(names, ["ara", "mezz"], 2) if len(names) > 2 else 0)

        with st.expander("Method settings"):
            q_ok = st.slider("Good limit = this percentile of the good room", 0.50, 0.95, 0.75, 0.05,
                             help="0.75: 75% of the good room's readings get full points")
            q_bad = st.slider("Bad limit = this percentile of the bad room", 0.25, 0.90, 0.50, 0.05,
                              help="0.50: the bad room's typical (median) value gets 0 points")
            cur = load_calib() or DEFAULT_CALIB
            st.markdown("**Temperature / humidity standards** (ideal low, ideal high, bad low, bad high)")
            tc = st.columns(4)
            t_vals = [tc[i].number_input(lbl, value=float(cur["t"][i]), step=0.5, key=f"t{i}")
                      for i, lbl in enumerate(["T ideal low", "T ideal high", "T bad low", "T bad high"])]
            hc = st.columns(4)
            h_vals = [hc[i].number_input(lbl, value=float(cur["h"][i]), step=1.0, key=f"h{i}")
                      for i, lbl in enumerate(["RH ideal low", "RH ideal high", "RH bad low", "RH bad high"])]

        if good == bad:
            st.error("Good and bad references must be different rooms.")
        else:
            cur = load_calib() or DEFAULT_CALIB
            rows = []
            for var, (_, label, _) in CAL_VARS.items():
                g, b = valid_rows(raw[good], var), valid_rows(raw[bad], var)
                ok_s = bad_s = None
                if len(g) < 10 or len(b) < 10:
                    status = "⚠️ not enough data → current limit"
                else:
                    ok_s, bad_s = float(g.quantile(q_ok)), float(b.quantile(q_bad))
                    if bad_s <= ok_s or b.median() <= g.median():
                        status = "⚠️ rooms not distinguishable → current limit"
                        ok_s = bad_s = None
                    else:
                        status = "✅ suggested from data"
                rows.append({"var": var, "Sensor": label,
                             "Good limit": round(ok_s if ok_s is not None else cur[var][0], 1),
                             "Bad limit": round(bad_s if bad_s is not None else cur[var][1], 1),
                             "Status": status})
            table = pd.DataFrame(rows)

            st.markdown("#### Suggested limits")
            st.caption("Higher value = worse. Up to the good limit: 100 points; at the bad limit: 0 points. "
                       "You can also edit the values in the table.")
            edited = st.data_editor(
                table.drop(columns="var"), hide_index=True, width="stretch",
                disabled=["Sensor", "Status"],
                key=f"cal_ed_{good}_{bad}_{q_ok}_{q_bad}")
            edited["var"] = table["var"].values

            new_cal = {"t": t_vals, "h": h_vals}
            problems = []
            for _, r in edited.iterrows():
                new_cal[r["var"]] = [float(r["Good limit"]), float(r["Bad limit"])]
                if r["Bad limit"] <= r["Good limit"]:
                    problems.append(r["Sensor"])
            if problems:
                st.error("Bad limit must be greater than good limit: " + ", ".join(problems))

            # --- dağılım grafikleri ---
            st.markdown("#### Raw value distributions")
            roles = [(good, "✅ " + good), (bad, "❌ " + bad)]
            if test != "(none)" and test not in (good, bad):
                roles.append((test, "🧪 " + test))
            gc = st.columns(2)
            for i, (var, (_, label, _)) in enumerate(CAL_VARS.items()):
                parts = []
                for name, role in roles:
                    v = valid_rows(raw[name], var)
                    if len(v):
                        parts.append(pd.DataFrame({var: v.values, "oda": role}))
                if not parts:
                    gc[i % 2].info(f"{label}: no data")
                    continue
                hist = pd.concat(parts)
                fig = px.histogram(hist, x=var, color="oda", barmode="overlay", opacity=0.55,
                                   histnorm="percent", nbins=40, title=label, height=300)
                okv, badv = new_cal[var]
                fig.add_vline(x=okv, line_dash="dash", line_color="green",
                              annotation_text="good", annotation_position="top")
                fig.add_vline(x=badv, line_dash="dash", line_color="red",
                              annotation_text="bad", annotation_position="top")
                fig.update_layout(margin=dict(l=10, r=10, t=45, b=10), xaxis_title="",
                                  yaxis_title="% of readings", legend_title="")
                gc[i % 2].plotly_chart(fig, width="stretch", key=f"cal_h_{var}")

            # --- yeni sınırlarla sonuç ---
            if not problems:
                st.markdown("#### Room scores with these limits")
                res = []
                for name, d in raw.items():
                    r = rescore(d, new_cal)
                    role = ("✅ good ref." if name == good else "❌ bad ref." if name == bad
                            else "🧪 test" if name == test else "other")
                    row = {"Room": name, "Role": role, "Comfort": r["konfor"].mean()}
                    for pcol, lbl in SUB_SCORES.items():
                        row[lbl] = r[pcol].mean()
                    res.append(row)
                res = pd.DataFrame(res).sort_values("Comfort", ascending=False)

                fig = px.bar(res, x="Room", y="Comfort", color="Role", range_y=[0, 100],
                             text=res["Comfort"].round(0), height=330,
                             color_discrete_map={"✅ good ref.": "#2ecc71", "❌ bad ref.": "#e74c3c",
                                                 "🧪 test": "#3498db", "other": "#95a5a6"})
                fig.update_layout(margin=dict(l=10, r=10, t=20, b=10), xaxis_title="")
                st.plotly_chart(fig, width="stretch", key="cal_res")
                st.dataframe(res.round(0), hide_index=True, width="stretch")

                gm = res.loc[res["Room"] == good, "Comfort"].iloc[0]
                bm = res.loc[res["Room"] == bad, "Comfort"].iloc[0]
                if test != "(none)" and test not in (good, bad):
                    tm = res.loc[res["Room"] == test, "Comfort"].iloc[0]
                    if bm < tm < gm:
                        st.success(f"✅ Validation passed: test room **{test}** ({tm:.0f}) falls between the good "
                                   f"({gm:.0f}) and bad ({bm:.0f}) references.")
                    else:
                        st.warning(f"⚠️ Test room **{test}** ({tm:.0f}) is not between the references "
                                   f"(good {gm:.0f}, bad {bm:.0f}). Review the limits or percentiles.")

                b1, b2 = st.columns(2)
                if b1.button("💾 Save calibration (used by all tabs)", type="primary",
                             width="stretch"):
                    save_calib(new_cal)
                    st.rerun()
                if os.path.exists(CALIB_FILE) and b2.button("↩️ Reset to default limits", width="stretch"):
                    os.remove(CALIB_FILE)
                    st.rerun()

                st.markdown("#### Values to paste into the ESP32 sketch")
                st.caption("Replace the lines with the same names in the KALİBRASYON section of `oda_konfor.ino`.")
                t, h = new_cal["t"], new_cal["h"]
                code = (f"float T_OK_LO = {t[0]:g}, T_OK_HI = {t[1]:g}, T_BAD_LO = {t[2]:g}, T_BAD_HI = {t[3]:g};\n"
                        f"float H_OK_LO = {h[0]:g}, H_OK_HI = {h[1]:g}, H_BAD_LO = {h[2]:g}, H_BAD_HI = {h[3]:g};\n")
                for var, (_, _, (n_ok, n_bad)) in CAL_VARS.items():
                    code += f"float {n_ok} = {new_cal[var][0]:.0f}, {n_bad} = {new_cal[var][1]:.0f};\n"
                st.code(code, language="cpp")
