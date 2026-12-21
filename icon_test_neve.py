"""Mappe neve ICON-2I RUC per McSpark Meteo.

- snow_cm: stima della neve fresca (cm) da SWE + T_2M, calcolata step per step.
- snow_level: quota neve minima (SNOWLMT), considerata solo negli step in cui
  precipita davvero (soglia oraria) e sulla terraferma.

Assunzione sui GRIB: SNOW_GSP, SNOW_CON, GRAU_GSP e TOT_PREC sono cumulate dall'inizio
del run (stepType "accum"), quindi gli incrementi per step si ottengono per differenza.
SNOWLMT e T_2M sono istantanei.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
import re
import shutil
from urllib.error import HTTPError
import urllib.request

import matplotlib

matplotlib.use("Agg")  # sicuro per cron/server senza display

from matplotlib.colors import (  # noqa: E402
    BoundaryNorm,
    LinearSegmentedColormap,
    ListedColormap,
)
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402
from matplotlib.ticker import FixedLocator  # noqa: E402
import numpy as np  # noqa: E402
import xarray as xr  # noqa: E402

# --- cartopy (opzionale: senza, le mappe non hanno coste/confini) -------------
HAS_CARTOPY = False
try:
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    import cartopy.io.shapereader as shpreader
    from cartopy.mpl.ticker import LatitudeFormatter, LongitudeFormatter

    HAS_CARTOPY = True
except ImportError:
    print(
        "Avviso: cartopy non disponibile, le mappe saranno senza coste e confini.",
        flush=True,
    )

# --- shapely: import separato, cosi' un problema di versione non spegne cartopy
_contains_xy = None
try:
    from shapely import contains_xy as _contains_xy  # shapely >= 2.0
except ImportError:
    try:
        from shapely.vectorized import contains as _contains_xy  # shapely < 2.0
    except ImportError:
        print(
            "Avviso: shapely non disponibile, maschere Italia/terraferma disattivate.",
            flush=True,
        )

METEOHUB_BASE = "https://meteohub.agenziaitaliameteo.it/nwp/ICON_2I_RUC/"
CACHE_DIR = "grib_cache_snow"
RUN_DIR_RE = re.compile(r'href=["\']?(20\d{8})/?["\']?')
UA = {"User-Agent": "McSparkMeteo/1.0"}

LAT_MIN, LAT_MAX = 36.0, 47.8
LON_MIN, LON_MAX = 6.0, 19.0

FOLDER_SUFFIXES: dict[str, tuple[str, ...]] = {
    "SNOW_GSP": ("surface-0.grib",),
    "SNOW_CON": ("surface-0.grib",),
    "GRAU_GSP": ("surface-0.grib",),
    "TOT_PREC": ("surface-0.grib",),
    "SNOWLMT": ("isothermZero-0.grib", "surface-0.grib"),
    "T_2M": ("heightAboveGround-2.grib", "surface-0.grib"),
}

VAR_CANDIDATES = {
    "SNOW_GSP": ("lsfwe", "snow_gsp", "tp", "unknown"),
    "SNOW_CON": ("csfwe", "snow_con", "tp", "unknown"),
    "GRAU_GSP": ("grau_gsp", "graupel", "unknown"),
    "TOT_PREC": ("tp", "tot_prec", "unknown"),
    "SNOWLMT": ("snowlmt", "snow_limit", "unknown"),
    "T_2M": ("t2m", "2t", "t_2m", "unknown"),
}

MACRO_AREAS = {
    "Alpi Ovest": (44.0, 47.2, 6.0, 9.5),
    "Alpi Centro-Est": (45.2, 47.5, 9.5, 14.0),
    "Appennino Nord": (43.3, 45.0, 9.0, 12.6),
    "Appennino Centro-Sud": (39.5, 43.3, 12.3, 16.8),
}

SNOW_LEVEL_LEVELS = [400, 700, 1000, 1250, 1450, 1650, 1850, 2200, 2600, 3000]

# Punti in cui SNOWLMT e' vuoto mentre nevica: il limite e' sotto il terreno.
BELOW_COLOR = "#7c3aed"
BELOW_LABEL = "Nevica fino al suolo (limite sotto il terreno)"

# Rapporto neve/acqua indicativo (cm di neve per mm di SWE), interpolato in modo
# continuo sulla temperatura a 2 m (°C) per evitare bande nette sulla mappa.
SLR_TEMPS_C = np.array([-10.0, -5.0, -2.0, 0.0, 1.5, 3.0])
SLR_VALUES = np.array([1.4, 1.3, 1.1, 0.8, 0.4, 0.2])


# ------------------------------------------------------------------------------
# Colori
# ------------------------------------------------------------------------------
def build_snow_level_cmap(
    levels: list[float], extend: str = "both"
) -> tuple[ListedColormap, BoundaryNorm]:
    """Scala ad alto contrasto: <1000m azzurro, ~1400m verde, >=1800m arancione/rosso.

    I colori restano legati alle quote anche quando la scala e' accorciata in alto
    (extend="min"): un livello ha sempre lo stesso colore, a prescindere dal tetto.
    """
    anchors = [
        (0.00, "#1d4ed8"),
        (0.18, "#0ea5e9"),
        (0.30, "#38bdf8"),
        (0.45, "#22c55e"),
        (0.58, "#84cc16"),
        (0.70, "#f59e0b"),
        (0.85, "#ea580c"),
        (1.00, "#b91c1c"),
    ]
    base_cmap = LinearSegmentedColormap.from_list(
        "snow_level_mcspark", anchors, N=256
    )
    full_bins = (len(SNOW_LEVEL_LEVELS) - 1) + 2
    full_colors = base_cmap(np.linspace(0.04, 0.98, full_bins))
    n_bins = (len(levels) - 1) + (2 if extend == "both" else 1)
    cmap = ListedColormap(full_colors[:n_bins])
    norm = BoundaryNorm(levels, ncolors=n_bins, extend=extend)
    return cmap, norm


# ------------------------------------------------------------------------------
# Maschere geografiche (calcolate una sola volta in main)
# ------------------------------------------------------------------------------
def _polygon_mask(geoms, lats_1d: np.ndarray, lons_1d: np.ndarray) -> np.ndarray:
    if _contains_xy is None:
        raise RuntimeError("shapely non disponibile")
    lon2d, lat2d = np.meshgrid(lons_1d, lats_1d)
    mask = np.zeros(lat2d.shape, dtype=bool)
    for geom in geoms:
        res = _contains_xy(geom, lon2d.ravel(), lat2d.ravel())
        mask |= np.asarray(res, dtype=bool).reshape(lat2d.shape)
    return mask


def _is_italy(rec) -> bool:
    name = (rec.attributes.get("NAME") or "").lower()
    admin = (rec.attributes.get("ADMIN") or "").lower()
    iso3 = (rec.attributes.get("ISO_A3") or "").upper()
    return name == "italy" or admin == "italy" or iso3 == "ITA"


def get_italy_mask(lats_1d: np.ndarray, lons_1d: np.ndarray) -> np.ndarray:
    full = np.ones((len(lats_1d), len(lons_1d)), dtype=bool)
    if not HAS_CARTOPY:
        return full
    try:
        shp_path = shpreader.natural_earth(
            resolution="10m", category="cultural", name="admin_0_countries"
        )
        geoms = [r.geometry for r in shpreader.Reader(shp_path).records() if _is_italy(r)]
        if not geoms:
            raise RuntimeError("poligono Italia non trovato")
        return _polygon_mask(geoms, lats_1d, lons_1d)
    except Exception as exc:
        print(
            f"Avviso: maschera Italia non disponibile ({exc}); uso l'intero dominio.",
            flush=True,
        )
        return full


def get_land_mask(lats_1d: np.ndarray, lons_1d: np.ndarray) -> np.ndarray:
    full = np.ones((len(lats_1d), len(lons_1d)), dtype=bool)
    if not HAS_CARTOPY:
        return full
    try:
        shp_path = shpreader.natural_earth(
            resolution="10m", category="physical", name="land"
        )
        geoms = [r.geometry for r in shpreader.Reader(shp_path).records()]
        return _polygon_mask(geoms, lats_1d, lons_1d)
    except Exception as exc:
        print(
            f"Avviso: maschera terraferma non disponibile ({exc}); il mare non viene mascherato.",
            flush=True,
        )
        return full


# ------------------------------------------------------------------------------
# Rete e cache
# ------------------------------------------------------------------------------
def _http_get_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _url_exists(url: str, timeout: int = 6) -> bool:
    """HEAD, poi GET a un solo byte se il server non gradisce HEAD."""
    for method in ("HEAD", "GET"):
        headers = dict(UA)
        if method == "GET":
            headers["Range"] = "bytes=0-0"
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except HTTPError as e:
            if method == "HEAD" and e.code in (403, 405, 501):
                continue  # alcuni server rifiutano HEAD ma servono il GET
            return False
        except OSError:
            # URLError, timeout, connessione resettata...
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
            print(f"Cache neve: rimosso run scaduto {old_run}", flush=True)
        except OSError as exc:
            print(f"Avviso: impossibile rimuovere {old_path} ({exc})", flush=True)


def _download_file(url: str, dest_path: str, timeout: int = 120) -> None:
    """Scarica in un .part e verifica che il file sia completo prima di tenerlo."""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    tmp_path = dest_path + ".part"
    req = urllib.request.Request(url, headers=UA)
    try:
        written = 0
        with (
            urllib.request.urlopen(req, timeout=timeout) as resp,
            open(tmp_path, "wb") as f,
        ):
            expected = resp.headers.get("Content-Length")
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
        if written == 0:
            raise RuntimeError(f"File scaricato vuoto: {url}")
        if expected and expected.isdigit() and written != int(expected):
            raise RuntimeError(
                f"Download incompleto ({written} di {expected} byte): {url}"
            )
        # Ogni messaggio GRIB termina con '7777': se manca, il file e' troncato
        # (es. run ancora in scrittura sul server).
        with open(tmp_path, "rb") as f:
            f.seek(max(0, written - 64))
            if b"7777" not in f.read():
                raise RuntimeError(f"GRIB apparentemente troncato: {url}")
        os.replace(tmp_path, dest_path)
        _cleanup_cfgrib_indexes(dest_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _candidate_runs(
    forced_run: str | None = None, max_hours_back: int = 36
) -> list[str]:
    if forced_run:
        return [forced_run]
    try:
        html = _http_get_text(METEOHUB_BASE)
        found = sorted(set(RUN_DIR_RE.findall(html)), reverse=True)
        if found:
            return found[:12]
    except Exception:
        pass
    now_utc = datetime.now(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )
    return [
        (now_utc - timedelta(hours=h)).strftime("%Y%m%d%H")
        for h in range(max_hours_back + 1)
    ]


def _resolve_remote_url(run_id: str, folder: str) -> str | None:
    suffixes = FOLDER_SUFFIXES.get(folder, ("surface-0.grib",))
    for suffix in suffixes:
        url = (
            f"{METEOHUB_BASE}{run_id}/{folder}/"
            f"ICON_2I_RUC_{run_id}_{suffix}"
        )
        if _url_exists(url):
            return url
    return None


def _has_local_grib(run_id: str, folder: str) -> bool:
    local_path = os.path.join(CACHE_DIR, run_id, folder, "data.grib")
    return os.path.exists(local_path) and os.path.getsize(local_path) > 0


def _fetch_folder_grib(
    run_id: str, folder: str, no_fetch: bool, prechecked_url: str | None = None
) -> str | None:
    local_path = os.path.join(CACHE_DIR, run_id, folder, "data.grib")
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        return local_path
    if no_fetch:
        return None

    url = prechecked_url or _resolve_remote_url(run_id, folder)
    if not url:
        return None
    try:
        print(f"Scarico {folder}: {url}", flush=True)
        _download_file(url, local_path)
        return local_path
    except Exception as exc:
        print(f"Avviso download {folder}: {exc}", flush=True)
        return None


def _prepare_run(
    run_id: str, args: argparse.Namespace, need_cm: bool, need_level: bool
) -> dict[str, str | None] | None:
    """Scarica (o recupera da cache) solo i GRIB davvero necessari per il run.

    Restituisce None se il run non e' utilizzabile per la modalita' richiesta.
    """
    fetched: dict[str, str | None] = {}
    # La neve (SWE) serve sempre: per i cm, per la maschera sulla neve e per
    # riconoscere i punti in cui SNOWLMT e' vuoto perche' nevica fino al suolo.
    want_swe = True

    # SNOWLMT: serve solo per la quota neve; il run e' scartato solo in modalita'
    # snow_level (in "both" la quota viene saltata con un avviso).
    sl_ok = False
    remote_sl = None
    if need_level:
        sl_ok = _has_local_grib(run_id, "SNOWLMT")
        if not sl_ok and not args.no_fetch:
            remote_sl = _resolve_remote_url(run_id, "SNOWLMT")
            sl_ok = remote_sl is not None
        if args.mode == "snow_level" and not sl_ok:
            return None

    def fetch_swe() -> bool:
        fetched["SNOW_GSP"] = _fetch_folder_grib(run_id, "SNOW_GSP", args.no_fetch)
        fetched["SNOW_CON"] = _fetch_folder_grib(run_id, "SNOW_CON", args.no_fetch)
        return bool(fetched["SNOW_GSP"] or fetched["SNOW_CON"])

    if want_swe:
        has_swe = fetch_swe()
        if need_cm and not has_swe:
            return None

    if need_level:
        fetched["SNOWLMT"] = (
            _fetch_folder_grib(
                run_id, "SNOWLMT", args.no_fetch, prechecked_url=remote_sl
            )
            if sl_ok
            else None
        )
        if args.mode == "snow_level" and not fetched["SNOWLMT"]:
            return None
        fetched["TOT_PREC"] = _fetch_folder_grib(run_id, "TOT_PREC", args.no_fetch)
        if not fetched["TOT_PREC"] and not want_swe:
            # Senza TOT_PREC la neve serve come proxy della precipitazione.
            if not fetch_swe() and args.mode == "snow_level":
                return None

    if args.include_graupel and any(
        fetched.get(k) for k in ("SNOW_GSP", "SNOW_CON")
    ):
        fetched["GRAU_GSP"] = _fetch_folder_grib(run_id, "GRAU_GSP", args.no_fetch)

    if need_cm:
        fetched["T_2M"] = _fetch_folder_grib(run_id, "T_2M", args.no_fetch)

    return fetched


# ------------------------------------------------------------------------------
# Lettura GRIB e campi per step
# ------------------------------------------------------------------------------
@dataclass
class Field:
    """Serie temporale di griglie: vals ha forma (n_step, lat, lon)."""

    minutes: np.ndarray  # step in minuti dall'inizio del run
    vals: np.ndarray
    dt_h: np.ndarray | None = None  # durata di ogni intervallo, in ore


def pick_var_name(ds: xr.Dataset, folder: str) -> str:
    cands = VAR_CANDIDATES.get(folder, ("unknown",))
    for name in cands:
        if name in ds.data_vars:
            return name
    fallback = list(ds.data_vars)[0]
    print(
        f"Avviso: {folder}: nessuna variabile attesa {cands} nel GRIB; "
        f"uso '{fallback}' (variabili presenti: {list(ds.data_vars)}). Verificare.",
        flush=True,
    )
    return fallback


def _read_da(path: str, folder: str) -> xr.DataArray:
    ds = open_grib_clean(path)
    try:
        name = pick_var_name(ds, folder)
        da = ds[name].load()
    finally:
        ds.close()
    return da


def _warn_if_not_accum(da: xr.DataArray, folder: str) -> None:
    step_type = da.attrs.get("GRIB_stepType")
    if step_type and step_type != "accum":
        print(
            f"Avviso: {folder} ha stepType '{step_type}' (atteso 'accum'): "
            "gli incrementi per step potrebbero essere errati.",
            flush=True,
        )


def _to_step_cube(da: xr.DataArray) -> xr.DataArray:
    """Porta il DataArray alla forma (step, latitude, longitude)."""
    if "step" not in da.dims:
        if "step" in da.coords:
            da = da.expand_dims("step")
        else:
            da = da.expand_dims(step=[np.timedelta64(0, "h")])
    for dim in list(da.dims):
        if dim not in ("step", "latitude", "longitude"):
            if da.sizes[dim] > 1:
                print(
                    f"Avviso: dimensione extra '{dim}' ({da.sizes[dim]} valori): uso il primo.",
                    flush=True,
                )
            da = da.isel({dim: 0}, drop=True)
    return da.sortby("step").transpose("step", "latitude", "longitude")


def _step_minutes(steps: np.ndarray) -> np.ndarray:
    steps = np.atleast_1d(steps)
    if np.issubdtype(steps.dtype, np.timedelta64):
        return np.rint(steps / np.timedelta64(1, "m")).astype(int)
    return np.rint(steps.astype(float) * 60.0).astype(int)  # step in ore


def _crop_axes(da: xr.DataArray) -> tuple[np.ndarray, np.ndarray]:
    lats = da["latitude"].values
    lons = da["longitude"].values
    return (
        lats[(lats >= LAT_MIN) & (lats <= LAT_MAX)],
        lons[(lons >= LON_MIN) & (lons <= LON_MAX)],
    )


def _field_from_da(
    da: xr.DataArray, lats_sub: np.ndarray, lons_sub: np.ndarray
) -> Field:
    cube = _to_step_cube(da).sel(
        latitude=lats_sub, longitude=lons_sub, method="nearest"
    )
    return Field(
        minutes=_step_minutes(cube["step"].values),
        vals=np.asarray(cube.values, dtype=np.float32),
    )


def _accum_to_increments(f: Field) -> Field:
    """Da cumulata dall'inizio del run a incremento per ogni step (mai negativo)."""
    hours = f.minutes / 60.0
    dt = np.diff(hours, prepend=0.0)
    dt = np.where(dt > 0, dt, 1.0)
    inc = np.diff(f.vals, axis=0, prepend=np.zeros_like(f.vals[:1]))
    inc = np.clip(inc, 0.0, None)  # azzera eventuali reset della cumulata
    return Field(f.minutes, inc.astype(np.float32), dt)


