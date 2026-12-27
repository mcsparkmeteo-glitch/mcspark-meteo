# ============================================================
# McSPARK METEO - ANIMAZIONE FLUIDA ZERO TERMICO 168h (Italia)
# MEDIA MULTIMODELLO ECMWF + GFS - dati ogni 6 ore,
# fotogrammi intermedi ogni mezz'ora
# ============================================================

import io
import sys
import datetime as dt
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import imageio.v2 as imageio
import numpy as np
import requests
from PIL import Image
from scipy.interpolate import PchipInterpolator
from scipy.ndimage import gaussian_filter, zoom

# ---------------- CONFIGURAZIONE ----------------
STEPS = list(range(0, 174, 6))
LON_MIN, LON_MAX = 6.0, 19.0
LAT_MIN, LAT_MAX = 35.5, 47.5
ECMWF_RESOLUTION = "0p25"
LIVELLI_PRESSIONE = [1000, 925, 850, 700, 600, 500]

FRAME_PER_ORA = 2          # più alto = più morbido, ma più lento da creare
FPS = 24                   # 168 ore -> circa 14 secondi
DPI = 120
LISCIATURA = 0.8           # ammorbidisce le linee (0 = dati grezzi)
MERIDIANI_ETICHETTE = [8.0, 16.5]
PARALLELI_ETICHETTE = [37.0, 45.5]

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "dati_multimodello"
LOGO_FILE = BASE_DIR / "logo.jpg"
ECMWF_FILE = DATA_DIR / "ecmwf_pl_multistep_6h.grib2"
OUTPUT_MP4_FILE = BASE_DIR / "McSpark_Meteo_ZeroTermico_Animazione_168h.mp4"
MAX_GFS_ATTEMPTS = 8


# ---------------- CALCOLO ZERO TERMICO ----------------
def zero_termico(t, gh):
    """Primo passaggio per 0 °C salendo dal basso.
    t (K) e gh (m): (livelli, lat, lon), dal livello 1000 hPa in su."""
    a = t - 273.15
    passa = ((a[:-1] >= 0) & (a[1:] <= 0)) | ((a[:-1] <= 0) & (a[1:] >= 0))
    trovato = passa.any(axis=0)
    k = passa.argmax(axis=0)[None]
    prendi = lambda x, i: np.take_along_axis(x, i, axis=0)[0]
    a1, a2 = prendi(a, k), prendi(a, k + 1)
    h1, h2 = prendi(gh, k), prendi(gh, k + 1)
    diff = np.where(a2 == a1, 1.0, a2 - a1)
    quota = np.where(a2 == a1, h1, h1 - a1 * (h2 - h1) / diff)
    return np.where(trovato, quota, np.where(a[0] < 0, 0.0, gh[-1]))


# ---------------- GRAFICA ----------------
def nuova_figura():
    """La mappa fissa: si disegna una volta sola."""
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    fig = plt.figure(figsize=(11, 10), dpi=DPI)
    ax = plt.axes(projection=ccrs.PlateCarree())
    ax.set_extent([LON_MIN, LON_MAX, LAT_MIN, LAT_MAX], crs=ccrs.PlateCarree())
    ax.coastlines(resolution="10m", linewidth=1.1, color="darkslategray")
    ax.add_feature(cfeature.BORDERS, linestyle=":", linewidth=0.8, alpha=0.7)
    ax.add_feature(cfeature.LAKES, alpha=0.25)
    gl = ax.gridlines(draw_labels=True, linestyle="--", linewidth=0.5, alpha=0.25)
    gl.top_labels = False
    gl.right_labels = False
    return fig, ax, {"transform": ccrs.PlateCarree()}


