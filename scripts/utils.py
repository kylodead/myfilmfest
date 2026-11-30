"""
Utilidades comunes: metadatos de películas (reparto, director, géneros, nota,
póster), caché en disco para no repetir peticiones, y helpers varios.

FUENTE DE METADATOS — IMPORTANTE:
IMDb bloquea sistemáticamente (HTTP 202, no 200) las peticiones a sus fichas
completas (/title/ttXXXXXXX/) cuando vienen desde IPs de datacenter como las
de GitHub Actions. Ni con reintentos ni con esperas crecientes se consigue
pasar ese bloqueo de forma fiable — no es un problema puntual, es un bloqueo
activo para ese patrón de tráfico. El único endpoint de IMDb que SÍ funciona
siempre es el de autocompletado/sugerencias (IMDb Suggestion), que seguimos
usando para resolver el imdb_id a partir de un título.

Por eso, para el reparto/director/géneros/nota (lo que hace falta para saber
si una peli encaja con tus gustos) usamos TMDB (themoviedb.org) como fuente
principal: es una API pensada para consumo automático, no bloquea tráfico de
GitHub Actions, y es gratuita. Solo hace falta una clave de API gratuita
(variable de entorno TMDB_API_KEY). Si esa clave no está configurada, o TMDB
no encuentra la ficha, caemos al scraping de IMDb como último recurso
best-effort (puede fallar, igual que antes).
"""
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# GitHub Actions (y el propio contenedor donde corre esto en general) usa
# UTC, no hora de Madrid. Bug real confirmado por log: TMDB daba a "La bola
# negra" una fecha de estreno EN ESPAÑA de "hoy mismo" (2026-09-25), pero
# `date.today()` en UTC devolvía todavía el día anterior en el tramo horario
# en que ya es "mañana" en Madrid (CEST = UTC+2) pero aún no en UTC — con
# eso, `fecha_estreno > hoy` salía True por error y una película que se
# estrena HOY se trataba como preventa futura. Cualquier sitio que compare
# una fecha de estreno/cartelera real con "hoy" debe usar `madrid_today()`
# de aquí, nunca `date.today()` a secas.
MADRID_TZ = ZoneInfo("Europe/Madrid")


def madrid_today() -> date:
    return datetime.now(MADRID_TZ).date()

CACHE_DIR = Path(__file__).resolve().parent.parent / "cache"
CACHE_DIR.mkdir(exist_ok=True)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "es-ES,es;q=0.9",
}

REQUEST_DELAY = 0.6  # segundos entre peticiones, para ser buenos ciudadanos

TMDB_API_KEY = (os.environ.get("TMDB_API_KEY") or "").strip()
TMDB_BASE = "https://api.themoviedb.org/3"


def _cache_path(key: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", key)[:150]
    return CACHE_DIR / f"{safe}.json"


# Prefijos de clave de caché que ya NO usa ningún código actual (quedaron
# huérfanos al subir la versión de la clave — ver el porqué de este patrón
# en tmdb_title_info_by_tmdb_id/tmdb_title_info_by_imdb más abajo). Se
# pueden borrar sin miedo: nada los vuelve a leer nunca.
_OBSOLETE_CACHE_PREFIXES = (
    "tmdb_by_imdb_v2_", "tmdb_by_imdb_v3_", "tmdb_by_imdb_v4_", "tmdb_by_imdb_v5_",
    "tmdb_v2_", "tmdb_v3_", "tmdb_v4_", "tmdb_v5_",
)

# Cuánto tiempo sin tocarse (ni leerse ni refrescarse) tiene que pasar para
# borrar un fichero de caché "vivo" (de una clave que sí se sigue usando) —
# si una película lleva más de un año sin que nadie la vuelva a mirar, es
# muy poco probable que se necesite pronto, y si hiciera falta, volver a
# pedirla a TMDB/IMDb una vez es gratis. Bastante más generoso que
# max_age_days (25/60), que solo decide "sirve esto o pide otra vez" — esto
# decide "hace falta seguir guardando el fichero en absoluto".
STALE_CACHE_FILE_MAX_AGE_DAYS = 365

# El historial de streaming (pick_history.py) tiene su propia poda por
# semanas (ver ese fichero) — nunca lo debe tocar esta limpieza genérica.
_CACHE_PRUNE_EXCLUDE_NAMES = {"streaming_pick_history.json", "awards_imdb_ids.json"}


def prune_stale_cache():
    """
    Limpieza de cache/ para que no crezca sin control en el repo (ni en
    número de ficheros ni en peso): pensada para llamarse UNA vez al
    principio de cada ejecución de build_site.py, antes de generar nada.

    Borra dos tipos de fichero:
      1. Los de una versión de clave ya obsoleta (_OBSOLETE_CACHE_PREFIXES)
         — huérfanos desde que se subió el sufijo de versión, nadie los lee.
      2. Cualquier otro fichero de caché cuyo mtime lleve más de
         STALE_CACHE_FILE_MAX_AGE_DAYS sin refrescarse — se asume que ya no
         hace falta conservarlo.

    Devuelve (borrados_obsoletos, borrados_por_antiguos) para que
    build_site.py pueda dejarlo dicho en el log, sin sorpresas silenciosas.
    """
    if not CACHE_DIR.exists():
        return 0, 0
    now = time.time()
    obsolete_count = 0
    stale_count = 0
    for path in CACHE_DIR.glob("*.json"):
        if path.name in _CACHE_PRUNE_EXCLUDE_NAMES:
            continue
        if path.name.startswith(_OBSOLETE_CACHE_PREFIXES):
            try:
                path.unlink()
                obsolete_count += 1
            except OSError:
                pass
            continue
        age_days = (now - path.stat().st_mtime) / 86400
        if age_days > STALE_CACHE_FILE_MAX_AGE_DAYS:
            try:
                path.unlink()
                stale_count += 1
            except OSError:
                pass
    return obsolete_count, stale_count


def cached_get_json(key: str, fetch_fn, max_age_days: int = 25, cache_empty: bool = True):
    """
    Devuelve datos cacheados si existen y son recientes; si no, llama a
    fetch_fn(). La caché SE COMMITEA al repo (ver .gitignore) para no
    repetir peticiones semana tras semana con las mismas películas.

    cache_empty=False es para las llamadas de "ficha completa" (TMDB/IMDb):
    un resultado vacío ahí normalmente significa que la petición falló (red,
    bloqueo, límite de la API), no que la película no tenga datos — así que
    NO lo guardamos, para poder reintentarlo la semana que viene en vez de
    quedarnos 25 días con una ficha en blanco por un fallo puntual.
    """
    path = _cache_path(key)
    if path.exists():
        age_days = (time.time() - path.stat().st_mtime) / 86400
        if age_days < max_age_days:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
    data = fetch_fn()
    if data or cache_empty:
        try:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return data


def normalize_title(title: str) -> str:
    t = title.lower().strip()
    t = "".join(
        c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c)
    )
    t = re.sub(r"[^a-z0-9 ]", "", t)
    t = re.sub(r"\s+", " ", t)
    return t