def _common_minutes(fields: list[Field]) -> np.ndarray:
    common = set(int(m) for m in fields[0].minutes)
    for f in fields[1:]:
        common &= set(int(m) for m in f.minutes)
    if not common:
        raise RuntimeError("Nessuno step in comune tra i campi GRIB caricati.")
    return np.array(sorted(common), dtype=int)


def _select(f: Field, minutes: np.ndarray) -> Field:
    pos = {int(m): i for i, m in enumerate(f.minutes)}
    idx = [pos[int(m)] for m in minutes]
    return Field(
        np.asarray(minutes),
        f.vals[idx],
        None if f.dt_h is None else f.dt_h[idx],
    )


def _sum_fields(fields: list[Field]) -> Field:
    common = _common_minutes(fields)
    sel = [_select(f, common) for f in fields]
    total = np.zeros_like(sel[0].vals)
    for f in sel:
        total += np.nan_to_num(f.vals, nan=0.0)
    return Field(common, total, sel[0].dt_h)


# ------------------------------------------------------------------------------
# Calcolo per step
# ------------------------------------------------------------------------------
def _compute_slr_factor(t2m_c: np.ndarray) -> np.ndarray:
    """cm di neve fresca per mm di SWE, interpolato sulla T a 2 m (°C)."""
    slr = np.interp(t2m_c, SLR_TEMPS_C, SLR_VALUES)
    slr = np.where(np.isfinite(t2m_c), slr, 1.0)
    return slr.astype(np.float32)


