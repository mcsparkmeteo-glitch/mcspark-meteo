from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
from urllib.error import HTTPError, URLError
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")  # nessun display necessario (cron, server)
from matplotlib.colors import BoundaryNorm, LinearSegmentedColormap, ListedColormap
import matplotlib.pyplot as plt
from matplotlib.ticker import FixedLocator
import numpy as np
import xarray as xr

try:
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    import cartopy.io.shapereader as shpreader
    from cartopy.mpl.ticker import LatitudeFormatter, LongitudeFormatter
    from shapely.geometry import Point
    from shapely.prepared import prep

    HAS_CARTOPY = True
except ImportError:
    HAS_CARTOPY = False

try:
    from shapely import contains_xy as shapely_contains_xy
except ImportError:
    try:
        from shapely.vectorized import contains as shapely_contains_xy
    except ImportError:
        shapely_contains_xy = None

METEOHUB_BASE = "https://meteohub.agenziaitaliameteo.it/nwp/ICON_2I_RUC/"
CACHE_DIR = "grib_cache_rain"
DEM_FILE_DEFAULT = "dem_italy_002deg.nc"
RUN_DIR_RE = re.compile(r'href=["\']?(20\d{8})/?["\']?')
ROME_TZ = ZoneInfo("Europe/Rome")
FOOTER_CREDIT = (
    "Fonte: ICON-2I-RUC (Agenzia ItaliaMeteo / Arpae ER "
    "Idro-Meteo-Clima Service) — CC BY 4.0"
)

FOLDER_ALIASES: dict[str, tuple[str, ...]] = {
    "TOT_PREC": ("TOT_PREC", "TOT PREC", "TP"),
    "RAIN_CON": ("RAIN_CON", "RAIN CON", "RC"),
    "CAPE_ML": ("CAPE_ML", "CAPE ML", "CAPE"),
    "WSHEAR_U": ("WSHEAR_U", "WSHEAR U"),
    "WSHEAR_V": ("WSHEAR_V", "WSHEAR V"),
    "LPI": ("LPI",),
    "UH_MAX": ("UH_MAX", "UH MAX"),
    "SDI_2": ("SDI_2", "SDI 2"),
    "TQV": ("TQV", "TCWV"),
    "RUNOFF_S": ("RUNOFF_S", "RUNOFF S", "SRO"),
}

FOLDER_SUFFIXES: dict[str, tuple[str, ...]] = {
    "TOT_PREC": ("surface-0.grib", "heightAboveGround-0.grib"),
    "RAIN_CON": ("surface-0.grib", "heightAboveGround-0.grib"),
    "CAPE_ML": ("atmML-0.grib", "surface-0.grib", "heightAboveGround-0.grib"),
    "WSHEAR_U": ("heightAboveGround-0.grib", "surface-0.grib"),
    "WSHEAR_V": ("heightAboveGround-0.grib", "surface-0.grib"),
    "LPI": ("surface-0.grib",),
    "UH_MAX": ("surface-0.grib",),
    "SDI_2": ("surface-0.grib",),
    "TQV": ("entireAtmosphere-0.grib", "surface-0.grib"),
    "RUNOFF_S": ("surface-0.grib",),
}

VAR_CANDIDATES: dict[str, tuple[str, ...]] = {
    "TOT_PREC": ("tp", "tot_prec", "prate", "unknown"),
    "RAIN_CON": ("rain_con", "cp", "acpcp", "unknown"),
    "CAPE_ML": ("cape_ml", "cape", "unknown"),
    "WSHEAR_U": ("wshear_u", "u", "unknown"),
    "WSHEAR_V": ("wshear_v", "v", "unknown"),
    "LPI": ("lpi", "unknown"),
    "UH_MAX": ("uh_max", "mxuphl", "unknown"),
    "SDI_2": ("sdi_2", "sdi2", "unknown"),
    "TQV": ("tqv", "tcwv", "unknown"),
    "RUNOFF_S": ("runoff_s", "sro", "unknown"),
}

CUMULATIVE_FOLDERS = {"TOT_PREC", "RAIN_CON", "RUNOFF_S"}

# Indice di severità scelto da riga di comando -> cartella remota / etichetta.
STORM_INDEX_FOLDERS = {"lpi": "LPI", "uh_max": "UH_MAX", "sdi2": "SDI_2"}
STORM_INDEX_LABELS = {"lpi": "LPI (J/kg)", "uh_max": "UH_MAX (m²/s²)", "sdi2": "SDI_2"}

# Campi senza i quali un run non è utilizzabile per la modalità scelta.
ESSENTIAL_BY_MODE: dict[str, tuple[str, ...]] = {
    "rain": ("TOT_PREC",),
    "moisture": ("TQV",),
    "storms": ("CAPE_ML",),
    "all": ("TOT_PREC", "TQV", "CAPE_ML"),
}

RAIN_LEVELS = [0.2, 1, 2, 5, 10, 20, 35, 50, 75, 100, 140, 200]
CONV_SHARE_LEVELS = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
CAPE_LEVELS = [250, 500, 1000, 1500, 2000, 2500, 3000, 4000]
SHEAR_LEVELS = [5, 10, 15, 20, 25, 30, 35, 40]
TQV_LEVELS = [5, 10, 15, 20, 25, 30, 35, 40, 50, 60]
RUNOFF_LEVELS = [1, 3, 5, 10, 20, 35, 50, 75, 100]
STORM_INDEX_LEVELS: dict[str, list[float]] = {
    "lpi": [5, 15, 30, 50, 75, 100, 150, 200],
    "uh_max": [25, 50, 100, 150, 250, 400, 600],
    "sdi2": [1, 2, 4, 6, 8, 10, 14, 18],
}