def imdb_suggestion_search(title: str):
    """
    Usa el endpoint público de autocompletado de IMDb (el mismo que usa la caja
    de búsqueda de imdb.com). No cuelga de /user/ ni de /title/*/reviews, así
    que no está afectado por el bloqueo de robots.txt de las páginas de listas
    personales. Devuelve una lista de candidatos {id, title, year, poster}.
    """
    q = re.sub(r"[^a-z0-9]", "", normalize_title(title))
    if not q:
        return []
    first_char = q[0]
    url = f"https://v2.sg.media-imdb.com/suggestion/{first_char}/{q}.json"

    def _fetch():
        try:
            r = requests.get(url, headers=HEADERS, timeout=10)
            if r.status_code != 200:
                return []
            data = r.json()
            out = []
            for item in data.get("d", []):
                if not item.get("id", "").startswith("tt"):
                    continue
                out.append(
                    {
                        "imdb_id": item["id"],
                        "title": item.get("l"),
                        "year": item.get("y"),
                        "poster": (item.get("i") or {}).get("imageUrl"),
                        # "qid" distingue película/corto/TV/especial... y "rank"
                        # es la popularidad interna de IMDb (más bajo = más
                        # popular) — las guardamos porque best_guess_imdb las
                        # necesita para no perder pelis cuyo título en IMDb no
                        # se parece en nada al de la cartelera española (ver
                        # comentario ahí, caso real: "El ser querido" / "The
                        # Beloved").
                        "qid": item.get("qid"),
                        "rank": item.get("rank"),
                    }
                )
            return out
        except Exception:
            return []

    return cached_get_json(f"suggest_{q}", _fetch, max_age_days=60)


def imdb_title_info(imdb_id: str):
    """
    Lee la ficha pública /title/ttXXXXXXX/ (permitida por robots.txt) y extrae
    del JSON-LD: título, año, poster, rating, géneros, actores, director.
    """
    url = f"https://www.imdb.com/title/{imdb_id}/"

    def _fetch():
        r = None
        # IMDb devuelve a veces HTTP 202 (no 200) desde IPs de datacenter
        # como las de GitHub Actions — parece un reto/limitación puntual, no
        # un bloqueo total, así que reintentamos un par de veces con espera
        # antes de rendirnos, en vez de descartar la película a la primera.
        for attempt in range(3):
            try:
                r = requests.get(url, headers=HEADERS, timeout=10)
            except Exception as e:
                print(f"      [imdb_title_info] {imdb_id}: ERROR intento {attempt + 1}/3: {e!r}")
                time.sleep(REQUEST_DELAY)
                continue
            if r.status_code == 200:
                break
            print(
                f"      [imdb_title_info] {imdb_id}: intento {attempt + 1}/3 -> "
                f"HTTP {r.status_code} al pedir {url}"
            )
            time.sleep(REQUEST_DELAY * (attempt + 2))  # espera creciente: 1.2s, 1.8s
        else:
            return {}
        time.sleep(REQUEST_DELAY)
        try:
            if r.status_code != 200:
                return {}
            m = re.search(
                r'<script type="application/ld\+json">(.*?)</script>',
                r.text,
                re.DOTALL,
            )
            if not m:
                print(
                    f"      [imdb_title_info] {imdb_id}: HTTP 200 pero no se encontró "
                    f"el bloque JSON-LD ({len(r.text)} bytes recibidos — ¿página de bloqueo/captcha?)"
                )
                return {}
            ld = json.loads(m.group(1))
            actors = ld.get("actor") or []
            if isinstance(actors, dict):
                actors = [actors]
            directors = ld.get("director") or []
            if isinstance(directors, dict):
                directors = [directors]
            genres = ld.get("genre") or []
            if isinstance(genres, str):
                genres = [genres]
            rating = (ld.get("aggregateRating") or {}).get("ratingValue")
            return {
                "imdb_id": imdb_id,
                "title": ld.get("name"),
                "poster": ld.get("image"),
                "rating": rating,
                "genres": genres,
                "actors": [a.get("name") for a in actors if a.get("name")],
                "directors": [d.get("name") for d in directors if d.get("name")],
                "description": ld.get("description"),
                "url": url,
            }
        except Exception as e:
            print(f"      [imdb_title_info] {imdb_id}: ERROR {e!r}")
            return {}

    return cached_get_json(f"title_{imdb_id}", _fetch, max_age_days=25, cache_empty=False)


