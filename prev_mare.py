import argparse
import json
import requests
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import contextily as ctx
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
from matplotlib.cm import ScalarMappable
from matplotlib.lines import Line2D
from pyproj import Transformer

DEFAULT_OUT_DIR = Path(".")

BOUNDS = [0.0, 0.5, 1.0, 1.5, 2.5, 3.5, 5.0]
PALETTE = ["#2c7bb6", "#00a6ca", "#7fcdbb", "#fed976", "#fd8d3c", "#bd0026"]
LABELS = ["<0.5", "0.5–1", "1–1.5", "1.5–2.5", "2.5–3.5", ">3.5 m"]

# Lunghezza fissa delle frecce (metri in EPSG:3857): l'altezza dell'onda è già nel colore
ARROW_LEN = 34000.0


def resolve_json_file(out_dir: Path, explicit_json: str | None) -> Path:
    if explicit_json:
        p = Path(explicit_json)
        if not p.exists():
            raise FileNotFoundError(f"File JSON non trovato: {p}")
        return p
    files = list(out_dir.glob("marine_24h_*.json"))
    if not files:
        raise FileNotFoundError(f"Nessun file marine_24h_*.json trovato in {out_dir}")
    # Il più recente per data di modifica, non per nome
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
    """Picco di Hs per ogni punto nella finestra [start, start + hours).

    Se start è None non si filtra per orario e si usano le prime `hours` voci.
    Se la direzione manca, il punto viene tenuto con dir_deg=None (niente freccia).
    """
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
    ax_x, ax_y, ax_hs, ax_u, ax_v = [], [], [], [], []   # punti con freccia
    no_x, no_y, no_hs = [], [], []                        # punti senza direzione

    for r in rows:
        x, y = transformer.transform(r["lon"], r["lat"])
        if r["dir_deg"] is None:
            no_x.append(x)
            no_y.append(y)
            no_hs.append(r["hs"])
            continue
        # Direzione meteorologica (da dove proviene) -> verso di propagazione (+180°)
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
        # Altezza valida ma direzione assente: cerchio colorato senza freccia
        ax.scatter(
            no_x, no_y, c=no_hs, cmap=cmap, norm=norm,
            s=38, edgecolors="#0f172a", linewidths=0.5, zorder=4,
        )

    # Colorbar discreta con tacche centrate su ciascuna fascia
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
        f"Mari italiani — Moto ondoso, picco {window}\nDati: Open-Meteo Marine",
        fontsize=12.5, fontweight="bold", pad=12,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    out_png = out_dir / f"{json_file.stem}_mappa_{hours}h.png"
    plt.savefig(out_png, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return out_png


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Genera PNG moto ondoso mari italiani.")
    parser.add_argument("--json", dest="json_path", default=None, help="Percorso JSON specifico (default: ultimo modificato)")
    parser.add_argument("--out", dest="out_dir", default=str(DEFAULT_OUT_DIR), help="Cartella di output")
    parser.add_argument("--hours", type=int, default=24, help="Finestra oraria da considerare (default: 24)")
    parser.add_argument("--dpi", type=int, default=200, help="Risoluzione PNG (default: 200)")
    parser.add_argument("--no-time-filter", action="store_true",
                        help="Usa le prime N ore del file invece delle prossime N ore da adesso (UTC)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    out_dir = Path(args.out_dir)
    json_file = download_latest_marine_json(out_dir, Path("marine_24h_20261220_1901.json"))
    output_path = render_map(
        json_file=json_file, out_dir=out_dir, hours=args.hours,
        dpi=args.dpi, use_time_filter=not args.no_time_filter,
    )
    print(f"Salvato PNG: {output_path}")
