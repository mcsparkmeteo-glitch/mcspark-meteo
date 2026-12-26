# ============================================================
# McSPARK METEO - ICON-2I (2.2 km) ANIMAZIONE FLUIDA NUBI E PIOGGIA
# Finestra 00:00 - 24:00 di domani, ora italiana -> MP4
# Librerie in più rispetto al vecchio script: scipy, opencv-python
# ============================================================

import gc
import os
import re
import sys
import zipfile
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import cv2
import numpy as np
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from PIL import Image, ImageDraw, ImageFont
import imageio.v2 as imageio
from scipy.ndimage import map_coordinates

import xarray as xr


# ---------------- CONFIGURAZIONE ----------------
LON_MIN, LON_MAX = 4.0, 21.0
LAT_MIN, LAT_MAX = 35.0, 48.5
LARGHEZZA = 1080            # pixel (abbassare a 800 se manca memoria)
FRAME_PER_ORA = 16          # più alto = più morbido (e più lento)
FPS = 24                    # 24 ore -> circa 16 secondi

ITALY_TZ = ZoneInfo("Europe/Rome")
BASE_DIR = Path(__file__).resolve().parent
ICON2I_DATA_DIR = BASE_DIR / "dati_icon2i"
LOGO_FILE = BASE_DIR / "logo.jpg"
OUTPUT_MP4 = BASE_DIR / "McSpark_Meteo_ICON2I_Precipitazioni_24h_Italia.mp4"

METEOHUB_DATASET_ID = "ICON_2I_SURFACE_PRESSURE_LEVELS"
METEOHUB_OPENDATA_URL = (
    f"https://meteohub.agenziaitaliameteo.it/api/opendata/{METEOHUB_DATASET_ID}/download"
)
METEOHUB_NWP_BASE_URL = (
    "https://meteohub.agenziaitaliameteo.it/nwp/ICON-2I_SURFACE_PRESSURE_LEVELS"
)
METEOHUB_VAR_DIR = "TOT_PREC"

ICON2I_URL_TEMPLATE = os.environ.get("ICON2I_URL_TEMPLATE", "").strip()
ICON2I_API_TOKEN = os.environ.get("ICON2I_API_TOKEN", "").strip()


MARE, TERRA, COSTA = "#2b3845", "#a89062", "#111111"
NUBI_MARE, NUBI_TERRA = "#f4f4f4", "#f3ead0"   # sulla terra le nubi sono color crema

# soglie in mm/1h e colori (sfumati fra loro)
SOGLIE = [0.2, 1, 2, 4, 7, 10, 15, 25, 40, 60]
COLORI = ["#8fd3fa", "#4aaef0", "#1f74e0", "#1a3fc4", "#5a20b0",
          "#b0208a", "#e0203a", "#ff8c00", "#ffe000", "#fff6c0"]


# ---------------- GEOMETRIA (proiezione di Mercatore) ----------------
def merc(lat):
    return np.log(np.tan(np.pi / 4 + np.radians(lat) / 2))

ALTEZZA = int(round(LARGHEZZA * (merc(LAT_MAX) - merc(LAT_MIN))
                    / np.radians(LON_MAX - LON_MIN) / 2)) * 2
LON_PX = np.linspace(LON_MIN, LON_MAX, LARGHEZZA)
LAT_PX = np.degrees(2 * np.arctan(np.exp(
    np.linspace(merc(LAT_MAX), merc(LAT_MIN), ALTEZZA))) - np.pi / 2)


def su_pixel(campo, lats, lons):
    """Dalla griglia del modello ai pixel, con interpolazione cubica."""
    if lats[0] > lats[-1]:
        lats, campo = lats[::-1], campo[::-1, :]
    iy = np.interp(LAT_PX, lats, np.arange(len(lats)))
    ix = np.interp(LON_PX, lons, np.arange(len(lons)))
    yy, xx = np.meshgrid(iy.astype(np.float32), ix.astype(np.float32), indexing="ij")
    out = map_coordinates(np.nan_to_num(campo), [yy, xx], order=1, mode="nearest")
    return np.clip(out, 0, None).astype(np.float32)