# Pedimos la ficha de TMDB en español (language=es-ES) para que título y
# sinopsis salgan en tu idioma — pero eso significa que el NOMBRE del género
# también viene en español ("Comedia", "Ciencia ficción"...), y tu perfil de
# gustos está construido con los nombres en inglés tal cual los exporta IMDb
# ("Comedy", "Sci-Fi"...). Si comparásemos el texto tal cual, NUNCA
# coincidirían — un bug real que se coló al añadir el idioma español.
# La solución fiable: los IDs de género de TMDB son fijos y no dependen del
# idioma (28 siempre es "Action", pase lo que pase en `name`), así que
# traducimos por ID a los mismos nombres que usa IMDb, no por el texto.
TMDB_GENRE_ID_TO_NAME = {
    28: "Action",
    12: "Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    14: "Fantasy",
    36: "History",
    27: "Horror",
    10402: "Music",
    9648: "Mystery",
    10749: "Romance",
    878: "Sci-Fi",
    10770: "TV Movie",
    53: "Thriller",
    10752: "War",
    37: "Western",
}

GENRE_ALIASES = {
    # Respaldo por si algún día TMDB añade un id nuevo que no está en el
    # mapa de arriba: al menos cubrimos el caso en inglés más habitual.
    "science fiction": "Sci-Fi",
}


def _normalize_genre_name(genre_obj):
    """Recibe el dict {id, name} de TMDB y devuelve el nombre en el mismo
    idioma/formato que usa tu CSV de IMDb (ver comentario de TMDB_GENRE_ID_TO_NAME)."""
    if not genre_obj:
        return None
    gid = genre_obj.get("id")
    if gid in TMDB_GENRE_ID_TO_NAME:
        return TMDB_GENRE_ID_TO_NAME[gid]
    name = (genre_obj.get("name") or "").strip()
    if not name:
        return None
    return GENRE_ALIASES.get(name.lower(), name)


# Margen de días para el respaldo SIN dato específico de España (ver
# _spain_release_info) antes de tratar una fecha global futura como preventa
# real — evita falsos positivos en títulos pequeños con la fecha de España
# aún sin cargar en TMDB justo el día de su estreno.
FALLBACK_FUTURE_BUFFER_DAYS = 5


def _spain_release_info(d: dict):
    """
    Devuelve (fecha_ya_estrenada, fecha_futura_conocida) a partir de
    "release_dates" de TMDB (pedida gratis en la misma petición vía
    append_to_response) — como mucho una de las dos tiene valor, nunca las
    dos a la vez.

    TMDB guarda, por país, una LISTA de fechas de estreno con un "type": 1
    premiere, 2 estreno limitado, 3 estreno general, 4 digital, 5 físico, 6
    TV. Nos interesan solo 2 y 3 (cine). De esas, para España: si hay alguna
    que YA ha pasado, se usa la más reciente de ellas (esto cubre bien un
    reestreno/restauración de un clásico — p.ej. "Cronos" de 1993 con
    reestreno en cines este año: aquí sale la fecha del reestreno, no la de
    1993). Si NO hay ninguna pasada pero sí una futura, se devuelve esa por
    separado como "fecha_futura_conocida" — significa "sabemos con certeza
    que todavía no se ha estrenado", una situación distinta de "no tenemos
    ningún dato" (donde ambas devueltas son None). Esta distinción es la que
    permite, en match_engine.py, descartar de la cartelera de esta semana lo
    que consta como preventa real sin tener que fiarnos de ninguna insignia
    de texto de una página de terceros (bug real que costó dos intentos
    fallidos: "La bola negra" seguía colándose en Cinesa Proyecciones).

    Si España no tiene datos en absoluto, se cae a la fecha global de TMDB
    (puede ser la del estreno en otro país o la del estreno mundial en su
    día) con el mismo criterio pasada/futura — PERO con un margen de
    tolerancia (ver FALLBACK_FUTURE_BUFFER_DAYS): sin un dato específico de
    España que lo confirme, una fecha global que cae unos pocos días por
    delante de hoy es más probablemente una imprecisión de TMDB (título
    pequeño, ficha con la fecha de estreno en otro país, o el dato de España
    que aún no se ha cargado justo el día del estreno) que una preventa real
    — bug real que esto corrige: "Lionel", estreno en cines el mismo día en
    que se generó la propuesta, sin entrada específica de España en TMDB
    todavía, se descartó como si fuera preventa por culpa de una fecha
    global ligeramente distinta. Cuando SÍ hay un dato explícito de España
    (best_past/earliest_future de arriba), es autoritativo y no lleva
    margen: ahí sí nos fiamos a rajatabla, sea la fecha que sea.
    """
    today = madrid_today()
    best_past = None
    earliest_future = None
    for entry in (d.get("release_dates") or {}).get("results") or []:
        if entry.get("iso_3166_1") != "ES":
            continue
        for rd in entry.get("release_dates") or []:
            if rd.get("type") not in (2, 3):
                continue
            raw = (rd.get("release_date") or "")[:10]
            if not raw:
                continue
            try:
                parsed = date.fromisoformat(raw)
            except ValueError:
                continue
            if parsed > today:
                if earliest_future is None or parsed < earliest_future:
                    earliest_future = parsed
            elif best_past is None or parsed > best_past:
                best_past = parsed
        break  # ya hemos encontrado el bloque "ES", no hace falta seguir
    if best_past:
        return best_past.isoformat(), None
    if earliest_future:
        return None, earliest_future.isoformat()

    # Sin nada específico de España: respaldo con la fecha global de TMDB,
    # con margen de tolerancia (ver docstring de arriba) antes de tratarla
    # como preventa.
    fallback = (d.get("release_date") or "")[:10]
    if not fallback:
        return None, None
    try:
        fallback_date = date.fromisoformat(fallback)
    except ValueError:
        return None, None
    if (fallback_date - today).days > FALLBACK_FUTURE_BUFFER_DAYS:
        return None, fallback_date.isoformat()
    return fallback, None


