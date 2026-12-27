# ============================================================
# McSPARK METEO - ANIMAZIONE FLUIDA MSLP 168h (Area Italia)
# MEDIA MULTIMODELLO ECMWF + GFS - dati ogni 6 ore,
# fotogrammi intermedi ogni mezz'ora
# ============================================================

import io
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import matplotlib
matplotlib.use("Agg")
from matplotlib.cm import ScalarMappable
from matplotlib.colors import BoundaryNorm, ListedColormap
import matplotlib.pyplot as plt
import imageio.v2 as imageio
import numpy as np
import requests
from PIL import Image
from scipy.interpolate import CubicSpline
from scipy.ndimage import gaussian_filter, zoom

# ============================================================
# CONFIGURAZIONE (AREA ITALIA & ANIMAZIONE 6H)
# ============================================================

STEPS = list(range(0, 174, 6))  # 0 a 168 ore, passo 6h

# Area Italia
LON_MIN = 6.0
LON_MAX = 19.0
LAT_MIN = 35.0
LAT_MAX = 48.0

# Risoluzione ECMWF Open Data
ECMWF_RESOLUTION = "0p25"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "mslp_multimodello"
LOGO_FILE = BASE_DIR / "logo.jpg"
ECMWF_FILE = DATA_DIR / "ecmwf_msl_multistep_6h.grib2"
OUTPUT_MP4_FILE = BASE_DIR / "McSpark_Meteo_MSLP_Animazione_168h.mp4"

FRAME_PER_ORA = 2          # più alto = più morbido, ma più lento da creare
FPS = 24                   # 168 ore -> circa 14 secondi
DPI = 120
LISCIATURA = 0.8           # ammorbidisce le isobare (0 = dati grezzi)
MERIDIANI_ETICHETTE = [8.0, 16.5]      # dove scrivere i valori delle isobare
PARALLELI_ETICHETTE = [37.0, 45.5]

# Scala barica a fasce da 2 hPa (990 -> 1044 hPa = 27 fasce interne)
COLORI_MSLP = [
    "#14002B",  # 990 - 992 hPa
    "#290052",  # 992 - 994 hPa
    "#3E007A",  # 994 - 996 hPa
    "#08297A",  # 996 - 998 hPa
    "#0B439E",  # 998 - 1000 hPa
    "#1261C2",  # 1000 - 1002 hPa
    "#1E81DC",  # 1002 - 1004 hPa
    "#299FE8",  # 1004 - 1006 hPa
    "#37B8E0",  # 1006 - 1008 hPa
    "#58C9C7",  # 1008 - 1010 hPa
    "#7FD6AC",  # 1010 - 1012 hPa
    "#A7E39B",  # 1012 - 1014 hPa
    "#D0F0B8",  # 1014 - 1016 hPa
    "#FFF8C6",  # 1016 - 1018 hPa
    "#FFEA99",  # 1018 - 1020 hPa
    "#FFD666",  # 1020 - 1022 hPa
    "#FFBD3B",  # 1022 - 1024 hPa
    "#FC9E26",  # 1024 - 1026 hPa
    "#EC7518",  # 1026 - 1028 hPa
    "#D14910",  # 1028 - 1030 hPa
    "#B8141E",  # 1030 - 1032 hPa
    "#9E0038",  # 1032 - 1034 hPa
    "#800054",  # 1034 - 1036 hPa
    "#5C0066",  # 1036 - 1038 hPa
    "#3B0059",  # 1038 - 1040 hPa
    "#210038",  # 1040 - 1042 hPa
    "#0D0017",  # 1042 - 1044 hPa
]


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
  raise ValueError("Coordinate lat/lon non riconosciute.")


def clip_area(ds):
  lat_name, lon_name = get_lat_lon(ds)
  lat = ds[lat_name]
  if float(lat[0]) < float(lat[-1]):
    ds = ds.sel({
        lat_name: slice(LAT_MIN, LAT_MAX),
        lon_name: slice(LON_MIN, LON_MAX),
    })
  else:
    ds = ds.sel({
        lat_name: slice(LAT_MAX, LAT_MIN),
        lon_name: slice(LON_MIN, LON_MAX),
    })
  return ds


