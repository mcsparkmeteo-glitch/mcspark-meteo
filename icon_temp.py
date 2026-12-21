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
CACHE_DIR = "grib_cache_temp"
DEM_FILE_DEFAULT = "dem_italy_002deg.nc"
RUN_DIR_RE = re.compile(r'href=["\']?(20\d{8})/?["\']?')
ROME_TZ = ZoneInfo("Europe/Rome")
G_STD = 9.80665

REDUCER_LABELS = {
    "last": "ultimo istante",
    "max": "massima",
    "min": "minima",
    "mean": "media",
}

FOLDER_ALIASES: dict[str, tuple[str, ...]] = {
    "T_2M": ("T_2M", "T 2M"),
    "TD_2M": ("TD_2M", "TD 2M"),
    "T_G": ("T_G", "T G"),
    "HSURF": ("HSURF", "HSURF ", "OROG"),
}

FOLDER_SUFFIXES: dict[str, tuple[str, ...]] = {
    "T_2M": ("heightAboveGround-2.grib", "surface-0.grib"),
    "TD_2M": ("heightAboveGround-2.grib", "surface-0.grib"),
    "T_G": ("surface-0.grib", "heightAboveGround-0.grib"),
    "HSURF": ("surface-0.grib", "heightAboveGround-0.grib"),
}

VAR_CANDIDATES: dict[str, tuple[str, ...]] = {
    "T_2M": ("t2m", "2t", "t_2m", "unknown"),
    "TD_2M": ("d2m", "td2m", "2d", "td_2m", "unknown"),
    "T_G": ("t_g", "tg", "t", "skt", "unknown"),
    "HSURF": ("hsurf", "orog", "h", "z", "unknown"),
}

TEMP_LEVELS_WINTER = [-12, -8, -4, -2, 0, 2, 4, 6, 8, 10, 12, 15, 18, 22, 26, 30, 35]
TEMP_LEVELS_SUMMER = [8, 12, 16, 20, 22, 24, 26, 28, 30, 32, 34, 36, 38, 40, 42, 45]
SPREAD_LEVELS = [0, 1, 2, 3, 5, 7, 10, 14, 18, 24]

_LAND_MASK_CACHE: dict[tuple[int, int, float, float, float, float], np.ndarray] = {}
_ITALY_MASK_CACHE: dict[tuple[int, int, float, float, float, float], np.ndarray] = {}


def build_temp_cmap_norm(
    levels: list[float],
) -> tuple[ListedColormap, BoundaryNorm]:
    anchors = [
        (0.00, "#312e81"),
        (0.16, "#1d4ed8"),
        (0.30, "#0ea5e9"),
        (0.45, "#22c55e"),
        (0.60, "#eab308"),
        (0.76, "#f97316"),
        (0.90, "#dc2626"),
        (1.00, "#7f1d1d"),
    ]
    base = LinearSegmentedColormap.from_list("temp_mcspark", anchors, N=256)
    n_bins = (len(levels) - 1) + 2
    cmap = ListedColormap(base(np.linspace(0.03, 0.98, n_bins)))
    norm = BoundaryNorm(levels, ncolors=n_bins, extend="both")
    return cmap, norm


def build_spread_cmap_norm(
    levels: list[float],
) -> tuple[ListedColormap, BoundaryNorm]:
    anchors = [
        (0.00, "#0284c7"),
        (0.25, "#22c55e"),
        (0.50, "#eab308"),
        (0.78, "#f97316"),
        (1.00, "#991b1b"),
    ]
    base = LinearSegmentedColormap.from_list("spread_mcspark", anchors, N=256)
    n_bins = (len(levels) - 1) + 2
    cmap = ListedColormap(base(np.linspace(0.05, 0.96, n_bins)))
    norm = BoundaryNorm(levels, ncolors=n_bins, extend="both")
    return cmap, norm