def _spain_release_date(d: dict):
    """Solo la fecha ya estrenada (o None) — ver _spain_release_info.
    Se mantiene como función aparte porque es lo único que se usaba antes
    de añadir la detección de preventa; sigue siendo la fuente de la fecha
    que se muestra en la ficha y con la que se ordena la cartelera."""
    return _spain_release_info(d)[0]


def _tmdb_movie_full_fetch(tmdb_id, fallback_imdb_id=None):
    try:
        r = requests.get(
            f"{TMDB_BASE}/movie/{tmdb_id}",
            params={
                "api_key": TMDB_API_KEY,
                "language": "es-ES",
                "append_to_response": "credits,release_dates",
            },
            timeout=10,
        )
        if r.status_code != 200:
            print(f"      [tmdb] {tmdb_id}: HTTP {r.status_code}")
            return {}
        d = r.json()
    except Exception as e:
        print(f"      [tmdb] {tmdb_id}: ERROR {e!r}")
        return {}

    genres = [n for n in (_normalize_genre_name(g) for g in (d.get("genres") or [])) if n]
    credits = d.get("credits") or {}
    cast = credits.get("cast") or []
    # 25 en vez de 10: un actor favorito con un papel secundario (no de
    # cabecera) se quedaba fuera del corte anterior y el match nunca se
    # detectaba — sale gratis en la misma petición, así que no cuesta nada
    # ampliarlo.
    actors = [c.get("name") for c in cast[:25] if c.get("name")]
    crew = credits.get("crew") or []
    directors = [c.get("name") for c in crew if c.get("job") == "Director" and c.get("name")]
    poster_path = d.get("poster_path")
    poster = f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None
    imdb_id = d.get("imdb_id") or fallback_imdb_id
    if not d.get("title") and not d.get("id"):
        return {}
    # Si la peli pertenece a una saga (p.ej. "Insidious Collection"), TMDB nos
    # lo da GRATIS en esta misma petición — lo guardamos para poder detectar
    # "ya has visto y puntuado bien otra peli de esta saga", sin tener que
    # pedir la lista completa de la colección (eso sí costaría una petición
    # aparte por cada peli con saga).
    collection = d.get("belongs_to_collection") or {}
    return {
        "imdb_id": imdb_id,
        # Se guarda también el propio tmdb_id (antes se descartaba): hace
        # falta para poder pedir después /watch/providers de esta misma
        # película sin tener que volver a resolverlo — ver
        # tmdb_flatrate_providers_es().
        "tmdb_id": d.get("id"),
        "title": d.get("title") or d.get("original_title"),
        "poster": poster,
        "rating": d.get("vote_average"),
        "genres": genres,
        "actors": actors,
        "directors": directors,
        "collection_name": collection.get("name"),
        "url": f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else d.get("homepage"),
        # OJO — NO se calcula aquí "release_date"/"upcoming_release_date"
        # (si ya se estrenó o si es preventa futura): eso depende de "hoy",
        # que cambia cada día, y esta ficha entera se cachea en disco hasta
        # 25 días (ver cached_get_json). Bug real que esto corrige: aunque
        # la lógica de fechas ya estaba arreglada (margen de tolerancia,
        # zona horaria de Madrid...), el veredicto de "es preventa" quedaba
        # CONGELADO en la caché el día en que se pidió por primera vez —
        # "La bola negra" se cacheó como preventa el primer día y siguió
        # apareciendo así aunque el código ya no tuviera el bug, porque
        # nunca se recalculaba. Se guardan aquí solo los datos CRUDOS de
        # TMDB (sin depender de "hoy"), y el veredicto se calcula fresco en
        # cada llamada a get_title_metadata, venga la ficha de caché o no.
        "_raw_release_dates": d.get("release_dates"),
        "_raw_global_release_date": d.get("release_date"),
    }


def _with_fresh_release_verdict(info: dict) -> dict:
    """
    Toma una ficha (recién pedida o recuperada de caché de hace hasta 25
    días, da igual) y le añade "release_date"/"upcoming_release_date"
    calculados AHORA MISMO, con la fecha de hoy real — nunca un veredicto
    que viniera ya calculado y congelado dentro de la propia caché. Bug real
    que esto corrige: "La bola negra" se cacheó como preventa el día en que
    se pidió por primera vez, y aunque la lógica de fechas se arregló
    después, la ficha cacheada seguía sirviendo ese mismo veredicto viejo
    sin recalcularlo — cambiar el código no servía de nada mientras la
    caché no expirase sola (hasta 25 días).
    """
    if not info:
        return info
    release_date, upcoming_release_date = _spain_release_info(
        {
            "release_dates": info.get("_raw_release_dates"),
            "release_date": info.get("_raw_global_release_date"),
        }
    )
    out = dict(info)
    out["release_date"] = release_date
    # Solo tiene valor cuando TMDB SÍ registra una fecha de estreno en
    # España y esa fecha todavía no ha llegado — "sabemos que aún no se ha
    # estrenado", distinto de "no tenemos el dato" (release_date=None sin
    # esto tampoco). Ver uso en match_engine.select_cinema_picks.
    out["upcoming_release_date"] = upcoming_release_date
    return out


