from datetime import date, timedelta
import calendar
import json
import os
from pathlib import Path
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from PIL import Image, ImageDraw
import requests

# ==============================================================================
# CONFIGURAZIONE
# ==============================================================================
BASE_DIR = Path(__file__).resolve().parent
JSON_FILE = BASE_DIR / "IPRATO80_2023-01-01_oggi_daily.json"
ENV_FILE = BASE_DIR / ".env"
LOGO_FILE = BASE_DIR / "unnamed.jpg"
OUTPUT_DIR = BASE_DIR / "output_mcspark"

WU_API_URL = "https://api.weather.com/v2/pws/history/daily"
STATION_ID = "IPRATO80"
BRAND_TEXT = "Stazione meteo Mc Spark"
START_DATE = date(2023, 1, 1)
EXTREME_TEMP_THRESHOLD = 35.0
LOGO_SIZE_PX = 56

EXPECTED_COLUMNS = [
    "lat", "lon", "temp_max", "temp_avg", "temp_min",
    "dew_point", "humidity", "wind_speed", "wind_gust",
    "wind_dir", "pressure", "precipitation", "temp_excursion",
    "year", "month", "season"
]


def load_dotenv_if_present(env_path: Path):
    """Carica variabili chiave=valore da .env senza sovrascrivere variabili già impostate."""
    if not env_path or not env_path.exists():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key and os.getenv(key) is None:
            os.environ[key] = val


def get_wu_api_key() -> str:
    """Restituisce WU_API_KEY da ambiente o da file .env locale."""
    load_dotenv_if_present(ENV_FILE)
    return os.getenv("WU_API_KEY", "").strip()


def ensure_dirs():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def extract_record_date_str(rec: dict) -> str | None:
    """Estrae la data YYYY-MM-DD da un record (formato WU API o JSON precedente)."""
    for key in ("obsTimeLocal", "obsTimeUtc", "date", "dt", "datetime", "day"):
        val = rec.get(key)
        if val:
            s = str(val).strip()
            if len(s) >= 10 and s[4] == "-" and s[7] == "-":
                return s[:10]
            parsed = pd.to_datetime(s, errors="coerce")
            if pd.notna(parsed):
                return parsed.strftime("%Y-%m-%d")
    return None


def fetch_wu_range(station_id: str, api_key: str, d_from: date, d_to: date) -> list[dict]:
    """Scarica le osservazioni giornaliere WU PWS nell'intervallo [d_from, d_to]."""
    params = {
        "stationId": station_id,
        "format": "json",
        "units": "m",
        "numericPrecision": "decimal",
        "startDate": d_from.strftime("%Y%m%d"),
        "endDate": d_to.strftime("%Y%m%d"),
        "apiKey": api_key,
    }
    resp = requests.get(WU_API_URL, params=params, timeout=30)
    if resp.status_code != 200:
        print(f"[AVVISO API] Intervallo {d_from} -> {d_to}: HTTP {resp.status_code} | {resp.text[:250]}")
        return []
    payload = resp.json()
    obs = payload.get("observations", [])
    return obs if isinstance(obs, list) else []


