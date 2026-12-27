# ============================================================
# McSPARK METEO - ANIMAZIONE FLUIDA SPESSORE 1000-500 hPa (0 -> 168 ore)
# MEDIA MULTIMODELLO ECMWF + GFS - Area Euro-Atlantica
# Dati ogni 6 ore, fotogrammi intermedi ogni mezz'ora
# ============================================================

import io
import sys
import datetime as dt
from pathlib import Path

import numpy as np
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from PIL import Image
import imageio.v2 as imageio
from scipy.interpolate import CubicSpline
from scipy.ndimage import gaussian_filter

# ---------------- CONFIGURAZIONE ----------------
STEPS = list(range(0, 174, 6))

LON_MIN, LON_MAX = -25.0, 40.0
LAT_MIN, LAT_MAX = 30.0, 72.0
ECMWF_RESOLUTION = "0p25"

FRAME_PER_ORA = 2          # più alto = più morbido, ma più lento da creare
FPS = 24                   # 168 ore -> circa 14 secondi
DPI = 120
MERIDIANI_ETICHETTE = [-14.0, 8.0, 30.0]    # dove scrivere i valori delle linee di spessore
DISTANZA_MINIMA = 1.7      # gradi di latitudine fra due numeri vicini
LINEA_FREDDO = 528         # dam: isolinea evidenziata
COLORE_FREDDO = "#08306b"  # blu scuro
LISCIATURA = 2.0           # ammorbidisce le linee (0 = dati grezzi)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "dati_multimodello"
LOGO_FILE = BASE_DIR / "logo.jpg"
ECMWF_FILE = DATA_DIR / "ecmwf_spessore_multistep_6h.grib2"
OUTPUT_MP4_FILE = BASE_DIR / "McSpark_Meteo_Spessore_Animazione_168h.mp4"
MAX_GFS_ATTEMPTS = 8


def messaggio(testo):
    print()
    print("=" * 70)
    print(testo)
    print("=" * 70)

def controlla_file(path):
    if not path.exists():
        return False
    if path.stat().st_size < 1000:
        return False
    return True

def normalizza_longitudine(da):
    lon = da["lon"]
    lon_normalizzata = ((lon + 180) % 360) - 180
    da = da.assign_coords(lon=lon_normalizzata)
    return da.sortby("lon")

# ---------------- GRAFICA ----------------
def nuova_figura():
    """La mappa fissa: si disegna una volta sola."""
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    fig = plt.figure(figsize=(14, 8), dpi=DPI)
    ax = plt.axes(projection=ccrs.PlateCarree())
    ax.set_extent([LON_MIN, LON_MAX, LAT_MIN, LAT_MAX], crs=ccrs.PlateCarree())
    ax.coastlines(resolution="50m", linewidth=0.9, color="darkslategray")
    ax.add_feature(cfeature.BORDERS, linestyle=":", linewidth=0.7, edgecolor="black", alpha=0.7)
    ax.add_feature(cfeature.LAKES, alpha=0.25)
    gl = ax.gridlines(draw_labels=True, linestyle="--", linewidth=0.5, alpha=0.25)
    gl.top_labels = False
    gl.right_labels = False
    return fig, ax, {"transform": ccrs.PlateCarree()}


def etichette_spessore(ax, lon, lat, t, levels, kw):
    """Valori scritti lungo meridiani fissi: scorrono con le linee senza saltare."""
    ordine = np.argsort(lat)
    lat = lat[ordine]
    scritte = []
    for meridiano in MERIDIANI_ETICHETTE:
        colonna = t[ordine, int(np.argmin(np.abs(lon - meridiano)))]
        punti = []                                       # (livello, latitudine)
        for livello in levels:
            d = colonna - livello
            for i in np.where(np.signbit(d[:-1]) != np.signbit(d[1:]))[0]:
                y = lat[i] + (lat[i + 1] - lat[i]) * d[i] / (d[i] - d[i + 1])
                if LAT_MIN + 1 < y < LAT_MAX - 1:
                    punti.append((livello, y))
        messi = []
        # prima i multipli di 8, poi gli altri se c'è posto
        for livello, y in sorted(punti, key=lambda p: (p[0] != LINEA_FREDDO, p[0] % 8 != 0, p[1])):
            if any(abs(y - v) < DISTANZA_MINIMA or (l == livello and abs(y - v) < 5)
                   for l, v in messi):
                continue
            messi.append((livello, y))
            frazione = (livello - levels[0]) / (levels[-1] - levels[0])
            freddo = livello == LINEA_FREDDO
            sfondo = (COLORE_FREDDO if freddo else
                      0.85 * np.array(plt.get_cmap("coolwarm")(frazione)[:3]) + 0.15)
            scritte.append(ax.text(
                meridiano, y, f"{livello:.0f}", fontsize=8, ha="center", va="center",
                zorder=5, clip_on=True,
                bbox=dict(boxstyle="square,pad=0.1", ec="none",
                          fc=sfondo),
                color="white" if freddo else "black",
                fontweight="bold" if freddo else "normal", **kw))
    return scritte