# ---------------- MOVIMENTO (optical flow) ----------------
def flusso(a, b, scala):
    """Stima di quanto e dove si spostano le strutture fra due istanti."""
    img = [np.clip(np.sqrt(x / scala) * 255, 0, 255).astype(np.uint8) for x in (a, b)]
    return cv2.calcOpticalFlowFarneback(img[0], img[1], None, 0.5, 5, 61, 5, 7, 1.5,
                                        cv2.OPTFLOW_FARNEBACK_GAUSSIAN)


class Sequenza:
    """Campi a istanti noti; restituisce il campo a un'ora qualsiasi."""
    def __init__(self, ore, campi, scala):
        self.ore, self.campi, self.scala = ore, campi, scala
        self.flussi = {}
        self.x, self.y = np.meshgrid(np.arange(LARGHEZZA, dtype=np.float32),
                                     np.arange(ALTEZZA, dtype=np.float32))

    def a(self, ora):
        i = int(np.clip(np.searchsorted(self.ore, ora, "right") - 1, 0, len(self.ore) - 2))
        t = float(np.clip((ora - self.ore[i]) / (self.ore[i + 1] - self.ore[i]), 0, 1))
        A, B = self.campi[i], self.campi[i + 1]
        if i not in self.flussi:
            self.flussi = {i: flusso(A, B, self.scala)}
        fx, fy = self.flussi[i][..., 0], self.flussi[i][..., 1]

        def sposta(c, k):
            return cv2.remap(c, self.x + k * fx, self.y + k * fy,
                             cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        return (1 - t) * sposta(A, -t) + t * sposta(B, 1 - t)


# ---------------- GRAFICA ----------------
def sfondo_mappa():
    """Disegna una sola volta terra/mare e, a parte, coste e confini."""
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    proj = ccrs.Mercator()
    pts = proj.transform_points(ccrs.PlateCarree(),
                                np.array([LON_MIN, LON_MAX]), np.array([LAT_MIN, LAT_MAX]))

    def disegna(linee):
        fig = plt.figure(figsize=(LARGHEZZA / 100, ALTEZZA / 100), dpi=100)
        ax = fig.add_axes([0, 0, 1, 1], projection=proj)
        ax.set_xlim(pts[0, 0], pts[1, 0])
        ax.set_ylim(pts[0, 1], pts[1, 1])
        ax.set_aspect("auto")
        ax.spines["geo"].set_visible(False)
        ax.patch.set_alpha(0)
        fig.patch.set_alpha(0)
        if linee:
            ax.coastlines("50m", linewidth=1.6, color=COSTA)
            ax.add_feature(cfeature.BORDERS.with_scale("50m"), linewidth=0.9, edgecolor=COSTA)
        else:
            ax.patch.set_alpha(1)
            ax.set_facecolor(MARE)
            ax.add_feature(cfeature.LAND.with_scale("50m"), facecolor=TERRA)
        fig.canvas.draw()
        img = np.asarray(fig.canvas.buffer_rgba()).copy()
        plt.close(fig)
        return img

    return disegna(False)[..., :3].astype(np.float32), disegna(True).astype(np.float32)


def rgb(c):
    return np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)


_MM = np.linspace(0, SOGLIE[-1], int(SOGLIE[-1] * 20) + 1)          # passo 0,05 mm
_POS = np.interp(_MM, SOGLIE, np.arange(len(SOGLIE)))
LUT_COL = np.stack([np.interp(_POS, np.arange(len(COLORI)), [rgb(c)[k] for c in COLORI])
                    for k in range(3)], axis=-1).astype(np.float32)
LUT_ALPHA = np.interp(_MM, [0.1, 0.5], [0, 0.92]).astype(np.float32)


def colora_pioggia(mm):
    """Colore e trasparenza presi da una tabella pronta: occupa poca memoria."""
    i = np.clip(mm * 20, 0, len(_MM) - 1).astype(np.int16)
    return LUT_COL[i], LUT_ALPHA[i][..., None]


def font(px, grassetto=True):
    nome = font_manager.FontProperties(family="DejaVu Sans",
                                       weight="bold" if grassetto else "normal")
    return ImageFont.truetype(font_manager.findfont(nome), px)