def sync_weather_json(json_path: Path, station_id: str, start_date: date) -> dict:
    """Sincronizza il file JSON locale con l'API WU in modo incrementale (a blocchi di 30 gg)."""
    today = date.today()
    if json_path.exists():
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[AVVISO JSON] Impossibile leggere {json_path}: {e}")
            raw = {}

        if isinstance(raw, dict) and isinstance(raw.get("observations"), list):
            base_obj = raw
            existing_records = raw["observations"]
        elif isinstance(raw, dict) and isinstance(raw.get("days"), list):
            base_obj = {"stationID": station_id, "observations": []}
            existing_records = raw["days"]
        elif isinstance(raw, list):
            base_obj = {"stationID": station_id, "observations": []}
            existing_records = raw
        else:
            base_obj = {"stationID": station_id, "observations": []}
            existing_records = []
    else:
        base_obj = {"stationID": station_id, "observations": []}
        existing_records = []

    by_date: dict[str, dict] = {}
    for rec in existing_records:
        if isinstance(rec, dict):
            d_str = extract_record_date_str(rec)
            if d_str:
                by_date[d_str] = rec

    api_key = get_wu_api_key()
    if api_key:
        if by_date:
            last_dt = date.fromisoformat(max(by_date.keys()))
            fetch_from = max(start_date, last_dt - timedelta(days=2))
        else:
            fetch_from = start_date

        print(f"[SYNC API] WU_API_KEY rilevata. Scaricamento {station_id} da {fetch_from} a {today}...")
        cur_start = fetch_from
        added_count = 0
        while cur_start <= today:
            cur_end = min(today, cur_start + timedelta(days=29))
            batch = fetch_wu_range(station_id, api_key, cur_start, cur_end)
            for rec in batch:
                d_str = extract_record_date_str(rec)
                if d_str:
                    by_date[d_str] = rec
                    added_count += 1
            cur_start = cur_end + timedelta(days=1)

        merged = [by_date[d] for d in sorted(by_date.keys())]
        base_obj["observations"] = merged
        base_obj.pop("days", None)

        json_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = json_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(base_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(json_path)
        print(f"[SYNC API] Aggiornati/letti {added_count} record. Totale in archivio: {len(merged)} giorni.")
    else:
        print(f"[AVVISO] WU_API_KEY non trovata in ambiente né in {ENV_FILE}.")
        base_obj["observations"] = [by_date[d] for d in sorted(by_date.keys())]

    return base_obj


def pick_value(rec: dict, candidates: list[str]):
    for path in candidates:
        parts = path.split(".")
        cur = rec
        ok = True
        for p in parts:
            if isinstance(cur, dict) and p in cur:
                cur = cur[p]
            else:
                ok = False
                break
        if ok and cur is not None:
            return cur
    return np.nan


def empty_weather_df() -> pd.DataFrame:
    df = pd.DataFrame(columns=EXPECTED_COLUMNS)
    df.index = pd.DatetimeIndex([], name="date")
    return df


def load_weather_dataframe(data_obj: dict) -> pd.DataFrame:
    records = data_obj.get("observations", []) if isinstance(data_obj, dict) else []
    if not records:
        return empty_weather_df()

    rows = []
    for r in records:
        if not isinstance(r, dict):
            continue
        p_max = pd.to_numeric(pick_value(r, ["metric.pressureMax", "pressureMax"]), errors="coerce")
        p_min = pd.to_numeric(pick_value(r, ["metric.pressureMin", "pressureMin"]), errors="coerce")
        p_single = pd.to_numeric(pick_value(r, ["metric.pressureAvg", "pressure", "pressure_avg"]), errors="coerce")
        if pd.notna(p_max) and pd.notna(p_min):
            p_val = (float(p_max) + float(p_min)) / 2.0
        else:
            p_val = p_single

        rows.append({
            "date": extract_record_date_str(r),
            "lat": pick_value(r, ["lat", "latitude"]),
            "lon": pick_value(r, ["lon", "longitude"]),
            "temp_max": pick_value(r, ["metric.tempHigh", "temp_max", "tempMax", "temperature.max"]),
            "temp_avg": pick_value(r, ["metric.tempAvg", "temp_avg", "tempAvg", "temperature.avg"]),
            "temp_min": pick_value(r, ["metric.tempLow", "temp_min", "tempMin", "temperature.min"]),
            "dew_point": pick_value(r, ["metric.dewptAvg", "dew_point", "dewPoint"]),
            "humidity": pick_value(r, ["humidityAvg", "humidity", "humidity_avg"]),
            "wind_speed": pick_value(r, ["metric.windspeedAvg", "wind_speed", "windSpeed"]),
            "wind_gust": pick_value(r, ["metric.windgustHigh", "wind_gust", "windGust"]),
            "wind_dir": pick_value(r, ["winddirAvg", "wind_dir", "windDir"]),
            "pressure": p_val,
            "precipitation": pick_value(r, ["metric.precipTotal", "precipitation", "precip", "rain"]),
        })

    if not rows:
        return empty_weather_df()

    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"]).sort_values("date").drop_duplicates(subset=["date"])
    df = df.set_index("date")

    if df.empty:
        return empty_weather_df()

    for c in df.columns:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    if df["temp_avg"].isna().all() and not (df["temp_max"].isna().all() or df["temp_min"].isna().all()):
        df["temp_avg"] = (df["temp_max"] + df["temp_min"]) / 2.0

    df["temp_excursion"] = df["temp_max"] - df["temp_min"]
    df["year"] = df.index.year
    df["month"] = df.index.month
    df["season"] = df["month"].map({
        12: "Inverno", 1: "Inverno", 2: "Inverno",
        3: "Primavera", 4: "Primavera", 5: "Primavera",
        6: "Estate", 7: "Estate", 8: "Estate",
        9: "Autunno", 10: "Autunno", 11: "Autunno"
    })
    return df


def get_clean_logo_array(logo_path: Path, size_px: int = LOGO_SIZE_PX):
    if not logo_path or not logo_path.exists():
        return None

    img = Image.open(logo_path).convert("RGBA")
    w, h = img.size
    side = int(min(w, h) * 0.62)
    cx, cy = w // 2, h // 2
    left = max(0, cx - side // 2)
    top = max(0, cy - side // 2)
    crop = img.crop((left, top, left + side, top + side)).resize((size_px * 2, size_px * 2), Image.Resampling.LANCZOS)

    mask = Image.new("L", (size_px * 2, size_px * 2), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((2, 2, size_px * 2 - 2, size_px * 2 - 2), fill=255)
    crop.putalpha(mask)
    return np.asarray(crop.resize((size_px, size_px), Image.Resampling.LANCZOS))


def add_header_branding(fig, ax, base_title: str, logo_arr, fontsize: int = 12.5):
    """
    - Scritta 'Stazione meteo Mc Spark' accanto a IPRATO80 su tutti i grafici e tabelle.
    - Logo posizionato subito dopo la fine della scritta del titolo, ben visibile e mai sovrapposto al testo.
    """
    full_title = f"{base_title} — {STATION_ID}  •  {BRAND_TEXT}"
    fig.subplots_adjust(top=0.80)

    title_artist = fig.text(
        0.04, 0.91, full_title,
        fontsize=fontsize, fontweight="bold", color="#0F172A",
        ha="left", va="center", transform=fig.transFigure
    )

    if logo_arr is not None:
        try:
            fig.canvas.draw()
            renderer = fig.canvas.get_renderer()
            fig_w, fig_h = fig.canvas.get_width_height()
            t_bbox = title_artist.get_window_extent(renderer=renderer)

            logo_px = 46.0
            w_frac = logo_px / max(1.0, float(fig_w))
            h_frac = logo_px / max(1.0, float(fig_h))

            x_px = t_bbox.x1 + 14.0
            y_center_px = (t_bbox.y0 + t_bbox.y1) * 0.5

            x_frac = min(max(0.02, x_px / max(1.0, float(fig_w))), max(0.02, 0.98 - w_frac))
            y_frac = min(max(0.02, (y_center_px - logo_px * 0.5) / max(1.0, float(fig_h))), max(0.02, 0.98 - h_frac))

            logo_ax = fig.add_axes([x_frac, y_frac, w_frac, h_frac], anchor="W", zorder=999)
            logo_ax.imshow(logo_arr, interpolation="lanczos")
            logo_ax.axis("off")
        except Exception as e:
            print(f"[AVVISO LOGO] Impossibile posizionare il logo su {base_title}: {e}")


def save_table_image(df_table: pd.DataFrame, title: str, filename: str, logo_arr):
    display_df = df_table.copy()
    for col in display_df.columns:
        if pd.api.types.is_float_dtype(display_df[col]):
            display_df[col] = display_df[col].map(lambda x: f"{x:.2f}" if pd.notna(x) else "N/D")

    n_rows, n_cols = display_df.shape
    fig_w = max(9.5, min(18, n_cols * 1.65 + 2.5))
    fig_h = max(3.6, min(16, n_rows * 0.45 + 2.2))

    bg_warm = "#FBF8F3"
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=180, facecolor=bg_warm)
    ax.set_facecolor(bg_warm)
    ax.axis("off")

    tbl = ax.table(
        cellText=display_df.values,
        colLabels=display_df.columns,
        rowLabels=display_df.index.astype(str),
        cellLoc="center",
        rowLoc="left",
        loc="center"
    )
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(9)
    tbl.scale(1.0, 1.35)

    for (r, c), cell in tbl.get_celld().items():
        cell.set_edgecolor("#CBD5E1")
        if r == 0:
            cell.set_facecolor("#0F172A")
            cell.set_text_props(color="white", fontweight="bold")
        elif c == -1:
            cell.set_facecolor("#E2E8F0")
            cell.set_text_props(color="#0F172A", fontweight="bold")
        elif r % 2 == 0:
            cell.set_facecolor("#F3ECE0")
        else:
            cell.set_facecolor(bg_warm)

    add_header_branding(fig, ax, title, logo_arr)
    out_path = OUTPUT_DIR / filename
    plt.savefig(out_path, dpi=180, bbox_inches="tight", pad_inches=0.22, facecolor=fig.get_facecolor())
    plt.close(fig)


def dry_spell_stats(df: pd.DataFrame):
    precip = df["precipitation"].fillna(0)
    is_dry = (precip <= 0).astype(int)
    spell_id = (is_dry != is_dry.shift()).cumsum()
    dry_runs = (
        df.assign(is_dry=is_dry, spell_id=spell_id)
        .loc[is_dry == 1]
        .groupby("spell_id")
        .agg(
            days=("is_dry", "count"),
            start_date=("temp_avg", lambda s: s.index.min().strftime("%Y-%m-%d")),
            end_date=("temp_avg", lambda s: s.index.max().strftime("%Y-%m-%d")),
        )
    )
    if dry_runs.empty:
        return None
    return dry_runs.sort_values("days", ascending=False).iloc[0].to_dict()


def output_01_and_02(df: pd.DataFrame, logo_arr):
    plt.style.use("seaborn-v0_8-whitegrid")
    month_labels = ["Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic"]

    monthly = df.groupby("month")[["temp_min", "temp_avg", "temp_max"]].mean()
    bg_01 = "#FAF6F0"
    fig, ax = plt.subplots(figsize=(11, 5.8), dpi=180, facecolor=bg_01)
    ax.set_facecolor(bg_01)
    ax.plot(monthly.index, monthly["temp_max"], marker="o", linewidth=2.2, color="#EA580C", label="Temp. Max Media (°C)")
    ax.plot(monthly.index, monthly["temp_avg"], marker="o", linewidth=2.5, color="#0284C7", label="Temp. Media (°C)")
    ax.plot(monthly.index, monthly["temp_min"], marker="o", linewidth=2.2, color="#2563EB", label="Temp. Min Media (°C)")
    ax.fill_between(monthly.index, monthly["temp_min"], monthly["temp_max"], color="#38BDF8", alpha=0.12)
    ax.set_xticks(range(1, 13))
    ax.set_xticklabels(month_labels)
    ax.set_ylabel("Temperatura (°C)")
    ax.legend(loc="upper left")
    add_header_branding(fig, ax, "01 — Andamento Termico Mensile Medio", logo_arr)
    plt.savefig(OUTPUT_DIR / "01_andamento_mensile_temperature.png", dpi=180, bbox_inches="tight", pad_inches=0.22, facecolor=fig.get_facecolor())
    plt.close(fig)

    annual = df.groupby("year")[["temp_min", "temp_avg", "temp_max"]].mean().dropna(how="all")
    bg_02 = "#F7F3EB"
    fig, ax = plt.subplots(figsize=(11.5, 5.8), dpi=180, facecolor=bg_02)
    ax.set_facecolor(bg_02)
    ax.plot(annual.index, annual["temp_avg"], marker="s", linewidth=2.5, color="#0F172A", label="Media Annua (°C)")
    ax.plot(annual.index, annual["temp_max"], marker="^", linestyle="--", color="#DC2626", label="Max Media Annua (°C)")
    ax.plot(annual.index, annual["temp_min"], marker="v", linestyle="--", color="#2563EB", label="Min Media Annua (°C)")

    if len(annual) >= 2 and annual["temp_avg"].notna().sum() >= 2:
        valid = annual["temp_avg"].dropna()
        slope, intercept = np.polyfit(valid.index, valid.values, 1)
        ax.plot(valid.index, slope * valid.index + intercept, color="#F59E0B", linewidth=2, linestyle=":",
                label=f"Trend lineare ({slope:+.2f} °C/anno)")

    ax.set_xticks(annual.index)
    ax.set_ylabel("Temperatura (°C)")
    ax.legend(loc="center left", bbox_to_anchor=(1.02, 0.5), frameon=True, framealpha=0.95)
    add_header_branding(fig, ax, "02 — Trend Temperatura Annuale", logo_arr)
    plt.savefig(OUTPUT_DIR / "02_trend_temperatura_annuale.png", dpi=180, bbox_inches="tight", pad_inches=0.22, facecolor=fig.get_facecolor())
    plt.close(fig)


def output_03_and_04(df: pd.DataFrame, logo_arr):
    seasonal = df.groupby("season").agg(
        temp_min_media=("temp_min", "mean"),
        temp_avg_media=("temp_avg", "mean"),
        temp_max_media=("temp_max", "mean"),
        escursione_media=("temp_excursion", "mean"),
        giorni_gelo=("temp_min", lambda s: int((s <= 0).sum())),
        giorni_caldo_estremo=("temp_max", lambda s: int((s >= EXTREME_TEMP_THRESHOLD).sum())),
    ).reindex(["Inverno", "Primavera", "Estate", "Autunno"])
    save_table_image(seasonal, "03 — Analisi Climatica Stagionale", "03_tabella_climatica_stagionale.png", logo_arr)

    yoy_cols = {
        "temp_avg": ("temp_avg", "mean"),
        "temp_max_abs": ("temp_max", "max"),
        "temp_min_abs": ("temp_min", "min"),
        "escursione_media": ("temp_excursion", "mean"),
        "giorni_gelo": ("temp_min", lambda s: int((s <= 0).sum())),
        "giorni_estremi": ("temp_max", lambda s: int((s >= EXTREME_TEMP_THRESHOLD).sum())),
        "pioggia_tot_mm": ("precipitation", "sum"),
    }
    if not df["pressure"].isna().all():
        yoy_cols["press_media_hpa"] = ("pressure", "mean")
    if not df["wind_gust"].isna().all():
        yoy_cols["raffica_max"] = ("wind_gust", "max")

    yoy = df.groupby("year").agg(**yoy_cols)
    save_table_image(yoy, "04 — Confronto Annuale", "04_tabella_confronto_annuale.png", logo_arr)


def output_07(df: pd.DataFrame, logo_arr):
    cols = ["precipitation", "temp_avg"]
    if not df["pressure"].isna().all():
        cols.append("pressure")
    if not df["wind_gust"].isna().all():
        cols.append("wind_gust")

    top_rain = df.sort_values("precipitation", ascending=False).head(10)[cols].copy()
    top_rain.index = top_rain.index.strftime("%Y-%m-%d")
    save_table_image(top_rain, "07 — Top 10 Giorni più Piovosi", "07_tabella_giorni_piu_piovosi.png", logo_arr)


def output_08_current_month(df: pd.DataFrame, logo_arr):
    """Grafico giornaliero del mese in corso con trendline Max/Min, cumulata pioggia e box dettaglio."""
    plt.style.use("seaborn-v0_8-whitegrid")
    ref_dt = df.index.max().date() if not df.empty else date.today()
    year = ref_dt.year
    month = ref_dt.month
    days_in_month = calendar.monthrange(year, month)[1]
    month_names_it = {
        1: "Gennaio", 2: "Febbraio", 3: "Marzo", 4: "Aprile",
        5: "Maggio", 6: "Giugno", 7: "Luglio", 8: "Agosto",
        9: "Settembre", 10: "Ottobre", 11: "Novembre", 12: "Dicembre"
    }

    full_idx = pd.date_range(date(year, month, 1), date(year, month, days_in_month), freq="D")
    sub = df[(df.index.year == year) & (df.index.month == month)].reindex(full_idx)

    days = np.arange(1, days_in_month + 1)
    tmax = pd.to_numeric(sub["temp_max"], errors="coerce")
    tmin = pd.to_numeric(sub["temp_min"], errors="coerce")
    tavg = pd.to_numeric(sub["temp_avg"], errors="coerce")

    # Consideriamo presenti solo i giorni effettivamente rilevati (evita di sommare 0 su giorni futuri)
    has_data = sub[["temp_max", "temp_min", "temp_avg", "precipitation"]].notna().any(axis=1)
    last_present_day = int(days[has_data.values][-1]) if has_data.any() else 0

    rain_raw = pd.to_numeric(sub["precipitation"], errors="coerce")
    rain = rain_raw.where(has_data, np.nan).fillna(0.0)
    rain_cum = rain.where(has_data, np.nan).cumsum()

    # Medie temperature sui giorni presenti
    valid_max = tmax.dropna()
    valid_min = tmin.dropna()
    media_max = float(valid_max.mean()) if len(valid_max) else np.nan
    media_min = float(valid_min.mean()) if len(valid_min) else np.nan

    # Dettaglio precipitazioni giorno per giorno (solo giorni con pioggia > 0)
    rainy_items = [
        f"g.{int(d)}: {float(rain_raw.loc[dt]):.1f}"
        for d, dt in zip(days, full_idx)
        if has_data.loc[dt] and pd.notna(rain_raw.loc[dt]) and float(rain_raw.loc[dt]) > 0
    ]
    tot_precip = float(rain_cum.dropna().iloc[-1]) if rain_cum.notna().any() else 0.0

    bg_08 = "#F9F4EC"
    fig, ax_temp = plt.subplots(figsize=(14.6, 6.4), dpi=180, facecolor=bg_08)
    ax_temp.set_facecolor(bg_08)
    ax_rain = ax_temp.twinx()

    ax_temp.set_zorder(ax_rain.get_zorder() + 1)
    ax_temp.patch.set_visible(False)

    rain_mask = has_data.values & (rain.values > 0)
    rain_days = days[rain_mask]
    rain_vals = rain.values[rain_mask]
    bars = ax_rain.bar(
        rain_days,
        rain_vals,
        width=0.62,
        color="#38BDF8",
        edgecolor="#0284C7",
        linewidth=0.8,
        alpha=0.65,
        label="Pioggia (mm)"
    )

    # Linea cumulativa opzionale fino all'ultimo giorno presente
    cum_handles = []
    if last_present_day > 0:
        x_cum = days[:last_present_day]
        y_cum = rain_cum.values[:last_present_day]
        l_cum, = ax_rain.plot(
            x_cum, y_cum,
            color="#0369A1", linestyle=":", linewidth=2.0, marker=".", markersize=5,
            label="Cumulata pioggia (mm)"
        )
        cum_handles.append(l_cum)

    l_max, = ax_temp.plot(days, tmax.values, color="#DC2626", linestyle="-", linewidth=2.3, marker="o", markersize=4.5, label="Temp. Max (°C)")
    l_min, = ax_temp.plot(days, tmin.values, color="#2563EB", linestyle="-", linewidth=2.3, marker="o", markersize=4.5, label="Temp. Min (°C)")
    l_avg, = ax_temp.plot(days, tavg.values, color="#6B7280", linestyle="-", linewidth=2.0, marker="s", markersize=4.0, label="Temp. Media (°C)")

    # Rette di tendenza sui giorni validi del mese
    trend_handles = []
    mask_max = tmax.notna().values
    if mask_max.sum() >= 2:
        x_m = days[mask_max]
        y_m = tmax.values[mask_max]
        m_max, q_max = np.polyfit(x_m, y_m, 1)
        l_tr_max, = ax_temp.plot(x_m, m_max * x_m + q_max, color="#DC2626", linestyle="--", linewidth=1.8, alpha=0.85, label="Trend Max")
        trend_handles.append(l_tr_max)

    mask_min = tmin.notna().values
    if mask_min.sum() >= 2:
        x_n = days[mask_min]
        y_n = tmin.values[mask_min]
        m_min, q_min = np.polyfit(x_n, y_n, 1)
        l_tr_min, = ax_temp.plot(x_n, m_min * x_n + q_min, color="#2563EB", linestyle="--", linewidth=1.8, alpha=0.85, label="Trend Min")
        trend_handles.append(l_tr_min)

    ax_temp.set_xlim(0.5, days_in_month + 0.5)
    ax_temp.set_xticks(days)
    ax_temp.set_xticklabels([str(d) for d in days])
    ax_temp.set_xlabel(f"Giorno di {month_names_it.get(month, month)} {year}")
    ax_temp.set_ylabel("Temperatura (°C)")

    max_rain_axis = max(
        float(rain_vals.max()) if len(rain_vals) else 0.0,
        float(rain_cum.max()) if rain_cum.notna().any() else 0.0,
        5.0
    )
    ax_rain.set_ylim(0, max_rain_axis * 1.15)
    ax_rain.set_ylabel("Precipitazioni (mm)", color="#0284C7")
    ax_rain.tick_params(axis="y", colors="#0284C7")
    ax_rain.grid(False)

    legend_handles = [l_max, l_min, l_avg] + trend_handles + cum_handles
    if len(bars) > 0:
        legend_handles.append(bars)
    ax_temp.legend(
        handles=legend_handles,
        loc="upper left",
        bbox_to_anchor=(1.09, 1.0),
        frameon=True,
        framealpha=0.95
    )

    max_txt = f"{media_max:.1f} °C" if pd.notna(media_max) else "N/D"
    min_txt = f"{media_min:.1f} °C" if pd.notna(media_min) else "N/D"

    # Dettaglio compatto (a capo ogni 3 giorni piovosi per non allargare il box)
    if rainy_items:
        chunks = [", ".join(rainy_items[i:i + 3]) for i in range(0, len(rainy_items), 3)]
        detail_txt = "\n".join(chunks)
    else:
        detail_txt = "Nessuna pioggia"

    summary_text = (
        f"Media temp. Max: {max_txt}\n"
        f"Media temp. Min: {min_txt}\n"
        f"Tot. precip. (fino g.{last_present_day}): {tot_precip:.1f} mm\n"
        f"Giorni pioggia: {len(rainy_items)}\n"
        f"Dettaglio mm:\n{detail_txt}"
    )

    ax_temp.text(
        1.09, 0.44, summary_text,
        transform=ax_temp.transAxes,
        fontsize=9.2,
        fontweight="bold",
        color="#0F172A",
        va="top", ha="left",
        bbox=dict(boxstyle="round,pad=0.55", facecolor="#FFFFFF", edgecolor="#0F172A", linewidth=1.4)
    )

    fig.subplots_adjust(right=0.78)
    title = f"08 — Dettaglio Giornaliero {month_names_it.get(month, month)} {year}"
    add_header_branding(fig, ax_temp, title, logo_arr)
    plt.savefig(OUTPUT_DIR / "08_andamento_mensile_corrente.png", dpi=180, bbox_inches="tight", pad_inches=0.22, facecolor=fig.get_facecolor())
    plt.close(fig)


def main():
    ensure_dirs()
    data_obj = sync_weather_json(JSON_FILE, STATION_ID, START_DATE)
    df = load_weather_dataframe(data_obj)

    if df.empty:
        print(f"Nessun dato disponibile: crea '{ENV_FILE}' con WU_API_KEY=... oppure imposta la variabile d'ambiente e riavvia VSC.")
        return

    logo_arr = get_clean_logo_array(LOGO_FILE, LOGO_SIZE_PX)

    output_01_and_02(df, logo_arr)
    output_03_and_04(df, logo_arr)
    output_07(df, logo_arr)
    output_08_current_month(df, logo_arr)

    longest_dry = dry_spell_stats(df)
    print(f"=== {STATION_ID} ({df.index.min().strftime('%Y-%m-%d')} -> {df.index.max().strftime('%Y-%m-%d')}) ===")
    print(f"Giorni totali analizzati: {len(df)}")
    if longest_dry:
        print(f"Serie siccitosa più lunga: {longest_dry['days']} giorni ({longest_dry['start_date']} -> {longest_dry['end_date']})")
    print(f"Output 01, 02, 03, 04, 07, 08 salvati in: {OUTPUT_DIR.resolve()}")


if __name__ == "__main__":
    main()
