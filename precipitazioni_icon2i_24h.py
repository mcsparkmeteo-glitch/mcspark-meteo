# ============================================================
# McSPARK METEO - ANIMAZIONE PRECIPITAZIONI ICON-2I (2.2 km)
# Finestra 00:00 - 24:00 ora italiana (CET/CEST gestito in UTC)
# Passo orario esatto (1h) + logo compatto in alto a sinistra
# ============================================================

import os
import re
import sys
import zipfile
import tarfile
import numpy as np
import requests
import xarray as xr
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urljoin
from pathlib import Path

import cartopy.crs as ccrs
import cartopy.feature as cfeature
from PIL import Image, ImageDraw
import imageio.v2 as imageio_v2


# ============================================================
# CONFIGURAZIONE
# ============================================================

LON_MIN = 6.0
LON_MAX = 19.0
LAT_MIN = 35.0
LAT_MAX = 48.0

ITALY_TZ = ZoneInfo("Europe/Rome")

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "precipitazioni_icon2i"
OUT_DIR.mkdir(exist_ok=True)

FRAMES_DIR = OUT_DIR / "frames_icon2i_1h"
FRAMES_DIR.mkdir(exist_ok=True)

ICON2I_DATA_DIR = BASE_DIR / "dati_icon2i"
ICON2I_DATA_DIR.mkdir(exist_ok=True)

LOGO_FILE = BASE_DIR / "logo.jpg"
OUTPUT_MP4_FILE = BASE_DIR / "McSpark_Meteo_ICON2I_Precipitazioni_24h_Italia.mp4"

# Passo orario nativo di 1 ora: 24 scadenze orarie (01:00 -> 24:00 Ora IT)
STEP_HOURS = 1
VIDEO_FPS = 3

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


# ============================================================
# FUNZIONI DI SUPPORTO
# ============================================================

def messaggio(testo):
    print()
    print("=" * 70)
    print(testo)
    print("=" * 70)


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


def clip_area(da):
    lat_name, lon_name = get_lat_lon(da)
    lat = da[lat_name]
    if float(lat[0]) < float(lat[-1]):
        return da.sel({lat_name: slice(LAT_MIN, LAT_MAX), lon_name: slice(LON_MIN, LON_MAX)})
    else:
        return da.sel({lat_name: slice(LAT_MAX, LAT_MIN), lon_name: slice(LON_MIN, LON_MAX)})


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


def download_from_nwp_directory(run_dt, run_sub_dir, headers):
    run_tag = run_dt.strftime("%Y%m%d%H")
    index_url = f"{METEOHUB_NWP_BASE_URL}/{run_tag}/{METEOHUB_VAR_DIR}/"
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
            r_f = requests.get(file_url, headers=headers, timeout=120)
            r_f.raise_for_status()
            with open(out_path, "wb") as f_out:
                f_out.write(r_f.content)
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


def load_icon2i_dataset(run_dt, needed_steps):
    run_tag = run_dt.strftime("%Y%m%d%H")
    run_sub_dir = ICON2I_DATA_DIR / run_tag
    run_sub_dir.mkdir(exist_ok=True)

    headers = {"Authorization": f"Bearer {ICON2I_API_TOKEN}"} if ICON2I_API_TOKEN else {}

    data_files = find_local_icon2i_files(run_dt) + [
        p for p in sorted(run_sub_dir.glob("*"))
        if p.suffix.lower() in {".grib2", ".grib", ".grb2", ".nc", ".nc4"}
    ]

    if not data_files:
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


def build_exact_hourly_steps(run_dt, start_utc, end_utc, step_hours=1):
    first_valid_utc = start_utc + timedelta(hours=step_hours)
    steps = []
    cur_utc = first_valid_utc
    while cur_utc <= end_utc:
        step_h = int(round((cur_utc - run_dt).total_seconds() / 3600.0))
        if step_h >= 1:
            steps.append(step_h)
        cur_utc += timedelta(hours=step_hours)
    return steps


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


