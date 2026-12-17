import argparse
import glob
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import cartopy.crs as ccrs
import cartopy.feature as cfeature
import cfgrib
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import BoundaryNorm, ListedColormap
from matplotlib.offsetbox import AnnotationBbox, OffsetImage
from PIL import Image

TZ_ROME = ZoneInfo("Europe/Rome")
OPENDATA_URL = "https://meteohub.agenziaitaliameteo.it/api/datasets/WRF_DA_ITA/opendata"
DOWNLOAD_BASE_URL = "https://meteohub.agenziaitaliameteo.it/api/opendata"
DEFAULT_LOGO_PATH = r"C:\Users\simon\Documents\progetto meteo\previsioni\logo.jpg"


def _parse_run_sort_key(item: dict) -> tuple:
    date_str = str(item.get("date", ""))
    run_str = str(item.get("run", ""))
    try:
        dt = datetime.strptime(f"{date_str} {run_str}", "%Y-%m-%d %H:%M")
        return (1, dt, str(item.get("filename", "")))
    except ValueError:
        return (0, datetime.min, f"{date_str} {run_str} {item.get('filename', '')}")


def elimina_grib_vecchi(cartella: str, file_da_mantenere: str) -> None:
    mantenere_abs = os.path.abspath(file_da_mantenere)
    pattern = os.path.join(cartella, "*.grib")
    for path in glob.glob(pattern):
        if os.path.abspath(path) == mantenere_abs:
            continue
        try:
            os.remove(path)
            print(f"Rimosso GRIB vecchio: {path}")
        except OSError as exc:
            print(f"Avviso: impossibile eliminare '{path}': {exc}")


def scarica_ultimo_grib(cartella: str = ".", timeout: int = 60) -> str:
    req = urllib.request.Request(
        OPENDATA_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (McSparkMeteo)",
            "Accept": "application/json, text/plain, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if not isinstance(payload, list) or not payload:
        raise RuntimeError("La risposta di opendata non contiene corse disponibili.")

    ultima_corsa = max(payload, key=_parse_run_sort_key)
    filename = ultima_corsa.get("filename")
    if not filename or not str(filename).endswith(".grib"):
        raise RuntimeError(f"Filename non valido nella corsa più recente: {ultima_corsa}")

    os.makedirs(cartella, exist_ok=True)
    dest_path = os.path.join(cartella, filename)
    url = f"{DOWNLOAD_BASE_URL}/{filename}"

    print(
        f"Ultima corsa disponibile: {ultima_corsa.get('date')} run {ultima_corsa.get('run')} -> {filename}"
    )

    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
        print(f"File già presente in locale, salto il download: {dest_path}")
        elimina_grib_vecchi(cartella, dest_path)
        return dest_path

    tmp_path = f"{dest_path}.part"
    dl_req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (McSparkMeteo)"},
    )
    print(f"Scaricamento in corso da {url} ...")
    try:
        with urllib.request.urlopen(dl_req, timeout=timeout) as resp, open(tmp_path, "wb") as out_f:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                out_f.write(chunk)
        os.replace(tmp_path, dest_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    print(f"Download completato: {dest_path}")
    elimina_grib_vecchi(cartella, dest_path)
    return dest_path


def calcola_giorno_target(ora_riferimento: datetime | None = None, giorno_forzato: str | None = None):
    if giorno_forzato:
        return datetime.strptime(giorno_forzato, "%Y-%m-%d").date()

    now = ora_riferimento.astimezone(TZ_ROME) if ora_riferimento else datetime.now(TZ_ROME)
    if now.hour < 6:
        return now.date()
    return (now + timedelta(days=1)).date()


def trova_ultimo_grib(cartella: str = ".") -> str:
    pattern = os.path.join(cartella, "*.grib")
    files = glob.glob(pattern)
    if not files:
        raise FileNotFoundError(f"Nessun file .grib trovato in '{cartella}'.")
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files[0]


def carica_precipitazione_tp(grib_path: str):
    datasets = cfgrib.open_datasets(
        grib_path,
        backend_kwargs={"filter_by_keys": {"shortName": "tp"}, "indexpath": ""},
    )
    if not datasets:
        raise RuntimeError("Nessun messaggio con shortName='tp' trovato nel file GRIB.")

    candidati = []
    for ds in datasets:
        for var_name in ds.data_vars:
            da = ds[var_name]
            n_steps = da.sizes.get("step", da.sizes.get("valid_time", 1))
            candidati.append((n_steps, da))

    candidati.sort(key=lambda item: item[0], reverse=True)
    return candidati[0][1]


def estrai_precipitazione_giorno(da, target_date) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lat_name = "latitude" if "latitude" in da.coords else "lat"
    lon_name = "longitude" if "longitude" in da.coords else "lon"
    lats = np.asarray(da[lat_name].values, dtype=float).ravel()
    lons = np.asarray(da[lon_name].values, dtype=float).ravel()

    if np.nanmax(lons) > 180:
        lons = ((lons + 180) % 360) - 180

    time_coord = "valid_time" if "valid_time" in da.coords else ("time" if "time" in da.coords else None)

    if time_coord is not None:
        tempi = np.atleast_1d(da[time_coord].values)
        mask = []
        for t in tempi:
            dt_utc = np.datetime64(t, "s").astype("O")
            if isinstance(dt_utc, (int, float)):
                dt_local = datetime.fromtimestamp(dt_utc, tz=ZoneInfo("UTC")).astimezone(TZ_ROME)
            else:
                dt_local = dt_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ_ROME)
            mask.append(dt_local.date() == target_date)

        mask_arr = np.array(mask, dtype=bool)
        if not np.any(mask_arr):
            raise ValueError(
                f"Nessun passo temporale trovato per la data {target_date} nel file GRIB. "
                f"Verifica che il file sia aggiornato oppure passa --date YYYY-MM-DD per testare."
            )

        time_dims = da[time_coord].dims
        if time_dims:
            da_day = da.isel({time_dims[0]: mask_arr})
        else:
            da_day = da
    else:
        da_day = da

    vals = np.asarray(da_day.values, dtype=float)
    n_pts = lons.size

    if vals.ndim >= 2:
        if vals.shape[-1] != n_pts and n_pts in vals.shape:
            pts_axis = vals.shape.index(n_pts)
            vals = np.moveaxis(vals, pts_axis, -1)
        vals_2d = vals.reshape(-1, n_pts)
        if vals_2d.shape[0] > 1:
            diffs = np.diff(vals_2d, axis=0)
            if np.all(diffs >= -1e-6):
                prec_1d = np.maximum(0.0, vals_2d[-1] - vals_2d[0])
            else:
                prec_1d = np.maximum(0.0, np.nansum(vals_2d, axis=0))
        else:
            prec_1d = np.maximum(0.0, vals_2d[0])
    else:
        prec_1d = np.maximum(0.0, vals.ravel())

    if prec_1d.size != n_pts:
        raise ValueError(
            f"Impossibile allineare precipitazione ({prec_1d.size} valori) con la griglia ({n_pts} punti)."
        )

    return lons, lats, prec_1d


