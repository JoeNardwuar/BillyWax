import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from google import genai
from google.genai import types
from groq import Groq
from supabase import Client, create_client

CATALOG_SUPABASE_URL = os.environ["CATALOG_SUPABASE_URL"].strip()
CATALOG_SUPABASE_KEY = os.environ["CATALOG_SUPABASE_KEY"].strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()

HISTORICAL_CURATED_SOURCE_TYPES = {"excel_historico"}

MIXED_GENRE_SOURCES = {
    "burning ambulance",
    "the guardian",
    "uncut",
    "udiscovermusic",
    "editorial scout",
}

REAL_STREAMING_PLATFORMS = {
    "bandcamp",
    "spotify",
    "apple_music",
    "tidal",
    "qobuz",
    "deezer",
    "youtube_music",
    "youtube",
}

EXCLUDE_MODEL_KEYWORDS = [
    "embed",
    "imagen",
    "veo",
    "tts",
    "audio",
    "vision",
    "whisper",
    "guard",
    "prompt-guard",
]

def log(msg: str) -> None:
    print(msg, flush=True)

def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("utf-8")
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text

def clean_search_artist(artist: str) -> str:
    # Convierte "Domi Louna / JD Beck" en "Domi Louna JD Beck" para busquedas limpias
    cleaned = re.sub(r"\s*/\s*", " ", artist or "").strip()
    return re.sub(r"\s+", " ", cleaned)