def estrai_mslp_hpa(ds):
  gfs_var = next(
      (v for v in ["prmsl", "msl", "unknown"] if v in ds.data_vars), None
  )
  if gfs_var is None:
    return None
  msl_raw = ds[gfs_var]
  units = str(msl_raw.attrs.get("units", "")).lower()
  msl_hpa = (
      msl_raw / 100.0 if ("pa" in units and "hpa" not in units) else msl_raw
  ).load()
  msl_hpa.name = "mslp"
  return msl_hpa


# ---------------- GRAFICA ----------------
LIVELLI_FASCE = np.arange(990, 1046, 2)
LIVELLI_ISOBARE = np.arange(960, 1064, 4)
TACCHE = np.arange(990, 1045, 4)
MAPPA_COLORI = ListedColormap(["#0A0014"] + COLORI_MSLP + ["#05000A"])
NORMA = BoundaryNorm(LIVELLI_FASCE, ncolors=MAPPA_COLORI.N, extend="both")


def nuova_figura():
  """Mappa fissa e scala dei colori: si disegnano una volta sola."""
  import cartopy.crs as ccrs
  import cartopy.feature as cfeature
  fig = plt.figure(figsize=(12, 9), dpi=DPI)
  ax = plt.axes(projection=ccrs.PlateCarree())
  ax.set_extent([LON_MIN, LON_MAX, LAT_MIN, LAT_MAX], crs=ccrs.PlateCarree())
  ax.add_feature(cfeature.COASTLINE, linewidth=1.0)
  ax.add_feature(cfeature.BORDERS, linewidth=0.7)
  ax.add_feature(cfeature.LAKES, alpha=0.3)
  ax.add_feature(cfeature.RIVERS, alpha=0.3)
  gl = ax.gridlines(draw_labels=True, linewidth=0.4, alpha=0.4, linestyle="--")
  gl.top_labels = False
  gl.right_labels = False
  return fig, ax, {"transform": ccrs.PlateCarree()}


def etichette_isobare(ax, lon, lat, p, kw):
  """Valori lungo linee fisse: scorrono con le isobare senza saltare."""
  tagli = []
  for m in MERIDIANI_ETICHETTE:
    colonna = p[:, int(np.argmin(np.abs(lon - m)))]
    tagli.append((lat, colonna, lambda v, m=m: (m, v)))
  for q in PARALLELI_ETICHETTE:
    riga = p[int(np.argmin(np.abs(lat - q))), :]
    tagli.append((lon, riga, lambda v, q=q: (v, q)))

  messi, scritte = [], []
  for asse, valori, punto in tagli:
    for livello in LIVELLI_ISOBARE:
      d = valori - livello
      for i in np.where(np.signbit(d[:-1]) != np.signbit(d[1:]))[0]:
        x, y = punto(asse[i] + (asse[i + 1] - asse[i]) * d[i] / (d[i] - d[i + 1]))
        if not (LON_MIN + 0.5 < x < LON_MAX - 0.5 and LAT_MIN + 0.3 < y < LAT_MAX - 0.3):
          continue
        if any(np.hypot(x - a, y - b) < 1.2 for a, b in messi):
          continue
        messi.append((x, y))
        scritte.append(ax.text(
            x, y, f"{livello} hPa", fontsize=8, color="darkblue", ha="center",
            va="center", zorder=5, clip_on=True,
            bbox=dict(boxstyle="square,pad=0.1", ec="none",
                      fc=0.85 * np.array(MAPPA_COLORI(NORMA(livello + 0.5))[:3]) + 0.15),
            **kw))
  return scritte