def tmdb_title_info_by_tmdb_id(tmdb_id: str, imdb_id: str = None):
    """Ficha TMDB directa por su propio id (nos la da gratis JustWatch en
    cada resultado de búsqueda, así nos ahorramos una petición extra)."""
    if not TMDB_API_KEY or not tmdb_id:
        return {}
    info = cached_get_json(
        # "_v6" (25 sept 2026 — bug real encontrado tras el caso "Insidious"):
        # se añadió el campo "tmdb_id" al dict que devuelve
        # _tmdb_movie_full_fetch (hace falta para poder pedir después
        # /watch/providers de la misma película sin volver a resolverla, ver
        # tmdb_flatrate_providers_es). Como esta ficha se cachea en disco
        # hasta 25 días, cualquier ficha ya cacheada ANTES de ese cambio (bajo
        # la clave "v5") se seguía sirviendo tal cual — sin el campo nuevo —
        # así que `tmdb_flatrate_providers_es(info.get("tmdb_id"))` recibía
        # `None` para cualquier título ya visto antes, y al no poder
        # comprobarse, NUNCA se descartaba (criterio de "no descartar si no
        # se puede comprobar"). Resultado real: "Insidious: Fuera del más
        # allá" seguía colándose como novedad de Movistar Plus+ (solo
        # disponible en taquilla/alquiler ahí) pese a que el propio código
        # de la comprobación ya estaba bien, porque su ficha de TMDB llevaba
        # cacheada desde antes de añadir "tmdb_id". Se sube a "_v6" para
        # forzar que TODAS las fichas ya cacheadas se vuelvan a pedir una vez
        # y así lleven el campo nuevo — mismo motivo que el salto v4 -> v5
        # de más arriba, no es la primera vez que este tipo de cambio de
        # forma necesita esto.
        f"tmdb_v6_{tmdb_id}",
        lambda: _tmdb_movie_full_fetch(tmdb_id, imdb_id),
        max_age_days=25,
        cache_empty=False,
    )
    return _with_fresh_release_verdict(info)


def tmdb_title_info_by_imdb(imdb_id: str):
    """
    Resuelve el tmdb_id a partir de un imdb_id (caso de la cartelera de
    cines, donde solo tenemos imdb_id) usando el endpoint /find de TMDB, y
    luego pide la ficha completa.
    """
    if not TMDB_API_KEY or not imdb_id:
        return {}

    def _fetch():
        try:
            r = requests.get(
                f"{TMDB_BASE}/find/{imdb_id}",
                params={
                    "api_key": TMDB_API_KEY,
                    "external_source": "imdb_id",
                    "language": "es-ES",
                },
                timeout=10,
            )
            if r.status_code != 200:
                print(f"      [tmdb find] {imdb_id}: HTTP {r.status_code}")
                return {}
            results = (r.json() or {}).get("movie_results") or []
            if not results:
                return {}
            tmdb_id = results[0].get("id")
            if not tmdb_id:
                return {}
        except Exception as e:
            print(f"      [tmdb find] {imdb_id}: ERROR {e!r}")
            return {}
        return _tmdb_movie_full_fetch(tmdb_id, imdb_id)

    # "_v6" — mismo motivo que en tmdb_title_info_by_tmdb_id justo arriba
    # (ver el comentario largo ahí): la ficha volvió a cambiar de forma
    # (se añadió "tmdb_id") y una ficha "v5" ya cacheada no lo tiene, lo que
    # dejó inerte en silencio la comprobación de suscripción vs. alquiler
    # para cualquier título visto antes de ese cambio — caso real:
    # "Insidious: Fuera del más allá".
    info = cached_get_json(f"tmdb_by_imdb_v6_{imdb_id}", _fetch, max_age_days=25, cache_empty=False)
    return _with_fresh_release_verdict(info)


def _tmdb_watch_providers_fetch(tmdb_id) -> dict:
    """Ficha cruda de TMDB /watch/providers para España, o {} si falla."""
    try:
        r = requests.get(
            f"{TMDB_BASE}/movie/{tmdb_id}/watch/providers",
            params={"api_key": TMDB_API_KEY},
            timeout=10,
        )
        if r.status_code != 200:
            print(f"      [tmdb providers] {tmdb_id}: HTTP {r.status_code}")
            return {}
        return ((r.json() or {}).get("results") or {}).get("ES") or {}
    except Exception as e:
        print(f"      [tmdb providers] {tmdb_id}: ERROR {e!r}")
        return {}


