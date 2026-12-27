# ============================================================
# McSPARK METEO - SETTIMANA IN MOVIMENTO (6 giorni), NUBI E PRECIPITAZIONI
# ECMWF IFS (pioggia + nubi) + GFS NOAA/NCEP (pioggia) -> MP4
# Librerie in più rispetto al vecchio script: scipy, opencv-python
# ============================================================

from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo   # su Windows, se dà errore: pip install tzdata

import cv2
import numpy as np
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from PIL import Image, ImageDraw, ImageFont
import imageio.v2 as imageio
from scipy.ndimage import map_coordinates, gaussian_filter

# ---------------- CONFIGURAZIONE ----------------
LON_MIN, LON_MAX = -3.0, 23.0
LAT_MIN, LAT_MAX = 34.0, 49.0
LARGHEZZA = 1280            # pixel
ORE_TOTALI = 144            # sei giorni, a partire da domani
FRAME_PER_ORA = 5           # più alto = più morbido (e più lento)
FPS = 24                    # 144 ore -> circa 30 secondi
SFOCATURA = 7               # pixel: ammorbidisce nubi e pioggia (0 = nessuna)

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "dati_settimana"
LOGO_FILE = BASE_DIR / "logo.jpg"
OUTPUT_MP4 = BASE_DIR / "McSpark_Meteo_Settimana_ECMWF_GFS.mp4"

MARE, TERRA, COSTA = "#2b3845", "#a89062", "#111111"
NUBI_MARE, NUBI_TERRA = "#f4f4f4", "#f3ead0"   # sulla terra le nubi sono color crema

# soglie in mm/3h e colori (sfumati fra loro)
SOGLIE = [0.5, 1, 3, 6, 10, 20, 30, 50, 80]
COLORI = ["#8fd3fa", "#4aaef0", "#1f74e0", "#1a3fc4", "#5a20b0",
          "#b0208a", "#e0203a", "#ff8c00", "#ffe000"]


# ---------------- GEOMETRIA (proiezione di Mercatore) ----------------
def merc(lat):
    return np.log(np.tan(np.pi / 4 + np.radians(lat) / 2))

ALTEZZA = int(round(LARGHEZZA * (merc(LAT_MAX) - merc(LAT_MIN))
                    / np.radians(LON_MAX - LON_MIN) / 2)) * 2
LON_PX = np.linspace(LON_MIN, LON_MAX, LARGHEZZA)
LAT_PX = np.degrees(2 * np.arctan(np.exp(
    np.linspace(merc(LAT_MAX), merc(LAT_MIN), ALTEZZA))) - np.pi / 2)


def su_pixel(campo, lats, lons):
    """Dalla griglia del modello ai pixel, con interpolazione cubica."""
    if lats[0] > lats[-1]:
        lats, campo = lats[::-1], campo[::-1, :]
    iy = np.interp(LAT_PX, lats, np.arange(len(lats)))
    ix = np.interp(LON_PX, lons, np.arange(len(lons)))
    yy, xx = np.meshgrid(iy.astype(np.float32), ix.astype(np.float32), indexing="ij")
    out = map_coordinates(np.nan_to_num(campo), [yy, xx], order=3, mode="nearest")
    if SFOCATURA > 0:
        out = gaussian_filter(out, SFOCATURA)
    return np.clip(out, 0, None).astype(np.float32)


# ---------------- MOVIMENTO (optical flow) ----------------
def flusso(a, b, scala):
    """Stima di quanto e dove si spostano le strutture fra due istanti."""
    img = [np.clip(np.sqrt(x / scala) * 255, 0, 255).astype(np.uint8) for x in (a, b)]
    f = cv2.calcOpticalFlowFarneback(img[0], img[1], None, 0.5, 5, 61, 5, 7, 1.5,
                                        cv2.OPTFLOW_FARNEBACK_GAUSSIAN)
    return cv2.GaussianBlur(f, (0, 0), 12)   # spostamenti più regolari