def _risolvi_logo_path(logo_path: str | None) -> str | None:
    candidati = []
    if logo_path:
        candidati.append(logo_path)
    candidati.append(DEFAULT_LOGO_PATH)
    candidati.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.jpg"))
    candidati.append(os.path.join(os.getcwd(), "logo.jpg"))

    for p in candidati:
        if p and os.path.isfile(p):
            return p
    return None


def _aggiungi_logo_alto_destra(fig, ax, logo_path: str | None) -> None:
    resolved = _risolvi_logo_path(logo_path)
    if not resolved:
        print("Avviso: logo.jpg non trovato, procedo senza logo.")
        return

    with Image.open(resolved) as img:
        img_rgb = img.convert("RGB")
        target_h = 68
        ratio = target_h / max(1, img_rgb.height)
        target_w = max(1, int(round(img_rgb.width * ratio)))
        if target_w > 150:
            ratio = 150 / img_rgb.width
            target_w = 150
            target_h = max(1, int(round(img_rgb.height * ratio)))
        img_resized = img_rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
        arr = np.asarray(img_resized)

    ax_pos = ax.get_position()
    imagebox = OffsetImage(arr, zoom=1.0)
    ab = AnnotationBbox(
        imagebox,
        (ax_pos.x1, ax_pos.y1 + 0.042),
        xycoords="figure fraction",
        box_alignment=(1.0, 0.5),
        frameon=False,
        zorder=10,
    )
    fig.add_artist(ab)


def _formatta_colorbar_etichette(cax, cbar, soglie: list[float]) -> None:
    cbar.set_ticks(soglie)
    cbar.set_ticklabels([])
    cbar.ax.tick_params(axis="x", which="major", length=5, width=0.9, pad=2)

    soglie_nascoste = {1.0, 3.0}

    for val in soglie:
        if val in soglie_nascoste:
            continue
        cax.text(
            val,
            -0.30,
            f"{val:g}",
            transform=cax.get_xaxis_transform(),
            ha="center",
            va="top",
            fontsize=8.5,
            color="#111111",
        )


