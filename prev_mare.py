import argparse
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import contextily as ctx
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
import requests
from matplotlib.cm import ScalarMappable
from matplotlib.lines import Line2D
from pyproj import Transformer

DEFAULT_OUT_DIR = Path(".")
OPEN_METEO_MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"

BOUNDS = [0.0, 0.5, 1.0, 1.5, 2.5, 3.5, 5.0]
PALETTE = ["#2c7bb6", "#00a6ca", "#7fcdbb", "#fed976", "#fd8d3c", "#bd0026"]
LABELS = ["<0.5", "0.5–1", "1–1.5", "1.5–2.5", "2.5–3.5", ">3.5 m"]

# Lunghezza fissa delle frecce (metri in EPSG:3857): l'altezza dell'onda è già nel colore
ARROW_LEN = 34000.0

DEFAULT_MARINE_COORDS = [
    (44.1, 9.5), (43.5, 10.0), (42.5, 10.5), (41.5, 12.0), (40.5, 14.0),
    (40.0, 17.5), (39.5, 18.8), (38.5, 15.5), (37.5, 14.5), (37.0, 12.5),
    (40.5, 9.8), (42.8, 13.8), (44.5, 13.0), (45.3, 13.2),
]


def find_grid_file(out_dir: Path, explicit_json: str | None) -> Path | None:
    if explicit_json:
        p = Path(explicit_json)
        return p if p.exists() else None
    files = list(out_dir.glob("marine_24h_*.json"))
    if not files:
        files = list(Path(".").glob("marine_24h_*.json"))
    if not files:
        return None
    return max(files, key=lambda f: f.stat().st_mtime)


def extract_coords_from_json(grid_file: Path | None) -> list[tuple[float, float]]:
    if not grid_file or not grid_file.exists():
        return DEFAULT_MARINE_COORDS
    payload = json.loads(grid_file.read_text(encoding="utf-8"))
    records = payload if isinstance(payload, list) else [payload]
    coords: list[tuple[float, float]] = []
    for item in records:
        if "latitude" in item and "longitude" in item:
            coords.append((float(item["latitude"]), float(item["longitude"])))
    return coords or DEFAULT_MARINE_COORDS