def compute_snow_cm(swe_inc: Field, t2m: Field | None) -> np.ndarray:
    """Neve fresca (cm): somma sugli step di SWE(step) x SLR(T_2M dello stesso step)."""
    if t2m is None:
        return np.nansum(swe_inc.vals, axis=0)
    common = _common_minutes([swe_inc, t2m])
    swe = _select(swe_inc, common).vals
    t = _select(t2m, common).vals
    t_c = np.where(t > 100.0, t - 273.15, t)  # K -> °C
    return np.nansum(swe * _compute_slr_factor(t_c), axis=0)


def compute_snow_level(
    sl: Field,
    precip_inc: Field,
    rate_thr: float,
    total_thr: float,
    swe_inc: Field | None = None,
    min_swe: float = 0.0,
    snow_rate_thr: float = 0.05,
) -> tuple[np.ndarray, np.ndarray]:
    """Quota neve minima negli step con precipitazione >= rate_thr mm/h.

    Restituisce (quota, sotto_terreno):
    - quota: quota neve minima (m); NaN dove il punto non e' attivo o dove
      SNOWLMT non e' definito.
    - sotto_terreno: True dove, in uno step con precipitazione e con neve
      (SWE >= snow_rate_thr mm/h), SNOWLMT e' vuoto. In ICON succede quando il
      limite della neve e' sotto la superficie: in quel punto nevica fino al suolo.

    Un punto e' attivo se almeno uno step supera la soglia oraria, se la
    precipitazione dei soli step attivi supera total_thr mm e, se richiesto,
    se la SWE cumulata supera min_swe mm.
    """
    fields = [sl, precip_inc] + ([swe_inc] if swe_inc is not None else [])
    common = _common_minutes(fields)
    sl_c = _select(sl, common)
    p_c = _select(precip_inc, common)
    swe_c = _select(swe_inc, common) if swe_inc is not None else None

    rate = p_c.vals / p_c.dt_h[:, None, None]
    step_active = np.isfinite(rate) & (rate >= rate_thr)
    total_active = np.nansum(np.where(step_active, p_c.vals, 0.0), axis=0)
    active = step_active.any(axis=0) & (total_active >= total_thr)

    below = np.zeros(active.shape, dtype=bool)
    if swe_c is not None:
        if min_swe > 0.0:
            active &= np.nansum(swe_c.vals, axis=0) >= min_swe
        snow_rate = swe_c.vals / swe_c.dt_h[:, None, None]
        snowing = np.isfinite(snow_rate) & (snow_rate >= snow_rate_thr)
        empty_while_snowing = step_active & snowing & ~np.isfinite(sl_c.vals)
        below = active & empty_while_snowing.any(axis=0)

    lvl = np.where(step_active & np.isfinite(sl_c.vals), sl_c.vals, np.inf)
    lvl_min = lvl.min(axis=0)
    level = np.where(active & np.isfinite(lvl_min), lvl_min, np.nan)
    return level, below


