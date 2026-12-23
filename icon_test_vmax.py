import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import shutil
from urllib.error import HTTPError, URLError
import urllib.request

from matplotlib.colors import BoundaryNorm, ListedColormap
import matplotlib.pyplot as plt
from matplotlib.ticker import FixedLocator
import numpy as np
import xarray as xr

try:
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    import cartopy.io.shapereader as shpreader
    from cartopy.mpl.ticker import LatitudeFormatter, LongitudeFormatter
    from shapely import contains_xy as shapely_contains_xy
    from shapely.geometry import Point
    from shapely.prepared import prep

    HAS_CARTOPY = True
except ImportError:
    HAS_CARTOPY = False

METEOHUB_BASE = "https://meteohub.agenziaitaliameteo.it/nwp/ICON_2I_RUC/"
VARS = {
    "vmax": ("VMAX_10M", "vmax_10.grib"),
    "u": ("U_10M", "u_10m.grib"),
    "v": ("V_10M", "v_10m.grib"),
}
CACHE_DIR = "grib_cache"
RUN_DIR_RE = re.compile(r'href=["\']?(20\d{8})/?["\']?')
ELEVATION_API = "https://api.open-meteo.com/v1/elevation"


def get_italy_mask(lats_1d: np.ndarray, lons_1d: np.ndarray) -> np.ndarray:
    """Restituisce una maschera booleana 2D (lat, lon) True solo dentro i confini italiani."""
    lon2d, lat2d = np.meshgrid(lons_1d, lats_1d)
    mask = np.zeros(lat2d.shape, dtype=bool)

    if not HAS_CARTOPY:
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
            geom = rec.geometry
            try:
                mask |= shapely_contains_xy(geom, lon2d, lat2d)
            except Exception:
                prepared = prep(geom)
                for i in range(lat2d.shape[0]):
                    for j in range(lat2d.shape[1]):
                        if prepared.contains(Point(lon2d[i, j], lat2d[i, j])):
                            mask[i, j] = True

    return mask


