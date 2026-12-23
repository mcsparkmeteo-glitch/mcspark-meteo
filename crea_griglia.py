"""Crea mappe_icon.html: griglia delle mappe ICON con didascalie e ora di aggiornamento."""
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

# Ordine della griglia: (nome del file, titolo, breve descrizione)
MAPPE = [
    ("rain_tot.png", "Pioggia totale",
     "Quantità di precipitazione prevista, in millimetri."),
    ("rain_conv_share.png", "Quota convettiva",
     "Quanta parte della pioggia è dovuta a rovesci e temporali."),
    ("tqv.png", "Acqua precipitabile",
     "Vapore acqueo presente nella colonna d'aria."),
    ("test_vmax_10m_styled.png", "Raffiche di vento",
     "Raffiche massime previste a 10 metri dal suolo."),
    ("temp_2m.png", "Temperatura a 2 metri",
     "La temperatura dell'aria che avvertiamo."),
    ("temp_suolo_tg.png", "Temperatura al suolo",
     "Utile per valutare il rischio di gelate."),
    ("spread_2m.png", "Spread a 2 metri",
     "Differenza tra temperatura e punto di rugiada: se è bassa, l'aria è molto umida."),
    ("quota_neve.png", "Quota neve",
     "Altitudine stimata a partire dalla quale può nevicare."),
    ("neve_cm.png", "Neve al suolo",
     "Accumulo stimato di neve fresca, in centimetri."),
    ("marine_24h_*_mappa_24h.png", "Moto ondoso",
     "Altezza massima delle onde nelle 24 ore."),
]

RADICE = Path(__file__).resolve().parent
USCITA = RADICE / "mappe_icon.html"


def trova(nome):
    """Cerca l'immagine in tutto il repository; se ce n'è più d'una prende l'ultima per nome (data e ora)."""
    trovate = [p for p in RADICE.rglob(nome) if ".git" not in p.parts]
    return max(trovate, key=lambda p: (p.name, p.stat().st_mtime)) if trovate else None


def main():
    adesso = datetime.now(ZoneInfo("Europe/Rome"))
    versione = int(adesso.timestamp())
    schede = []

    for nome, titolo, testo in MAPPE:
        percorso = trova(nome)
        if percorso is None:
            print(f"ATTENZIONE: immagine non trovata: {nome}")
            continue
        url = f"{quote(percorso.relative_to(RADICE).as_posix())}?v={versione}"
        schede.append(
            f'<figure><a href="{url}">'
            f'<img src="{url}" alt="{escape(titolo)}" loading="lazy"></a>'
            f"<figcaption><strong>{escape(titolo)}</strong><br>{escape(testo)}"
            "</figcaption></figure>"
        )

    if not schede:
        raise SystemExit("Nessuna immagine trovata: pagina non creata.")

    html = f"""<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>McSpark Meteo - Mappe ICON</title>
<style>
  body {{ margin: 0; padding: 8px; font-family: system-ui, sans-serif;
         background: #0b0620; color: #fff; }}
  p {{ text-align: center; font-size: 14px; }}
  .griglia {{ display: grid; gap: 10px; grid-template-columns: repeat(3, 1fr); }}
  @media (max-width: 600px) {{ .griglia {{ grid-template-columns: repeat(2, 1fr); }} }}
  figure {{ margin: 0; }}
  img {{ width: 100%; aspect-ratio: 1; object-fit: contain; background: #fff; }}
  figcaption {{ text-align: center; font-size: 12px; line-height: 1.4; }}
  #zoom {{ display: none; position: fixed; inset: 0; z-index: 10; background: rgba(0,0,0,.9);
          cursor: zoom-out; }}
  #zoom img {{ position: absolute; inset: 0; margin: auto; width: 100%; height: 100%;
              aspect-ratio: auto; background: none; }}
  #zoom span {{ position: absolute; right: 8px; top: 4px; font-size: 34px; z-index: 1; }}
  #zoom.incorporato {{ position: absolute; bottom: auto; }}
  #zoom.incorporato img {{ inset: auto; left: 0; height: auto; }}
</style>
</head>
<body>
<p>Ultima elaborazione: {adesso:%d/%m/%Y alle %H:%M} (ora italiana). Tocca una mappa per ingrandirla, toccala di nuovo per chiuderla.</p>
<div class="griglia">
{chr(10).join(schede)}
</div>
<div id="zoom" role="dialog" aria-label="Mappa ingrandita"><span>&times;</span><img alt=""></div>
<script>
(function () {{
  var zoom = document.getElementById("zoom");
  var grande = zoom.querySelector("img");
  var croce = zoom.querySelector("span");
  var incorporato = window.self !== window.top;
  if (incorporato) zoom.classList.add("incorporato");

  document.querySelectorAll(".griglia a").forEach(function (link) {{
    link.addEventListener("click", function (e) {{
      e.preventDefault();
      var alto = link.getBoundingClientRect().top + window.scrollY;
      grande.onload = function () {{
        if (!incorporato) return;
        // Dentro WordPress: la mappa compare all'altezza di quella toccata
        var pagina = document.documentElement.scrollHeight;
        zoom.style.height = pagina + "px";
        var top = Math.max(0, Math.min(alto, pagina - grande.offsetHeight));
        grande.style.top = top + "px";
        croce.style.top = top + "px";
        croce.style.color = "#000";
      }};
      grande.removeAttribute("src");
      grande.src = link.href;
      grande.alt = link.querySelector("img").alt;
      zoom.style.display = "block";
    }});
  }});

  function chiudi() {{ zoom.style.display = "none"; zoom.style.height = ""; }}
  zoom.addEventListener("click", chiudi);
  document.addEventListener("keydown", function (e) {{ if (e.key === "Escape") chiudi(); }});
}})();
</script>
</body>
</html>
"""
    USCITA.write_text(html, encoding="utf-8")
    print(f"Creata {USCITA.name} con {len(schede)} mappe su {len(MAPPE)}.")


if __name__ == "__main__":
    main()