GIORNI = ["LUNEDÌ", "MARTEDÌ", "MERCOLEDÌ", "GIOVEDÌ", "VENERDÌ", "SABATO", "DOMENICA"]
MESI = ["GENNAIO", "FEBBRAIO", "MARZO", "APRILE", "MAGGIO", "GIUGNO", "LUGLIO",
        "AGOSTO", "SETTEMBRE", "OTTOBRE", "NOVEMBRE", "DICEMBRE"]


BLU, ARANCIO = "#0b5a8f", "#f7981d"      # colori McSpark


def etichette(img, quando, ora_testo, run, logo):
    d = ImageDraw.Draw(img)
    giorno = f"{GIORNI[quando.weekday()]} {quando.day} {MESI[quando.month - 1]}"
    f1 = font(28)
    w = int(d.textlength(giorno, font=f1))
    x = (LARGHEZZA - (w + 220)) // 2                      # al centro
    d.rounded_rectangle([x, 20, x + w + 220, 76], radius=28, fill=BLU)
    d.rounded_rectangle([x + w + 44, 25, x + w + 215, 71], radius=23, fill=ARANCIO)
    d.text((x + 24, 48), giorno, font=f1, fill="white", anchor="lm")
    d.text((x + w + 129, 48), f"ore {ora_testo}", font=f1, fill="#10202e", anchor="mm")

    # legenda
    x0, y0, passo = 24, ALTEZZA - 62, 62
    d.rectangle([x0 - 10, y0 - 30, x0 + passo * len(SOGLIE) + 10, ALTEZZA - 12], fill="#1d2733")
    d.text((x0, y0 - 16), "Precipitazioni (mm in 1 ora)", font=font(14), fill="white", anchor="lm")
    for i, (s, c) in enumerate(zip(SOGLIE, COLORI)):
        d.rectangle([x0 + i * passo, y0, x0 + (i + 1) * passo, y0 + 14], fill=c)
        d.text((x0 + i * passo + passo // 2, y0 + 30), f"{s:g}", font=font(13, False),
               fill="white", anchor="mm")
    for k, riga in enumerate(["Dati ICON-2I 2.2 km (MeteoHub)", f"Elaborazione McSpark Meteo · corsa {run:%d/%m %H} UTC"]):
        d.text((LARGHEZZA - 16, ALTEZZA - 46 + 22 * k), riga, font=font(14, False), fill="white",
               anchor="rm", stroke_width=2, stroke_fill="#10202e")
    if logo is not None:
        img.paste(logo, (LARGHEZZA - logo.width - 20, 24))


# ---------------- DOWNLOAD E LETTURA (dal tuo script) ----------------
def normalize_longitude(ds):
    if "longitude" in ds.coords:
        lon = ds.longitude
        if float(lon.max()) > 180:
            ds = ds.assign_coords(longitude=((lon + 180) % 360) - 180)
            ds = ds.sortby("longitude")
    elif "lon" in ds.coords:
        lon = ds.lon
        if float(lon.max()) > 180:
            ds = ds.assign_coords(lon=((lon + 180) % 360) - 180)
            ds = ds.sortby("lon")
    return ds


def get_lat_lon(ds):
    if "latitude" in ds.coords:
        return "latitude", "longitude"
    elif "lat" in ds.coords:
        return "lat", "lon"
    else:
        raise ValueError("Coordinate lat/lon non riconosciute nel dataset ICON-2I.")


def compute_italy_24h_window_utc(now_utc=None):
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)

    now_italy = now_utc.astimezone(ITALY_TZ)
    next_day_italy = (now_italy + timedelta(days=1)).date()

    start_italy = datetime(
        next_day_italy.year, next_day_italy.month, next_day_italy.day,
        0, 0, 0, tzinfo=ITALY_TZ
    )
    end_italy = start_italy + timedelta(hours=24)

    start_utc = start_italy.astimezone(timezone.utc)
    end_utc = end_italy.astimezone(timezone.utc)
    return start_italy, end_italy, start_utc, end_utc


def select_best_icon2i_run(start_utc, now_utc=None):
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    candidates = []
    for day_offset in (-1, 0, 1):
        base_date = (now_utc + timedelta(days=day_offset)).date()
        for hour in (12, 0):
            run_dt = datetime(base_date.year, base_date.month, base_date.day, hour, 0, tzinfo=timezone.utc)
            if run_dt <= now_utc - timedelta(hours=2):
                lead_start = (start_utc - run_dt).total_seconds() / 3600.0
                if lead_start >= 1.0:
                    candidates.append(run_dt)

    if not candidates:
        raise RuntimeError("Nessun run ICON-2I (00/12 UTC) compatibile trovato.")

    return max(candidates)


