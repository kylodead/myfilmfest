"""
Temporada de premios (30 nov 2026, pedido de David).

Lee data/awards.json (nominaciones por premio: Forqué, Goya, Feroz, Gaudí,
Globos de Oro, Oscars, European Film Academy), junta las películas que salen
en varios premios y ofrece:

  - `AwardsIndex.for_imdb(...)`: nominaciones de una película (para el recuadro
    especial de la web en cines y en streaming).
  - `select_awards_streaming_pick(...)`: UNA selección de streaming por semana
    entre las nominadas que no has visto y que ya están en suscripción en
    alguna de tus plataformas.

Los nominados se van publicando semana a semana: para añadir un premio basta
con rellenar su lista `peliculas` en data/awards.json y poner
`"pendiente": false` (ver "_leeme" en ese fichero). Los premios pendientes se
ignoran.

El imdb_id de cada película se resuelve con IMDb Suggestion (mismo criterio
que el resto de la app: año + director cuando se conoce) y se guarda en
cache/awards_imdb_ids.json, así solo se pide una vez.
"""
import json
from pathlib import Path

from utils import (
    best_guess_imdb,
    get_title_metadata,
    normalize_title,
    platform_label_matches_provider,
    tmdb_flatrate_providers_es,
)

ROOT = Path(__file__).resolve().parent.parent
AWARDS_PATH = ROOT / "data" / "awards.json"
IMDB_CACHE_PATH = ROOT / "cache" / "awards_imdb_ids.json"

# Nombre corto para el resumen de la tarjeta ("Feroz ×10 · Forqué ×5").
SHORT_NAMES = {
    "forque": "Forqué",
    "goya": "Goya",
    "feroz": "Feroz",
    "gaudi": "Gaudí",
    "globos": "Globos de Oro",
    "oscars": "Oscar",
    "efa": "European",
}

# Tus plataformas (mismas etiquetas que justwatch_streaming.NEW_RELEASES_PROVIDERS).
STREAMING_LABELS = ["Netflix", "Disney Plus", "Amazon Prime Video", "Filmin", "Movistar Plus+"]

# Año con el que se resuelve el imdb_id: las películas de esta temporada.
SEASON_FILM_YEAR = "2026"

# Máximo de candidatas a las que se pregunta disponibilidad (TMDB) por semana.
MAX_STREAMING_CANDIDATES_CHECKED = 40


class AwardsIndex:
    def __init__(self, films):
        # films: [{"titles": [..], "directors": [..], "nominations": [{premio_id, premio, categoria}], "imdb_id": str|None}]
        self.films = films
        self._by_imdb = {}
        self._by_title = {}
        self.reindex()

    def reindex(self):
        self._by_imdb = {}
        self._by_title = {}
        for f in self.films:
            if f.get("imdb_id"):
                self._by_imdb.setdefault(f["imdb_id"], f)
            for t in f["titles"]:
                self._by_title.setdefault(normalize_title(t), f)

    def find(self, imdb_id=None, titles=()):
        """Película del índice: por imdb_id; si ese imdb_id no está en el
        índice, SOLO por título cuando la película del índice no tiene imdb_id
        resuelto (evita que un homónimo con otro imdb_id herede premios)."""
        f = self._by_imdb.get(imdb_id) if imdb_id else None
        if f is not None:
            return f
        for t in titles:
            if not t:
                continue
            cand = self._by_title.get(normalize_title(t))
            if cand is not None and not cand.get("imdb_id"):
                return cand
        return None

    def for_imdb(self, imdb_id, titles=()):
        """Payload de premios para la web, o None si no está nominada."""
        f = self.find(imdb_id, titles)
        if not f:
            return None
        return _payload(f)

    def nominated(self):
        return [f for f in self.films if f.get("imdb_id")]


def _payload(film):
    """Lo que viaja a la web: SOLO qué premios la nominan (sin categorías)."""
    por_premio = {}
    for n in film["nominations"]:
        d = por_premio.setdefault(
            n["premio_id"],
            {"id": n["premio_id"], "nombre": n["premio"], "gala": n.get("gala"), "n": 0},
        )
        d["n"] += 1
    premios = sorted(por_premio.values(), key=lambda p: (-p["n"], p["nombre"]))
    summary = " · ".join(SHORT_NAMES.get(p["id"], p["nombre"]) for p in premios)
    return {
        "summary": summary,
        "total": sum(p["n"] for p in premios),
        "premios": premios,
    }


def award_weight(film):
    """Para elegir la mejor candidata de streaming: más premios distintos
    primero, luego más nominaciones."""
    payload = _payload(film)
    return (len(payload["premios"]), payload["total"])