def _geom_contains_grid(geom, lon2d: np.ndarray, lat2d: np.ndarray) -> np.ndarray:
    if shapely_contains_xy is not None:
        try:
            res = shapely_contains_xy(geom, lon2d, lat2d)
            return np.asarray(res, dtype=bool)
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
    if not HAS_CARTOPY:
        _ITALY_MASK_CACHE[key] = mask
        return mask

    shp_path = shpreader.natural_earth(
        resolution="10m", category="cultural", name="admin_0_countries"
    )
    reader = shpreader.Reader(shp_path)
    for rec in reader.records():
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
    mask = np.zeros(lat2d.shape, dtype=bool)
    if not HAS_CARTOPY:
        ones = np.ones(lat2d.shape, dtype=bool)
        _LAND_MASK_CACHE[key] = ones
        return ones

    shp_path = shpreader.natural_earth(
        resolution="10m", category="physical", name="land"
    )
    reader = shpreader.Reader(shp_path)
    for rec in reader.records():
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
        old_path = os.path.join(cache_dir, old_run)
        try:
            shutil.rmtree(old_path)
            print(f"Cache temp: rimosso run scaduto {old_run}", flush=True)
        except OSError as exc:
            print(f"Avviso: impossibile rimuovere {old_path} ({exc})", flush=True)


def _download_file(url: str, dest_path: str, timeout: int = 120) -> None:
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    tmp_path = dest_path + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "McSparkMeteo/1.0"})
    try:
        with (
            urllib.request.urlopen(req, timeout=timeout) as resp,
            open(tmp_path, "wb") as f,
        ):
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
        if os.path.getsize(tmp_path) == 0:
            raise RuntimeError(f"File scaricato vuoto: {url}")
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
    forced_run: str | None = None,
    no_fetch: bool = False,
    max_hours_back: int = 36,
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
    now_utc = datetime.now(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )
    return [
        (now_utc - timedelta(hours=h)).strftime("%Y%m%d%H")
        for h in range(max_hours_back + 1)
    ]


def _folder_candidates(folder_key: str) -> tuple[str, ...]:
    return FOLDER_ALIASES.get(folder_key, (folder_key,))


def _resolve_remote_url(run_id: str, folder_key: str) -> str | None:
    suffixes = FOLDER_SUFFIXES.get(folder_key, ("surface-0.grib",))
    for folder_name in _folder_candidates(folder_key):
        encoded_folder = urllib.parse.quote(folder_name)
        for suffix in suffixes:
            url = (
                f"{METEOHUB_BASE}{run_id}/{encoded_folder}/"
                f"ICON_2I_RUC_{run_id}_{suffix}"
            )
            if _url_exists(url):
                return url
    return None


def _fetch_folder_grib(
    run_id: str, folder_key: str, no_fetch: bool
) -> str | None:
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
    cands = VAR_CANDIDATES.get(folder_key, ("unknown",))
    for name in cands:
        if name in ds.data_vars:
            return name
    fallback = list(ds.data_vars)[0]
    print(
        f"Avviso ({folder_key}): nessuna variabile nota trovata, uso '{fallback}'.",
        flush=True,
    )
    return fallback


def _extract_step(da: xr.DataArray, reducer: str = "last") -> xr.DataArray:
    if "step" not in da.dims or da.sizes["step"] <= 1:
        return da.squeeze()
    if reducer == "min":
        return da.min(dim="step")
    if reducer == "max":
        return da.max(dim="step")
    if reducer == "mean":
        return da.mean(dim="step")
    return da.isel(step=-1)


def _format_dt_both(dt_utc: datetime) -> str:
    dt_rome = dt_utc.replace(tzinfo=timezone.utc).astimezone(ROME_TZ)
    return f"{dt_utc.strftime('%d/%m %H UTC')} ({dt_rome.strftime('%H:%M')} loc)"


def _extract_validity_text(
    da: xr.DataArray, run_id: str, is_single_step: bool
) -> str:
    try:
        if "valid_time" in da.coords:
            vt = np.atleast_1d(da.coords["valid_time"].values)
            t0 = np.datetime64(vt[0], "s").astype("datetime64[s]").item()
            t1 = np.datetime64(vt[-1], "s").astype("datetime64[s]").item()
            if is_single_step or t0 == t1:
                return _format_dt_both(t1)
            return f"{_format_dt_both(t0)} – {_format_dt_both(t1)}"

        if "step" in da.coords:
            base = datetime.strptime(run_id, "%Y%m%d%H")
            steps = np.atleast_1d(da.coords["step"].values)
            s0 = int(steps[0] / np.timedelta64(1, "h"))
            s1 = int(steps[-1] / np.timedelta64(1, "h"))
            t0 = base + timedelta(hours=s0)
            t1 = base + timedelta(hours=s1)
            if is_single_step or s0 == s1:
                return _format_dt_both(t1)
            return f"{_format_dt_both(t0)} – {_format_dt_both(t1)}"
    except Exception:
        pass
    return "intervallo run"