def crea_video(lon, lat, ore, campi, run):
    """ore: scadenze disponibili; campi: array (tempo, lat, lon) in dam."""
    if LISCIATURA > 0:                          # solo nello spazio, non nel tempo
        campi = gaussian_filter(campi, sigma=(0, LISCIATURA, LISCIATURA))
    curva = CubicSpline(ore, campi, axis=0)     # passaggio morbido fra le scadenze

    # scala di colori UNICA per tutta la settimana, altrimenti il video sfarfalla
    zmin = np.floor(campi.min() / 4) * 4
    zmax = np.ceil(campi.max() / 4) * 4
    levels = np.arange(zmin, zmax + 4, 4)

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
            cf = ax.contourf(lon, lat, z, levels=levels, cmap="coolwarm",
                             alpha=0.85, extend="both", **kw)
            linee = ax.contour(lon, lat, z, levels=levels, colors="black",
                               linewidths=1.2, alpha=0.8, **kw)
            fredda = ax.contour(lon, lat, z, levels=[LINEA_FREDDO], colors=COLORE_FREDDO,
                                linewidths=3.2, linestyles="solid", **kw)
            scritte = etichette_spessore(ax, lon, lat, z, levels, kw)

            valido = run + dt.timedelta(hours=int(h))
            ax.set_title(
                "McSPARK METEO – Spessore Troposferico 1000-500 hPa (Euro-Atlantico)\n"
                f"Media ECMWF + GFS | Lead Time: +{int(h)}h\n"
                f"Validità: {valido:%d/%m/%Y %H:%M} UTC",
                fontsize=12, fontweight="bold", pad=12)

            if ritaglio is None:           # uguale per tutti: la mappa non "balla"
                fig.canvas.draw()
                ritaglio = fig.get_tightbbox(fig.canvas.get_renderer()).padded(0.2)
            memoria = io.BytesIO()
            fig.savefig(memoria, format="png", dpi=DPI, bbox_inches=ritaglio, facecolor="white")
            img = Image.open(memoria).convert("RGB")
            img = img.crop((0, 0, img.width // 2 * 2, img.height // 2 * 2))
            if logo is not None:
                img.paste(logo, (74, 8))                 # sopra la mappa, a sinistra
            video.append_data(np.asarray(img))

            cf.remove()
            linee.remove()
            fredda.remove()
            for s in scritte:
                s.remove()
            if n % 25 == 0:
                print(f"Fotogramma {n}/{totale - 1}")
    plt.close(fig)
    print(f"Video MP4 completato! Salvato in: {OUTPUT_MP4_FILE}")


# ---------------- DATI ----------------
def scarica():
    import xarray as xr
    from ecmwf.opendata import Client
    DATA_DIR.mkdir(exist_ok=True)

    messaggio("RICERCA RUN ECMWF E DOWNLOAD MULTI-STEP SPESSORE (0-168h, step 6h)")

    ecmwf_client = Client(
        source="ecmwf",
        model="ifs",
        resol=ECMWF_RESOLUTION
    )

    print(f"Lead times richiesti: {STEPS}")

    try:
        ecmwf_result = ecmwf_client.retrieve(
            type="fc",
            step=STEPS,
            param="gh",
            levelist=[500, 1000],
            target=str(ECMWF_FILE)
        )
    except Exception as e:
        print("\nERRORE DURANTE IL DOWNLOAD ECMWF:", e)
        sys.exit(1)

    if not controlla_file(ECMWF_FILE):
        print("Il file ECMWF multi-step non è stato creato correttamente.")
        sys.exit(1)

    ecmwf_run_datetime = ecmwf_result.datetime
    if ecmwf_run_datetime.tzinfo is None:
        ecmwf_run_datetime = ecmwf_run_datetime.replace(tzinfo=dt.timezone.utc)

    print("Run ECMWF:", ecmwf_run_datetime)

    # ============================================================
    # 3. INDIVIDUAZIONE RUN GFS DI BASE
    # ============================================================

    messaggio("INDIVIDUAZIONE RUN GFS COMPATIBILE")

    session = requests.Session()
    session.headers.update({"User-Agent": "McSpark-Meteo/1.0"})

    def gfs_file_url(date_string, cycle, gfs_step):
        return (
            "https://nomads.ncep.noaa.gov/cgi-bin/"
            "filter_gfs_0p25.pl?"
            f"file=gfs.t{cycle:02d}z.pgrb2.0p25.f{gfs_step:03d}"
            "&lev_500_mb=on"
            "&lev_1000_mb=on"
            "&var_HGT=on"
            f"&dir=%2Fgfs.{date_string}%2F{cycle:02d}%2Fatmos"
        )

    def verifica_gfs_url(url):
        try:
            response = session.head(url, timeout=15, allow_redirects=True)
            if response.status_code == 200:
                return True
            response = session.get(url, timeout=20, stream=True)
            ok = response.status_code == 200
            response.close()
            return ok
        except:
            return False

    gfs_run_date = None
    gfs_run_cycle = None
    base_candidate_time = ecmwf_run_datetime.replace(minute=0, second=0, microsecond=0)

    for attempt in range(MAX_GFS_ATTEMPTS):
        candidate = base_candidate_time - dt.timedelta(hours=6 * attempt)
        date_string = candidate.strftime("%Y%m%d")
        cycle = candidate.hour
    
        test_url = gfs_file_url(date_string, cycle, 0)
        if verifica_gfs_url(test_url):
            gfs_run_date = date_string
            gfs_run_cycle = cycle
            print(f"RUN GFS BASE TROVATO: {date_string} {cycle:02d} UTC")
            break

    if not gfs_run_date:
        print("ERRORE: Nessun run GFS compatibile trovato.")
        sys.exit(1)

    gfs_run_dt = dt.datetime.strptime(f"{gfs_run_date} {gfs_run_cycle:02d}", "%Y%m%d %H").replace(tzinfo=dt.timezone.utc)

    def apri(percorso):
        ds = xr.open_dataset(percorso, engine="cfgrib", backend_kwargs={"indexpath": ""})
        ds = ds.rename({"latitude": "lat", "longitude": "lon"})
        ds = normalizza_longitudine(ds).sortby("lat", ascending=False)
        return ds

    def area(da):
        return da.sel(lat=slice(LAT_MAX, LAT_MIN), lon=slice(LON_MIN, LON_MAX))

    def spessore(z):
        """Spessore 1000-500 hPa in decametri."""
        return (z.sel(isobaricInhPa=500) - z.sel(isobaricInhPa=1000)) / 10.0

    ds_ecmwf = apri(ECMWF_FILE)
    ore, campi = [], []

    for step in STEPS:
        print(f"Elaborazione step +{step}h...")
        valid_time = ecmwf_run_datetime + dt.timedelta(hours=step)
        gfs_step_hours = int((valid_time - gfs_run_dt).total_seconds() / 3600)
        if gfs_step_hours < 0:
            continue
        gfs_temp_file = DATA_DIR / f"gfs_spessore_{step}h.grib2"
        try:
            resp = session.get(gfs_file_url(gfs_run_date, gfs_run_cycle, gfs_step_hours), timeout=60)
            resp.raise_for_status()
            gfs_temp_file.write_bytes(resp.content)

            z_e = ds_ecmwf["gh"].sel(step=np.timedelta64(step, "h"))
            sp_e = area(spessore(z_e))
            ds_gfs = apri(gfs_temp_file)
            v = next(v for v in ["gh", "hgt", "HGT", "GH"] if v in ds_gfs.data_vars)
            sp_g = area(spessore(ds_gfs[v].load()))
            ds_gfs.close()
            sp_g = sp_g.interp(lat=sp_e["lat"], lon=sp_e["lon"], method="linear")
            media = (sp_e + sp_g) / 2.0

            ore.append(step)
            campi.append(np.asarray(media.values, dtype=np.float32))
            lon, lat = sp_e["lon"].values, sp_e["lat"].values
        except Exception as ex:
            print(f"Scadenza +{step}h saltata: {ex}")

    ds_ecmwf.close()
    if len(ore) < 2 or len(ore) < len(STEPS) - 3:
        print("ERRORE: troppe scadenze mancanti, video non creato.")
        sys.exit(1)
    return lon, lat, np.array(ore, float), np.stack(campi), ecmwf_run_datetime


if __name__ == "__main__":
    crea_video(*scarica())