def tmdb_flatrate_providers_es(tmdb_id):
    """
    Nombres de las plataformas donde esta película está incluida EN
    SUSCRIPCIÓN ("flatrate" en TMDB) para España ahora mismo — NO cuenta
    alquiler ("rent") ni compra ("buy"), que es justo la distinción que
    pidió David: "Insidious: Fuera del más allá" apareció como novedad de
    Movistar Plus+ (vía la página de novedades de FilmAffinity, que mezcla
    catálogo y alquiler/compra sin distinguirlos) pero solo está disponible
    ahí en taquilla/alquiler, no en el catálogo de suscripción — "eso no me
    vale", palabras suyas.

    Devuelve `None` cuando no se puede saber (sin TMDB_API_KEY, la petición
    falla, o TMDB no tiene NINGÚN dato de España para esta ficha — ni
    "flatrate", ni "rent", ni "buy", ni "ads", ni "free"); devuelve un
    `set()` (vacío o con nombres) en cualquier otro caso, cuando TMDB SÍ
    tiene algún dato de España para esta ficha (confirma que la ha
    indexado). Quien llama a esto (`platform_label_matches_provider`)
    decide qué hacer con cada caso — ver el historial de criterio más abajo,
    ha cambiado dos veces en el mismo día.

    HISTORIAL DE CRITERIO (25-26 sept 2026, mismo caso "Insidious", tres
    vueltas en total):

    1ª vuelta: un `{}` vacío de TMDB (sin ninguna categoría) se trataba
    igual que "confirmado sin suscripción en ningún sitio" -> se descartaba.
    Bug real: muchos estrenos genuinos de esa misma semana en catálogo de
    suscripción (p.ej. "Unabomber" en Netflix, original recién publicado)
    se descartaban también, porque TMDB simplemente TODAVÍA no había
    indexado ningún dato para España de un título tan reciente — no porque
    de verdad no estuviera en ninguna plataforma.

    2ª vuelta: se cambió a que un `{}` vacío devolviera `None` ("no se
    puede comprobar"), y `platform_label_matches_provider` NO descartaba
    en ese caso — mismo criterio de "nunca descartar solo porque la
    detección haya fallado" que ya se usaba en `cines_madrid.py`. Esto
    arregló lo de "Unabomber", pero dejó sin resolver el caso original:
    con "Insidious" TMDB tampoco tiene NINGÚN dato de España, así que
    `None` -> no se descartaba -> seguía colándose como novedad de
    Movistar Plus+ pese a no estar realmente en su catálogo de suscripción.

    3ª vuelta (ESTA, pedida explícitamente por David tras ver que la 2ª
    vuelta no arreglaba el caso real): "el objetivo es que salgan películas
    que PUEDA ver, no películas inaccesibles" — así que ahora, si TMDB no
    puede CONFIRMAR POSITIVAMENTE que la plataforma está en su lista
    "flatrate" para España, se descarta, sea cual sea el motivo concreto
    (sin dato en absoluto, sin API key, fallo de red, o datos que
    confirman que está en OTRA plataforma). Esto es un cambio de
    prioridad consciente y pedido así, no un descuido: se prefiere
    perder ocasionalmente un estreno legítimo tan reciente que TMDB aún no
    ha indexado (build_site.py ya tiene su propio colchón para esto: si
    faltan candidatos amplía la ventana de búsqueda 7->14->21...->63 días,
    así que un título así tiene semanas siguientes para aparecer en cuanto
    TMDB lo indexe) antes que arriesgarse a mostrar otra vez algo que
    luego resulta no estar disponible de verdad.
    """
    if not TMDB_API_KEY or not tmdb_id:
        return None
    data = cached_get_json(
        f"tmdb_watchproviders_es_v1_{tmdb_id}",
        lambda: _tmdb_watch_providers_fetch(tmdb_id),
        max_age_days=5,  # las plataformas de streaming cambian de mes en
        # mes -- 5 días, no los 25 que usamos para el resto de la ficha
        # TMDB (reparto/año/estreno, que no cambian nunca).
        cache_empty=True,
    )
    if data is None:
        return None
    # TMDB no tiene NADA indexado para España en esta ficha (ni siquiera
    # alquiler/compra) -- se sigue distinguiendo de un `set()` real (por
    # claridad en los logs), pero desde la 3ª vuelta del criterio (ver
    # docstring) el llamante trata ambos casos igual: sin confirmación
    # positiva de suscripción, se descarta.
    if not any(data.get(k) for k in ("flatrate", "rent", "buy", "ads", "free")):
        return None
    flatrate = data.get("flatrate") or []
    names = {p.get("provider_name") for p in flatrate if p.get("provider_name")}
    return names


def platform_label_matches_provider(label: str, provider_names) -> bool:
    """
    ¿Aparece nuestra `label` bonita de plataforma (ej. "Movistar Plus+",
    "Amazon Prime Video") entre los nombres reales que da TMDB
    (`provider_names`, de tmdb_flatrate_providers_es)? Comparación
    tolerante (sin acentos, en minúsculas, por inclusión en cualquier
    sentido) porque TMDB a veces varía ligeramente el nombre exacto de la
    plataforma respecto al que usamos nosotros.

    CRITERIO (3ª vuelta, 26 sept 2026 — ver el historial largo en el
    docstring de `tmdb_flatrate_providers_es`): `provider_names is None`
    ("no se puede comprobar" -- sin API key, fallo de red, o TMDB sin
    ningún dato de España para esta ficha) ahora devuelve `False` (SÍ se
    descarta), no `True` como en la vuelta anterior. Pedido explícitamente
    por David: "el objetivo es que salgan películas que PUEDA ver, no
    películas inaccesibles" -- prefiere perder algún estreno legítimo tan
    reciente que TMDB no ha indexado todavía (recuperable en semanas
    siguientes, ver `filter_by_window`/ventana ampliada en build_site.py)
    antes que arriesgarse a mostrar otra vez un título que en realidad no
    está en el catálogo de suscripción de la plataforma (caso real:
    "Insidious: Fuera del más allá" en Movistar Plus+, que TMDB nunca ha
    llegado a indexar para España en ninguna categoría).
    """
    if provider_names is None:
        return False  # no se puede confirmar -> se descarta (ver docstring)
    norm_label = _strip_accents_local(label).lower()
    for name in provider_names:
        norm_name = _strip_accents_local(name).lower()
        if norm_label in norm_name or norm_name in norm_label:
            return True
    return False