def _format_run_label(run_id: str) -> str:
    try:
        dt_utc = datetime.strptime(run_id, "%Y%m%d%H").replace(
            tzinfo=timezone.utc
        )
        dt_rome = dt_utc.astimezone(ROME_TZ)
        return (
            f"run delle {dt_utc.strftime('%H UTC')} del "
            f"{dt_utc.strftime('%d/%m')} ({dt_rome.strftime('%H:%M')} loc)"
        )
    except Exception:
        return f"run {run_id}"


def _to_celsius(da: xr.DataArray) -> np.ndarray:
    arr = da.values.astype(float)
    if np.nanmedian(arr) > 150.0:
        return arr - 273.15
    return arr


def _subset_values(
    da: xr.DataArray,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    as_celsius: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lats = da["latitude"].values
    lons = da["longitude"].values
    lat_mask = (lats >= lat_min) & (lats <= lat_max)
    lon_mask = (lons >= lon_min) & (lons <= lon_max)
    arr = _to_celsius(da) if as_celsius else da.values.astype(float)
    return lats[lat_mask], lons[lon_mask], arr[np.ix_(lat_mask, lon_mask)]


def _subset_and_mask(
    da: xr.DataArray,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    include_sea: bool,
    as_celsius: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lats_sub, lons_sub, vals_sub = _subset_values(
        da, lat_min, lat_max, lon_min, lon_max, as_celsius=as_celsius
    )

    if not include_sea:
        land = get_land_mask(lats_sub, lons_sub)
        if np.any(land):
            vals_sub = np.where(land, vals_sub, np.nan)

    return lats_sub, lons_sub, vals_sub


def load_local_dem(dem_path: str | Path) -> xr.DataArray | None:
    """Carica il DEM locale a 0.02° (variabile elev_m), se presente."""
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
            da = ds[var_name].load()
        da = da.squeeze(drop=True)
        rename_map = {}
        if "lat" in da.dims and "latitude" not in da.dims:
            rename_map["lat"] = "latitude"
        if "lon" in da.dims and "longitude" not in da.dims:
            rename_map["lon"] = "longitude"
        if rename_map:
            da = da.rename(rename_map)
        if da.ndim != 2 or not {"latitude", "longitude"}.issubset(da.dims):
            print(
                f"Avviso: DEM locale '{path}' non 2D dopo squeeze (dims={da.dims}).",
                flush=True,
            )
            return None
        da = da.sortby(["latitude", "longitude"])
        return da.astype(float)
    except Exception as exc:
        print(f"Avviso: DEM locale '{path}' non leggibile ({exc}).", flush=True)
        return None


def align_elev_to_grid(
    elev_da: xr.DataArray | None,
    lats_target: np.ndarray,
    lons_target: np.ndarray,
) -> np.ndarray | None:
    """Allinea l'orografia alla griglia (lats_target, lons_target) con nearest."""
    if elev_da is None:
        return None
    try:
        lons_in = np.asarray(lons_target, dtype=float)
        if (
            float(np.nanmax(lons_in)) > 180.0
            and float(elev_da["longitude"].max()) <= 180.0
        ):
            lons_in = np.where(lons_in > 180.0, lons_in - 360.0, lons_in)
        aligned = elev_da.interp(
            latitude=xr.DataArray(
                np.asarray(lats_target, dtype=float), dims="latitude"
            ),
            longitude=xr.DataArray(lons_in, dims="longitude"),
            method="nearest",
        )
        arr = aligned.values.astype(float)
        if not np.any(np.isfinite(arr)):
            print(
                "Avviso: orografia allineata priva di valori finiti (tutti NaN).",
                flush=True,
            )
        return arr
    except Exception as exc:
        print(
            f"Avviso: impossibile allineare orografia alla griglia ({exc}).",
            flush=True,
        )
        return None


def _warn_low_italy_coverage(
    label: str,
    italy_mask: np.ndarray,
    vals_sub: np.ndarray,
    elev_sub: np.ndarray | None = None,
    max_elev_m: float = 300.0,
    min_ratio: float = 0.05,
) -> None:
    if not np.any(italy_mask):
        return
    valid_vals = italy_mask & np.isfinite(vals_sub)
    n_it = int(np.sum(italy_mask))
    ratio_vals = float(np.sum(valid_vals)) / n_it if n_it else 0.0
    if ratio_vals < min_ratio:
        print(
            f"Avviso ({label}): copertura dati valida sull'Italia molto bassa "
            f"({ratio_vals * 100:.1f}% finiti); l'estremo potrebbe mancare.",
            flush=True,
        )
    if elev_sub is not None and elev_sub.shape == vals_sub.shape:
        elev_finite = italy_mask & np.isfinite(elev_sub)
        ratio_elev = float(np.sum(elev_finite)) / n_it if n_it else 0.0
        if ratio_elev < min_ratio:
            print(
                f"Avviso ({label}): copertura DEM sull'Italia molto bassa "
                f"({ratio_elev * 100:.1f}% finiti); ripiego su latitudine.",
                flush=True,
            )
        else:
            lowland_valid = (
                elev_finite & (elev_sub <= max_elev_m) & np.isfinite(vals_sub)
            )
            if not np.any(lowland_valid):
                print(
                    f"Avviso ({label}): nessuna cella italiana valida sotto "
                    f"{max_elev_m:.0f} m; l'estremo non verrà mostrato.",
                    flush=True,
                )


def load_orography(run_id: str, no_fetch: bool) -> xr.DataArray | None:
    """Quota del terreno del modello (m) da HSURF remoto, se disponibile."""
    path = _fetch_folder_grib(run_id, "HSURF", no_fetch)
    if not path:
        return None
    try:
        with open_grib_clean(path) as ds:
            v = pick_var_name(ds, "HSURF")
            da = ds[v].load()
        da = _extract_step(da, reducer="last").squeeze(drop=True)
        if da.ndim != 2:
            return None
        # Se il campo è un geopotenziale (m²/s²) lo converto in metri.
        if float(np.nanmax(da.values)) > 9000.0:
            da = da / G_STD
        return da.sortby(["latitude", "longitude"])
    except Exception as exc:
        print(f"Avviso: orografia non leggibile ({exc}).", flush=True)
        return None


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
    unit_str: str,
    footer_note: str,
    validity_txt: str = "",
    extreme_mode: str | None = None,
    extreme_scope: str = "lowland",
    elev_sub: np.ndarray | None = None,
    max_elev_m: float = 300.0,
) -> None:
    lat_min, lat_max = 36.0, 47.8
    lon_min, lon_max = 6.0, 19.0

    peak_txt = ""
    if extreme_mode in ("min", "max") and extreme_scope != "none":
        italy_mask = get_italy_mask(lats_sub, lons_sub)
        _warn_low_italy_coverage(
            label=out_path,
            italy_mask=italy_mask,
            vals_sub=vals_sub,
            elev_sub=elev_sub if extreme_scope == "lowland" else None,
            max_elev_m=max_elev_m,
        )
        scope_mask = italy_mask.copy()
        scope_tag = "IT"
        if extreme_scope == "lowland":
            if (
                elev_sub is not None
                and elev_sub.shape == vals_sub.shape
                and np.any(italy_mask & np.isfinite(elev_sub))
            ):
                scope_mask &= np.isfinite(elev_sub) & (elev_sub <= max_elev_m)
                scope_tag = f"IT, quota ≤ {max_elev_m:.0f} m"
            else:
                _, lat2d = np.meshgrid(lons_sub, lats_sub)
                scope_mask &= lat2d <= 46.2
                scope_tag = "IT a sud di 46.2°N"

        if np.any(scope_mask) and np.any(np.isfinite(vals_sub[scope_mask])):
            vals_it = np.where(scope_mask, vals_sub, np.nan)
            idx_flat = (
                int(np.nanargmin(vals_it))
                if extreme_mode == "min"
                else int(np.nanargmax(vals_it))
            )
            iy, ix = np.unravel_index(idx_flat, vals_it.shape)
            peak_val = float(vals_it[iy, ix])
            lat_peak, lon_peak = float(lats_sub[iy]), float(lons_sub[ix])
            label_ext = "Min" if extreme_mode == "min" else "Max"
            peak_txt = (
                f"{label_ext} {scope_tag}: {peak_val:.1f} {unit_str} "
                f"a ({lat_peak:.2f}°N, {lon_peak:.2f}°E)"
            )

    cmap, norm = cmap_norm
    fig = plt.figure(figsize=(11, 11.5), dpi=150)
    fig.patch.set_facecolor("white")

    if HAS_CARTOPY:
        ax = fig.add_axes(
            [0.08, 0.09, 0.74, 0.75], projection=ccrs.PlateCarree()
        )
        ax.set_extent(
            [lon_min, lon_max, lat_min, lat_max], crs=ccrs.PlateCarree()
        )
        ax.add_feature(
            cfeature.LAND.with_scale("10m"), facecolor="#f4f6f8", zorder=0
        )
        ax.add_feature(
            cfeature.OCEAN.with_scale("10m"), facecolor="#eef3f7", zorder=0
        )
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
            lons_sub,
            lats_sub,
            vals_sub,
            cmap=cmap,
            norm=norm,
            shading="nearest",
        )
        pos = ax.get_position()
        cbar_ax = fig.add_axes([pos.x1 + 0.02, pos.y0, 0.028, pos.height])

    cbar = plt.colorbar(pm, cax=cbar_ax, ticks=levels, extend="both")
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

    header_parts = [_format_run_label(active_run)]
    if validity_txt:
        header_parts.append(f"Valida: {validity_txt}")
    header_line1 = "  |  ".join(header_parts)
    header_meta = f"{header_line1}\n{peak_txt}" if peak_txt else header_line1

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

    logo_candidates = [
        "logo.jpg",
        "logo.png",
        os.path.join("..", "logo.jpg"),
        os.path.join("..", "logo.png"),
    ]
    logo_path = next((p for p in logo_candidates if os.path.exists(p)), None)
    if logo_path:
        logo_img = plt.imread(logo_path)
        h_px, w_px = logo_img.shape[:2]
        aspect = w_px / h_px if h_px else 1.0
        logo_h = 0.085
        logo_w = min(0.12, logo_h * aspect)
        logo_ax = fig.add_axes([0.965 - logo_w, 0.975 - logo_h, logo_w, logo_h])
        logo_ax.imshow(logo_img)
        logo_ax.axis("off")

    fig.text(
        0.08,
        0.022,
        footer_note,
        ha="left",
        va="bottom",
        fontsize=8.8,
        fontweight="bold",
        color="#0A0A0A",
    )

    abs_out = os.path.abspath(out_path)
    plt.savefig(abs_out, dpi=150)
    plt.close(fig)
    print(f"Salvata {abs_out} | {header_meta.replace(chr(10), '  |  ')}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mappe temperatura ICON-2I RUC per McSpark Meteo (T_2M, TD_2M, T_G e spread)."
    )
    parser.add_argument(
        "--mode",
        choices=["all", "t2m", "td2m", "tg", "spread"],
        default="all",
    )
    parser.add_argument(
        "--season",
        choices=["winter", "summer"],
        default="winter",
        help="Scala termica stagionale (default: winter).",
    )
    parser.add_argument(
        "--t2m-reducer",
        choices=["last", "max", "min", "mean"],
        default="last",
    )
    parser.add_argument(
        "--td2m-reducer",
        choices=["last", "max", "min", "mean"],
        default="last",
    )
    parser.add_argument(
        "--tg-reducer",
        choices=["last", "max", "min", "mean"],
        default="min",
    )
    parser.add_argument(
        "--extreme-scope",
        choices=["lowland", "italy", "none"],
        default="lowland",
        help=(
            "Ambito dell'estremo in intestazione: lowland (Italia sotto la quota "
            "--max-elev, con ripiego su lat <= 46.2 se manca l'orografia), "
            "italy (tutta l'Italia) o none."
        ),
    )
    parser.add_argument(
        "--max-elev",
        type=float,
        default=300.0,
        help="Quota massima in metri per l'ambito lowland (default: 300).",
    )
    parser.add_argument(
        "--dem-file",
        default=DEM_FILE_DEFAULT,
        help=f"Percorso DEM NetCDF locale a 0.02° (default: {DEM_FILE_DEFAULT}).",
    )
    parser.add_argument("--include-sea", action="store_true")
    parser.add_argument("--run", default=None)
    parser.add_argument("--no-fetch", action="store_true")
    parser.add_argument("--out-t2m", default="temp_2m.png")
    parser.add_argument("--out-td2m", default="dewpoint_2m.png")
    parser.add_argument("--out-tg", default="temp_suolo_tg.png")
    parser.add_argument("--out-spread", default="spread_2m.png")
    parser.add_argument("--keep-runs", type=int, default=3)
    return parser.parse_args()