def _extract_validity_text(da: xr.DataArray, run_id: str) -> str:
    """Ricava l'intervallo di validità dal GRIB (es. '19/12 12 UTC – 21/12 12 UTC')."""
    try:
        if "valid_time" in da.coords:
            vt = np.atleast_1d(da.coords["valid_time"].values)
            t0 = np.datetime64(vt[0], "m").astype("datetime64[s]").item()
            t1 = np.datetime64(vt[-1], "m").astype("datetime64[s]").item()
            if t0 == t1:
                return t0.strftime("%d/%m %H:%M UTC")
            return f"{t0.strftime('%d/%m %H UTC')} – {t1.strftime('%d/%m %H UTC')}"

        if "step" in da.coords:
            base = datetime.strptime(run_id, "%Y%m%d%H")
            steps = np.atleast_1d(da.coords["step"].values)
            s0 = int(steps[0] / np.timedelta64(1, "h"))
            s1 = int(steps[-1] / np.timedelta64(1, "h"))
            t0 = base + timedelta(hours=s0)
            t1 = base + timedelta(hours=s1)
            if s0 == s1:
                return t0.strftime("%d/%m %H UTC")
            return f"{t0.strftime('%d/%m %H UTC')} – {t1.strftime('%d/%m %H UTC')}"
    except Exception:
        pass
    return "intervallo intero run"