def fetch_latest_marine_json(
    out_dir: Path,
    grid_file: Path | None = None,
    forecast_days: int = 2,
    chunk_size: int = 50,
) -> Path:
    coords = extract_coords_from_json(grid_file)
    all_records: list[dict] = []

    for i in range(0, len(coords), chunk_size):
        chunk = coords[i:i + chunk_size]
        params = {
            "latitude": ",".join(f"{lat:.4f}" for lat, _ in chunk),
            "longitude": ",".join(f"{lon:.4f}" for _, lon in chunk),
            "hourly": "wave_height,wave_direction",
            "forecast_days": forecast_days,
            "timezone": "GMT",
        }
        resp = requests.get(OPEN_METEO_MARINE_URL, params=params, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            all_records.extend(data)
        elif isinstance(data, dict):
            all_records.append(data)

    if not all_records:
        raise RuntimeError("Open-Meteo Marine non ha restituito record validi.")

    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / "marine_24h_latest.json"
    out_json.write_text(json.dumps(all_records), encoding="utf-8")
    return out_json


def resolve_json_file(out_dir: Path, explicit_json: str | None) -> Path:
    if explicit_json:
        p = Path(explicit_json)
        if not p.exists():
            raise FileNotFoundError(f"File JSON non trovato: {p}")
        return p
    files = list(out_dir.glob("marine_24h_*.json"))
    if not files:
        raise FileNotFoundError(f"Nessun file marine_24h_*.json trovato in {out_dir}")
    return max(files, key=lambda f: f.stat().st_mtime)


def parse_time(value: str) -> datetime | None:
    """Open-Meteo restituisce orari ISO senza fuso: con timezone=GMT sono UTC."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_peak_rows(records: list[dict], start: datetime | None, hours: int) -> list[dict]:
    """Picco di Hs per ogni punto nella finestra [start, start + hours)."""
    end = start + timedelta(hours=hours) if start else None
    rows = []
    for item in records:
        hourly = item.get("hourly", {})
        hs_list = hourly.get("wave_height", [])
        dir_list = hourly.get("wave_direction", [])
        times = hourly.get("time", [])
        if not hs_list:
            continue

        best_idx = None
        best_hs = -1.0
        for i, val in enumerate(hs_list):
            if val is None:
                continue
            if start is None:
                if i >= max(1, hours):
                    break
            else:
                t = parse_time(times[i]) if i < len(times) else None
                if t is None or t < start or t >= end:
                    continue
            fval = float(val)
            if not math.isnan(fval) and fval > best_hs:
                best_hs = fval
                best_idx = i

        if best_idx is None:
            continue

        dir_val = dir_list[best_idx] if best_idx < len(dir_list) else None
        rows.append({
            "lat": float(item["latitude"]),
            "lon": float(item["longitude"]),
            "time": times[best_idx] if best_idx < len(times) else "",
            "hs": best_hs,
            "dir_deg": None if dir_val is None else float(dir_val),
        })
    return rows


def render_map(json_file: Path, out_dir: Path, hours: int, dpi: int, use_time_filter: bool) -> Path:
    payload = json.loads(json_file.read_text(encoding="utf-8"))
    records = payload if isinstance(payload, list) else [payload]

    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now_utc if use_time_filter else None
    rows = extract_peak_rows(records, start=start, hours=hours)
    if not rows:
        raise RuntimeError(
            "Nessun punto valido nella finestra richiesta: il JSON potrebbe essere vecchio. "
            "Riscarica i dati oppure usa --no-time-filter."
        )

    cmap = mcolors.ListedColormap(PALETTE)
    norm = mcolors.BoundaryNorm(BOUNDS, cmap.N)

    transformer = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    ax_x, ax_y, ax_hs, ax_u, ax_v = [], [], [], [], []
    no_x, no_y, no_hs = [], [], []

    for r in rows:
        x, y = transformer.transform(r["lon"], r["lat"])
        if r["dir_deg"] is None:
            no_x.append(x)
            no_y.append(y)
            no_hs.append(r["hs"])
            continue
        prop_rad = math.radians((r["dir_deg"] + 180.0) % 360.0)
        ax_x.append(x)
        ax_y.append(y)
        ax_hs.append(r["hs"])
        ax_u.append(math.sin(prop_rad) * ARROW_LEN)
        ax_v.append(math.cos(prop_rad) * ARROW_LEN)

    xmin, ymin = transformer.transform(6.5, 35.5)
    xmax, ymax = transformer.transform(20.0, 45.8)

    fig, ax = plt.subplots(figsize=(12, 10), dpi=dpi)
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)

    try:
        ctx.add_basemap(ax, source=ctx.providers.Esri.OceanBasemap, attribution=False)
    except Exception:
        ctx.add_basemap(ax, source=ctx.providers.OpenStreetMap.Mapnik, attribution=False)

    if ax_x:
        ax.quiver(
            ax_x, ax_y, ax_u, ax_v, ax_hs,
            cmap=cmap, norm=norm,
            angles="xy", scale_units="xy", scale=1.0,
            width=0.0034, headwidth=3.2, headlength=4.8, headaxislength=4.0,
            edgecolors="#0f172a", linewidths=0.4,
            pivot="middle", zorder=4,
        )
    if no_x:
        ax.scatter(
            no_x, no_y, c=no_hs, cmap=cmap, norm=norm,
            s=38, edgecolors="#0f172a", linewidths=0.5, zorder=4,
        )

    centers = [0.5 * (BOUNDS[i] + BOUNDS[i + 1]) for i in range(len(LABELS))]
    sm = ScalarMappable(norm=norm, cmap=cmap)
    cbar = fig.colorbar(sm, ax=ax, boundaries=BOUNDS, ticks=centers, fraction=0.036, pad=0.02)
    cbar.set_ticklabels(LABELS)
    cbar.set_label(f"Altezza significativa massima nelle {hours} h (m)", fontsize=10, fontweight="bold")

    legend_handles = [
        Line2D([0], [0], marker=">", color="none",
               markerfacecolor="#0f172a", markeredgecolor="#0f172a", markersize=8,
               label="Freccia = verso di propagazione dell'onda"),
    ]
    if no_x:
        legend_handles.append(
            Line2D([0], [0], marker="o", color="none",
                   markerfacecolor="#ffffff", markeredgecolor="#0f172a", markersize=7,
                   label="Cerchio = direzione non disponibile")
        )
    ax.legend(handles=legend_handles, loc="lower left", frameon=True,
              facecolor="white", framealpha=0.92, fontsize=9)

    ax.set_axis_off()
    if start:
        end = start + timedelta(hours=hours)
        window = f"dalle {start:%H:%M} UTC del {start:%d/%m} alle {end:%H:%M} UTC del {end:%d/%m/%Y}"
    else:
        window = f"prime {hours} ore del file"
    ax.set_title(
        f"Mari italiani — Moto ondoso\nPicco {window}\nDati: Open-Meteo Marine",
        fontsize=12.5, fontweight="bold", pad=12,
    )

    # Intestazione e logo, come nelle altre mappe McSpark
    ax.annotate(
        "McSpark Meteo", xy=(0.5, 1.0), xytext=(0, 70),
        xycoords="axes fraction", textcoords="offset points",
        ha="center", va="bottom", fontsize=16, fontweight="bold", color="#0f172a",
    )
    logo_path = Path(__file__).resolve().parent / "logo.jpg"
    if logo_path.exists():
        fig.canvas.draw()  # serve per conoscere la posizione finale della mappa
        logo = plt.imread(str(logo_path))
        alto = 0.095
        largo = alto * fig.get_figheight() / fig.get_figwidth() * logo.shape[1] / logo.shape[0]
        sopra = ax.get_position().y1
        destra = cbar.ax.get_position().x1 + 0.04
        logo_ax = fig.add_axes([destra - largo, sopra + 0.015, largo, alto])
        logo_ax.imshow(logo)
        logo_ax.axis("off")
    else:
        print("ATTENZIONE: logo.jpg non trovato")

    out_dir.mkdir(parents=True, exist_ok=True)
    out_png = out_dir / f"{json_file.stem}_mappa_{hours}h.png"
    plt.savefig(out_png, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return out_png


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Genera PNG moto ondoso mari italiani.")
    parser.add_argument("--json", dest="json_path", default=None, help="JSON griglia o locale (con --no-fetch)")
    parser.add_argument("--out", dest="out_dir", default=str(DEFAULT_OUT_DIR), help="Cartella di output")
    parser.add_argument("--hours", type=int, default=24, help="Finestra oraria da considerare (default: 24)")
    parser.add_argument("--dpi", type=int, default=200, help="Risoluzione PNG (default: 200)")
    parser.add_argument("--no-fetch", action="store_true", help="Non scarica da Open-Meteo; usa il JSON locale")
    parser.add_argument("--no-time-filter", action="store_true",
                        help="Usa le prime N ore del file invece delle prossime N ore da adesso (UTC)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    out_dir = Path(args.out_dir)
    if args.no_fetch:
        json_file = resolve_json_file(out_dir, args.json_path)
    else:
        grid_file = find_grid_file(out_dir, args.json_path)
        json_file = fetch_latest_marine_json(out_dir, grid_file=grid_file, forecast_days=2)

    output_path = render_map(
        json_file=json_file,
        out_dir=out_dir,
        hours=args.hours,
        dpi=args.dpi,
        use_time_filter=not args.no_time_filter,
    )
    print(f"Salvato PNG: {output_path}")