def etichette(ax, lon, lat, z, levels, kw):
    """Quote scritte lungo linee fisse: scorrono senza saltare."""
    tagli = []
    for m in MERIDIANI_ETICHETTE:
        tagli.append((lat, z[:, int(np.argmin(np.abs(lon - m)))], lambda v, m=m: (m, v)))
    for q in PARALLELI_ETICHETTE:
        tagli.append((lon, z[int(np.argmin(np.abs(lat - q))), :], lambda v, q=q: (v, q)))

    messi, scritte = [], []
    for asse, valori, punto in tagli:
        for livello in levels:
            d = valori - livello
            for i in np.where(np.signbit(d[:-1]) != np.signbit(d[1:]))[0]:
                x, y = punto(asse[i] + (asse[i + 1] - asse[i]) * d[i] / (d[i] - d[i + 1]))
                if not (LON_MIN + 0.5 < x < LON_MAX - 0.5 and LAT_MIN + 0.3 < y < LAT_MAX - 0.3):
                    continue
                if any(np.hypot(x - a, y - b) < 0.9 for a, b in messi):
                    continue
                messi.append((x, y))
                colore = plt.get_cmap("terrain")((livello - levels[0]) / (levels[-1] - levels[0]))
                scritte.append(ax.text(
                    x, y, f"{livello:.0f} m", fontsize=8, ha="center", va="center",
                    zorder=5, clip_on=True,
                    bbox=dict(boxstyle="square,pad=0.1", ec="none",
                              fc=0.6 * np.array(colore[:3]) + 0.4), **kw))
    return scritte