def extract_precipitation_variable(ds):
    total_candidates = ["tp", "tot_prec", "apcp", "pr"]
    for name in total_candidates:
        if name in ds.data_vars:
            return ds[name]

    parts = []
    for part_name in ["RAIN_GSP", "RAIN_CON", "GRAU_GSP", "rain_gsp", "rain_con"]:
        if part_name in ds.data_vars:
            parts.append(ds[part_name])

    if parts:
        total = parts[0]
        for p in parts[1:]:
            total = total + p
        return total

    raise ValueError(
        f"Variabile precipitazione non trovata nel dataset. Variabili disponibili: {list(ds.data_vars)}"
    )


def unpack_if_archive(file_path, target_dir):
    extracted = []
    if zipfile.is_zipfile(file_path):
        with zipfile.ZipFile(file_path, "r") as zf:
            for member in zf.namelist():
                if not member.endswith("/"):
                    dest = target_dir / Path(member).name
                    with zf.open(member) as src_f, open(dest, "wb") as dst_f:
                        dst_f.write(src_f.read())
                    extracted.append(dest)
        return extracted

    if tarfile.is_tarfile(file_path):
        with tarfile.open(file_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    dest = target_dir / Path(member.name).name
                    src_f = tf.extractfile(member)
                    if src_f is not None:
                        with src_f, open(dest, "wb") as dst_f:
                            dst_f.write(src_f.read())
                        extracted.append(dest)
        return extracted

    return [file_path]


def find_local_icon2i_files(run_dt):
    tag_compact = run_dt.strftime("%Y%m%d%H")
    tag_iso = run_dt.strftime("%Y-%m-%dT%H")
    patterns = ["*.grib2", "*.grib", "*.grb2", "*.nc", "*.nc4"]

    matched = []
    for pat in patterns:
        for p in sorted(ICON2I_DATA_DIR.glob(pat)):
            if tag_compact in p.name or tag_iso in p.name:
                matched.append(p)
    return matched


def download_from_opendata_api(run_dt, run_sub_dir, headers):
    reftime_str = run_dt.strftime("%Y-%m-%d")
    run_hour_str = run_dt.strftime("%H")
    params_variants = [
        {"reftime": reftime_str, "run": run_hour_str, "variable": METEOHUB_VAR_DIR},
        {"reftime": reftime_str, "run": run_hour_str},
    ]

    for params in params_variants:
        try:
            print(f"Tentativo download API OpenData MeteoHub ({params})...")
            resp = requests.get(METEOHUB_OPENDATA_URL, params=params, headers=headers, timeout=180)
            if resp.status_code == 200 and len(resp.content) > 1024:
                archive_name = f"icon2i_{run_dt.strftime('%Y%m%d%H')}_opendata.bin"
                archive_path = run_sub_dir / archive_name
                with open(archive_path, "wb") as f_out:
                    f_out.write(resp.content)
                files = unpack_if_archive(archive_path, run_sub_dir)
                valid_files = [
                    f for f in files
                    if f.suffix.lower() in {".grib2", ".grib", ".grb2", ".nc", ".nc4"}
                ]
                if valid_files:
                    return valid_files
        except Exception as exc:
            print(f"API OpenData non disponibile per parametri {params}: {exc}")

    return []


def extract_href_links(html_text):
    regex_str = r"""href\s*=\s*["']([^"']+)["']"""
    return re.findall(regex_str, html_text, flags=re.IGNORECASE)


def download_from_nwp_directory(run_dt, run_sub_dir, headers, var=METEOHUB_VAR_DIR):
    run_tag = run_dt.strftime("%Y%m%d%H")
    index_url = f"{METEOHUB_NWP_BASE_URL}/{run_tag}/{var}/"
    print(f"Tentativo download da directory NWP: {index_url}")
    resp = requests.get(index_url, headers=headers, timeout=60)
    resp.raise_for_status()

    hrefs = extract_href_links(resp.text)
    file_links = [
        h for h in hrefs
        if not h.startswith("?") and not h.startswith("/") and not h.endswith("/")
        and any(h.lower().endswith(ext) for ext in (".grib2", ".grib", ".grb2", ".nc", ".nc4", ".zip", ".tar", ".tar.gz", ".tgz"))
    ]

    downloaded = []
    for fname in file_links:
        file_url = urljoin(index_url, fname)
        out_path = run_sub_dir / Path(fname).name
        if not out_path.exists():
            print(f"Download {fname}...")
            parziale = out_path.with_name(out_path.name + ".part")
            with requests.get(file_url, headers=headers, timeout=120, stream=True) as r_f:
                r_f.raise_for_status()
                with open(parziale, "wb") as f_out:
                    for blocco in r_f.iter_content(chunk_size=1024 * 1024):
                        f_out.write(blocco)
            parziale.replace(out_path)      # il file compare solo se completo
        downloaded.extend(unpack_if_archive(out_path, run_sub_dir))

    return [
        f for f in downloaded
        if f.suffix.lower() in {".grib2", ".grib", ".grb2", ".nc", ".nc4"}
    ]


def _open_single_grib_or_nc(file_path):
    if file_path.suffix.lower() in {".nc", ".nc4"}:
        return [xr.open_dataset(file_path, engine="netcdf4")]

    opened = []
    try:
        ds_single = xr.open_dataset(
            file_path,
            engine="cfgrib",
            cache=False,
            backend_kwargs={"indexpath": ""},
        )
        opened.append(ds_single)
        return opened
    except Exception:
        pass

    try:
        if hasattr(xr, "open_datasets"):
            ds_list = xr.open_datasets(
                file_path,
                engine="cfgrib",
            cache=False,
                backend_kwargs={"indexpath": ""},
            )
            if ds_list:
                return list(ds_list)
    except Exception:
        pass

    for step_type in ("accum", "instant"):
        try:
            ds_st = xr.open_dataset(
                file_path,
                engine="cfgrib",
            cache=False,
                backend_kwargs={
                    "indexpath": "",
                    "filter_by_keys": {"stepType": step_type},
                },
            )
            opened.append(ds_st)
        except Exception:
            pass

    if opened:
        return opened

    raise RuntimeError(f"Impossibile aprire {file_path.name} con cfgrib.")


def load_icon2i_dataset(run_dt, needed_steps, var=METEOHUB_VAR_DIR):
    run_tag = run_dt.strftime("%Y%m%d%H")
    pioggia = var == METEOHUB_VAR_DIR
    run_sub_dir = ICON2I_DATA_DIR / (run_tag if pioggia else f"{run_tag}_{var}")
    run_sub_dir.mkdir(parents=True, exist_ok=True)

    headers = {"Authorization": f"Bearer {ICON2I_API_TOKEN}"} if ICON2I_API_TOKEN else {}

    data_files = (find_local_icon2i_files(run_dt) if pioggia else []) + [
        p for p in sorted(run_sub_dir.glob("*"))
        if p.suffix.lower() in {".grib2", ".grib", ".grb2", ".nc", ".nc4"}
    ]

    if not data_files and not pioggia:
        data_files = download_from_nwp_directory(run_dt, run_sub_dir, headers, var)
    elif not data_files:
        if ICON2I_URL_TEMPLATE:
            for step_h in needed_steps:
                url = ICON2I_URL_TEMPLATE.format(
                    date=run_dt.strftime("%Y%m%d"),
                    hour=run_dt.strftime("%H"),
                    run=run_tag,
                    step=step_h,
                    step3=f"{step_h:03d}"
                )
                out_file = run_sub_dir / f"icon2i_{run_tag}_f{step_h:03d}.grib2"
                resp = requests.get(url, headers=headers, timeout=120)
                resp.raise_for_status()
                with open(out_file, "wb") as f_out:
                    f_out.write(resp.content)
                data_files.extend(unpack_if_archive(out_file, run_sub_dir))
        else:
            data_files = download_from_opendata_api(run_dt, run_sub_dir, headers)
            if not data_files:
                data_files = download_from_nwp_directory(run_dt, run_sub_dir, headers)

    if not data_files:
        msg_err = "Impossibile scaricare automaticamente i dati ICON-2I per il run "
        msg_err += f"{run_dt.strftime('%Y-%m-%d %H:%M UTC')}. "
        msg_err += "Controlla la connessione o imposta ICON2I_URL_TEMPLATE / ICON2I_API_TOKEN."
        raise FileNotFoundError(msg_err)

    datasets = []
    for f in sorted(set(data_files)):
        try:
            datasets.extend(_open_single_grib_or_nc(f))
        except Exception as exc:
            print(f"Attenzione: impossibile aprire {f.name}: {exc}")

    if not datasets:
        raise RuntimeError("Nessun file ICON-2I valido e leggibile.")
    if len(datasets) == 1:
        return datasets[0]
    try:
        return xr.combine_by_coords(datasets, combine_attrs="override")
    except Exception:
        return xr.merge(datasets, compat="override", combine_attrs="override")


def _clean_2d_field(da):
    lat_name, lon_name = get_lat_lon(da)
    keep_dims = {lat_name, lon_name}
    drop_squeeze = [d for d in da.dims if d not in keep_dims and da.sizes[d] == 1]
    if drop_squeeze:
        da = da.squeeze(drop_squeeze, drop=True)

    non_spatial_coords = [
        c for c in da.coords
        if c not in keep_dims and not set(da[c].dims).issubset(keep_dims)
    ]
    if non_spatial_coords:
        da = da.drop_vars(non_spatial_coords, errors="ignore")
    return da


def get_step_slice(precip_da, run_dt, step_h):
    target_dt = run_dt + timedelta(hours=step_h)

    for coord_name in ["valid_time", "time"]:
        if coord_name in precip_da.coords and coord_name in precip_da.dims:
            coord_vals = precip_da[coord_name].values
            if np.issubdtype(coord_vals.dtype, np.datetime64):
                target_np = np.datetime64(target_dt.replace(tzinfo=None))
                idx = int(np.argmin(np.abs(coord_vals - target_np)))
                diff_hours = abs((coord_vals[idx] - target_np) / np.timedelta64(1, "h"))
                if diff_hours <= 0.1:
                    return _clean_2d_field(precip_da.isel({coord_name: idx}))

    if "step" in precip_da.coords and "step" in precip_da.dims:
        step_vals = precip_da["step"].values
        td = np.timedelta64(step_h, "h")
        if np.issubdtype(step_vals.dtype, np.timedelta64):
            idx = int(np.argmin(np.abs(step_vals - td)))
            diff_hours = abs((step_vals[idx] - td) / np.timedelta64(1, "h"))
            if diff_hours <= 0.1:
                return _clean_2d_field(precip_da.isel(step=idx))
        else:
            idx = int(np.argmin(np.abs(np.asarray(step_vals, dtype=float) - float(step_h))))
            if abs(float(step_vals[idx]) - float(step_h)) <= 0.1:
                return _clean_2d_field(precip_da.isel(step=idx))

    for coord_name in ["valid_time", "time"]:
        if coord_name in precip_da.coords and coord_name not in precip_da.dims:
            coord_vals = precip_da[coord_name].values
            if np.issubdtype(coord_vals.dtype, np.datetime64):
                target_np = np.datetime64(target_dt.replace(tzinfo=None))
                flat_vals = np.asarray(coord_vals).ravel()
                if flat_vals.size > 0:
                    pos = int(np.argmin(np.abs(flat_vals - target_np)))
                    diff_hours = abs((flat_vals[pos] - target_np) / np.timedelta64(1, "h"))
                    if diff_hours <= 0.1 and "step" in precip_da.dims:
                        return _clean_2d_field(precip_da.isel(step=pos))

    raise KeyError(f"Step +{step_h}h ({target_dt.strftime('%Y-%m-%d %H:%M UTC')}) non trovato.")


# ---------------- VIDEO ----------------
def crea_video(pioggia, nubi, run, inizio_utc, fine_utc, sfondo, linee):
    logo = None
    if LOGO_FILE.exists():
        logo = Image.open(LOGO_FILE).convert("RGB")
        logo = logo.resize((110, int(logo.height * 110 / logo.width)), Image.Resampling.LANCZOS)

    a_linee = linee[..., 3:] / 255.0
    terra = sfondo[..., :1] > 120                  # il mare è scuro, la terra chiara
    bianco = np.where(terra, rgb(NUBI_TERRA), rgb(NUBI_MARE)).astype(np.float32)
    h0 = (inizio_utc - run).total_seconds() / 3600
    durata = (fine_utc - inizio_utc).total_seconds() / 3600   # 24 (23 o 25 al cambio d'ora)
    totale = int(durata * FRAME_PER_ORA) + 1
    with imageio.get_writer(OUTPUT_MP4, fps=FPS, codec="libx264", quality=8,
                            macro_block_size=2) as video:
        for n in range(totale):
            ora = h0 + n / FRAME_PER_ORA
            frame = sfondo
            if nubi is not None:
                copertura = np.clip(nubi.a(ora), 0, 1)
                a_nubi = (np.clip((copertura - 0.15) / 0.85, 0, 1) * 0.82)[..., None]
                frame = frame * (1 - a_nubi) + bianco * a_nubi
            col, a_p = colora_pioggia(pioggia.a(ora))
            frame = frame * (1 - a_p) + col * a_p
            frame = frame * (1 - a_linee) + linee[..., :3] * a_linee

            img = Image.fromarray(frame.astype(np.uint8))
            istante = run + timedelta(hours=int(ora))
            quando = istante.astimezone(ITALY_TZ)
            ora_testo = f"{quando:%H}:00"
            if istante >= fine_utc:                  # ultimo fotogramma: 24:00
                quando, ora_testo = quando - timedelta(days=1), "24:00"
            etichette(img, quando, ora_testo, run, logo)
            video.append_data(np.asarray(img))
            if n % 50 == 0:
                print(f"Fotogramma {n}/{totale - 1}")
    print(f"Video salvato in: {OUTPUT_MP4}")


# ---------------- DATI ----------------
def campo_su_pixel(da):
    da = normalize_longitude(_clean_2d_field(da))
    lat_name, lon_name = get_lat_lon(da)
    da = da.transpose(lat_name, lon_name).sortby(lat_name)
    return su_pixel(da.values, da[lat_name].values, da[lon_name].values)


def scarica():
    start_it, end_it, start_utc, end_utc = compute_italy_24h_window_utc()
    run = select_best_icon2i_run(start_utc)
    primo = int(round((start_utc - run).total_seconds() / 3600))
    ultimo = int(round((end_utc - run).total_seconds() / 3600))
    steps = list(range(primo, ultimo + 1))
    print(f"Giornata {start_it:%d/%m/%Y} - corsa ICON-2I {run:%d/%m %H} UTC - step +{primo}h / +{ultimo}h")

    ds = load_icon2i_dataset(run, steps)
    cumulata = extract_precipitation_variable(ds)
    ore_p, campi_p = [], []
    precedente = campo_su_pixel(get_step_slice(cumulata, run, primo))
    for s in steps[1:]:
        # se manca un'ora lo script si ferma: meglio che mostrare dati sbagliati
        attuale = campo_su_pixel(get_step_slice(cumulata, run, s))
        ore_p.append(s - 0.5)                  # l'accumulo vale a metà dell'ora
        campi_p.append(np.clip(attuale - precedente, 0, None))
        precedente = attuale
    ds.close()
    del ds, cumulata
    gc.collect()
    pioggia = Sequenza(np.array(ore_p), campi_p, 10.0)

    try:
        ds = load_icon2i_dataset(run, steps, var="CLCT")
        nome = "clct" if "clct" in ds.data_vars else list(ds.data_vars)[0]
        campi_n = [campo_su_pixel(get_step_slice(ds[nome], run, s)) for s in steps]
        ds.close()
        if max(c.max() for c in campi_n) > 1.5:          # da % a 0-1
            campi_n = [c / 100.0 for c in campi_n]
        nubi = Sequenza(np.array(steps, float), campi_n, 1.0)
    except Exception as e:
        print("ATTENZIONE: nuvolosità non disponibile, video con la sola pioggia:", e)
        nubi = None
    return pioggia, nubi, run, start_utc, end_utc


if __name__ == "__main__":
    ICON2I_DATA_DIR.mkdir(exist_ok=True)
    sfondo, linee = sfondo_mappa()
    pioggia, nubi, run, inizio, fine = scarica()
    crea_video(pioggia, nubi, run, inizio, fine, sfondo, linee)