_LAND_MASK_CACHE: dict[tuple[int, int, float, float, float, float], np.ndarray] = {}
_ITALY_MASK_CACHE: dict[tuple[int, int, float, float, float, float], np.ndarray] = {}


def build_cmap_norm(
    anchors: list[tuple[float, str]],
    levels: list[float],
    name: str,
    extend: str = "max",
) -> tuple[ListedColormap, BoundaryNorm]:
    base = LinearSegmentedColormap.from_list(name, anchors, N=256)
    n_bins = (len(levels) - 1) + (
        2 if extend == "both" else (1 if extend in ("min", "max") else 0)
    )
    cmap = ListedColormap(base(np.linspace(0.05, 0.98, max(n_bins, 2))))
    norm = BoundaryNorm(levels, ncolors=max(n_bins, 2), extend=extend)
    return cmap, norm


def _mask_below(vals: np.ndarray, levels: list[float]) -> np.ndarray:
    """I valori sotto il primo livello vanno resi NaN: con extend="max"
    matplotlib li colorerebbe altrimenti con il colore della prima classe."""
    with np.errstate(invalid="ignore"):
        return np.where(vals >= levels[0], vals, np.nan)


def _geom_contains_grid(geom, lon2d: np.ndarray, lat2d: np.ndarray) -> np.ndarray:
    if shapely_contains_xy is not None:
        try:
            return np.asarray(shapely_contains_xy(geom, lon2d, lat2d), dtype=bool)
        except Exception:
            pass
    prepared = prep(geom)
    out = np.zeros(lat2d.shape, dtype=bool)
    for i in range(lat2d.shape[0]):
        for j in range(lat2d.shape[1]):
            if prepared.contains(Point(lon2d[i, j], lat2d[i, j])):
                out[i, j] = True
    return out


def get_italy_mask(lats_1d: np.ndarray, lons_1d: np.ndarray) -> np.ndarray:
    key = (
        len(lats_1d),
        len(lons_1d),
        float(lats_1d[0]),
        float(lats_1d[-1]),
        float(lons_1d[0]),
        float(lons_1d[-1]),
    )
    if key in _ITALY_MASK_CACHE:
        return _ITALY_MASK_CACHE[key]
    lon2d, lat2d = np.meshgrid(lons_1d, lats_1d)
    mask = np.zeros(lat2d.shape, dtype=bool)
    if HAS_CARTOPY:
        shp_path = shpreader.natural_earth(
            resolution="10m", category="cultural", name="admin_0_countries"
        )
        for rec in shpreader.Reader(shp_path).records():
            name = (rec.attributes.get("NAME") or "").lower()
            admin = (rec.attributes.get("ADMIN") or "").lower()
            iso3 = (rec.attributes.get("ISO_A3") or "").upper()
            if name == "italy" or admin == "italy" or iso3 == "ITA":
                mask |= _geom_contains_grid(rec.geometry, lon2d, lat2d)
    _ITALY_MASK_CACHE[key] = mask
    return mask


def get_land_mask(lats_1d: np.ndarray, lons_1d: np.ndarray) -> np.ndarray:
    key = (
        len(lats_1d),
        len(lons_1d),
        float(lats_1d[0]),
        float(lats_1d[-1]),
        float(lons_1d[0]),
        float(lons_1d[-1]),
    )
    if key in _LAND_MASK_CACHE:
        return _LAND_MASK_CACHE[key]
    lon2d, lat2d = np.meshgrid(lons_1d, lats_1d)
    if not HAS_CARTOPY:
        ones = np.ones(lat2d.shape, dtype=bool)
        _LAND_MASK_CACHE[key] = ones
        return ones
    mask = np.zeros(lat2d.shape, dtype=bool)
    shp_path = shpreader.natural_earth(
        resolution="10m", category="physical", name="land"
    )
    for rec in shpreader.Reader(shp_path).records():
        mask |= _geom_contains_grid(rec.geometry, lon2d, lat2d)
    _LAND_MASK_CACHE[key] = mask
    return mask