def _required_folders(mode: str) -> list[str]:
    if mode == "t2m":
        return ["T_2M"]
    if mode == "td2m":
        return ["TD_2M"]
    if mode == "tg":
        return ["T_G"]
    if mode == "spread":
        return ["T_2M", "TD_2M"]
    return ["T_2M", "TD_2M", "T_G"]


def main() -> None:
    args = parse_args()
    required = _required_folders(args.mode)

    active_run = None
    fetched: dict[str, str | None] = {}

    for run_id in _candidate_runs(forced_run=args.run, no_fetch=args.no_fetch):
        run_files: dict[str, str | None] = {}
        complete = True
        for folder_key in required:
            path = _fetch_folder_grib(run_id, folder_key, args.no_fetch)
            if not path:
                complete = False
                break
            run_files[folder_key] = path

        if not complete:
            continue

        active_run = run_id
        fetched = run_files
        break

    if not active_run:
        raise RuntimeError(
            f"Nessun run completo disponibile per --mode {args.mode}."
        )

    print(f"Run attivo: {active_run}", flush=True)

    lat_min, lat_max = 36.0, 47.8
    lon_min, lon_max = 6.0, 19.0

    temp_levels = (
        TEMP_LEVELS_SUMMER if args.season == "summer" else TEMP_LEVELS_WINTER
    )
    temp_cmap_norm = build_temp_cmap_norm(temp_levels)
    spread_cmap_norm = build_spread_cmap_norm(SPREAD_LEVELS)
    footer_credit = (
        "Fonte: ICON-2I-RUC (Agenzia ItaliaMeteo / Arpae ER "
        "Idro-Meteo-Clima Service) — CC BY 4.0"
    )
    elev_da: xr.DataArray | None = None
    needs_extreme = args.mode in ("all", "t2m", "td2m", "tg")
    if args.extreme_scope == "lowland" and needs_extreme:
        elev_da = load_local_dem(args.dem_file)
        if elev_da is not None:
            print(
                f"Orografia locale caricata ({args.dem_file}): "
                f"filtro estremi a quota <= {args.max_elev:.0f} m",
                flush=True,
            )
        else:
            elev_da = load_orography(active_run, args.no_fetch)
            if elev_da is not None:
                print(
                    f"Orografia HSURF caricata: filtro estremi a quota <= {args.max_elev:.0f} m",
                    flush=True,
                )
            else:
                print(
                    "Avviso: orografia non disponibile, l'estremo 'lowland' usa lat <= 46.2°N "
                    "(le cime appenniniche e sarde restano incluse).",
                    flush=True,
                )

    t2m_raw = None
    td2m_raw = None

    if fetched.get("T_2M"):
        with open_grib_clean(fetched["T_2M"]) as ds:
            v = pick_var_name(ds, "T_2M")
            t2m_raw = ds[v].load()

        da_t = _extract_step(t2m_raw, reducer=args.t2m_reducer)
        val_t = _extract_validity_text(
            da_t if args.t2m_reducer == "last" else t2m_raw,
            active_run,
            is_single_step=(args.t2m_reducer == "last"),
        )
        lats_t, lons_t, sub_t = _subset_and_mask(
            da_t, lat_min, lat_max, lon_min, lon_max, args.include_sea
        )
        elev_sub_t = align_elev_to_grid(elev_da, lats_t, lons_t)
        if args.mode in ("all", "t2m"):
            lbl = REDUCER_LABELS[args.t2m_reducer]
            _render_map(
                out_path=args.out_t2m,
                active_run=active_run,
                lats_sub=lats_t,
                lons_sub=lons_t,
                vals_sub=sub_t,
                levels=temp_levels,
                cmap_norm=temp_cmap_norm,
                cbar_label="Temperatura a 2 m (°C)",
                title_sub=f"ICON-2I RUC (2.2 km) — Temperatura 2 m ({lbl})",
                unit_str="°C",
                footer_note=footer_credit,
                validity_txt=val_t,
                extreme_mode="min" if args.t2m_reducer == "min" else "max",
                extreme_scope=args.extreme_scope,
                elev_sub=elev_sub_t,
                max_elev_m=args.max_elev,
            )

    if fetched.get("TD_2M"):
        with open_grib_clean(fetched["TD_2M"]) as ds:
            v = pick_var_name(ds, "TD_2M")
            td2m_raw = ds[v].load()

        da_td = _extract_step(td2m_raw, reducer=args.td2m_reducer)
        val_td = _extract_validity_text(
            da_td if args.td2m_reducer == "last" else td2m_raw,
            active_run,
            is_single_step=(args.td2m_reducer == "last"),
        )
        lats_td, lons_td, sub_td = _subset_and_mask(
            da_td, lat_min, lat_max, lon_min, lon_max, args.include_sea
        )
        elev_sub_td = align_elev_to_grid(elev_da, lats_td, lons_td)
        if args.mode in ("all", "td2m"):
            lbl = REDUCER_LABELS[args.td2m_reducer]
            _render_map(
                out_path=args.out_td2m,
                active_run=active_run,
                lats_sub=lats_td,
                lons_sub=lons_td,
                vals_sub=sub_td,
                levels=temp_levels,
                cmap_norm=temp_cmap_norm,
                cbar_label="Dew point a 2 m (°C)",
                title_sub=f"ICON-2I RUC (2.2 km) — Temperatura di rugiada ({lbl})",
                unit_str="°C",
                footer_note=footer_credit,
                validity_txt=val_td,
                extreme_mode="max",
                extreme_scope=args.extreme_scope,
                elev_sub=elev_sub_td,
                max_elev_m=args.max_elev,
            )

    if fetched.get("T_G"):
        with open_grib_clean(fetched["T_G"]) as ds:
            v = pick_var_name(ds, "T_G")
            tg_raw = ds[v].load()

        da_tg = _extract_step(tg_raw, reducer=args.tg_reducer)
        val_tg = _extract_validity_text(
            da_tg if args.tg_reducer == "last" else tg_raw,
            active_run,
            is_single_step=(args.tg_reducer == "last"),
        )
        lats_tg, lons_tg, sub_tg = _subset_and_mask(
            da_tg, lat_min, lat_max, lon_min, lon_max, args.include_sea
        )
        elev_sub_tg = align_elev_to_grid(elev_da, lats_tg, lons_tg)
        lbl = REDUCER_LABELS[args.tg_reducer]
        _render_map(
            out_path=args.out_tg,
            active_run=active_run,
            lats_sub=lats_tg,
            lons_sub=lons_tg,
            vals_sub=sub_tg,
            levels=temp_levels,
            cmap_norm=temp_cmap_norm,
            cbar_label="Temperatura suolo T_G (°C)",
            title_sub=f"ICON-2I RUC (2.2 km) — Temperatura al suolo ({lbl})",
            unit_str="°C",
            footer_note=footer_credit,
            validity_txt=val_tg,
            extreme_mode="min" if args.tg_reducer == "min" else "max",
            extreme_scope=args.extreme_scope,
            elev_sub=elev_sub_tg,
            max_elev_m=args.max_elev,
        )

    if args.mode in ("all", "spread") and t2m_raw is not None and td2m_raw is not None:
        try:
            t_aligned, td_aligned = xr.align(t2m_raw, td2m_raw, join="exact")
        except ValueError:
            print(
                "Avviso: griglie o step di T_2M e TD_2M non coincidenti, "
                "salto spread_2m.png.",
                flush=True,
            )
        else:
            spread_raw = (t_aligned - td_aligned).clip(min=0.0)
            spread_step = _extract_step(spread_raw, reducer="min")
            val_sp = _extract_validity_text(
                spread_raw, active_run, is_single_step=False
            )
            lats_sp, lons_sp, sub_sp = _subset_and_mask(
                spread_step,
                lat_min,
                lat_max,
                lon_min,
                lon_max,
                args.include_sea,
                as_celsius=False,
            )
            _render_map(
                out_path=args.out_spread,
                active_run=active_run,
                lats_sub=lats_sp,
                lons_sub=lons_sp,
                vals_sub=sub_sp,
                levels=SPREAD_LEVELS,
                cmap_norm=spread_cmap_norm,
                cbar_label="Spread minimo T_2M - TD_2M (°C)",
                title_sub="ICON-2I RUC (2.2 km) — Spread minimo (saturazione/nebbie)",
                unit_str="°C",
                footer_note=footer_credit,
                validity_txt=val_sp,
                extreme_mode=None,
            )

    protected = {active_run} if re.fullmatch(r"20\d{8}", active_run) else set()
    cleanup_cache_retention(
        cache_dir=CACHE_DIR,
        keep_runs=args.keep_runs,
        protected_runs=protected,
    )


if __name__ == "__main__":
    main()