def deg_to_cardinal(deg: float) -> str:
    """Converte gradi meteorologici (provenienza) nel punto cardinale."""
    dirs = [
        "N",
        "NNE",
        "NE",
        "ENE",
        "E",
        "ESE",
        "SE",
        "SSE",
        "S",
        "SSO",
        "SO",
        "OSO",
        "O",
        "ONO",
        "NO",
        "NNO",
    ]
    return dirs[int((deg + 11.25) // 22.5) % 16]


def pick_wind_var(ds: xr.Dataset, candidates: tuple[str, ...]) -> str:
    """Individua il nome della variabile u/v nel dataset GRIB."""
    for name in candidates:
        if name in ds.data_vars:
            return name
    return list(ds.data_vars)[0]


def _http_get_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "McSparkMeteo/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _url_exists(url: str, timeout: int = 12) -> bool:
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
        except URLError:
            return False
    return False


def get_elevation(lat: float, lon: float) -> float:
    """Quota (m) di un punto tramite l'API gratuita di Open-Meteo; NaN se non disponibile."""
    try:
        url = f"{ELEVATION_API}?latitude={lat:.4f}&longitude={lon:.4f}"
        return float(json.loads(_http_get_text(url))["elevation"][0])
    except Exception:
        return float("nan")


def pick_percentile_cell(vals2d: np.ndarray, percentile: float):
    """Cella il cui valore e' il piu vicino al percentile richiesto.

    Restituisce (iy, ix, valore_percentile). Con percentile >= 100 coincide
    con il massimo assoluto.
    """
    finite = np.isfinite(vals2d)
    p_val = float(np.percentile(vals2d[finite], percentile))
    dist = np.where(finite, np.abs(vals2d - p_val), np.inf)
    iy, ix = np.unravel_index(int(np.argmin(dist)), dist.shape)
    return int(iy), int(ix), p_val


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
    """Apre un GRIB con cfgrib ripulendo eventuali indici incompatibili."""
    _cleanup_cfgrib_indexes(path)
    try:
        return xr.open_dataset(
            path,
            engine="cfgrib",
            backend_kwargs={"indexpath": ""},
        )
    except Exception:
        return xr.open_dataset(path, engine="cfgrib")


def cleanup_cache_retention(
    cache_dir: str = CACHE_DIR,
    keep_runs: int = 3,
    protected_runs: set[str] | None = None,
) -> None:
    """Elimina le cartelle run piu vecchie in cache mantenendo gli ultimi keep_runs."""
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
            print(f"Cache: rimosso run scaduto {old_run}")
        except OSError as exc:
            print(f"Avviso: impossibile rimuovere {old_path} ({exc})")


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


def _build_run_urls(run_id: str) -> dict[str, str]:
    return {
        key: (
            f"{METEOHUB_BASE}{run_id}/{folder}/"
            f"ICON_2I_RUC_{run_id}_heightAboveGround-10.grib"
        )
        for key, (folder, _) in VARS.items()
    }


def resolve_wind_gribs(
    auto_fetch: bool = True, forced_run: str | None = None
) -> tuple[str, str, str, str]:
    """Restituisce (vmax_path, u_path, v_path, run_label) con fallback locale."""
    if auto_fetch:
        for run_id in _candidate_runs(forced_run=forced_run):
            urls = _build_run_urls(run_id)
            if not all(_url_exists(u) for u in urls.values()):
                continue

            paths: dict[str, str] = {}
            try:
                for key, (folder, _) in VARS.items():
                    url = urls[key]
                    fname = os.path.basename(url)
                    out_path = os.path.join(CACHE_DIR, run_id, folder, fname)
                    if (
                        not os.path.exists(out_path)
                        or os.path.getsize(out_path) == 0
                    ):
                        print(f"Scarico {folder}: {url}")
                        _download_file(url, out_path)
                    paths[key] = out_path
                return paths["vmax"], paths["u"], paths["v"], run_id
            except Exception as exc:
                print(
                    f"Avviso: download incompleto per run {run_id} ({exc}), provo il precedente."
                )

        print(
            "Avviso: nessun run completo trovato su MeteoHub, uso fallback locale."
        )

    return (
        VARS["vmax"][1],
        VARS["u"][1],
        VARS["v"][1],
        "locale",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Genera mappa raffiche ICON-2I RUC con frecce direzionali."
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="Usa solo i file GRIB locali senza interrogare MeteoHub.",
    )
    parser.add_argument(
        "--run",
        default=None,
        help="Forza uno specifico run YYYYMMDDHH (es. 2026121718).",
    )
    parser.add_argument(
        "--out",
        default="test_vmax_10m_styled.png",
        help="Percorso PNG di output.",
    )
    parser.add_argument(
        "--keep-runs",
        type=int,
        default=3,
        help="Numero di run recenti da mantenere in grib_cache (default: 3).",
    )
    parser.add_argument(
        "--percentile",
        type=float,
        default=99.9,
        help="Percentile delle raffiche (su celle italiane) usato come picco (default: 99.9; 100 = massimo assoluto).",
    )
    parser.add_argument(
        "--no-diag",
        action="store_true",
        help="Disattiva la diagnostica del picco (quota, step, percentili).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    grib_file, u_file, v_file, active_run = resolve_wind_gribs(
        auto_fetch=not args.no_fetch,
        forced_run=args.run,
    )
    print(f"Run attivo: {active_run}")

    # Soglie per raffiche di vento (km/h) con colormap turbo
    levels = [25, 35, 45, 55, 70, 85, 100, 120, 140]
    cmap_name = "turbo"

    ds = open_grib_clean(grib_file)
    vmax_var = pick_wind_var(ds, ("fg10", "gust", "i10fg"))
    da = ds[vmax_var] * 3.6  # m/s -> km/h

    # Massimo delle raffiche sull'intero arco temporale del run e relativo step
    mappa_kmh = da.max(dim="step")
    step_max_da = da.argmax(dim="step")

    lats = mappa_kmh["latitude"].values
    lons = mappa_kmh["longitude"].values
    vals = mappa_kmh.values

    # Ritaglio sull'area italiana
    lat_min, lat_max = 36.0, 47.8
    lon_min, lon_max = 6.0, 19.0

    lat_mask = (lats >= lat_min) & (lats <= lat_max)
    lon_mask = (lons >= lon_min) & (lons <= lon_max)

    lats_sub = lats[lat_mask]
    lons_sub = lons[lon_mask]
    vals_sub = vals[np.ix_(lat_mask, lon_mask)]
    step_idx_sub = step_max_da.values[np.ix_(lat_mask, lon_mask)]

    # Individuazione del picco esclusivamente dentro i confini italiani
    italy_mask = get_italy_mask(lats_sub, lons_sub)
    if np.any(italy_mask) and np.any(np.isfinite(vals_sub[italy_mask])):
        vals_italy_only = np.where(italy_mask, vals_sub, np.nan)
        idx_flat = int(np.nanargmax(vals_italy_only))
        iy, ix = np.unravel_index(idx_flat, vals_italy_only.shape)
        lat_peak = float(lats_sub[iy])
        lon_peak = float(lons_sub[ix])
        max_italia = float(vals_italy_only[iy, ix])
        has_peak = True
    else:
        vals_italy_only = vals_sub
        idx_flat = int(np.nanargmax(vals_sub))
        iy, ix = np.unravel_index(idx_flat, vals_sub.shape)
        lat_peak = float(lats_sub[iy])
        lon_peak = float(lons_sub[ix])
        max_italia = float(vals_sub[iy, ix])
        has_peak = False

    # Il "picco" mostrato e' un percentile alto delle raffiche italiane (default
    # 99.9) e non il massimo assoluto: evita che una singola cella di cresta,
    # dove la raffica parametrizzata e' sovrastimata, domini titolo ed etichetta.
    # Il marker cade sulla cella il cui valore e' piu vicino al percentile.
    quota_peak = float("nan")
    picco_assoluto = (max_italia, lat_peak, lon_peak)
    if args.percentile < 100.0 and np.any(np.isfinite(vals_italy_only)):
        iy, ix, p_val = pick_percentile_cell(vals_italy_only, args.percentile)
        lat_peak = float(lats_sub[iy])
        lon_peak = float(lons_sub[ix])
        max_italia = float(vals_italy_only[iy, ix])
        print(
            f"Picco al {args.percentile:g}° percentile: {max_italia:.1f} km/h "
            f"(massimo assoluto: {picco_assoluto[0]:.1f} km/h)"
        )

    # Caricamento opzionale di u_10m e v_10m per le frecce direzionali
    u_at_peak = None
    v_at_peak = None
    peak_dir_str = ""
    has_wind_vectors = False
    u_p = float("nan")
    v_p = float("nan")

    if os.path.exists(u_file) and os.path.exists(v_file):
        ds_u = open_grib_clean(u_file)
        ds_v = open_grib_clean(v_file)

        u_var = pick_wind_var(ds_u, ("u10", "10u", "u", "U_10M"))
        v_var = pick_wind_var(ds_v, ("v10", "10v", "v", "V_10M"))

        u_sub = (
            ds_u[u_var]
            .sel(latitude=lats_sub, longitude=lons_sub, method="nearest")
            .values
        )
        v_sub = (
            ds_v[v_var]
            .sel(latitude=lats_sub, longitude=lons_sub, method="nearest")
            .values
        )

        # Allineamento allo step esatto del picco massimo per ogni cella
        n_steps_uv = min(u_sub.shape[0], v_sub.shape[0])
        step_idx_clipped = np.clip(step_idx_sub, 0, max(0, n_steps_uv - 1))
        y_grid, x_grid = np.indices(step_idx_clipped.shape)
        u_at_peak = u_sub[step_idx_clipped, y_grid, x_grid]
        v_at_peak = v_sub[step_idx_clipped, y_grid, x_grid]
        has_wind_vectors = True

        # Direzione da cui proviene il vento nel punto del picco IT
        u_p = float(u_at_peak[iy, ix])
        v_p = float(v_at_peak[iy, ix])
        if np.isfinite(u_p) and np.isfinite(v_p):
            wind_from_deg = (180.0 + np.degrees(np.arctan2(u_p, v_p))) % 360.0
            wind_card = deg_to_cardinal(wind_from_deg)
            peak_dir_str = f" ({wind_card} · {wind_from_deg:.0f}°)"
    else:
        print(
            f"Avviso: {u_file} o {v_file} non trovati; mappa generata senza frecce direzionali."
        )

    # ------------------------------------------------------------------
    # Diagnostica del picco: serve a capire se il massimo e' reale oppure
    # un artefatto di cresta / outlier isolato
    # ------------------------------------------------------------------
    if not args.no_diag:
        if not np.isfinite(quota_peak):
            quota_peak = get_elevation(lat_peak, lon_peak)

        step_peak = int(step_idx_sub[iy, ix])
        ora_peak = "n/d"
        if "valid_time" in ds.coords:
            vt_all = np.atleast_1d(ds["valid_time"].values)
            if vt_all.ndim == 1 and 0 <= step_peak < vt_all.size:
                ora_peak = (
                    np.datetime_as_string(vt_all[step_peak], unit="h").replace(
                        "T", " "
                    )
                    + " UTC"
                )

        vento_medio = (
            float(np.hypot(u_p, v_p)) * 3.6
            if np.isfinite(u_p) and np.isfinite(v_p)
            else float("nan")
        )
        fattore = (
            max_italia / vento_medio
            if np.isfinite(vento_medio) and vento_medio > 0
            else float("nan")
        )

        validi = vals_italy_only[np.isfinite(vals_italy_only)]
        print(
            f"[DIAG] Picco a {lat_peak:.3f}N {lon_peak:.3f}E, "
            f"quota ~{quota_peak:.0f} m, step {step_peak}, valido {ora_peak}"
        )
        print(
            f"[DIAG] Massimo assoluto: {picco_assoluto[0]:.0f} km/h "
            f"a {picco_assoluto[1]:.3f}N {picco_assoluto[2]:.3f}E"
        )
        print(
            f"[DIAG] Vento medio 10m allo stesso step: {vento_medio:.0f} km/h, "
            f"fattore di raffica {fattore:.1f}"
        )
        if validi.size:
            print(
                f"[DIAG] Percentili Italia: 99% = {np.percentile(validi, 99):.0f}, "
                f"99.9% = {np.percentile(validi, 99.9):.0f}, "
                f"max = {validi.max():.0f} km/h"
            )
            print(
                f"[DIAG] Prime 10 celle (km/h): "
                f"{np.sort(validi)[-10:][::-1].round(0)}"
            )

    # Informazioni temporali dal dataset
    run_vals = np.atleast_1d(ds["time"].values)
    run_dt = np.datetime_as_string(run_vals[0], unit="h")
    run_str = run_dt.replace("T", " ") + " UTC"

    if "valid_time" in ds.coords:
        vt = np.atleast_1d(ds["valid_time"].values)
        start_str = (
            np.datetime_as_string(np.min(vt), unit="h").replace("T", " ")
            + " UTC"
        )
        end_str = (
            np.datetime_as_string(np.max(vt), unit="h").replace("T", " ")
            + " UTC"
        )
        valid_line = f"Validita: {start_str} -> {end_str}"
    else:
        valid_line = f"Passi temporali: {len(ds.step)} step"

    # Con extend="both" servono (len(levels) - 1) + 2 colori
    n_bins = (len(levels) - 1) + 2
    base_cmap = plt.get_cmap(cmap_name)
    colors = base_cmap(np.linspace(0.08, 0.96, n_bins))
    cmap = ListedColormap(colors)
    norm = BoundaryNorm(levels, ncolors=n_bins, extend="both")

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

        cf = ax.contourf(
            lons_sub,
            lats_sub,
            vals_sub,
            levels=levels,
            cmap=cmap,
            norm=norm,
            extend="both",
            transform=ccrs.PlateCarree(),
            zorder=1,
        )

        # Frecce direzionali sfoltite per una lettura piu ariosa
        if u_at_peak is not None and v_at_peak is not None:
            stride = 22
            ax.quiver(
                lons_sub[::stride],
                lats_sub[::stride],
                u_at_peak[::stride, ::stride],
                v_at_peak[::stride, ::stride],
                color="#0f172a",
                scale=380,
                width=0.0022,
                headwidth=3.2,
                headlength=4.0,
                alpha=0.72,
                transform=ccrs.PlateCarree(),
                zorder=5,
            )

        ax.add_feature(
            cfeature.COASTLINE.with_scale("10m"),
            linewidth=1.8,
            edgecolor="#ffffff",
            alpha=0.85,
            zorder=2,
        )
        ax.add_feature(
            cfeature.COASTLINE.with_scale("10m"),
            linewidth=0.85,
            edgecolor="#111827",
            zorder=3,
        )
        ax.add_feature(
            cfeature.BORDERS.with_scale("10m"),
            linewidth=0.8,
            linestyle="--",
            edgecolor="#111827",
            alpha=0.85,
            zorder=3,
        )
        try:
            ax.add_feature(
                cfeature.NaturalEarthFeature(
                    "cultural",
                    "admin_1_states_provinces_lines",
                    "10m",
                    facecolor="none",
                ),
                linewidth=0.45,
                edgecolor="#cbd5e1",
                alpha=0.75,
                zorder=2,
            )
        except Exception:
            pass

        gl = ax.gridlines(
            draw_labels=True,
            linewidth=0.5,
            color="#334155",
            alpha=0.4,
            linestyle=":",
            zorder=4,
        )
        gl.top_labels = False
        gl.right_labels = False
        gl.xlocator = FixedLocator([6, 9, 12, 15, 18])
        gl.ylocator = FixedLocator([36, 39, 42, 45, 48])
        gl.xformatter = LongitudeFormatter()
        gl.yformatter = LatitudeFormatter()
        gl.xlabel_style = {"size": 9, "color": "#1e293b"}
        gl.ylabel_style = {"size": 9, "color": "#1e293b"}

        ax.scatter(
            lon_peak,
            lat_peak,
            s=75,
            marker="o",
            facecolor="#ffffff",
            edgecolor="#0f172a",
            linewidth=1.8,
            transform=ccrs.PlateCarree(),
            zorder=6,
        )

        dx = -2.4 if lon_peak > 15.2 else 0.45
        dy = -0.8 if lat_peak > 46.5 else 0.35
        label_prefix = "Picco IT" if has_peak else "Picco area"

        ax.annotate(
            f"{label_prefix}: {max_italia:.1f} km/h{peak_dir_str}",
            xy=(lon_peak, lat_peak),
            xytext=(lon_peak + dx, lat_peak + dy),
            xycoords=ccrs.PlateCarree()._as_mpl_transform(ax),
            textcoords=ccrs.PlateCarree()._as_mpl_transform(ax),
            fontsize=8.8,
            fontweight="bold",
            color="#0f172a",
            ha="left",
            va="bottom",
            bbox=dict(
                boxstyle="round,pad=0.28",
                facecolor="white",
                edgecolor="#0f172a",
                linewidth=0.9,
                alpha=0.94,
            ),
            arrowprops=dict(
                arrowstyle="-",
                color="#0f172a",
                lw=1.1,
                shrinkA=0,
                shrinkB=4,
            ),
            zorder=7,
        )
    else:
        ax = fig.add_axes([0.08, 0.09, 0.74, 0.75])
        cf = ax.contourf(
            lons_sub,
            lats_sub,
            vals_sub,
            levels=levels,
            cmap=cmap,
            norm=norm,
            extend="both",
        )
        ax.grid(True, linestyle=":", alpha=0.5)
        ax.set_xlabel("Longitudine")
        ax.set_ylabel("Latitudine")

    cbar_ax = fig.add_axes([0.84, 0.09, 0.028, 0.75])
    cbar = plt.colorbar(cf, cax=cbar_ax, ticks=levels, spacing="uniform")
    cbar.set_label(
        "Raffiche massime a 10m (km/h)", fontsize=10, fontweight="bold"
    )
    cbar.ax.tick_params(labelsize=9)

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
        "ICON-2I RUC (2.2 km) — Raffiche massime a 10m (Max run)",
        ha="center",
        va="top",
        fontsize=11.5,
        fontweight="bold",
        color="#1e293b",
    )
    fig.text(
        0.50,
        0.892,
        f"Run: {run_str}  |  {valid_line}\nPicco Italia: {max_italia:.1f} km/h{peak_dir_str}",
        ha="center",
        va="top",
        fontsize=14,
        fontweight="bold",
        color="#0F0F0F",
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
        logo_left = 0.965 - logo_w
        logo_bottom = 0.975 - logo_h
        logo_ax = fig.add_axes([logo_left, logo_bottom, logo_w, logo_h])
        logo_ax.imshow(logo_img)
        logo_ax.axis("off")

    footer_note = "Fonte: ICON-2I RUC — Elaborazione locale McSpark Meteo"
    if has_wind_vectors:
        footer_note += (
            "  |  Frecce: vento allo step del picco locale (non sincrono)"
        )

    fig.text(
        0.08,
        0.022,
        footer_note,
        ha="left",
        va="bottom",
        fontsize=10.8,
        color="#000000",
    )

    plt.savefig(args.out, dpi=150)

    if max_italia >= 180.0:
        print(
            f"Attenzione: picco estremo ({max_italia:.1f} km/h) su griglia ICON-2I RUC — verificare orografia/step prima della pubblicazione."
        )

    print(
        f"Salvata {args.out} | Run: {active_run} | Picco Italia: {max_italia:.1f} km/h{peak_dir_str} a ({lat_peak:.2f}°N, {lon_peak:.2f}°E)"
    )

    protected = {active_run} if re.fullmatch(r"20\d{8}", active_run) else set()
    cleanup_cache_retention(
        cache_dir=CACHE_DIR,
        keep_runs=args.keep_runs,
        protected_runs=protected,
    )


if __name__ == "__main__":
    main()