def paste_header_logo(img, logo_path, target_width=64, radius=10, margin_x=14, margin_y=12):
    # Inserisce una versione compatta del logo in alto a sinistra, allineata all'area intestazione
    if not logo_path.exists():
        return img
    base_rgba = img.convert("RGBA")
    logo_rgba = Image.open(logo_path).convert("RGBA")
    wpercent = target_width / float(logo_rgba.size[0])
    target_height = max(1, int(float(logo_rgba.size[1]) * wpercent))
    logo_resized = logo_rgba.resize((target_width, target_height), Image.Resampling.LANCZOS)

    mask = Image.new("L", (target_width, target_height), 255)
    if radius > 0:
        draw = ImageDraw.Draw(mask)
        r = min(radius, target_width // 2, target_height // 2)
        draw.rounded_rectangle([0, 0, target_width - 1, target_height - 1], radius=r, fill=255)

    pos_x = max(0, margin_x)
    pos_y = max(0, margin_y)
    base_rgba.paste(logo_resized, (pos_x, pos_y), mask)
    return base_rgba.convert("RGB")


# ============================================================
# 1. CALCOLO FINESTRA 00:00 - 24:00 ORA ITALIANA E RUN ICON-2I
# ============================================================

messaggio("DEFINIZIONE FINESTRA 00:00-24:00 ORA ITALIANA SU ICON-2I (2.2 km)")

start_italy, end_italy, start_utc, end_utc = compute_italy_24h_window_utc()
run_dt = select_best_icon2i_run(start_utc)

hourly_target_steps = build_exact_hourly_steps(run_dt, start_utc, end_utc, step_hours=STEP_HOURS)
needed_steps = sorted(set([s - 1 for s in hourly_target_steps if s - 1 >= 0] + hourly_target_steps))

print(f"Finestra Italia: {start_italy.strftime('%d/%m/%Y %H:%M %Z')} -> {end_italy.strftime('%d/%m/%Y %H:%M %Z')}")
print(f"Finestra UTC   : {start_utc.strftime('%d/%m/%Y %H:%M UTC')} -> {end_utc.strftime('%d/%m/%Y %H:%M UTC')}")
print(f"Run ICON-2I    : {run_dt.strftime('%Y-%m-%d %H:%M UTC')}")
print(f"Scadenze ({len(hourly_target_steps)}): step {hourly_target_steps[0]}h ... {hourly_target_steps[-1]}h (passo {STEP_HOURS}h)")


# ============================================================
# 2. DOWNLOAD AUTOMATICO E CALCOLO CUMULATE ORARIE (mm/1h)
# ============================================================

messaggio("DOWNLOAD AUTOMATICO E CALCOLO PRECIPITAZIONI ORARIE (mm/1h)")

try:
    ds_icon = load_icon2i_dataset(run_dt, needed_steps)
except Exception as e:
    print("ERRORE CARICAMENTO ICON-2I:", e)
    sys.exit(1)

precip_cum = extract_precipitation_variable(ds_icon)

hourly_rain = {}
for step_h in hourly_target_steps:
    prev_h = step_h - STEP_HOURS
    try:
        curr_field = get_step_slice(precip_cum, run_dt, step_h)
        if prev_h >= 0:
            prev_field = get_step_slice(precip_cum, run_dt, prev_h)
            curr_field, prev_field = xr.align(curr_field, prev_field, join="exact")
            inc_1h = curr_field - prev_field
        else:
            inc_1h = curr_field

        inc_1h = _clean_2d_field(inc_1h)
        inc_1h = clip_area(normalize_longitude(inc_1h))
        inc_1h = xr.where(inc_1h < 0, 0.0, inc_1h)
        hourly_rain[step_h] = inc_1h
    except Exception as ex:
        print(f"Attenzione: impossibile calcolare accumulo orario per step +{step_h}h: {ex}")

if not hourly_rain:
    print("ERRORE: Nessun campo orario valido calcolato.")
    ds_icon.close()
    sys.exit(1)


# ============================================================
# 3. GENERAZIONE FRAME ORARI (PASSO 1h ESATTO, 01:00 -> 24:00 IT)
# ============================================================

messaggio("GENERAZIONE FRAME ORARI AD ALTA RISOLUZIONE (2.2 km)")

for old_png in FRAMES_DIR.glob("frame_icon2i_*.png"):
    old_png.unlink()

levels = [0.2, 1, 2, 4, 7, 10, 15, 25, 40, 60]
colors_list = [
    "#b8f3ff",
    "#46b4e6",
    "#1e82dc",
    "#005ac8",
    "#00a000",
    "#f0f000",
    "#ff7800",
    "#e11400",
    "#960032",
]
cmap = mcolors.ListedColormap(colors_list)
cmap.set_under("white", alpha=0.0)
cmap.set_over("#4b006e", alpha=1.0)
norm_cbar = mcolors.BoundaryNorm(levels, ncolors=cmap.N, clip=False)

frame_filenames = []
day_label_it = start_italy.strftime("%d/%m/%Y")

for idx_frame, step_h in enumerate(sorted(hourly_rain.keys())):
    field_1h = hourly_rain[step_h]
    lat_name, lon_name = get_lat_lon(field_1h)
    lon_vals = field_1h[lon_name]
    lat_vals = field_1h[lat_name]

    valid_utc = run_dt + timedelta(hours=step_h)
    valid_it = valid_utc.astimezone(ITALY_TZ)
    ora_it_label = "24:00 Ora IT" if valid_it == end_italy else f"{valid_it.strftime('%H:%M')} Ora IT"

    fig = plt.figure(figsize=(10, 10.6), dpi=120)
    ax = plt.axes([0.08, 0.16, 0.88, 0.72], projection=ccrs.PlateCarree())
    ax.set_extent([LON_MIN, LON_MAX, LAT_MIN, LAT_MAX], crs=ccrs.PlateCarree())

    mesh = ax.contourf(
        lon_vals, lat_vals, field_1h,
        levels=levels, cmap=cmap, norm=norm_cbar, extend="max",
        transform=ccrs.PlateCarree(), alpha=0.92
    )

    cbar = plt.colorbar(mesh, ax=ax, orientation="horizontal", pad=0.06, shrink=0.82)
    cbar.set_label("Precipitazione oraria (mm / 1h)", fontsize=10, fontweight="bold")
    cbar.set_ticks(levels)
    cbar.ax.tick_params(labelsize=8)

    ax.add_feature(cfeature.COASTLINE, linewidth=1.1, edgecolor="black")
    ax.add_feature(cfeature.BORDERS, linewidth=0.8, edgecolor="black")
    ax.add_feature(cfeature.LAKES, alpha=0.3)
    ax.add_feature(cfeature.RIVERS, alpha=0.3)

    gl = ax.gridlines(draw_labels=True, linewidth=0.4, alpha=0.4, linestyle="--")
    gl.top_labels = False
    gl.right_labels = False

    # Intestazione allineata a sinistra per affiancarsi al logo in alto a sinistra
    title_line1 = f"McSPARK METEO - ICON-2I (2.2 km) Precipitazioni ({day_label_it})"
    title_line2 = f"Cumulata 1h | Scadenza: {ora_it_label} ({valid_utc.strftime('%H:%M UTC')}) | Run {run_dt.strftime('%H UTC')}"
    ax.text(
        0.0, 1.045, title_line1 + "\n" + title_line2,
        transform=ax.transAxes,
        ha="left", va="bottom",
        fontsize=11, fontweight="bold"
    )

    temp_frame_path = FRAMES_DIR / f"frame_icon2i_{idx_frame:03d}_{step_h:03d}.png"
    plt.savefig(temp_frame_path, dpi=120, bbox_inches="tight", pad_inches=0.22, facecolor="white")
    plt.close(fig)

    with Image.open(temp_frame_path) as img:
        w, h_img = img.size
        new_w = w if w % 2 == 0 else w + 1
        new_h = h_img if h_img % 2 == 0 else h_img + 1
        if new_w != w or new_h != h_img:
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

        img = paste_header_logo(img, LOGO_FILE, target_width=64, radius=10, margin_x=14, margin_y=12)
        img.save(temp_frame_path)

    frame_filenames.append(temp_frame_path)

ds_icon.close()


# ============================================================
# 4. ASSEMBLAGGIO VIDEO MP4
# ============================================================

if frame_filenames:
    messaggio(f"CREAZIONE VIDEO MP4 (FPS {VIDEO_FPS}, {len(frame_filenames)} FRAME)")
    frames = [imageio_v2.imread(str(f)) for f in frame_filenames]
    imageio_v2.mimsave(
        OUTPUT_MP4_FILE,
        frames,
        fps=VIDEO_FPS,
        codec="libx264",
        quality=8,
        macro_block_size=None
    )
    print(f"Video MP4 completato! Salvato in: {OUTPUT_MP4_FILE}")
else:
    print("Nessun frame generato: video MP4 non creato.")