class Sequenza:
    """Campi a istanti noti; restituisce il campo a un'ora qualsiasi."""
    def __init__(self, ore, campi, scala):
        self.ore, self.campi, self.scala = ore, campi, scala
        self.flussi = {}
        self.x, self.y = np.meshgrid(np.arange(LARGHEZZA, dtype=np.float32),
                                     np.arange(ALTEZZA, dtype=np.float32))

    def a(self, ora):
        i = int(np.clip(np.searchsorted(self.ore, ora, "right") - 1, 0, len(self.ore) - 2))
        t = float(np.clip((ora - self.ore[i]) / (self.ore[i + 1] - self.ore[i]), 0, 1))
        A, B = self.campi[i], self.campi[i + 1]
        if i not in self.flussi:
            self.flussi = {i: flusso(A, B, self.scala)}
        fx, fy = self.flussi[i][..., 0], self.flussi[i][..., 1]

        def sposta(c, k):
            return cv2.remap(c, self.x + k * fx, self.y + k * fy,
                             cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

        return (1 - t) * sposta(A, -t) + t * sposta(B, 1 - t)


# ---------------- GRAFICA ----------------
def sfondo_mappa():
    """Disegna una sola volta terra/mare e, a parte, coste e confini."""
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    proj = ccrs.Mercator()
    pts = proj.transform_points(ccrs.PlateCarree(),
                                np.array([LON_MIN, LON_MAX]), np.array([LAT_MIN, LAT_MAX]))

    def disegna(linee):
        fig = plt.figure(figsize=(LARGHEZZA / 100, ALTEZZA / 100), dpi=100)
        ax = fig.add_axes([0, 0, 1, 1], projection=proj)
        ax.set_xlim(pts[0, 0], pts[1, 0])
        ax.set_ylim(pts[0, 1], pts[1, 1])
        ax.set_aspect("auto")
        ax.spines["geo"].set_visible(False)
        ax.patch.set_alpha(0)
        fig.patch.set_alpha(0)
        if linee:
            ax.coastlines("50m", linewidth=1.6, color=COSTA)
            ax.add_feature(cfeature.BORDERS.with_scale("50m"), linewidth=0.9, edgecolor=COSTA)
        else:
            ax.patch.set_alpha(1)
            ax.set_facecolor(MARE)
            ax.add_feature(cfeature.LAND.with_scale("50m"), facecolor=TERRA)
        fig.canvas.draw()
        img = np.asarray(fig.canvas.buffer_rgba()).copy()
        plt.close(fig)
        return img

    return disegna(False)[..., :3].astype(np.float32), disegna(True).astype(np.float32)


def rgb(c):
    return np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)


_MM = np.linspace(0, SOGLIE[-1], int(SOGLIE[-1] * 20) + 1)          # passo 0,05 mm
_POS = np.interp(_MM, SOGLIE, np.arange(len(SOGLIE)))
LUT_COL = np.stack([np.interp(_POS, np.arange(len(COLORI)), [rgb(c)[k] for c in COLORI])
                    for k in range(3)], axis=-1).astype(np.float32)
LUT_ALPHA = np.interp(_MM, [0.3, 0.6], [0, 0.92]).astype(np.float32)


def colora_pioggia(mm):
    """Colore e trasparenza presi da una tabella pronta: occupa poca memoria."""
    i = np.clip(mm * 20, 0, len(_MM) - 1).astype(np.int16)
    return LUT_COL[i], LUT_ALPHA[i][..., None]


def font(px, grassetto=True):
    nome = font_manager.FontProperties(family="DejaVu Sans",
                                       weight="bold" if grassetto else "normal")
    return ImageFont.truetype(font_manager.findfont(nome), px)


GIORNI = ["LUNEDÌ", "MARTEDÌ", "MERCOLEDÌ", "GIOVEDÌ", "VENERDÌ", "SABATO", "DOMENICA"]
MESI = ["GENNAIO", "FEBBRAIO", "MARZO", "APRILE", "MAGGIO", "GIUGNO", "LUGLIO",
        "AGOSTO", "SETTEMBRE", "OTTOBRE", "NOVEMBRE", "DICEMBRE"]


MULTIMODELLO = True      # diventa False da solo se GFS non si scarica


BLU, ARANCIO = "#0b5a8f", "#f7981d"      # colori McSpark