def http_get_json(url: str, timeout: int = 12) -> Optional[Any]:
    try:
        resp = cffi_requests.get(url, impersonate="chrome", timeout=timeout)
        if 200 <= resp.status_code < 300:
            return resp.json()
    except Exception:
        pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if 200 <= r.status < 300:
                return json.loads(r.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None
    return None

def http_get_html(url: str, timeout: int = 12) -> Optional[str]:
    try:
        resp = cffi_requests.get(url, impersonate="chrome", timeout=timeout)
        if 200 <= resp.status_code < 300:
            return resp.text
    except Exception:
        return None
    return None

def tokens_overlap_ratio(needle: str, haystack: str) -> float:
    n_toks = set(normalize_text(needle).split())
    h_toks = set(normalize_text(haystack).split())
    if not n_toks or not h_toks:
        return 0.0
    return len(n_toks & h_toks) / len(n_toks)


def search_bandcamp_direct(artist: str, title: str) -> Optional[str]:
    q_artist = clean_search_artist(artist)
    query = urllib.parse.quote_plus(f"{q_artist} {title}")
    base = "https://bandcamp.com"
    path = "/search?q="
    url = f"{base}{path}{query}&item_type=a"
    raw_html = http_get_html(url, timeout=14)
    if not raw_html:
        return None

    soup = BeautifulSoup(raw_html, "html.parser")
    results = soup.select("li.searchresult")

    for item in results[:5]:
        link_el = item.select_one("div.itemurl a")
        heading_el = item.select_one("div.heading a")
        subhead_el = item.select_one("div.subhead")

        if not (link_el and heading_el and subhead_el):
            continue

        found_url = (link_el.get("href") or "").split("?")[0].strip()
        if "/album/" not in found_url:
            continue

        found_title = heading_el.get_text(strip=True)
        found_artist = re.sub(
            r"^\s*by\s+", "", subhead_el.get_text(" ", strip=True), flags=re.IGNORECASE
        ).strip()

        if tokens_overlap_ratio(q_artist, found_artist) >= 0.5 and tokens_overlap_ratio(title, found_title) >= 0.65:
            return found_url

    return None

def search_deezer_album(artist: str, title: str) -> Optional[str]:
    q_artist = clean_search_artist(artist)
    term = urllib.parse.quote_plus(f"{q_artist} {title}")
    
    base = "https://" + "api." + "deezer.com"
    
    path = "/search/album?q="
    url = f"{base}{path}{term}&limit=6"
    data = http_get_json(url, timeout=10)
    if not data or not isinstance(data.get("data"), list):
        return None

    for item in data["data"]:
        c_title = item.get("title") or ""
        c_artist = (item.get("artist") or {}).get("name") or ""
        c_link = (item.get("link") or "").split("?")[0].strip()
        if not c_link:
            continue
        if tokens_overlap_ratio(q_artist, c_artist) >= 0.5 and tokens_overlap_ratio(title, c_title) >= 0.6:
            return c_link
    return None

def search_itunes_album(artist: str, title: str, target_year: Optional[int]) -> Optional[Dict[str, Any]]:
    q_artist = clean_search_artist(artist)
    term = urllib.parse.quote_plus(f"{q_artist} {title}")
    
    base = "https://" + "itunes." + "apple.com"

    path = "/search?term="
    url = f"{base}{path}{term}&entity=album&limit=6"
    data = http_get_json(url, timeout=10)
    if not data or not isinstance(data.get("results"), list):
        return None

    best_match = None
    for item in data["results"]:
        c_artist = item.get("artistName") or ""
        c_title = item.get("collectionName") or ""
        c_url = (item.get("collectionViewUrl") or "").split("?")[0]
        if not c_url:
            continue

        if tokens_overlap_ratio(q_artist, c_artist) < 0.5 or tokens_overlap_ratio(title, c_title) < 0.6:
            continue

        rel_date = (item.get("releaseDate") or "")[:10]
        rel_year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        year_diff = abs(rel_year - target_year) if (rel_year and target_year) else 0

        candidate = {
            "apple_music_url": c_url,
            "release_year": rel_year,
            "release_date": rel_date if len(rel_date) == 10 else None,
            "year_diff": year_diff,
        }
        if best_match is None or candidate["year_diff"] < best_match["year_diff"]:
            best_match = candidate

    return best_match

def resolve_odesli_links(seed_url: str) -> Dict[str, str]:
    if not seed_url or not seed_url.startswith("http"):
        return {}
    encoded = urllib.parse.quote_plus(seed_url)

    base = "https://" + "api." + "song.link"
    
    path = "/v1-alpha.1/links?url="
    api_url = f"{base}{path}{encoded}&userCountry=US"
    data = http_get_json(api_url, timeout=12)
    if not data or not isinstance(data.get("linksByPlatform"), dict):
        return {}

    mapping = {
        "bandcamp": "bandcamp",
        "spotify": "spotify",
        "appleMusic": "apple_music",
        "tidal": "tidal",
        "qobuz": "qobuz",
        "deezer": "deezer",
        "youtubeMusic": "youtube_music",
        "youtube": "youtube",
    }
    links: Dict[str, str] = {}
    platforms = data["linksByPlatform"]
    for odesli_key, our_key in mapping.items():
        entry = platforms.get(odesli_key)
        if isinstance(entry, dict) and entry.get("url"):
            links[our_key] = entry["url"].strip()
    return links


def gather_streaming_and_basic_meta(
    artist: str,
    title: str,
    release_year: Optional[int],
    existing_links: Dict[str, str],
) -> Tuple[Dict[str, str], Optional[int], Optional[str]]:
    # Filtramos cualquier enlace no musical previo (ej. official_label o noticias)
    links = {k: v for k, v in (existing_links or {}).items() if k in REAL_STREAMING_PLATFORMS and v}
    found_year = release_year
    found_date = None

    # 1. Prioridad maxima: buscar Bandcamp directo
    if "bandcamp" not in links:
        bc_url = search_bandcamp_direct(artist, title)
        if bc_url:
            links["bandcamp"] = bc_url
        time.sleep(0.4)

    # 2. Buscar en Deezer API (muy fiable desde GitHub Actions y excelente semilla para Odesli)
    if "deezer" not in links:
        dz_url = search_deezer_album(artist, title)
        if dz_url:
            links["deezer"] = dz_url

    # 3. Buscar en iTunes para obtener Apple Music + anio/fecha
    itunes_hit = search_itunes_album(artist, title, release_year)
    if itunes_hit:
        if "apple_music" not in links and itunes_hit.get("apple_music_url"):
            links["apple_music"] = itunes_hit["apple_music_url"]
        if not found_year and itunes_hit.get("release_year"):
            found_year = itunes_hit["release_year"]
        if itunes_hit.get("release_date"):
            found_date = itunes_hit["release_date"]

    # 4. Usar Odesli con una plataforma musical real para completar Spotify, Tidal, Qobuz, Bandcamp, etc.
    seed = (
        links.get("bandcamp")
        or links.get("spotify")
        or links.get("apple_music")
        or links.get("deezer")
    )
    if seed and len(links) < 4:
        odesli_links = resolve_odesli_links(seed)
        for k, v in odesli_links.items():
            if k not in links and v:
                links[k] = v
        time.sleep(0.5)

    ordered_links: Dict[str, str] = {}
    priority_order = [
        "bandcamp",
        "spotify",
        "apple_music",
        "tidal",
        "qobuz",
        "deezer",
        "youtube_music",
        "youtube",
    ]
    for p in priority_order:
        if p in links:
            ordered_links[p] = links[p]
    for k, v in links.items():
        if k not in ordered_links:
            ordered_links[k] = v

    return ordered_links, found_year, found_date


def parse_gemini_version(model_id: str) -> Tuple[float, int]:
    match = re.search(r"gemini-(\d+(?:\.\d+)?)", model_id.lower())
    ver = float(match.group(1)) if match else 0.0
    is_flash = 1 if "flash" in model_id.lower() else 0
    return (ver, is_flash)


def discover_models() -> List[Tuple[str, str]]:
    gemini_candidates: List[Tuple[Tuple[float, int], str]] = []
    groq_candidates: List[Tuple[int, str]] = []

    if GEMINI_API_KEY:
        try:
            g_client = genai.Client(api_key=GEMINI_API_KEY)
            for m in g_client.models.list():
                name = getattr(m, "name", "") or ""
                clean_name = name.replace("models/", "").strip()
                if not clean_name:
                    continue
                methods = getattr(m, "supported_generation_methods", None) or []
                if methods and "generateContent" not in methods:
                    continue
                low = clean_name.lower()
                if any(ex in low for ex in EXCLUDE_MODEL_KEYWORDS):
                    continue
                gemini_candidates.append((parse_gemini_version(clean_name), clean_name))
        except Exception as exc:
            log(f"[WARN] Error listando modelos Gemini: {exc}")

    if GROQ_API_KEY:
        try:
            q_client = Groq(api_key=GROQ_API_KEY)
            resp = q_client.models.list()
            for m in getattr(resp, "data", []) or []:
                mid = getattr(m, "id", "") or ""
                if not mid:
                    continue
                low = mid.lower()
                if any(ex in low for ex in EXCLUDE_MODEL_KEYWORDS):
                    continue
                created_ts = int(getattr(m, "created", 0) or 0)
                groq_candidates.append((created_ts, mid))
        except Exception as exc:
            log(f"[WARN] Error listando modelos Groq: {exc}")

    gemini_candidates.sort(key=lambda x: x[0], reverse=True)
    groq_candidates.sort(key=lambda x: x[0], reverse=True)

    ordered: List[Tuple[str, str]] = []
    for _, mid in gemini_candidates:
        ordered.append(("gemini", mid))
    for _, mid in groq_candidates:
        ordered.append(("groq", mid))
    return ordered


def call_ai_provider(provider: str, model_id: str, system_prompt: str, user_prompt: str) -> str:
    if provider == "gemini":
        client = genai.Client(api_key=GEMINI_API_KEY)
        resp = client.models.generate_content(
            model=model_id,
            contents=f"{system_prompt}\n\n{user_prompt}",
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        return resp.text or ""
    elif provider == "groq":
        client = Groq(api_key=GROQ_API_KEY)
        resp = client.chat.completions.create(
            model=model_id,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            response_format={"type": "json_object"},
            temperature=0.1,
        )
        return resp.choices[0].message.content or ""
    raise ValueError(f"Proveedor desconocido: {provider}")


def parse_json_obj(raw_output: str) -> Optional[Dict[str, Any]]:
    if not raw_output:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_output.strip(), flags=re.IGNORECASE).strip()
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


MUSICOLOGIST_SYSTEM_PROMPT = """You are an expert jazz discographer and archivist (expert in The Penguin Guide to Jazz, Blue Note, Impulse, ECM, FMP, Intakt, Pi Recordings, Hatology, Clean Feed, and contemporary improvised music).
Given an album entry with potentially incomplete metadata, verify and complete its discographic facts accurately.

Rules:
1. Never invent or guess labels or years if genuinely uncertain; return null for unknown fields.
2. Prefer the ORIGINAL first release label and recording/original release year over cheap European public-domain bootleg reissues.
3. Determine strictly whether this release belongs to Jazz, Free Jazz, Creative Improvised Music, Spiritual Jazz, Jazz-Fusion, or closely adjacent jazz traditions (`is_jazz_or_improvised`: true/false). Pure rock, indie, metal, pop, or standard hip-hop without jazz grounding MUST be false.
4. Provide key personnel (`credits`: list of objects `{"artist_name": "...", "role": "leader|co-leader|sideman", "instruments": ["..."]}`) if known with high confidence.
5. Provide up to 3 concise lowercase `subgenres` (e.g., "hard bop", "free jazz", "modal jazz", "avant-garde jazz", "post-bop").
6. If the title is a compilation box set or has extra subtitle clutter, provide `canonical_search_title` to help locate the core album on Bandcamp/streaming.

Return ONLY valid JSON with exact keys:
{
  "is_jazz_or_improvised": boolean,
  "canonical_artist": string or null,
  "canonical_search_title": string or null,
  "original_label": string or null,
  "original_release_year": integer or null,
  "subgenres": [string],
  "credits": [{"artist_name": string, "role": string, "instruments": [string]}],
  "confidence": "high" | "medium" | "low",
  "notes": string
}"""


def enrich_with_musicologist_ai(
    cascade: List[Tuple[str, str]],
    dead_models: set,
    soft_failures: Dict[Tuple[str, str], int],
    row: Dict[str, Any],
    timeout_sec: int = 25,
) -> Optional[Dict[str, Any]]:
    user_prompt = (
        f"ARTIST_CREDIT: {row.get('artist_credit')}\n"
        f"ALBUM_TITLE: {row.get('title')}\n"
        f"CURRENT_LABEL: {row.get('label') or 'Unknown'}\n"
        f"CURRENT_YEAR: {row.get('release_year') or 'Unknown'}\n"
        f"SOURCE_CONTEXT: {row.get('source_type')} / {row.get('source_name')}\n"
        f"EXTRA_DATA: {json.dumps(row.get('extra_data') or {}, ensure_ascii=False)}"
    )

    for provider, model_id in cascade:
        key = (provider, model_id)
        if key in dead_models:
            continue

        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(call_ai_provider, provider, model_id, MUSICOLOGIST_SYSTEM_PROMPT, user_prompt)
        try:
            raw = future.result(timeout=timeout_sec)
            parsed = parse_json_obj(raw)
            if parsed and "is_jazz_or_improvised" in parsed:
                soft_failures[key] = 0
                parsed["_meta_model"] = f"{provider}/{model_id}"
                return parsed
            soft_failures[key] = soft_failures.get(key, 0) + 1
            if soft_failures[key] >= 2:
                dead_models.add(key)
        except FuturesTimeout:
            soft_failures[key] = soft_failures.get(key, 0) + 1
            if soft_failures[key] >= 2:
                dead_models.add(key)
        except Exception as exc:
            err = str(exc).lower()
            if any(m in err for m in ("404", "not_found", "decommissioned", "400", "invalid_model")):
                dead_models.add(key)
            else:
                soft_failures[key] = soft_failures.get(key, 0) + 1
                if soft_failures[key] >= 2:
                    dead_models.add(key)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    return None


def run() -> None:
    sb: Client = create_client(CATALOG_SUPABASE_URL, CATALOG_SUPABASE_KEY)
    batch_size = int(os.environ.get("ENRICHER_BATCH_SIZE", "35"))
    cascade = discover_models()
    log(f"BillyWax Enricher iniciado. Modelos IA disponibles: {len(cascade)}")

    rows = (
        sb.table("albums_proxy")
        .select("*")
        .eq("merge_status", "pending")
        .in_("enrichment_status", ["pending", "partial"])
        .lt("enrichment_attempts", 3)
        .order("enrichment_attempts", desc=False)
        .order("created_at", desc=False)
        .limit(batch_size)
        .execute()
        .data
        or []
    )

    if not rows:
        log("No hay registros pendientes de enriquecimiento en albums_proxy.")
        promo = sb.rpc("promote_ready_proxy_to_albums", {}).execute()
        log(f"Resultado promotor: {promo.data}")
        return

    log(f"Procesando bloque de {len(rows)} discos en albums_proxy...")

    dead_models: set = set()
    soft_failures: Dict[Tuple[str, str], int] = {}
    stats = {"enriched": 0, "partial": 0, "ignored_non_jazz": 0, "failed": 0}

    for row in rows:
        row_id = row["id"]
        source_type = (row.get("source_type") or "").strip().lower()
        source_name = (row.get("source_name") or "").strip()
        is_curated_historical = source_type in HISTORICAL_CURATED_SOURCE_TYPES
        is_mixed_source = source_name.lower() in MIXED_GENRE_SOURCES

        artist = (row.get("artist_credit") or "").strip()
        title = (row.get("title") or "").strip()
        label = (row.get("label") or "").strip() or None
        release_year = row.get("release_year")
        release_date = row.get("release_date")
        streaming_links = dict(row.get("streaming_links") or {})
        credits = list(row.get("credits") or [])
        subgenres = list(row.get("subgenres") or [])
        extra_data = dict(row.get("extra_data") or {})
        attempts = int(row.get("enrichment_attempts") or 0) + 1

        log(f"[ENRICH #{attempts}] ({source_name}) {artist} - {title}")

        if artist and artist.lower() != "unknown artist" and title:
            streaming_links, release_year, found_date = gather_streaming_and_basic_meta(
                artist=artist,
                title=title,
                release_year=release_year,
                existing_links=streaming_links,
            )
            if not release_date and found_date:
                release_date = found_date

        has_detailed_credits = any(
            len(c.get("instruments") or []) > 0 or c.get("role") == "sideman"
            for c in credits
        )
        needs_ai = (
            is_mixed_source
            or not label
            or not release_year
            or not streaming_links
            or not has_detailed_credits
            or artist.lower() == "unknown artist"
        )

        ai_notes = ""
        if needs_ai and cascade:
            ai_res = enrich_with_musicologist_ai(cascade, dead_models, soft_failures, row)
            if ai_res:
                if is_mixed_source and ai_res.get("is_jazz_or_improvised") is False:
                    reason = ai_res.get("notes") or "Discarded by AI: not jazz or creative improvised music."
                    sb.table("albums_proxy").update({
                        "merge_status": "ignored",
                        "enrichment_status": "failed",
                        "enrichment_attempts": attempts,
                        "last_enriched_at": datetime.now(timezone.utc).isoformat(),
                        "enrichment_notes": f"[NON-JAZZ] {reason}",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }).eq("id", row_id).execute()
                    stats["ignored_non_jazz"] += 1
                    log(f"  [IGNORED-NON-JAZZ] {artist} - {title}: {reason[:100]}")
                    continue

                if (not artist or artist.lower() == "unknown artist") and ai_res.get("canonical_artist"):
                    artist = ai_res["canonical_artist"].strip()

                if not label and ai_res.get("original_label"):
                    label = ai_res["original_label"].strip()

                if not release_year and isinstance(ai_res.get("original_release_year"), int):
                    release_year = ai_res["original_release_year"]

                if not subgenres and isinstance(ai_res.get("subgenres"), list):
                    subgenres = sorted(
                        list({s.strip().lower() for s in ai_res["subgenres"] if isinstance(s, str) and s.strip()})
                    )

                ai_credits = ai_res.get("credits") or []
                if isinstance(ai_credits, list) and len(ai_credits) > len(credits):
                    credits = ai_credits

                if ai_res.get("notes"):
                    ai_notes = str(ai_res["notes"]).strip()

                canon_title = (ai_res.get("canonical_search_title") or "").strip()
                if not streaming_links and canon_title and normalize_text(canon_title) != normalize_text(title):
                    log(f"  [RETRY-STREAM] Buscando con titulo canonico: '{canon_title}'")
                    streaming_links, release_year, found_date = gather_streaming_and_basic_meta(
                        artist=artist,
                        title=canon_title,
                        release_year=release_year,
                        existing_links=streaming_links,
                    )
                    if not release_date and found_date:
                        release_date = found_date

        has_core_meta = bool(artist and artist.lower() != "unknown artist" and title and label and release_year)
        has_streaming = any(k in REAL_STREAMING_PLATFORMS for k in streaming_links.keys())
        allow_no_streaming = bool(is_curated_historical and has_core_meta)

        if has_core_meta and has_streaming:
            new_status = "enriched"
            stats["enriched"] += 1
        elif allow_no_streaming:
            new_status = "enriched"
            stats["enriched"] += 1
            if not ai_notes:
                ai_notes = "Curated historical gem without available streaming link (historical exemption)."
        else:
            missing = []
            if not artist or artist.lower() == "unknown artist":
                missing.append("artista")
            if not label:
                missing.append("sello")
            if not release_year:
                missing.append("anio")
            if not has_streaming:
                missing.append("streaming")

            max_tries = 1 if is_mixed_source else 3
            new_status = "failed" if attempts >= max_tries else "partial"
            if new_status == "failed":
                stats["failed"] += 1
            else:
                stats["partial"] += 1
            ai_notes = f"Falta: {', '.join(missing)}. {ai_notes}".strip()

        now_iso = datetime.now(timezone.utc).isoformat()
        sb.table("albums_proxy").update({
            "artist_credit": artist,
            "label": label,
            "release_year": release_year,
            "release_date": release_date,
            "subgenres": subgenres,
            "credits": credits,
            "streaming_links": streaming_links,
            "allow_no_streaming": allow_no_streaming,
            "enrichment_status": new_status,
            "enrichment_attempts": attempts,
            "last_enriched_at": now_iso,
            "enrichment_notes": ai_notes or None,
            "extra_data": extra_data,
            "updated_at": now_iso,
        }).eq("id", row_id).execute()

        log(
            f"  -> status={new_status} | sello={label} | anio={release_year} "
            f"| links={list(streaming_links.keys())} | bula={allow_no_streaming}"
        )
        time.sleep(0.8)

    promo = sb.rpc("promote_ready_proxy_to_albums", {}).execute()
    log(f"FIN ENRICHER: {stats} | Promocion a public.albums: {promo.data}")


if __name__ == "__main__":
    run()
    sys.stdout.flush()
    os._exit(0)