def genera_mappa(
    lons: np.ndarray,
    lats: np.ndarray,
    prec_mm: np.ndarray,
    target_date,
    output_path: str,
    logo_path: str | None = DEFAULT_LOGO_PATH,
) -> None:
    lon_min, lon_max = 6.0, 19.0
    lat_min, lat_max = 36.0, 47.5

    lons_flat = np.ravel(lons)
    lats_flat = np.ravel(lats)
    prec_flat = np.ravel(prec_mm)

    mask_box = (
        (lons_flat >= lon_min - 1.0)
        & (lons_flat <= lon_max + 1.0)
        & (lats_flat >= lat_min - 1.0)
        & (lats_flat <= lat_max + 1.0)
        & np.isfinite(lons_flat)
        & np.isfinite(lats_flat)
        & np.isfinite(prec_flat)
    )
    lons_sub = lons_flat[mask_box]
    lats_sub = lats_flat[mask_box]
    prec_sub = prec_flat[mask_box]

    fig = plt.figure(figsize=(9, 10.6), dpi=180)
    ax = plt.axes([0.08, 0.175, 0.88, 0.72], projection=ccrs.PlateCarree())
    ax.set_extent([lon_min, lon_max, lat_min, lat_max], crs=ccrs.PlateCarree())

    ax.add_feature(cfeature.LAND, facecolor="#f4f5f7", zorder=0)
    ax.add_feature(cfeature.OCEAN, facecolor="#e6eef5", zorder=0)
    ax.add_feature(cfeature.COASTLINE, linewidth=0.8, edgecolor="#333333", zorder=3)
    ax.add_feature(cfeature.BORDERS, linewidth=0.7, edgecolor="#555555", zorder=3)
    ax.add_feature(cfeature.RIVERS, linewidth=0.4, edgecolor="#5b8db8", alpha=0.7, zorder=2)

    soglie = [0.1, 1.0, 3.0, 5.0, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0, 100.0, 150.0, 200.0]
    colori_fasce = [
        "#b9f0ff",  # 0.1 - 1.0
        "#89d8f5",  # 1.0 - 3.0
        "#4eb5e5",  # 3.0 - 5.0
        "#2982d8",  # 5.0 - 10.0
        "#145ec2",  # 10.0 - 15.0
        "#1c8c1c",  # 15.0 - 20.0
        "#5ce048",  # 20.0 - 30.0
        "#f4ee23",  # 30.0 - 45.0
        "#f5c714",  # 45.0 - 60.0
        "#f27d16",  # 60.0 - 100.0
        "#d9231e",  # 100.0 - 150.0
        "#691469",  # 150.0 - 200.0
    ]
    colore_over = "#3b073b"  # > 200.0

    cmap = ListedColormap(colori_fasce)
    cmap.set_over(colore_over)
    norm = BoundaryNorm(soglie, ncolors=len(colori_fasce), clip=False)

    cf = ax.tricontourf(
        lons_sub,
        lats_sub,
        prec_sub,
        levels=soglie,
        cmap=cmap,
        norm=norm,
        extend="max",
        transform=ccrs.PlateCarree(),
        zorder=2,
    )

    cax = fig.add_axes([0.08, 0.085, 0.88, 0.024])
    cbar = plt.colorbar(
        cf,
        cax=cax,
        orientation="horizontal",
        ticks=soglie,
        extend="max",
        spacing="proportional",
    )
    _formatta_colorbar_etichette(cax, cbar, soglie)
    cbar.set_label("Precipitazione cumulata 24 h (mm)", fontsize=10, labelpad=18)

    data_str = target_date.strftime("%d/%m/%Y")
    ax.set_title(
        f"McSpark Meteo — Precipitazioni previste WRF_DA_ITA\nGiorno: {data_str}",
        fontsize=12,
        fontweight="bold",
        pad=14,
    )

    gl = ax.gridlines(draw_labels=True, linewidth=0.4, color="gray", alpha=0.5, linestyle="--")
    gl.top_labels = False
    gl.right_labels = False

    _aggiungi_logo_alto_destra(fig, ax, logo_path)

    plt.savefig(output_path, bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scarica l'ultimo GRIB WRF e genera la mappa precipitazioni.")
    parser.add_argument("--grib", type=str, default=None, help="Percorso esplicito di un file .grib locale")
    parser.add_argument("--dir", type=str, default=".", help="Cartella in cui salvare/cercare i file .grib")
    parser.add_argument("--date", type=str, default=None, help="Forza data target (YYYY-MM-DD)")
    parser.add_argument("--out", type=str, default="previsioni_precipitazioni_wrf.png", help="File PNG di output")
    parser.add_argument("--logo", type=str, default=DEFAULT_LOGO_PATH, help="Percorso del file logo.jpg")
    parser.add_argument("--timeout", type=int, default=60, help="Timeout di rete in secondi")
    args = parser.parse_args()

    target_date = calcola_giorno_target(giorno_forzato=args.date)

    if args.grib:
        grib_path = args.grib
    else:
        try:
            grib_path = scarica_ultimo_grib(args.dir, timeout=args.timeout)
        except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError, OSError) as exc:
            print(f"Avviso: download automatico non riuscito ({exc}). Provo con l'ultimo file locale...")
            grib_path = trova_ultimo_grib(args.dir)

    print(f"Data target: {target_date.isoformat()}")
    print(f"File GRIB in uso: {grib_path}")

    da_tp = carica_precipitazione_tp(grib_path)
    lons, lats, prec_mm = estrai_precipitazione_giorno(da_tp, target_date)
    genera_mappa(lons, lats, prec_mm, target_date, args.out, logo_path=args.logo)
    print(f"Mappa salvata in: {args.out}")


if __name__ == "__main__":
    main()