def etichette(img, quando, run, logo, giorno_n):
    d = ImageDraw.Draw(img)
    giorno = f"{GIORNI[quando.weekday()]} {quando.day} {MESI[quando.month - 1]}"
    f1 = font(28)
    w = int(d.textlength(giorno, font=f1))
    x = (LARGHEZZA - (w + 220)) // 2                      # al centro
    d.rounded_rectangle([x, 20, x + w + 220, 76], radius=28, fill=BLU)
    d.rounded_rectangle([x + w + 44, 25, x + w + 215, 71], radius=23, fill=ARANCIO)
    d.text((x + 24, 48), giorno, font=f1, fill="white", anchor="lm")
    d.text((x + w + 129, 48), f"ore {quando:%H}:00", font=f1, fill="#10202e", anchor="mm")

    # che cosa si sta guardando
    if MULTIMODELLO:
        testo = "Elaborazione multimodello ECMWF-GFS  ·  pioggia: media dei due  ·  nubi: ECMWF"
    else:
        testo = "Solo modello ECMWF (GFS non disponibile)"
    f2, f3 = font(18), font(20)
    if giorno_n < 3:                          # primi tre giorni
        nota = "PREVISIONE  ·  griglia di circa 25 km, senza dettaglio locale"
    else:
        nota = "TENDENZA, affidabilità ridotta  ·  posizione e orari possono cambiare"
    largo = max(d.textlength(testo, font=f2), d.textlength(nota, font=f3))
    x = (LARGHEZZA - (int(largo) + 32)) // 2
    d.rounded_rectangle([x, 82, x + int(largo) + 32, 154], radius=14, fill="#10202e")
    d.text((LARGHEZZA // 2, 100), testo, font=f2, fill="white", anchor="mm")
    d.text((LARGHEZZA // 2, 133), nota, font=f3, fill=ARANCIO, anchor="mm")

    # legenda
    x0, y0, passo = 24, ALTEZZA - 62, 62
    d.rectangle([x0 - 10, y0 - 30, x0 + passo * len(SOGLIE) + 10, ALTEZZA - 12], fill="#1d2733")
    d.text((x0, y0 - 16), "Precipitazioni (mm in 3 ore)", font=font(14), fill="white", anchor="lm")
    for i, (s, c) in enumerate(zip(SOGLIE, COLORI)):
        d.rectangle([x0 + i * passo, y0, x0 + (i + 1) * passo, y0 + 14], fill=c)
        d.text((x0 + i * passo + passo // 2, y0 + 30), f"{s:g}", font=font(13, False),
               fill="white", anchor="mm")
    fonti = "Dati ECMWF Open Data (CC BY 4.0)" + (" e NOAA GFS" if MULTIMODELLO else "")
    for k, riga in enumerate([fonti, f"Elaborazione McSpark Meteo · corsa {run:%d/%m %H} UTC"]):
        d.text((LARGHEZZA - 16, ALTEZZA - 46 + 22 * k), riga, font=font(14, False), fill="white",
               anchor="rm", stroke_width=2, stroke_fill="#10202e")
    if logo is not None:
        img.paste(logo, (LARGHEZZA - logo.width - 20, 24))


def crea_video(pioggia, nubi, run, inizio, sfondo, linee):
    logo = None
    if LOGO_FILE.exists():
        logo = Image.open(LOGO_FILE).convert("RGB")
        logo = logo.resize((130, int(logo.height * 130 / logo.width)), Image.Resampling.LANCZOS)

    a_linee = linee[..., 3:] / 255.0
    terra = sfondo[..., :1] > 120                  # il mare è scuro, la terra chiara
    bianco = np.where(terra, rgb(NUBI_TERRA), rgb(NUBI_MARE)).astype(np.float32)
    totale = ORE_TOTALI * FRAME_PER_ORA + 1
    with imageio.get_writer(OUTPUT_MP4, fps=FPS, codec="libx264", quality=5,
                            macro_block_size=2) as video:
        for n in range(totale):
            ora = inizio + n / FRAME_PER_ORA          # ore dall'inizio del run
            copertura = np.clip(nubi.a(ora), 0, 1)
            a_nubi = (np.clip((copertura - 0.15) / 0.85, 0, 1) * 0.82)[..., None]
            frame = sfondo * (1 - a_nubi) + bianco * a_nubi
            col, a_p = colora_pioggia(pioggia.a(ora))
            frame = frame * (1 - a_p) + col * a_p
            frame = frame * (1 - a_linee) + linee[..., :3] * a_linee

            img = Image.fromarray(frame.astype(np.uint8))
            quando = (run + timedelta(hours=int(ora))).astimezone(ZoneInfo("Europe/Rome"))
            giorno_n = int((ora - inizio) // 24)
            etichette(img, quando, run, logo, giorno_n)
            video.append_data(np.asarray(img))
            if n % 50 == 0:
                print(f"Fotogramma {n}/{totale - 1}")
    print(f"Video salvato in: {OUTPUT_MP4}")


# ---------------- DATI ----------------
def ritaglia(da):
    """Porta le longitudini in -180/180 e ritaglia con un grado di margine."""
    da = da.assign_coords(longitude=((da.longitude + 180) % 360) - 180).sortby("longitude")
    da = da.sortby("latitude")
    return da.sel(latitude=slice(LAT_MIN - 1, LAT_MAX + 1),
                  longitude=slice(LON_MIN - 1, LON_MAX + 1))


def gfs_accumulata(run, step):
    """Pioggia GFS accumulata da inizio run fino a 'step' (mm)."""
    import xarray as xr
    if step == 0:
        return 0.0
    url = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl?" + urlencode({
        "dir": f"/gfs.{run:%Y%m%d}/{run:%H}/atmos",
        "file": f"gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}",
        "lev_surface": "on", "var_APCP": "on"})
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    f = OUT_DIR / f"gfs_f{step:03d}.grib2"
    f.write_bytes(r.content)
    ds = xr.open_dataset(f, engine="cfgrib", backend_kwargs={
        "filter_by_keys": {"startStep": 0}, "indexpath": ""})
    da = ritaglia(ds["tp"].load())
    ds.close()
    return da


def scegli_step(inizio):
    """ECMWF: passi di 3 ore fino a +144, poi di 6 ore."""
    tutti = list(range(0, 145, 3)) + list(range(150, 361, 6))
    primo = max(x for x in tutti if x <= inizio - 3)
    ultimo = min(x for x in tutti if x >= inizio + ORE_TOTALI + 3)
    return [x for x in tutti if primo <= x <= ultimo]


def scarica():
    global MULTIMODELLO
    import xarray as xr
    from ecmwf.opendata import Client
    OUT_DIR.mkdir(exist_ok=True)
    client = Client(source="ecmwf", model="ifs", resol="0p25")

    # solo le corse 00 e 12 UTC arrivano oltre le 144 ore
    run = client.latest(type="fc", stream="oper", step=ORE_TOTALI + 36, param="tp")
    oggi = datetime.now(ZoneInfo("Europe/Rome")).date()
    domani = datetime.combine(oggi + timedelta(days=1), datetime.min.time())
    inizio = int((domani - run).total_seconds() // 3600)
    steps = scegli_step(inizio)
    print(f"Run {run:%d/%m %H} UTC, step da +{steps[0]}h a +{steps[-1]}h")

    dati = {}
    for par in ("tp", "tcc"):
        f = OUT_DIR / f"ecmwf_{par}.grib2"
        client.retrieve(date=run.date(), time=run.hour, type="fc", stream="oper",
                        levtype="sfc", step=steps, param=par, target=str(f))
        ds = xr.open_dataset(f, engine="cfgrib", backend_kwargs={"indexpath": ""})
        dati[par] = ritaglia(ds[par].load())
        ds.close()
    run = run.replace(tzinfo=timezone.utc)

    tp = dati["tp"] * 1000.0                       # m -> mm
    tcc = dati["tcc"]
    if float(tcc.max()) > 1.5:                     # da % a 0-1
        tcc = tcc / 100.0
    lats, lons = tp.latitude.values, tp.longitude.values
    preso = lambda da, s: da.sel(step=np.timedelta64(s, "h"))

    try:
        gfs = {s: gfs_accumulata(run, s) for s in steps}
    except Exception as e:
        print("ATTENZIONE: GFS non disponibile, uso solo ECMWF:", e)
        gfs = None
    MULTIMODELLO = gfs is not None

    ore_p, campi_p = [], []
    for s0, s1 in zip(steps[:-1], steps[1:]):
        p = (preso(tp, s1) - preso(tp, s0)).values.clip(0)
        if gfs is not None:
            g = gfs[s1] - gfs[s0]
            g = g.interp(latitude=lats, longitude=lons).values
            p = (p + np.nan_to_num(g).clip(0)) / 2
        p = p * 3.0 / (s1 - s0)                    # tutto riportato a mm in 3 ore
        ore_p.append((s0 + s1) / 2)                # l'accumulo vale a metà intervallo
        campi_p.append(su_pixel(p, lats, lons))

    campi_n = [su_pixel(preso(tcc, s).values, lats, lons) for s in steps]
    return (Sequenza(np.array(ore_p), campi_p, 20.0),
            Sequenza(np.array(steps, float), campi_n, 1.0), run, inizio)


if __name__ == "__main__":
    sfondo, linee = sfondo_mappa()
    pioggia, nubi, run, inizio = scarica()
    crea_video(pioggia, nubi, run, inizio, sfondo, linee)