def crea_video(lon, lat, ore, campi, run):
  """ore: scadenze; campi: array (tempo, lat, lon) in hPa, lat crescente."""
  if LISCIATURA > 0:
    campi = gaussian_filter(campi, sigma=(0, LISCIATURA, LISCIATURA))
  # griglia 4 volte più fitta: linee tonde invece che spigolose
  campi = zoom(campi, (1, 4, 4), order=3)
  lon = np.linspace(lon[0], lon[-1], campi.shape[2])
  lat = np.linspace(lat[0], lat[-1], campi.shape[1])
  curva = CubicSpline(ore, campi, axis=0)     # passaggio morbido fra le scadenze

  logo = None
  if LOGO_FILE.exists():
    logo = Image.open(LOGO_FILE).convert("RGB")
    logo = logo.resize((int(logo.width * 86 / logo.height), 86), Image.Resampling.LANCZOS)

  fig, ax, kw = nuova_figura()
  barra = fig.colorbar(ScalarMappable(norm=NORMA, cmap=MAPPA_COLORI), ax=ax,
                       orientation="vertical", fraction=0.042, pad=0.04,
                       ticks=TACCHE, alpha=0.85)
  barra.set_label("Pressione al Livello del Mare - MSLP (hPa)", fontsize=11)
  barra.ax.tick_params(labelsize=9)

  ritaglio = None
  totale = int((ore[-1] - ore[0]) * FRAME_PER_ORA) + 1
  with imageio.get_writer(OUTPUT_MP4_FILE, fps=FPS, codec="libx264", quality=5,
                          macro_block_size=2) as video:
    for n in range(totale):
      h = ore[0] + n / FRAME_PER_ORA
      p = curva(h)
      fasce = ax.contourf(lon, lat, p, levels=LIVELLI_FASCE, cmap=MAPPA_COLORI,
                          norm=NORMA, extend="both", alpha=0.85, **kw)
      linee = ax.contour(lon, lat, p, levels=LIVELLI_ISOBARE, colors="darkblue",
                         linewidths=0.9, **kw)
      scritte = etichette_isobare(ax, lon, lat, p, kw)

      valido = run + timedelta(hours=int(h))
      ax.set_title(
          f"McSpark Meteo – MSLP (Area Italia) | Lead Time: +{int(h)}h\n"
          f"Media ECMWF + GFS | Validità: {valido:%d/%m/%Y %H:%M} UTC",
          fontsize=12, fontweight="bold", pad=12)

      if ritaglio is None:          # uguale per tutti: la mappa non "balla"
        fig.canvas.draw()
        ritaglio = fig.get_tightbbox(fig.canvas.get_renderer()).padded(0.2)
        # spazio in alto per il logo
        ritaglio = matplotlib.transforms.Bbox.from_extents(
            ritaglio.x0, ritaglio.y0, ritaglio.x1, ritaglio.y1 + 0.45)
      memoria = io.BytesIO()
      fig.savefig(memoria, format="png", dpi=DPI, bbox_inches=ritaglio, facecolor="white")
      img = Image.open(memoria).convert("RGB")
      img = img.crop((0, 0, img.width // 2 * 2, img.height // 2 * 2))
      if logo is not None:
        img.paste(logo, (16, 8))                       # in alto a sinistra
      video.append_data(np.asarray(img))

      fasce.remove()
      linee.remove()
      for s in scritte:
        s.remove()
      if n % 25 == 0:
        print(f"Fotogramma {n}/{totale - 1}")
  plt.close(fig)
  print(f"Video MP4 MSLP completato! Salvato in: {OUTPUT_MP4_FILE}")


# ---------------- DATI ----------------
def scarica():
  import cfgrib
  import xarray as xr
  from ecmwf.opendata import Client
  DATA_DIR.mkdir(exist_ok=True)

  messaggio("RICERCA RUN ECMWF E DOWNLOAD MULTI-STEP MSLP (0-168h, step 6h)")

  client = Client(source="ecmwf", model="ifs", resol=ECMWF_RESOLUTION)

  print(f"Lead times richiesti: {STEPS}")

  try:
    ecmwf_result = client.retrieve(
        type="fc",
        stream="oper",
        levtype="sfc",
        param="msl",
        step=STEPS,
        target=str(ECMWF_FILE),
    )
  except Exception as e:
    print("\nERRORE DURANTE IL DOWNLOAD ECMWF:", e)
    sys.exit(1)

  if not controlla_file(ECMWF_FILE):
    print("Il file ECMWF multi-step non è stato creato correttamente.")
    sys.exit(1)

  ecmwf_run_datetime = ecmwf_result.datetime
  if ecmwf_run_datetime.tzinfo is None:
    ecmwf_run_datetime = ecmwf_run_datetime.replace(tzinfo=timezone.utc)
  else:
    ecmwf_run_datetime = ecmwf_run_datetime.astimezone(timezone.utc)

  print("Run ECMWF:", ecmwf_run_datetime)


  # ============================================================
  # 2. INDIVIDUAZIONE RUN GFS DI BASE
  # ============================================================

  messaggio("INDIVIDUAZIONE RUN GFS COMPATIBILE")

  session = requests.Session()
  session.headers.update({"User-Agent": "McSpark-Meteo/1.0"})

  GFS_CYCLES = [0, 6, 12, 18]
  candidate_runs = []

  for hours_back in range(0, 25, 6):
    candidate_time = ecmwf_run_datetime - timedelta(hours=hours_back)
    if candidate_time.hour in GFS_CYCLES:
      candidate_runs.append(
          candidate_time.replace(minute=0, second=0, microsecond=0)
      )

  candidate_runs = list(dict.fromkeys(candidate_runs))

  base_url = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
  gfs_run = None

  for candidate_run in candidate_runs:
    test_lead = 0
    gfs_date = candidate_run.strftime("%Y%m%d")
    gfs_cycle = candidate_run.strftime("%H")

    params = {
        "dir": f"/gfs.{gfs_date}/{gfs_cycle}/atmos",
        "file": f"gfs.t{gfs_cycle}z.pgrb2.0p25.f{test_lead:03d}",
        "var_PRMSL": "on",
        "lev_mean_sea_level": "on",
        "leftlon": str(LON_MIN),
        "rightlon": str(LON_MAX),
        "toplat": str(LAT_MAX),
        "bottomlat": str(LAT_MIN),
    }
    test_url = base_url + "?" + urlencode(params)

    try:
      resp = session.head(test_url, timeout=15, allow_redirects=True)
      if resp.status_code == 200:
        gfs_run = candidate_run
        print(f"RUN GFS BASE TROVATO: {gfs_run.strftime('%Y-%m-%d %H UTC')}")
        break
      resp_get = session.get(test_url, timeout=20, stream=True)
      if resp_get.status_code == 200:
        gfs_run = candidate_run
        resp_get.close()
        print(f"RUN GFS BASE TROVATO: {gfs_run.strftime('%Y-%m-%d %H UTC')}")
        break
      resp_get.close()
    except Exception:
      continue

  if not gfs_run:
    print("ERRORE: Nessun run GFS compatibile trovato.")
    sys.exit(1)

  ds_ecmwf = xr.open_dataset(ECMWF_FILE, engine="cfgrib", backend_kwargs={"indexpath": ""})
  msl_ecmwf = ds_ecmwf["msl"] / 100.0                 # Pa -> hPa
  ore, campi = [], []

  for step in STEPS:
    print(f"Elaborazione step +{step}h...")
    valid_time = ecmwf_run_datetime + timedelta(hours=step)
    lead = int((valid_time - gfs_run).total_seconds() / 3600)
    if lead < 0 or lead > 384:
      continue
    gfs_date, gfs_cycle = gfs_run.strftime("%Y%m%d"), gfs_run.strftime("%H")
    params = {
        "dir": f"/gfs.{gfs_date}/{gfs_cycle}/atmos",
        "file": f"gfs.t{gfs_cycle}z.pgrb2.0p25.f{lead:03d}",
        "var_PRMSL": "on",
        "lev_mean_sea_level": "on",
    }
    gfs_file = DATA_DIR / f"gfs_mslp_{step}h.grib2"
    try:
      resp = session.get(base_url + "?" + urlencode(params), timeout=60)
      resp.raise_for_status()
      if not resp.content.startswith(b"GRIB"):
        raise ValueError("file GFS non valido")
      gfs_file.write_bytes(resp.content)

      msl_g = None
      for d in cfgrib.open_datasets(str(gfs_file), backend_kwargs={"indexpath": ""}):
        msl_g = estrai_mslp_hpa(d)
        d.close()
        if msl_g is not None:
          break
      if msl_g is None:
        raise ValueError("variabile MSLP non trovata")

      e = clip_area(normalize_longitude(msl_ecmwf.sel(step=np.timedelta64(step, "h"))))
      g = clip_area(normalize_longitude(msl_g))
      lat_e, lon_e = get_lat_lon(e)
      lat_g, lon_g = get_lat_lon(g)
      e = e.sortby(lat_e)
      g = g.interp({lat_g: e[lat_e], lon_g: e[lon_e]}, method="linear")
      media = (e + g) / 2.0

      campi.append(np.asarray(media.values, dtype=np.float32))
      ore.append(step)
      lon, lat = e[lon_e].values, e[lat_e].values
    except Exception as ex:
      print(f"Scadenza +{step}h saltata: {ex}")
      print(traceback.format_exc())

  ds_ecmwf.close()
  if len(ore) < 2 or len(ore) < len(STEPS) - 3:
    print("ERRORE: troppe scadenze mancanti, video non creato.")
    sys.exit(1)
  return lon, lat, np.array(ore, float), np.stack(campi), ecmwf_run_datetime


if __name__ == "__main__":
  crea_video(*scarica())