# ------------------------------------------------------------------------------
# Orografia (opzionale) e riepilogo macro-aree
# ------------------------------------------------------------------------------
def _load_orography(
    path: str, lats: np.ndarray, lons: np.ndarray
) -> np.ndarray | None:
    """Quota del terreno (m) sulla griglia della mappa, da GRIB o NetCDF."""
    try:
        if path.lower().endswith((".grib", ".grib2", ".grb", ".grb2")):
            ds = open_grib_clean(path)
        else:
            ds = xr.open_dataset(path)
        try:
            name = next(
                (
                    n
                    for n in ("orog", "HSURF", "hsurf", "h", "z", "unknown")
                    if n in ds.data_vars
                ),
                list(ds.data_vars)[0],
            )
            da = ds[name].load()
            units = str(da.attrs.get("units", "")).replace(" ", "")
        finally:
            ds.close()
        da = da.squeeze(drop=True)
        da = da.rename(
            {k: v for k, v in {"lat": "latitude", "lon": "longitude"}.items() if k in da.dims}
        )
        vals = da.sel(latitude=lats, longitude=lons, method="nearest").values.astype(float)
        if vals.ndim != 2:
            raise RuntimeError(f"orografia con forma inattesa {vals.shape}")
        if name == "z" or "m2s-2" in units or "m**2s**-2" in units:
            vals = vals / 9.80665  # geopotenziale -> metri
        return vals
    except Exception as exc:
        print(f"Avviso: orografia non utilizzabile ({exc}); nessun filtro di quota.", flush=True)
        return None


def _print_macro_summary(
    lats: np.ndarray,
    lons: np.ndarray,
    vals: np.ndarray,
    base_mask: np.ndarray,
    elev_note: str,
    what: str = "punti con precipitazione",
    below: np.ndarray | None = None,
) -> None:
    print(
        f"Riepilogo quota neve per macro-area (solo Italia{elev_note}, {what}):",
        flush=True,
    )
    for area, (la0, la1, lo0, lo1) in MACRO_AREAS.items():
        lat_idx = np.where((lats >= la0) & (lats <= la1))[0]
        lon_idx = np.where((lons >= lo0) & (lons <= lo1))[0]
        if len(lat_idx) == 0 or len(lon_idx) == 0:
            continue
        ix = np.ix_(lat_idx, lon_idx)
        sub = vals[ix]
        valid = sub[base_mask[ix] & np.isfinite(sub)]
        n_below = int((below[ix] & base_mask[ix]).sum()) if below is not None else 0
        if valid.size == 0 and n_below == 0:
            print(f"  - {area}: nessun episodio rilevante", flush=True)
            continue
        if valid.size == 0:
            print(
                f"  - {area}: nevica fino al suolo su {n_below} punti (limite sotto il terreno)",
                flush=True,
            )
            continue
        med = float(np.nanmedian(valid))
        p25 = float(np.nanpercentile(valid, 25))
        txt = f"mediana {med:.0f} m slm (P25 {p25:.0f} m, n={valid.size})"
        if n_below:
            share = 100.0 * n_below / (n_below + valid.size)
            txt += (
                f"; in piu' {n_below} punti ({share:.0f}% della neve) con limite "
                "sotto il terreno, esclusi dalla mediana"
            )
        print(f"  - {area}: {txt}", flush=True)