def crea_video(lon, lat, ore, campi, run):
    """ore: scadenze; campi: (tempo, lat, lon) in metri, lat crescente."""
    if LISCIATURA > 0:
        campi = gaussian_filter(campi, sigma=(0, LISCIATURA, LISCIATURA))
    campi = zoom(campi, (1, 4, 4), order=3).clip(0)      # linee tonde
    lon = np.linspace(lon[0], lon[-1], campi.shape[2])
    lat = np.linspace(lat[0], lat[-1], campi.shape[1])
    curva = PchipInterpolator(ore, campi, axis=0)        # morbido, senza valori inventati

    # scala di colori UNICA per tutta la settimana, altrimenti il video sfarfalla
    zmin = max(0, np.floor(campi.min() / 300) * 300)
    zmax = np.ceil(campi.max() / 300) * 300
    levels = np.arange(zmin, zmax + 300, 300)

    logo = None
    if LOGO_FILE.exists():
        logo = Image.open(LOGO_FILE).convert("RGB")
        logo = logo.resize((int(logo.width * 86 / logo.height), 86), Image.Resampling.LANCZOS)

    fig, ax, kw = nuova_figura()
    ritaglio = None
    totale = int((ore[-1] - ore[0]) * FRAME_PER_ORA) + 1
    with imageio.get_writer(OUTPUT_MP4_FILE, fps=FPS, codec="libx264", quality=5,
                            macro_block_size=2) as video:
        for n in range(totale):
            h = ore[0] + n / FRAME_PER_ORA
            z = curva(h)
            fasce = ax.contourf(lon, lat, z, levels=levels, cmap="terrain",
                                alpha=0.85, extend="both", **kw)
            linee = ax.contour(lon, lat, z, levels=levels, colors="black",
                               linewidths=1.0, alpha=0.75, **kw)
            scritte = etichette(ax, lon, lat, z, levels, kw)

            valido = run + dt.timedelta(hours=int(h))
            ax.set_title(
                f"McSPARK METEO – Quota Zero Termico Italia | Lead Time: +{int(h)}h\n"
                f"Media ECMWF + GFS | Validità: {valido:%d/%m/%Y %H:%M} UTC",
                fontsize=12, fontweight="bold", pad=12)

            if ritaglio is None:          # uguale per tutti: la mappa non "balla"
                fig.canvas.draw()
                r = fig.get_tightbbox(fig.canvas.get_renderer()).padded(0.2)
                ritaglio = matplotlib.transforms.Bbox.from_extents(
                    r.x0, r.y0, r.x1, r.y1 + 0.45)     # spazio per il logo
            memoria = io.BytesIO()
            fig.savefig(memoria, format="png", dpi=DPI, bbox_inches=ritaglio, facecolor="white")
            img = Image.open(memoria).convert("RGB")
            img = img.crop((0, 0, img.width // 2 * 2, img.height // 2 * 2))
            if logo is not None:
                img.paste(logo, (16, 8))                 # in alto a sinistra
            video.append_data(np.asarray(img))

            fasce.remove()
            linee.remove()
            for s in scritte:
                s.remove()
            if n % 25 == 0:
                print(f"Fotogramma {n}/{totale - 1}")
    plt.close(fig)
    print(f"Video MP4 Zero Termico completato! Salvato in: {OUTPUT_MP4_FILE}")


# ---------------- DATI ----------------
def scarica():
    import xarray as xr
    from ecmwf.opendata import Client
    DATA_DIR.mkdir(exist_ok=True)

    print("Download ECMWF (temperatura e geopotenziale sui livelli di pressione)...")
    client = Client(source="ecmwf", model="ifs", resol=ECMWF_RESOLUTION)
    risultato = client.retrieve(type="fc", step=STEPS, levtype="pl",
                                levelist=LIVELLI_PRESSIONE, param=["t", "gh"],
                                target=str(ECMWF_FILE))
    run = risultato.datetime
    if run.tzinfo is None:
        run = run.replace(tzinfo=dt.timezone.utc)
    print("Run ECMWF:", run)

    session = requests.Session()
    session.headers.update({"User-Agent": "McSpark-Meteo/1.0"})

    def gfs_url(ciclo, lead):
        return ("https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl?"
                f"file=gfs.t{ciclo:%H}z.pgrb2.0p25.f{lead:03d}"
                "&lev_0C_isotherm=on&var_HGT=on"
                f"&dir=%2Fgfs.{ciclo:%Y%m%d}%2F{ciclo:%H}%2Fatmos")

    gfs_run = None
    for tentativo in range(MAX_GFS_ATTEMPTS):
        candidato = run - dt.timedelta(hours=6 * tentativo)
        if session.get(gfs_url(candidato, 0), timeout=30).status_code == 200:
            gfs_run = candidato
            break
    if gfs_run is None:
        print("ERRORE: Nessun run GFS compatibile trovato.")
        sys.exit(1)
    print(f"Run GFS: {gfs_run:%d/%m %H} UTC")

    def area(da):
        da = da.assign_coords(longitude=((da.longitude + 180) % 360) - 180)
        da = da.sortby("longitude").sortby("latitude")
        return da.sel(latitude=slice(LAT_MIN, LAT_MAX), longitude=slice(LON_MIN, LON_MAX))

    ds = xr.open_dataset(ECMWF_FILE, engine="cfgrib", backend_kwargs={"indexpath": ""})
    ore, campi = [], []
    for step in STEPS:
        print(f"Elaborazione step +{step}h...")
        lead = int((run + dt.timedelta(hours=step) - gfs_run).total_seconds() / 3600)
        if lead < 0 or lead > 384:
            continue
        try:
            uno = ds.sel(step=np.timedelta64(step, "h"))
            t = area(uno["t"]).sortby("isobaricInhPa", ascending=False)
            gh = area(uno["gh"]).sortby("isobaricInhPa", ascending=False)
            t = t.transpose("isobaricInhPa", "latitude", "longitude")
            gh = gh.transpose("isobaricInhPa", "latitude", "longitude")
            z_e = zero_termico(t.values, gh.values)

            r = session.get(gfs_url(gfs_run, lead), timeout=60)
            r.raise_for_status()
            f = DATA_DIR / f"gfs_zero_{step}h.grib2"
            f.write_bytes(r.content)
            ds_g = xr.open_dataset(f, engine="cfgrib", backend_kwargs={"indexpath": ""})
            nome = next(v for v in ["gh", "hgt", "HGT", "GH"] if v in ds_g)
            z_g = area(ds_g[nome]).interp(latitude=t.latitude, longitude=t.longitude).values
            ds_g.close()

            campi.append(((z_e + z_g) / 2.0).astype(np.float32))
            ore.append(step)
            lon, lat = t.longitude.values, t.latitude.values
        except Exception as ex:
            print(f"Scadenza +{step}h saltata: {ex}")
    ds.close()

    if len(ore) < 2 or len(ore) < len(STEPS) - 3:
        print("ERRORE: troppe scadenze mancanti, video non creato.")
        sys.exit(1)
    return lon, lat, np.array(ore, float), np.stack(campi), run


if __name__ == "__main__":
    crea_video(*scarica())