def _strip_accents_local(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


# Memoria SOLO de esta ejecución (no se guarda en disco, se pierde al
# terminar el proceso) — evita el problema real que se vio en el log: una
# peli que sale en 8-9 cines a la vez (p.ej. un estreno grande) provocaba
# 8-9 peticiones IDÉNTICAS a TMDB/IMDb para el mismo imdb_id, una por cada
# cine donde aparecía, porque cada aparición se puntuaba por separado. Como
# cache_empty=False no guarda los fallos en disco (a propósito, para poder
# reintentarlos la semana que viene), sin esto un fallo se repetía una y
# otra vez EN LA MISMA ejecución en vez de solo una — eso multiplicaba por
# 8-9 el tiempo perdido contra el bloqueo de IMDb.
_RUN_METADATA_CACHE = {}


def get_title_metadata(imdb_id: str = None, tmdb_id: str = None):
    """
    Punto único para pedir reparto/director/géneros/nota/póster de una
    película. Primero intenta TMDB (fiable, no bloqueado); si no hay
    TMDB_API_KEY configurada, o TMDB no encuentra la ficha, cae al scraping
    best-effort de IMDb (el mismo de siempre, que puede fallar por bloqueo).
    """
    cache_key = (imdb_id, tmdb_id)
    if cache_key in _RUN_METADATA_CACHE:
        return _RUN_METADATA_CACHE[cache_key]

    info = {}
    if TMDB_API_KEY:
        if tmdb_id:
            info = tmdb_title_info_by_tmdb_id(tmdb_id, imdb_id)
        if not info and imdb_id:
            info = tmdb_title_info_by_imdb(imdb_id)
    if not info and imdb_id:
        info = imdb_title_info(imdb_id)
    info = info or {}
    _RUN_METADATA_CACHE[cache_key] = info
    return info


def _title_similarity(a: str, b: str) -> float:
    import difflib

    return difflib.SequenceMatcher(None, normalize_title(a), normalize_title(b)).ratio()


def _year_key(c):
    try:
        return int(c.get("year") or 0)
    except (TypeError, ValueError):
        return 0


def _rank_key(c):
    # Popularidad interna de IMDb: más bajo = más popular/más probable que
    # sea "el" resultado correcto entre varios homónimos.
    try:
        return int(c.get("rank") or 10**9)
    except (TypeError, ValueError):
        return 10**9


def _normalize_person_name(name: str) -> str:
    return normalize_title(name or "")


def _director_hint_matches(directors, hint: str) -> bool:
    hint_norm = _normalize_person_name(hint)
    if not hint_norm:
        return False
    for d in directors or []:
        d_norm = _normalize_person_name(d)
        if not d_norm:
            continue
        if hint_norm == d_norm or hint_norm in d_norm or d_norm in hint_norm:
            return True
    return False


def _pick_by_director(candidates, director_hint: str, max_checked: int = 8):
    """
    Entre varios candidatos homónimos, pide la ficha completa (TMDB/IMDb) de
    los más populares y se queda con el primero cuyo director de verdad
    coincide con `director_hint` — la pista que sacamos de la propia web del
    cine/FilmAffinity junto al título. Es la señal más fiable de todas para
    homónimos (dos películas con el mismo título casi nunca comparten
    director), por eso se prueba antes que año o similitud de texto.
    Limitado a `max_checked` para no disparar una ficha completa por cada
    candidato si el título es muy genérico (subido de 5 a 8 — IMDb Suggestion
    normalmente devuelve como mucho unos 8 candidatos por búsqueda, así que
    esto en la práctica revisa la lista entera sin añadir coste real).

    Devuelve (candidato_o_None, se_comprobó_algún_candidato). El segundo
    valor importa en `best_guess_imdb`: si SÍ se comprobaron candidatos y
    NINGUNO tenía el director esperado, es una señal fuerte de que la
    película real no está en esta lista de sugerencias de IMDb (caso real:
    "La boda" (1973) de Wajda no aparece nunca al buscar "La boda" en IMDb
    Suggestion — solo está indexada bajo su título original polaco,
    "Wesele" — así que ningún candidato de esa búsqueda iba a tener nunca a
    Wajda de director, por muchos que se comprobaran).
    """
    ordered = sorted(candidates, key=_rank_key)[:max_checked]
    checked_any = False
    for c in ordered:
        info = get_title_metadata(imdb_id=c.get("imdb_id"))
        if info:
            checked_any = True
            if _director_hint_matches(info.get("directors"), director_hint):
                return c, checked_any
    return None, checked_any


def best_guess_imdb(title: str, year: str = None, director_hint: str = None, min_similarity: float = 0.82):
    """
    Busca en IMDb Suggestion y devuelve el candidato más plausible.

    Con UN ÚNICO candidato nos fiamos de él aunque el texto no se parezca en
    absoluto al nuestro: el motor de sugerencias de IMDb ya indexa por
    título original/AKA (no solo por el que ves en pantalla), así que si de
    verdad no hubiera relación no habría devuelto nada.

    Si nos pasan `director_hint` (sacado de la propia web del cine/
    FilmAffinity junto al título, cuando está disponible) y hay más de un
    candidato, lo comprobamos ANTES que nada más: es la confirmación más
    fiable posible contra el caso real que reportaste — "La conspiración"
    en el Doré es "The Conspirator" (2010) de Robert Redford, y sin esta
    comprobación el sistema podía quedarse con OTRA película distinta que
    también se llama "La conspiración".

    Si no hay pista de director, o no coincide con ninguno, el caso real que
    esto arregla es "El ser querido" (cartelera en español) / "The Beloved"
    en IMDb: título completamente distinto, así que la similitud de texto
    SIEMPRE lo iba a descartar, aunque IMDb Suggestion sí lo tenía entre los
    candidatos y con el año correcto. Por eso miramos si hay un candidato
    del año exacto esperado (año real de la sesión si lo sacamos de la
    propia web, o el actual/anterior como respaldo) antes de exigir que el
    texto se parezca — el año + ser la única/la más popular coincidencia de
    ese año es una señal más fiable que el texto cuando el título está
    traducido. Si hay varios del mismo año, nos quedamos con el más popular
    en IMDb (rank más bajo), no con el primero que devuelva la API.

    Si nada de eso resuelve la ambigüedad, caemos al criterio más antiguo:
    exigir similitud de texto >= min_similarity y, entre los que la cumplen,
    preferir el más reciente (evita el caso "Malabestia" 2026 resolviendo a
    una peli italiana de los 80 con el mismo título).

    Caso real (septiembre 2026, Doré): "La boda" (Wesele, Wajda, 1973) NUNCA
    aparece entre los candidatos de IMDb Suggestion al buscar "La boda" —
    solo está indexada bajo su título original polaco. Antes de este cambio,
    cuando `_pick_by_director` no encontraba ningún candidato con el
    director esperado, el código seguía adelante y acababa devolviendo el
    homónimo moderno (2026) por año/similitud de texto — un falso positivo
    con mucha confianza, mostrando una película que NO es la de la sesión
    real. Ahora, si tenemos un `director_hint` (una pista real, sacada de la
    propia web del cine, no una suposición) y NINGÚN candidato resulta
    confirmado con ese director — ya sea porque se comprobaron y no
    coincidía ninguno, O porque no se pudo comprobar ni uno solo (fallo de
    TMDB/IMDb al pedir sus fichas, ver `_pick_by_director`) — se trata igual
    en los dos casos como "sin confirmación", y se prefiere no resolver
    (devolver None, "sin imdb_id") antes que arriesgarse a mostrar con
    confianza el homónimo equivocado.

    SEGUNDA vuelta sobre este mismo caso (26 sept 2026): el propio David
    reportó que "La boda" (2026, homónimo) seguía apareciendo pese a este
    arreglo. Investigado en vivo: con `year_hint`/`director_hint` extraídos
    correctamente de la web del Doré ("1973"/"Andrzej Wajda"), la única
    forma de que esto pasara es que `_pick_by_director` no llegara a
    comprobar con éxito NINGÚN candidato (`checked_any=False`) — la versión
    anterior de este código solo protegía el caso "se comprobó y no
    coincidía" (`checked_any=True`), dejando sin cubrir el caso "no se pudo
    comprobar ninguno", que caía sin red de seguridad al respaldo de
    similitud de texto — y ese respaldo encuentra coincidencia EXACTA de
    texto con el homónimo de 2026 (y con otro de 2019), quedándose sin año
    real que desempate con el más reciente de los dos. Arreglado tratando
    ambos casos (`checked_any` True o False) exactamente igual.
    """
    candidates = imdb_suggestion_search(title)
    if not candidates:
        return None

    if len(candidates) == 1:
        return candidates[0]

    # Descarta personas homónimas (directores, actores...) que a veces se
    # cuelan en las sugerencias junto a los títulos — se reconocen porque no
    # tienen año de estreno.
    films = [c for c in candidates if c.get("year")]
    if not films:
        films = candidates

    same_year = [c for c in films if year and str(c.get("year")) == str(year)] if year else []

    if director_hint and len(films) > 1:
        by_director, checked_any = _pick_by_director(films, director_hint)
        if by_director:
            return by_director
        if not same_year:
            # CUARTA vuelta sobre el caso "La boda" (26 sept 2026, reportado
            # de nuevo por David: seguía resolviendo al homónimo moderno de
            # 2026 pese a este arreglo). Antes esta rama solo se activaba si
            # `checked_any` era True (se llegó a comprobar el director de
            # algún candidato y ninguno coincidía). Pero si NO se pudo
            # comprobar el director de NI UN SOLO candidato (`checked_any`
            # False -- p.ej. TMDB/IMDb fallando esa semana para todos los
            # candidatos, o sin TMDB_API_KEY), el código cala igualmente por
            # aquí sin entrar en este `if`, y acababa cayendo al respaldo de
            # similitud de texto de más abajo -- que para "La boda" encuentra
            # coincidencia EXACTA de texto con el homónimo de 2026 (y con
            # otro más de 2019) y, sin año que desempate, se queda con el más
            # reciente: exactamente el homónimo equivocado otra vez.
            #
            # "No se pudo comprobar ninguno" y "se comprobaron y ninguno
            # coincidía" son las dos, en el fondo, "no tengo confirmación
            # positiva de que este candidato sea la película real" -- no hay
            # motivo para tratar la primera con más confianza que la segunda,
            # así que ahora las dos evitan el respaldo de similitud de texto
            # por igual. Preferimos no resolver antes que arriesgarnos al
            # homónimo equivocado.
            if not checked_any:
                print(
                    f"      [best_guess_imdb] {title!r}: no se pudo comprobar "
                    f"el director de NINGÚN candidato (fallo de TMDB/IMDb al "
                    f"pedir su ficha) -- se trata igual que 'comprobado y "
                    f"ninguno coincide', no se resuelve por similitud de "
                    f"texto sin más"
                )
            return None
        # Si SÍ hay un candidato del año exacto (aunque el director_hint no
        # haya coincidido — puede ser un alias/mote como "Los Javis" que
        # IMDb no lista igual, ver caso real "La bola negra"), seguimos
        # confiando en el año como ya se hacía antes de este cambio: es una
        # señal independiente y ya demostrada fiable (caso "El ser querido").

    if same_year:
        if len(same_year) == 1:
            return same_year[0]
        return min(same_year, key=_rank_key)

    filtered = [c for c in films if _title_similarity(title, c.get("title") or "") >= min_similarity]
    if not filtered:
        return None

    if year:
        for c in filtered:
            if str(c.get("year")) == str(year):
                return c

    return max(filtered, key=_year_key)