# ------------------------------------------------------------------------------
# Rendering
# ------------------------------------------------------------------------------
def _render_map(
    out_path: str,
    active_run: str,
    lats_sub: np.ndarray,
    lons_sub: np.ndarray,
    vals_sub: np.ndarray,
    levels: list[float],
    cmap_name: str,
    cbar_label: str,
    title_sub: str,
    unit_str: str,
    footer_note: str,
    find_min: bool,
    italy_mask: np.ndarray,
    validity_txt: str = "",
    custom_cmap_norm: tuple[ListedColormap, BoundaryNorm] | None = None,
    edge_contour_level: float | None = None,
    show_peak_marker: bool = True,
    show_peak_label: bool = False,
    below_mask: np.ndarray | None = None,
    extend: str = "both",
) -> None:
    finite = np.isfinite(vals_sub)
    below_any = below_mask is not None and bool(np.any(below_mask))
    has_data = bool(finite.any()) or below_any

    peak_val = float("nan")
    lat_peak, lon_peak = float(lats_sub[0]), float(lons_sub[0])
    if finite.any():
        src = (
            np.where(italy_mask, vals_sub, np.nan)
            if np.any(italy_mask & finite)
            else vals_sub
        )
        idx_flat = int(np.nanargmin(src)) if find_min else int(np.nanargmax(src))
        iy, ix = np.unravel_index(idx_flat, src.shape)
        peak_val = float(src[iy, ix])
        lat_peak, lon_peak = float(lats_sub[iy]), float(lons_sub[ix])

    if not find_min and np.isfinite(peak_val) and peak_val >= 120.0:
        print(
            f"Attenzione: stima neve molto elevata ({peak_val:.1f} {unit_str}) — verificare orografia.",
            flush=True,
        )

    if custom_cmap_norm is not None:
        cmap, norm = custom_cmap_norm
    else:
        n_bins = (len(levels) - 1) + 2
        cmap = ListedColormap(
            plt.get_cmap(cmap_name)(np.linspace(0.14, 0.94, n_bins))
        )
        norm = BoundaryNorm(levels, ncolors=n_bins, extend="both")

    fig = plt.figure(figsize=(11, 11.5), dpi=150)
    fig.patch.set_facecolor("white")

    empty_kw = dict(
        ha="center",
        va="center",
        fontsize=15,
        fontweight="bold",
        color="#475569",
        bbox=dict(
            boxstyle="round,pad=0.5",
            facecolor="white",
            edgecolor="#94a3b8",
            alpha=0.9,
        ),
    )
    empty_txt = "Nessun episodio rilevante\nnel periodo di validità"

    if HAS_CARTOPY:
        ax = fig.add_axes(
            [0.08, 0.09, 0.74, 0.75], projection=ccrs.PlateCarree()
        )
        ax.set_extent(
            [LON_MIN, LON_MAX, LAT_MIN, LAT_MAX], crs=ccrs.PlateCarree()
        )
        ax.add_feature(
            cfeature.LAND.with_scale("10m"), facecolor="#f4f6f8", zorder=0
        )
        ax.add_feature(
            cfeature.OCEAN.with_scale("10m"), facecolor="#eef3f7", zorder=0
        )
        if finite.any():
            ax.contourf(
                lons_sub,
                lats_sub,
                vals_sub,
                levels=levels,
                cmap=cmap,
                norm=norm,
                extend=extend,
                transform=ccrs.PlateCarree(),
                zorder=1,
            )
            if edge_contour_level is not None:
                ax.contour(
                    lons_sub,
                    lats_sub,
                    np.nan_to_num(vals_sub, nan=0.0),
                    levels=[edge_contour_level],
                    colors="#0f172a",
                    linewidths=0.65,
                    alpha=0.55,
                    transform=ccrs.PlateCarree(),
                    zorder=2,
                )
        if below_any:
            ax.contourf(
                lons_sub,
                lats_sub,
                below_mask.astype(float),
                levels=[0.5, 1.5],
                colors=[BELOW_COLOR],
                transform=ccrs.PlateCarree(),
                zorder=1.5,
            )
        if not has_data:
            ax.text(
                0.5, 0.5, empty_txt, transform=ax.transAxes, zorder=8, **empty_kw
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

        if show_peak_marker and np.isfinite(peak_val):
            ax.scatter(
                lon_peak,
                lat_peak,
                s=95,
                marker="o",
                facecolor="#ef4444",
                edgecolor="#0f172a",
                linewidth=1.8,
                transform=ccrs.PlateCarree(),
                zorder=6,
            )
            if show_peak_label:
                ax.text(
                    lon_peak + 0.25,
                    lat_peak - 0.15,
                    f"{peak_val:.0f} {unit_str}",
                    fontsize=8.5,
                    fontweight="bold",
                    color="#0f172a",
                    bbox=dict(
                        boxstyle="round,pad=0.18",
                        facecolor="white",
                        edgecolor="#0f172a",
                        alpha=0.85,
                        linewidth=0.6,
                    ),
                    transform=ccrs.PlateCarree(),
                    zorder=7,
                )
    else:
        ax = fig.add_axes([0.08, 0.09, 0.74, 0.75])
        ax.set_xlim(LON_MIN, LON_MAX)
        ax.set_ylim(LAT_MIN, LAT_MAX)
        if finite.any():
            ax.contourf(
                lons_sub,
                lats_sub,
                vals_sub,
                levels=levels,
                cmap=cmap,
                norm=norm,
                extend=extend,
            )
        if below_any:
            ax.contourf(
                lons_sub,
                lats_sub,
                below_mask.astype(float),
                levels=[0.5, 1.5],
                colors=[BELOW_COLOR],
            )
        if not has_data:
            ax.text(0.5, 0.5, empty_txt, transform=ax.transAxes, **empty_kw)

    if below_any:
        ax.legend(
            handles=[
                Patch(facecolor=BELOW_COLOR, edgecolor="#0f172a", label=BELOW_LABEL)
            ],
            loc="lower left",
            fontsize=9,
            framealpha=0.95,
        ).set_zorder(10)

    # Colorbar da ScalarMappable: funziona anche quando non c'e' nessun dato.
    cbar_ax = fig.add_axes([0.84, 0.09, 0.028, 0.75])
    sm = plt.cm.ScalarMappable(norm=norm, cmap=cmap)
    sm.set_array([])
    cbar = fig.colorbar(
        sm, cax=cbar_ax, ticks=levels, spacing="uniform", extend=extend
    )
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
    peak_txt = (
        f"{peak_val:.1f} {unit_str} a ({lat_peak:.2f}°N, {lon_peak:.2f}°E)"
        if np.isfinite(peak_val)
        else ("solo neve fino al suolo" if below_any else "nessun dato attivo")
    )
    header_meta = f"Run: {active_run}"
    if validity_txt:
        header_meta += f"  |  Valida: {validity_txt}"
    header_meta += f"  |  Estremo IT: {peak_txt}"

    fig.text(
        0.50,
        0.892,
        header_meta,
        ha="center",
        va="top",
        fontsize=8.8,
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
        fontsize=9.5,
        color="#475569",
    )

    abs_out = os.path.abspath(out_path)
    plt.savefig(abs_out, dpi=150)
    plt.close(fig)
    print(
        f"Salvata {abs_out} | Run: {active_run} | Valida: {validity_txt} | Estremo IT: {peak_txt}",
        flush=True,
    )


# ------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mappe neve ICON-2I RUC per McSpark Meteo (cm stimati e quota neve mascherata)."
    )
    parser.add_argument(
        "--mode",
        choices=["both", "snow_cm", "snow_level"],
        default="both",
        help="both (default): genera entrambe le mappe in un lancio; snow_cm: solo cm; snow_level: solo quota neve.",
    )
    parser.add_argument(
        "--include-graupel",
        action="store_true",
        help="Include GRAU_GSP nella stima SWE/cm.",
    )
    parser.add_argument(
        "--precip-rate",
        type=float,
        default=0.3,
        help="Soglia oraria (mm/h): la quota neve vale solo negli step con precipitazione >= soglia (default: 0.3).",
    )
    parser.add_argument(
        "--precip-threshold",
        type=float,
        default=3.0,
        help="Soglia minima (mm) di precipitazione totale, sommata sui soli step attivi, per mostrare SNOWLMT (default: 3.0).",
    )
    parser.add_argument(
        "--min-snow-swe",
        type=float,
        default=0.0,
        help="Se > 0, mostra SNOWLMT solo dove il modello produce almeno questa SWE (mm). Attenzione: toglie le zone di transizione dove la quota e' piu' informativa (default: 0).",
    )
    parser.add_argument(
        "--max-level",
        type=float,
        default=2000.0,
        help="Quota (m) oltre la quale SNOWLMT non viene mostrato (di fatto pioggia); la scala colori finisce a questo valore. 0 per disattivare (default: 2200).",
    )
    parser.add_argument(
        "--include-sea",
        action="store_true",
        help="Non maschera il mare su quota_neve.png.",
    )
    parser.add_argument(
        "--peak-label",
        action="store_true",
        help="Mostra etichetta numerica accanto al marker del picco su neve_cm.png.",
    )
    parser.add_argument(
        "--orography",
        default=None,
        help="File GRIB/NetCDF con la quota del terreno (orog/HSURF/z) per filtrare il riepilogo macro-aree.",
    )
    parser.add_argument(
        "--min-elev",
        type=float,
        default=500.0,
        help="Quota minima del terreno (m) per il riepilogo macro-aree, se --orography e' dato (default: 500).",
    )
    parser.add_argument("--run", default=None, help="Forza run YYYYMMDDHH.")
    parser.add_argument("--no-fetch", action="store_true", help="Usa solo cache.")
    parser.add_argument(
        "--out-cm", default="neve_cm.png", help="PNG di output per i cm stimati."
    )
    parser.add_argument(
        "--out-level",
        default="quota_neve.png",
        help="PNG di output per la quota neve.",
    )
    parser.add_argument(
        "--keep-runs", type=int, default=3, help="Run da tenere in cache."
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    need_cm = args.mode in ("both", "snow_cm")
    need_level = args.mode in ("both", "snow_level")

    active_run = None
    fetched: dict[str, str | None] = {}
    for run_id in _candidate_runs(forced_run=args.run):
        got = _prepare_run(run_id, args, need_cm, need_level)
        if got is not None:
            active_run, fetched = run_id, got
            break

    if not active_run:
        raise RuntimeError(
            f"Nessun GRIB disponibile per --mode {args.mode} sul run/cache."
        )
    print(f"Run attivo: {active_run}", flush=True)

    # Lettura (un solo accesso per file) e griglia di riferimento
    das = {
        folder: _read_da(path, folder)
        for folder, path in fetched.items()
        if path
    }
    if not das:
        raise RuntimeError("Nessun GRIB leggibile.")
    lats_sub, lons_sub = _crop_axes(next(iter(das.values())))
    fields = {k: _field_from_da(da, lats_sub, lons_sub) for k, da in das.items()}

    # SWE: incrementi per step di neve (e graupel se richiesto)
    used_snow = [k for k in ("SNOW_GSP", "SNOW_CON", "GRAU_GSP") if k in fields]
    for k in used_snow:
        _warn_if_not_accum(das[k], k)
    if "TOT_PREC" in das:
        _warn_if_not_accum(das["TOT_PREC"], "TOT_PREC")
    swe_inc = (
        _sum_fields([_accum_to_increments(fields[k]) for k in used_snow])
        if used_snow
        else None
    )
    validity_cm = (
        _extract_validity_text(das[used_snow[0]], active_run) if used_snow else ""
    )
    validity_sl = (
        _extract_validity_text(das["SNOWLMT"], active_run)
        if "SNOWLMT" in das
        else ""
    )
    del das  # libera memoria

    italy_mask = get_italy_mask(lats_sub, lons_sub)  # calcolata una volta sola

    if need_cm:
        if swe_inc is None:
            raise RuntimeError("Nessun dato SNOW_GSP/SNOW_CON disponibile.")

        t2m = fields.get("T_2M")
        vals_cm = compute_snow_cm(swe_inc, t2m)
        slr_note = (
            "cm stimati step per step da SWE e T_2M (stima indicativa, non osservazione)"
            if t2m is not None
            else "cm stimati da SWE con fattore 1:1 (stima indicativa, non osservazione)"
        )
        vals_cm = np.where(vals_cm >= 1.5, vals_cm, np.nan)

        _render_map(
            out_path=args.out_cm,
            active_run=active_run,
            lats_sub=lats_sub,
            lons_sub=lons_sub,
            vals_sub=vals_cm,
            levels=[2, 5, 10, 20, 35, 50, 75, 100, 140],
            cmap_name="Blues",
            cbar_label="Stima neve fresca (cm — indicativa)",
            title_sub=f"ICON-2I RUC (2.2 km) — Stima cm neve fresca ({' + '.join(used_snow)})",
            unit_str="cm",
            footer_note=f"Fonte: ICON-2I RUC — {slr_note}",
            find_min=False,
            italy_mask=italy_mask,
            validity_txt=validity_cm,
            edge_contour_level=2.0,
            show_peak_marker=True,
            show_peak_label=args.peak_label,
        )

    if need_level:
        if "SNOWLMT" not in fields:
            print(
                "Avviso: SNOWLMT non disponibile per il run attivo; salto quota_neve.png.",
                flush=True,
            )
        else:
            if "TOT_PREC" in fields:
                precip_inc = _accum_to_increments(fields["TOT_PREC"])
            elif swe_inc is not None:
                print(
                    "Avviso: TOT_PREC non disponibile; uso la neve (SWE) come proxy della precipitazione.",
                    flush=True,
                )
                precip_inc = swe_inc
            else:
                precip_inc = None

            if precip_inc is None:
                print(
                    "Avviso: nessun dato di precipitazione/neve per mascherare SNOWLMT; salto quota_neve.png.",
                    flush=True,
                )
            else:
                vals_level, below = compute_snow_level(
                    fields["SNOWLMT"],
                    precip_inc,
                    rate_thr=args.precip_rate,
                    total_thr=args.precip_threshold,
                    swe_inc=swe_inc,
                    min_swe=args.min_snow_swe,
                )

                if not args.include_sea:
                    land = get_land_mask(lats_sub, lons_sub)
                    vals_level = np.where(land, vals_level, np.nan)
                    below = below & land

                # Quote alte = pioggia: non si mostrano e la scala finisce al tetto.
                levels_used = SNOW_LEVEL_LEVELS
                extend_mode = "both"
                cap_note = ""
                if SNOW_LEVEL_LEVELS[0] < args.max_level < SNOW_LEVEL_LEVELS[-1]:
                    cap = args.max_level
                    cap = int(cap) if float(cap).is_integer() else cap
                    levels_used = [x for x in SNOW_LEVEL_LEVELS if x < cap] + [cap]
                    extend_mode = "min"
                    with np.errstate(invalid="ignore"):
                        vals_level = np.where(
                            vals_level <= cap, vals_level, np.nan
                        )
                    cap_note = f", quote > {cap} m non mostrate"

                base_mask = italy_mask.copy()
                elev_note = ""
                if args.orography:
                    elev = _load_orography(args.orography, lats_sub, lons_sub)
                    if elev is not None:
                        base_mask &= elev >= args.min_elev
                        elev_note = f", terreno >= {args.min_elev:.0f} m"
                if not elev_note and args.min_snow_swe <= 0.0:
                    print(
                        "Nota: nessun filtro di quota nel riepilogo (usa --orography oppure --min-snow-swe per escludere le zone senza neve).",
                        flush=True,
                    )
                what = (
                    f"punti con neve, SWE >= {args.min_snow_swe:.1f} mm"
                    if args.min_snow_swe > 0.0
                    else "punti con precipitazione"
                )
                _print_macro_summary(
                    lats_sub,
                    lons_sub,
                    vals_level,
                    base_mask,
                    elev_note,
                    what,
                    below=below,
                )

                sl_cmap, sl_norm = build_snow_level_cmap(
                    levels_used, extend=extend_mode
                )
                mask_desc = (
                    f"precip >= {args.precip_rate:.1f} mm/h "
                    f"(totale step attivi >= {args.precip_threshold:.1f} mm)"
                )
                if args.min_snow_swe > 0.0:
                    mask_desc += f" & SWE >= {args.min_snow_swe:.1f} mm"
                mask_desc += cap_note

                _render_map(
                    out_path=args.out_level,
                    active_run=active_run,
                    lats_sub=lats_sub,
                    lons_sub=lons_sub,
                    vals_sub=vals_level,
                    levels=levels_used,
                    cmap_name="viridis_r",
                    cbar_label="Quota neve minima (m slm)",
                    title_sub="ICON-2I RUC (2.2 km) — Quota neve negli step con precipitazione (SNOWLMT)",
                    unit_str="m",
                    footer_note=f"Fonte: ICON-2I RUC — Terraferma con {mask_desc}",
                    find_min=True,
                    italy_mask=italy_mask,
                    validity_txt=validity_sl,
                    custom_cmap_norm=(sl_cmap, sl_norm),
                    show_peak_marker=False,
                    below_mask=below,
                    extend=extend_mode,
                )

    protected = {active_run} if re.fullmatch(r"20\d{8}", active_run) else set()
    cleanup_cache_retention(
        cache_dir=CACHE_DIR,
        keep_runs=args.keep_runs,
        protected_runs=protected,
    )


if __name__ == "__main__":
    main()