def _http_get_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "McSparkMeteo/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _url_exists(url: str, timeout: int = 6) -> bool:
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(
            url, method=method, headers={"User-Agent": "McSparkMeteo/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except HTTPError as e:
            if e.code == 405 and method == "HEAD":
                continue
            return False
        except (URLError, TimeoutError, OSError):
            return False
    return False


def _cleanup_cfgrib_indexes(dest_path: str) -> None:
    folder = os.path.dirname(dest_path) or "."
    base = os.path.basename(dest_path)
    if not os.path.isdir(folder):
        return
    for fname in os.listdir(folder):
        if fname.endswith(".idx") and (
            fname == base + ".idx" or fname.startswith(base + ".")
        ):
            try:
                os.remove(os.path.join(folder, fname))
            except OSError:
                pass


def open_grib_clean(path: str) -> xr.Dataset:
    _cleanup_cfgrib_indexes(path)
    try:
        return xr.open_dataset(
            path, engine="cfgrib", backend_kwargs={"indexpath": ""}
        )
    except Exception:
        return xr.open_dataset(path, engine="cfgrib")


def cleanup_cache_retention(
    cache_dir: str = CACHE_DIR,
    keep_runs: int = 3,
    protected_runs: set[str] | None = None,
) -> None:
    if keep_runs < 1 or not os.path.isdir(cache_dir):
        return
    protected = protected_runs or set()
    run_dirs = sorted(
        [
            d
            for d in os.listdir(cache_dir)
            if os.path.isdir(os.path.join(cache_dir, d))
            and re.fullmatch(r"20\d{8}", d)
        ],
        reverse=True,
    )
    for old_run in run_dirs[keep_runs:]:
        if old_run in protected:
            continue
        try:
            shutil.rmtree(os.path.join(cache_dir, old_run))
            print(f"Cache rain: rimosso run scaduto {old_run}", flush=True)
        except OSError as exc:
            print(f"Avviso: impossibile rimuovere {old_run} ({exc})", flush=True)


def _download_file(url: str, dest_path: str, timeout: int = 120) -> None:
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    tmp_path = dest_path + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "McSparkMeteo/1.0"})
    try:
        written = 0
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(
            tmp_path, "wb"
        ) as f:
            expected = resp.headers.get("Content-Length")
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
        if written == 0:
            raise RuntimeError(f"File scaricato vuoto: {url}")
        # read(n) di urllib non segnala una connessione interrotta a metà:
        # senza questo controllo un GRIB troncato finirebbe in cache.
        if expected and expected.isdigit() and written != int(expected):
            raise RuntimeError(
                f"Download incompleto ({written} su {expected} byte): {url}"
            )
        os.replace(tmp_path, dest_path)
        _cleanup_cfgrib_indexes(dest_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _cached_runs(cache_dir: str = CACHE_DIR) -> list[str]:
    if not os.path.isdir(cache_dir):
        return []
    return sorted(
        [
            d
            for d in os.listdir(cache_dir)
            if os.path.isdir(os.path.join(cache_dir, d))
            and re.fullmatch(r"20\d{8}", d)
        ],
        reverse=True,
    )


def _candidate_runs(
    forced_run: str | None = None, no_fetch: bool = False, max_hours_back: int = 36
) -> list[str]:
    if forced_run:
        return [forced_run]
    if no_fetch:
        return _cached_runs(CACHE_DIR)
    try:
        html = _http_get_text(METEOHUB_BASE)
        found = sorted(set(RUN_DIR_RE.findall(html)), reverse=True)
        if found:
            return found[:12]
    except (URLError, TimeoutError, OSError):
        pass
    cached = _cached_runs(CACHE_DIR)
    if cached:
        return cached
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return [
        (now_utc - timedelta(hours=h)).strftime("%Y%m%d%H")
        for h in range(max_hours_back + 1)
    ]


def _resolve_remote_url(run_id: str, folder_key: str) -> str | None:
    aliases = FOLDER_ALIASES.get(folder_key, (folder_key,))
    suffixes = FOLDER_SUFFIXES.get(folder_key, ("surface-0.grib",))
    for folder_name in aliases:
        encoded = urllib.parse.quote(folder_name)
        for suffix in suffixes:
            url = (
                f"{METEOHUB_BASE}{run_id}/{encoded}/"
                f"ICON_2I_RUC_{run_id}_{suffix}"
            )
            if _url_exists(url):
                return url
    # Nessun nome noto ha funzionato: leggo l'elenco della cartella e, se c'è
    # un solo file .grib per questo run, uso quello.
    for folder_name in aliases:
        url = _list_folder_grib(run_id, folder_name)
        if url:
            print(
                f"Avviso ({folder_key}): file trovato dall'elenco della cartella: "
                f"{url.rsplit('/', 1)[-1]}",
                flush=True,
            )
            return url
    return None


def _list_folder_grib(run_id: str, folder_name: str) -> str | None:
    base = f"{METEOHUB_BASE}{run_id}/{urllib.parse.quote(folder_name)}/"
    try:
        html = _http_get_text(base)
    except (URLError, TimeoutError, OSError):
        return None
    hrefs = re.findall(r'href=["\']?([^"\'<>\s]+\.grib)', html)
    names = sorted(
        {urllib.parse.unquote(h).rsplit("/", 1)[-1] for h in hrefs}
    )
    names = [n for n in names if run_id in n]
    if len(names) == 1:
        return base + urllib.parse.quote(names[0])
    if len(names) > 1:
        print(
            f"Avviso: in {folder_name} ci sono più file .grib ({', '.join(names)}), "
            "aggiungi il suffisso giusto a FOLDER_SUFFIXES.",
            flush=True,
        )
    return None


def _fetch_folder_grib(run_id: str, folder_key: str, no_fetch: bool) -> str | None:
    local_path = os.path.join(CACHE_DIR, run_id, folder_key, "data.grib")
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        return local_path
    if no_fetch:
        return None
    url = _resolve_remote_url(run_id, folder_key)
    if not url:
        return None
    try:
        print(f"Scarico {folder_key}: {url}", flush=True)
        _download_file(url, local_path)
        return local_path
    except Exception as exc:
        print(f"Avviso download {folder_key}: {exc}", flush=True)
        return None


def pick_var_name(ds: xr.Dataset, folder_key: str) -> str:
    for name in VAR_CANDIDATES.get(folder_key, ("unknown",)):
        if name in ds.data_vars:
            return name
    fallback = list(ds.data_vars)[0]
    print(
        f"Avviso ({folder_key}): uso variabile di ripiego '{fallback}'.",
        flush=True,
    )
    return fallback


def _to_dt(v) -> datetime:
    """numpy datetime64 -> datetime naive (UTC)."""
    return np.datetime64(v, "s").astype(datetime)


def _valid_span(da: xr.DataArray) -> tuple[datetime, datetime] | None:
    """Primo e ultimo istante di validità (UTC) di un campo, se noti."""
    try:
        vt = np.atleast_1d(da.coords["valid_time"].values).ravel()
        if vt.size == 0:
            return None
        return _to_dt(vt.min()), _to_dt(vt.max())
    except Exception:
        return None


def _run_start(da: xr.DataArray) -> datetime | None:
    try:
        return _to_dt(np.atleast_1d(da.coords["time"].values).ravel()[0])
    except Exception:
        return None


def _step_hours(da: xr.DataArray) -> np.ndarray | None:
    try:
        return (da["step"].values / np.timedelta64(1, "h")).astype(float)
    except Exception:
        return None


def _reduce_window(
    da: xr.DataArray, folder_key: str, window: str = "run", reducer: str = "max"
) -> tuple[xr.DataArray, str, tuple[datetime, datetime] | None]:
    """Riduce un campo a 2D e restituisce (campo, etichetta, validità UTC).

    Campi cumulati (pioggia, runoff): ultimo step oppure differenza su una
    finestra 3h/6h/24h. Gli altri: massimo (o media/ultimo) sugli step.
    La validità va calcolata qui, prima della riduzione, perché differenze e
    massimi fanno perdere la coordinata valid_time.
    """
    if "step" not in da.dims or da.sizes["step"] <= 1:
        return da.squeeze(drop=True), "istantaneo", _valid_span(da)

    arr = da.sortby("step")

    if folder_key in CUMULATIVE_FOLDERS:
        last = arr.isel(step=-1)
        end_idx = arr.sizes["step"] - 1
        steps_h = _step_hours(arr)

        if window in ("3h", "6h", "24h") and steps_h is not None:
            target_h = steps_h[end_idx] - float(window[:-1])
            if target_h > steps_h[0] + 1e-6:
                start_idx = int(np.argmin(np.abs(steps_h - target_h)))
                if start_idx < end_idx:
                    first = arr.isel(step=start_idx)
                    diff = (last - first).clip(min=0.0)
                    s0, s1 = _valid_span(first), _valid_span(last)
                    span = (s0[0], s1[1]) if s0 and s1 else None
                    return diff.squeeze(drop=True), f"finestra {window}", span
            else:
                print(
                    f"Avviso ({folder_key}): finestra {window} più lunga della "
                    "previsione disponibile, uso il cumulato del run.",
                    flush=True,
                )

        span_last = _valid_span(last)
        start = _run_start(arr)
        if span_last and start:
            span = (start, span_last[1])
        else:
            span = _valid_span(arr)
        return last.squeeze(drop=True), "cumulato run", span

    if reducer == "last":
        last = arr.isel(step=-1)
        return last.squeeze(drop=True), "ultimo istante", _valid_span(last)
    if reducer == "mean":
        return arr.mean(dim="step").squeeze(drop=True), "media", _valid_span(arr)
    return arr.max(dim="step").squeeze(drop=True), "massimo", _valid_span(arr)


def _format_dt_both(dt_utc: datetime) -> str:
    dt_rome = dt_utc.replace(tzinfo=timezone.utc).astimezone(ROME_TZ)
    return f"{dt_utc.strftime('%d/%m %H UTC')} ({dt_rome.strftime('%H:%M')} loc)"


def _format_span(span: tuple[datetime, datetime] | None, run_id: str) -> str:
    if not span:
        return f"run {run_id}"
    t0, t1 = span
    if t0 == t1:
        return _format_dt_both(t1)
    return f"{_format_dt_both(t0)} – {_format_dt_both(t1)}"


def _format_run_label(run_id: str) -> str:
    try:
        dt_utc = datetime.strptime(run_id, "%Y%m%d%H").replace(tzinfo=timezone.utc)
        dt_rome = dt_utc.astimezone(ROME_TZ)
        return (
            f"run delle {dt_utc.strftime('%H UTC')} del "
            f"{dt_utc.strftime('%d/%m')} ({dt_rome.strftime('%H:%M')} loc)"
        )
    except Exception:
        return f"run {run_id}"


def load_local_dem(dem_path: str | Path) -> xr.DataArray | None:
    path = Path(dem_path)
    if not path.is_absolute() and not path.exists():
        alt = Path(__file__).resolve().parent / path
        if alt.exists():
            path = alt
    if not path.exists():
        return None
    try:
        with xr.open_dataset(path) as ds:
            var_name = (
                "elev_m" if "elev_m" in ds.data_vars else list(ds.data_vars)[0]
            )
            da = ds[var_name].load().squeeze(drop=True)
        rename_map = {}
        if "lat" in da.dims and "latitude" not in da.dims:
            rename_map["lat"] = "latitude"
        if "lon" in da.dims and "longitude" not in da.dims:
            rename_map["lon"] = "longitude"
        if rename_map:
            da = da.rename(rename_map)
        if da.ndim != 2 or not {"latitude", "longitude"}.issubset(da.dims):
            return None
        return da.sortby(["latitude", "longitude"]).astype(float)
    except Exception:
        return None


def align_elev_to_grid(
    elev_da: xr.DataArray | None, lats_target: np.ndarray, lons_target: np.ndarray
) -> np.ndarray | None:
    if elev_da is None:
        return None
    try:
        lons_in = np.asarray(lons_target, dtype=float)
        if (
            float(np.nanmax(lons_in)) > 180.0
            and float(elev_da["longitude"].max()) <= 180.0
        ):
            lons_in = np.where(lons_in > 180.0, lons_in - 360.0, lons_in)
        # sel(nearest) non richiede scipy, a differenza di interp
        aligned = elev_da.sel(
            latitude=np.asarray(lats_target, dtype=float),
            longitude=lons_in,
            method="nearest",
        )
        return aligned.values.astype(float)
    except Exception:
        return None


def _subset_land(
    da: xr.DataArray,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    include_sea: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    da = da.transpose("latitude", "longitude", ...).sortby(["latitude", "longitude"])
    lats = da["latitude"].values
    lons = da["longitude"].values
    lat_m = (lats >= lat_min) & (lats <= lat_max)
    lon_m = (lons >= lon_min) & (lons <= lon_max)
    lats_sub = lats[lat_m]
    lons_sub = lons[lon_m]
    vals_sub = da.values.astype(float)[np.ix_(lat_m, lon_m)]
    if not include_sea:
        land = get_land_mask(lats_sub, lons_sub)
        if np.any(land):
            vals_sub = np.where(land, vals_sub, np.nan)
    return lats_sub, lons_sub, vals_sub


def _render_map(
    out_path: str,
    active_run: str,
    lats_sub: np.ndarray,
    lons_sub: np.ndarray,
    vals_sub: np.ndarray,
    levels: list[float],
    cmap_norm: tuple[ListedColormap, BoundaryNorm],
    cbar_label: str,
    title_sub: str,
    validity_txt: str = "",
    peak_txt: str = "",
) -> None:
    lat_min, lat_max = 36.0, 47.8
    lon_min, lon_max = 6.0, 19.0
    cmap, norm = cmap_norm
    vals_sub = _mask_below(vals_sub, levels)

    fig = plt.figure(figsize=(11, 11.5), dpi=150)
    fig.patch.set_facecolor("white")

    if HAS_CARTOPY:
        ax = fig.add_axes([0.08, 0.09, 0.74, 0.75], projection=ccrs.PlateCarree())
        ax.set_extent([lon_min, lon_max, lat_min, lat_max], crs=ccrs.PlateCarree())
        ax.add_feature(cfeature.LAND.with_scale("10m"), facecolor="#f4f6f8", zorder=0)
        ax.add_feature(cfeature.OCEAN.with_scale("10m"), facecolor="#eef3f7", zorder=0)
        pm = ax.pcolormesh(
            lons_sub,
            lats_sub,
            vals_sub,
            cmap=cmap,
            norm=norm,
            shading="nearest",
            transform=ccrs.PlateCarree(),
            zorder=1,
        )
        ax.add_feature(
            cfeature.COASTLINE.with_scale("10m"),
            linewidth=1.1,
            edgecolor="#0f172a",
            zorder=3,
        )
        ax.add_feature(
            cfeature.BORDERS.with_scale("10m"),
            linewidth=0.85,
            linestyle="--",
            edgecolor="#0f172a",
            zorder=3,
        )
        gl = ax.gridlines(
            draw_labels=True,
            linewidth=0.5,
            color="#334155",
            alpha=0.35,
            linestyle=":",
            zorder=4,
        )
        gl.top_labels = False
        gl.right_labels = False
        gl.xlocator = FixedLocator([6, 9, 12, 15, 18])
        gl.ylocator = FixedLocator([36, 39, 42, 45, 48])
        gl.xformatter = LongitudeFormatter()
        gl.yformatter = LatitudeFormatter()
        ax.apply_aspect()
        pos = ax.get_position()
        cbar_ax = fig.add_axes([pos.x1 + 0.02, pos.y0, 0.028, pos.height])
    else:
        ax = fig.add_axes([0.08, 0.09, 0.74, 0.75])
        pm = ax.pcolormesh(
            lons_sub, lats_sub, vals_sub, cmap=cmap, norm=norm, shading="nearest"
        )
        ax.set_xlim(lon_min, lon_max)
        ax.set_ylim(lat_min, lat_max)
        pos = ax.get_position()
        cbar_ax = fig.add_axes([pos.x1 + 0.02, pos.y0, 0.028, pos.height])

    cbar = plt.colorbar(pm, cax=cbar_ax, ticks=levels, extend=norm.extend)
    cbar.set_label(cbar_label, fontsize=10, fontweight="bold")

    fig.text(
        0.50,
        0.955,
        "McSpark Meteo",
        ha="center",
        va="top",
        fontsize=15,
        fontweight="bold",
        color="#0f172a",
    )
    fig.text(
        0.50,
        0.922,
        title_sub,
        ha="center",
        va="top",
        fontsize=11.5,
        fontweight="bold",
        color="#1e293b",
    )

    line1 = _format_run_label(active_run)
    if validity_txt:
        line1 = f"{line1}  |  Valida: {validity_txt}"
    header_meta = f"{line1}\n{peak_txt}" if peak_txt else line1
    fig.text(
        0.50,
        0.896,
        header_meta,
        ha="center",
        va="top",
        fontsize=8.6,
        linespacing=1.35,
        color="#475569",
    )

    for cand in (
        "logo.jpg",
        "logo.png",
        os.path.join("..", "logo.jpg"),
        os.path.join("..", "logo.png"),
    ):
        if os.path.exists(cand):
            logo_img = plt.imread(cand)
            h_px, w_px = logo_img.shape[:2]
            aspect = w_px / h_px if h_px else 1.0
            logo_h = 0.085
            logo_w = min(0.12, logo_h * aspect)
            logo_ax = fig.add_axes([0.965 - logo_w, 0.975 - logo_h, logo_w, logo_h])
            logo_ax.imshow(logo_img)
            logo_ax.axis("off")
            break

    fig.text(
        0.08,
        0.022,
        FOOTER_CREDIT,
        ha="left",
        va="bottom",
        fontsize=8.8,
        fontweight="bold",
        color="#334155",
    )

    abs_out = os.path.abspath(out_path)
    plt.savefig(abs_out, dpi=150)
    plt.close(fig)
    print(f"Salvata {abs_out}", flush=True)


def _run_arg(value: str) -> str:
    if not re.fullmatch(r"20\d{8}", value):
        raise argparse.ArgumentTypeError("formato atteso: YYYYMMDDHH (es. 2026122003)")
    return value


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Mappe pioggia, umidità, deflusso e severità temporalesca ICON-2I RUC."
    )
    p.add_argument(
        "--mode",
        choices=["all", "rain", "storms", "moisture"],
        default="all",
    )
    p.add_argument("--precip-window", choices=["run", "24h", "6h", "3h"], default="run")
    p.add_argument("--conv-min-mm", type=float, default=2.0)
    p.add_argument("--cape-min", type=float, default=250.0)
    p.add_argument("--shear-min", type=float, default=5.0)
    p.add_argument(
        "--storm-index", choices=["lpi", "uh_max", "sdi2", "none"], default="lpi"
    )
    p.add_argument("--runoff-mode", choices=["auto", "always", "off"], default="auto")
    p.add_argument("--runoff-auto-rain-mm", type=float, default=25.0)
    p.add_argument("--runoff-auto-mm", type=float, default=5.0)
    p.add_argument("--extreme-scope", choices=["lowland", "italy", "none"], default="italy")
    p.add_argument("--max-elev", type=float, default=300.0)
    p.add_argument("--dem-file", default=DEM_FILE_DEFAULT)
    p.add_argument("--include-sea", action="store_true")
    p.add_argument("--run", type=_run_arg, default=None)
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument("--keep-runs", type=int, default=3)
    return p.parse_args()


def _required_folders(args: argparse.Namespace) -> list[str]:
    folders: list[str] = []
    if args.mode in ("all", "rain"):
        folders += ["TOT_PREC", "RAIN_CON"]
    if args.mode in ("all", "moisture"):
        folders += ["TQV"]
        if args.runoff_mode != "off":
            folders += ["RUNOFF_S"]
        if args.runoff_mode == "auto":
            # la soglia automatica del runoff dipende dalla pioggia massima
            folders += ["TOT_PREC"]
    if args.mode in ("all", "storms"):
        folders += ["CAPE_ML", "WSHEAR_U", "WSHEAR_V"]
        if args.storm_index != "none":
            folders += [STORM_INDEX_FOLDERS[args.storm_index]]
    return list(dict.fromkeys(folders))


def main() -> None:
    args = parse_args()
    required = _required_folders(args)
    essential = list(ESSENTIAL_BY_MODE[args.mode])

    # Un run è accettabile solo se ha i campi essenziali della modalità scelta;
    # solo allora si scaricano gli altri (evita download inutili su run incompleti).
    active_run: str | None = None
    fetched: dict[str, str | None] = {}
    for run_id in _candidate_runs(args.run, args.no_fetch):
        files = {k: _fetch_folder_grib(run_id, k, args.no_fetch) for k in essential}
        missing = [k for k, v in files.items() if not v]
        if missing:
            print(f"Run {run_id} scartato: mancano {', '.join(missing)}", flush=True)
            continue
        for k in required:
            if k not in files:
                files[k] = _fetch_folder_grib(run_id, k, args.no_fetch)
        active_run = run_id
        fetched = files
        break

    if not active_run:
        raise RuntimeError(
            "Nessun run disponibile con i campi richiesti "
            f"({', '.join(essential)})."
        )

    print(f"Run attivo: {active_run}", flush=True)
    lat_min, lat_max, lon_min, lon_max = 36.0, 47.8, 6.0, 19.0

    rain_cmap = build_cmap_norm(
        [(0.0, "#e0f2fe"), (0.25, "#0284c7"), (0.55, "#16a34a"), (0.8, "#f59e0b"), (1.0, "#7f1d1d")],
        RAIN_LEVELS,
        "rain_mcspark",
    )
    conv_cmap = build_cmap_norm(
        [(0.0, "#fef3c7"), (0.5, "#f97316"), (1.0, "#991b1b")],
        CONV_SHARE_LEVELS,
        "conv_mcspark",
        extend="neither",  # percentuale 0-100: niente freccia oltre il 100%
    )
    cape_cmap = build_cmap_norm(
        [(0.0, "#fde047"), (0.5, "#ea580c"), (1.0, "#701a75")],
        CAPE_LEVELS,
        "cape_mcspark",
    )
    shear_cmap = build_cmap_norm(
        [(0.0, "#38bdf8"), (0.5, "#2563eb"), (1.0, "#be123c")],
        SHEAR_LEVELS,
        "shear_mcspark",
    )
    tqv_cmap = build_cmap_norm(
        [(0.0, "#fef9c3"), (0.4, "#06b6d4"), (0.75, "#1d4ed8"), (1.0, "#312e81")],
        TQV_LEVELS,
        "tqv_mcspark",
    )
    runoff_cmap = build_cmap_norm(
        [(0.0, "#bae6fd"), (0.5, "#0369a1"), (1.0, "#450a0a")],
        RUNOFF_LEVELS,
        "runoff_mcspark",
    )

    dem_da = load_local_dem(args.dem_file) if args.extreme_scope == "lowland" else None

    tot_arr: np.ndarray | None = None
    lats_r = lons_r = None
    max_rain_it = 0.0

    if fetched.get("TOT_PREC"):
        with open_grib_clean(fetched["TOT_PREC"]) as ds:
            da_raw = ds[pick_var_name(ds, "TOT_PREC")].load()
        da_r, win_lbl, span_r = _reduce_window(
            da_raw, "TOT_PREC", window=args.precip_window
        )
        val_r = _format_span(span_r, active_run)
        lats_r, lons_r, tot_arr = _subset_land(
            da_r, lat_min, lat_max, lon_min, lon_max, args.include_sea
        )
        tot_arr = np.where(tot_arr >= 0.2, tot_arr, np.nan)

        # Area su cui cercare il massimo di pioggia
        scope_lbl = "Max dominio"
        scope_m = np.ones(tot_arr.shape, dtype=bool)
        if args.extreme_scope != "none":
            italy_m = get_italy_mask(lats_r, lons_r)
            if np.any(italy_m):
                scope_m = italy_m
                scope_lbl = "Max IT"
                if args.extreme_scope == "lowland":
                    elev_sub = (
                        align_elev_to_grid(dem_da, lats_r, lons_r)
                        if dem_da is not None
                        else None
                    )
                    if elev_sub is not None:
                        scope_m = scope_m & np.isfinite(elev_sub) & (elev_sub <= args.max_elev)
                        scope_lbl = f"Max IT (≤ {args.max_elev:.0f} m)"
                    else:
                        print(
                            "Avviso: DEM non disponibile, massimo calcolato su tutta l'Italia.",
                            flush=True,
                        )
            else:
                print(
                    "Avviso: maschera Italia non disponibile (serve cartopy), "
                    "massimo calcolato sull'intero dominio.",
                    flush=True,
                )

        peak_txt = ""
        if np.any(scope_m) and np.any(np.isfinite(tot_arr[scope_m])):
            max_rain_it = float(np.nanmax(tot_arr[scope_m]))
            iy, ix = np.unravel_index(
                int(np.nanargmax(np.where(scope_m, tot_arr, np.nan))), tot_arr.shape
            )
            peak_txt = f"{scope_lbl}: {max_rain_it:.1f} mm a ({lats_r[iy]:.2f}°N, {lons_r[ix]:.2f}°E)"

        if args.mode in ("all", "rain"):
            _render_map(
                "rain_tot.png",
                active_run,
                lats_r,
                lons_r,
                tot_arr,
                RAIN_LEVELS,
                rain_cmap,
                "Precipitazione totale (mm)",
                f"ICON-2I RUC (2.2 km) — Pioggia totale ({win_lbl})",
                val_r,
                peak_txt,
            )

        if args.mode in ("all", "rain") and fetched.get("RAIN_CON"):
            with open_grib_clean(fetched["RAIN_CON"]) as ds:
                da_c_raw = ds[pick_var_name(ds, "RAIN_CON")].load()
            da_c, _, _ = _reduce_window(da_c_raw, "RAIN_CON", window=args.precip_window)
            _, _, conv_arr = _subset_land(
                da_c, lat_min, lat_max, lon_min, lon_max, args.include_sea
            )
            if conv_arr.shape != tot_arr.shape:
                print(
                    "Avviso: griglie TOT_PREC e RAIN_CON diverse, quota convettiva saltata.",
                    flush=True,
                )
            else:
                if np.any(np.isfinite(conv_arr)):
                    max_conv = float(np.nanmax(conv_arr))
                    print(f"RAIN_CON: massimo {max_conv:.2f} mm", flush=True)
                    if max_conv < 0.5:
                        print(
                            "Avviso: RAIN_CON è quasi nulla ovunque, la mappa della "
                            "quota convettiva è poco informativa.",
                            flush=True,
                        )
                valid_rain = np.isfinite(tot_arr) & (tot_arr >= args.conv_min_mm)
                share = np.where(
                    valid_rain,
                    np.clip((conv_arr / np.maximum(tot_arr, 1e-6)) * 100.0, 0.0, 100.0),
                    np.nan,
                )
                _render_map(
                    "rain_conv_share.png",
                    active_run,
                    lats_r,
                    lons_r,
                    share,
                    CONV_SHARE_LEVELS,
                    conv_cmap,
                    "Quota convettiva (%)",
                    f"ICON-2I RUC (2.2 km) — Frazione convettiva (TOT ≥ {args.conv_min_mm:.0f} mm)",
                    val_r,
                )

    if args.mode in ("all", "moisture") and fetched.get("TQV"):
        with open_grib_clean(fetched["TQV"]) as ds:
            da_tqv = ds[pick_var_name(ds, "TQV")].load()
        da_tqv_r, _, span_tqv = _reduce_window(da_tqv, "TQV", reducer="max")
        val_tqv = _format_span(span_tqv, active_run)
        lats_q, lons_q, sub_q = _subset_land(
            da_tqv_r, lat_min, lat_max, lon_min, lon_max, args.include_sea
        )
        _render_map(
            "tqv.png",
            active_run,
            lats_q,
            lons_q,
            sub_q,
            TQV_LEVELS,
            tqv_cmap,
            "Acqua precipitabile TQV (kg/m²)",
            "ICON-2I RUC (2.2 km) — Umidità integrata di colonna (massimo)",
            val_tqv,
        )

    if args.mode in ("all", "moisture") and args.runoff_mode != "off" and fetched.get("RUNOFF_S"):
        with open_grib_clean(fetched["RUNOFF_S"]) as ds:
            da_ro_raw = ds[pick_var_name(ds, "RUNOFF_S")].load()
        da_ro, _, span_ro = _reduce_window(
            da_ro_raw, "RUNOFF_S", window=args.precip_window
        )
        val_ro = _format_span(span_ro, active_run)
        lats_o, lons_o, sub_ro = _subset_land(
            da_ro, lat_min, lat_max, lon_min, lon_max, args.include_sea
        )
        max_ro = float(np.nanmax(sub_ro)) if np.any(np.isfinite(sub_ro)) else 0.0
        should_render_ro = args.runoff_mode == "always" or (
            max_rain_it >= args.runoff_auto_rain_mm and max_ro >= args.runoff_auto_mm
        )
        if should_render_ro:
            _render_map(
                "runoff_s.png",
                active_run,
                lats_o,
                lons_o,
                sub_ro,
                RUNOFF_LEVELS,
                runoff_cmap,
                "Deflusso superficiale RUNOFF_S (mm)",
                "ICON-2I RUC (2.2 km) — Deflusso superficiale",
                val_ro,
                f"Max: {max_ro:.1f} mm",
            )
        else:
            print(
                f"RUNOFF_S (auto): saltato (max pioggia {max_rain_it:.1f} mm, max runoff {max_ro:.1f} mm).",
                flush=True,
            )

    if args.mode in ("all", "storms"):
        # Per le mappe temporalesche includiamo sempre il mare, così il segnale
        # convettivo invernale sul Mediterraneo resta visibile.
        storms_include_sea = True

        if fetched.get("CAPE_ML"):
            with open_grib_clean(fetched["CAPE_ML"]) as ds:
                da_cape = ds[pick_var_name(ds, "CAPE_ML")].load()
            da_cape_r, _, span_c = _reduce_window(da_cape, "CAPE_ML", reducer="max")
            val_c = _format_span(span_c, active_run)
            lats_c, lons_c, sub_c = _subset_land(
                da_cape_r, lat_min, lat_max, lon_min, lon_max, storms_include_sea
            )
            _render_map(
                "cape_ml.png",
                active_run,
                lats_c,
                lons_c,
                np.where(sub_c >= args.cape_min, sub_c, np.nan),
                CAPE_LEVELS,
                cape_cmap,
                "CAPE ML (J/kg)",
                f"ICON-2I RUC (2.2 km) — CAPE misto massimo (≥ {args.cape_min:.0f} J/kg)",
                val_c,
            )

        if fetched.get("WSHEAR_U") and fetched.get("WSHEAR_V"):
            with open_grib_clean(fetched["WSHEAR_U"]) as ds_u, open_grib_clean(
                fetched["WSHEAR_V"]
            ) as ds_v:
                da_u = ds_u[pick_var_name(ds_u, "WSHEAR_U")].load()
                da_v = ds_v[pick_var_name(ds_v, "WSHEAR_V")].load()
            # Il modulo va calcolato a ogni istante e solo dopo si prende il
            # massimo: il massimo delle singole componenti (con segno) non è
            # il massimo del vento di shear.
            shear_all = np.hypot(da_u, da_v)
            shear_r, _, span_s = _reduce_window(shear_all, "WSHEAR", reducer="max")
            val_s = _format_span(span_s, active_run)
            lats_s, lons_s, shear_mag = _subset_land(
                shear_r, lat_min, lat_max, lon_min, lon_max, storms_include_sea
            )
            _render_map(
                "shear_0_6km.png",
                active_run,
                lats_s,
                lons_s,
                np.where(shear_mag >= args.shear_min, shear_mag, np.nan),
                SHEAR_LEVELS,
                shear_cmap,
                "Bulk Shear (m/s)",
                f"ICON-2I RUC (2.2 km) — Wind Shear massimo (≥ {args.shear_min:.0f} m/s)",
                val_s,
            )
        else:
            print("Avviso: WSHEAR_U/WSHEAR_V non entrambi disponibili, shear saltato.", flush=True)

        idx_key = STORM_INDEX_FOLDERS.get(args.storm_index)
        if idx_key and fetched.get(idx_key):
            with open_grib_clean(fetched[idx_key]) as ds_i:
                da_i = ds_i[pick_var_name(ds_i, idx_key)].load()
            i_r, _, span_i = _reduce_window(da_i, idx_key, reducer="max")
            val_i = _format_span(span_i, active_run)
            lats_i, lons_i, sub_i = _subset_land(
                i_r, lat_min, lat_max, lon_min, lon_max, storms_include_sea
            )
            levels_i = STORM_INDEX_LEVELS[args.storm_index]
            idx_cmap = build_cmap_norm(
                [(0.0, "#facc15"), (0.5, "#ef4444"), (1.0, "#4c0519")],
                levels_i,
                f"{args.storm_index}_mcspark",
            )
            _render_map(
                f"storm_{args.storm_index}.png",
                active_run,
                lats_i,
                lons_i,
                np.where(sub_i >= levels_i[0], sub_i, np.nan),
                levels_i,
                idx_cmap,
                STORM_INDEX_LABELS[args.storm_index],
                f"ICON-2I RUC (2.2 km) — Indice {idx_key} massimo",
                val_i,
            )
        elif idx_key:
            print(f"Avviso: {idx_key} non disponibile per questo run, indice saltato.", flush=True)

    protected = {active_run} if re.fullmatch(r"20\d{8}", active_run) else set()
    cleanup_cache_retention(CACHE_DIR, keep_runs=args.keep_runs, protected_runs=protected)


if __name__ == "__main__":
    main()