def load_awards_index(path=AWARDS_PATH, resolve=True):
    """Lee awards.json, junta películas repetidas entre premios y (si
    `resolve`) resuelve sus imdb_id."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    films = []
    by_title = {}
    for premio_id, p in (data.get("premios") or {}).items():
        if p.get("pendiente"):
            continue
        for peli in p.get("peliculas") or []:
            titles = [peli["titulo"]] + list(peli.get("titulos_alternativos") or [])
            keys = [normalize_title(t) for t in titles]
            film = next((by_title[k] for k in keys if k in by_title), None)
            if film is None:
                film = {"titles": [], "directors": [], "nominations": [], "imdb_id": None}
                films.append(film)
            for t, k in zip(titles, keys):
                if t not in film["titles"]:
                    film["titles"].append(t)
                by_title.setdefault(k, film)
            if peli.get("director"):
                for d in str(peli["director"]).split(","):
                    d = d.strip()
                    if d and d not in film["directors"]:
                        film["directors"].append(d)
            if peli.get("imdb_id"):
                film["imdb_id"] = peli["imdb_id"]
            for cat in peli.get("categorias") or []:
                film["nominations"].append(
                    {
                        "premio_id": premio_id,
                        "premio": p.get("nombre") or premio_id,
                        "gala": p.get("gala"),
                        "categoria": cat,
                    }
                )
    index = AwardsIndex(films)
    if resolve:
        resolve_imdb_ids(index)
    return index


def _read_cache():
    try:
        return json.loads(IMDB_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_cache(cache):
    try:
        IMDB_CACHE_PATH.parent.mkdir(exist_ok=True)
        IMDB_CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    except Exception as e:
        print(f"    [premios] no se pudo guardar la caché de imdb_id: {e!r}")


def resolve_imdb_ids(index):
    """imdb_id de cada película nominada. Solo se cachean los ACIERTOS (un
    fallo se reintenta la próxima vez). Con director conocido se exige que
    coincida (best_guess_imdb con director_hint), así un homónimo no hereda
    las nominaciones."""
    cache = _read_cache()
    changed = False
    unresolved = []
    for f in index.films:
        if f.get("imdb_id"):
            continue
        key = normalize_title(f["titles"][0])
        if key in cache:
            f["imdb_id"] = cache[key]
            continue
        guess = None
        hints = f["directors"] or [None]
        for t in f["titles"]:
            for d in hints:
                try:
                    guess = best_guess_imdb(t, year=SEASON_FILM_YEAR, director_hint=d)
                except Exception as e:
                    print(f"    [premios] error resolviendo {t!r}: {e!r}")
                    guess = None
                if guess:
                    break
            if guess:
                break
        if guess:
            f["imdb_id"] = guess["imdb_id"]
            cache[key] = guess["imdb_id"]
            changed = True
        else:
            unresolved.append(f["titles"][0])
    if changed:
        _write_cache(cache)
    index.reindex()
    resolved = sum(1 for f in index.films if f.get("imdb_id"))
    print(f"    [premios] {len(index.films)} películas nominadas, {resolved} con imdb_id")
    if unresolved:
        print(f"    [premios] sin imdb_id (se emparejarán solo por título): {', '.join(unresolved)}")
    return index


def reason_text(payload):
    return f"Nominada a {payload['summary']}"


def select_awards_streaming_pick(
    index, taste_profile, excluded_ids=(), labels=STREAMING_LABELS, skip_ids=()
):
    """UNA película nominada, no vista, no ofrecida ya, que esté EN SUSCRIPCIÓN
    ahora mismo en alguna de tus plataformas (TMDB flatrate España; si TMDB no
    puede confirmarlo se descarta, mismo criterio que el resto de streaming).
    Devuelve un pick con el formato de streaming + "awards", o None."""
    rated = taste_profile.get("rated_ids", set())
    candidates = [
        f
        for f in index.nominated()
        if f["imdb_id"] not in rated
        and f["imdb_id"] not in set(excluded_ids)
        and f["imdb_id"] not in set(skip_ids)
    ]
    candidates.sort(key=award_weight, reverse=True)
    for f in candidates[:MAX_STREAMING_CANDIDATES_CHECKED]:
        imdb_id = f["imdb_id"]
        info = get_title_metadata(imdb_id=imdb_id) or {}
        tmdb_id = info.get("tmdb_id")
        if not tmdb_id:
            continue
        providers = tmdb_flatrate_providers_es(tmdb_id)
        where = [l for l in labels if platform_label_matches_provider(l, providers)]
        if not where:
            continue
        payload = _payload(f)
        print(f"    [premios] pick de streaming: {f['titles'][0]!r} ({imdb_id}) en {where[0]} — {payload['summary']}")
        return {
            "imdb_id": imdb_id,
            "title": info.get("title") or f["titles"][0],
            "poster": info.get("poster"),
            "rating": info.get("rating"),
            "imdb_url": info.get("url", f"https://www.imdb.com/title/{imdb_id}/"),
            "platform": where[0],
            "release_date": info.get("release_date"),
            "reason": reason_text(payload),
            "score": 90,
            "awards": payload,
            "source": "premios",
        }
    print("    [premios] ninguna nominada sin ver está en tus plataformas esta semana")
    return None


def apply_awards_to_streaming(picks, award_pick, index, weekend_days):
    """Garantiza que UNA de las selecciones es nominada: si ya hay una nominada
    entre las normales, solo se le añade el recuadro; si no, el pick de premios
    sustituye al último (el de menor encaje). Todos los picks nominados llevan
    "awards". Devuelve la lista final (máx. 3) con "day" reasignado."""
    picks = list(picks)
    for p in picks:
        payload = index.for_imdb(p.get("imdb_id"), [p.get("title")])
        if payload:
            p["awards"] = payload
    already = any(p.get("awards") for p in picks)
    if award_pick and not already:
        if len(picks) >= 3:
            picks = picks[:2]
        picks.append(award_pick)
    for i, p in enumerate(picks):
        p["day"] = weekend_days[i] if i < len(weekend_days) else None
    return picks
