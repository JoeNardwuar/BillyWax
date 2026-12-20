import json
import os
import re
import time
import urllib.parse
import html as html_lib
import requests
from bs4 import BeautifulSoup
from supabase import create_client, Client

SUPABASE_URL = os.environ.get("CATALOG_SUPABASE_URL", "").strip()
SUPABASE_KEY = os.environ.get("CATALOG_SUPABASE_KEY", "").strip()
TABLE_NAME = "test_bandcamp"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9"
}


def formatear_duracion_iso(iso: str) -> str:
    if not iso:
        return ""
    match = re.match(r"P(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso)
    if not match:
        return iso
    h = int(match.group(1) or 0)
    m = int(match.group(2) or 0)
    s = int(match.group(3) or 0)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def buscar_url_bandcamp(artista: str, titulo: str) -> str:
    query = urllib.parse.quote_plus(f"{artista} {titulo}".strip())
    search_url = f"https://bandcamp.com/search?q={query}&item_type=a"
    try:
        res = requests.get(search_url, headers=HEADERS, timeout=15)
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, "html.parser")
            item_url = soup.select_one("div.itemurl a")
            if item_url and item_url.get("href"):
                return item_url["href"].split("?")[0].strip()
    except Exception as e:
        print(f"Aviso en búsqueda directa Bandcamp: {e}")

    try:
        ddg_query = urllib.parse.quote_plus(f'site:bandcamp.com/album "{artista}" "{titulo}"')
        ddg_url = f"https://html.duckduckgo.com/html/?q={ddg_query}"
        res_ddg = requests.get(ddg_url, headers=HEADERS, timeout=15)
        match = re.search(r"https?://[a-z0-9-]+\.bandcamp\.com/album/[a-z0-9-]+", res_ddg.text, re.I)
        if match:
            return match.group(0).strip()
    except Exception as e:
        print(f"Aviso en respaldo DuckDuckGo: {e}")

    return ""


def extraer_ficha_bandcamp(url: str) -> dict:
    res = requests.get(url, headers=HEADERS, timeout=15)
    res.raise_for_status()
    html = res.text

    json_ld_match = re.search(r'<script type="application/ld\+json">([\s\S]*?)</script>', html)
    if not json_ld_match:
        raise ValueError("No se encontraron metadatos JSON-LD en la URL.")

    data = json.loads(json_ld_match.group(1))

    tralbum = {}
    tralbum_match = re.search(r'data-tralbum="([^"]+)"', html)
    if tralbum_match:
        try:
            tralbum = json.loads(html_lib.unescape(tralbum_match.group(1)))
        except Exception:
            pass

    album_release = data.get("albumRelease", [])
    if isinstance(album_release, list) and len(album_release) > 0:
        release_principal = album_release[0]
        formatos = " | ".join(
            r.get("musicReleaseFormat") or r.get("name") or ""
            for r in album_release
            if r.get("musicReleaseFormat") or r.get("name")
        )
    elif isinstance(album_release, dict):
        release_principal = album_release
        formatos = album_release.get("musicReleaseFormat") or album_release.get("name") or ""
    else:
        release_principal = {}
        formatos = ""

    by_artist = data.get("byArtist") or {}
    publisher = data.get("publisher") or {}
    keywords = data.get("keywords", "")
    if isinstance(keywords, list):
        keywords = ", ".join(keywords)

    upc = (
        release_principal.get("gtin13")
        or release_principal.get("upc")
        or (tralbum.get("current") or {}).get("upc")
        or ""
    )

    tracks = []
    track_list = (data.get("track") or {}).get("itemListElement", [])
    for item in track_list:
        track = item.get("item") or {}
        tracks.append({
            "position": item.get("position"),
            "name": track.get("name", ""),
            "duration": formatear_duracion_iso(track.get("duration", "")),
            "isrc": track.get("isrcCode", ""),
            "description": track.get("description", ""),
            "url": track.get("@id", ""),
        })

    num_tracks_raw = data.get("numTracks")
    try:
        num_tracks = int(num_tracks_raw) if num_tracks_raw is not None else len(tracks)
    except (ValueError, TypeError):
        num_tracks = len(tracks)

    return {
        "found_url": url,
        "canonical_url": data.get("@id") or None,
        "tralbum_id": str(tralbum.get("id")) if tralbum.get("id") is not None else None,
        "album_title": data.get("name") or None,
        "artist_name": by_artist.get("name") or None,
        "artist_url": by_artist.get("@id") or None,
        "publisher_name": publisher.get("name") or None,
        "publisher_url": publisher.get("@id") or None,
        "date_published": data.get("datePublished") or None,
        "date_modified": data.get("dateModified") or None,
        "upc": str(upc) if upc else None,
        "catalog_number": str(release_principal.get("catalogNumber")) if release_principal.get("catalogNumber") else None,
        "formats": formatos or None,
        "num_tracks": num_tracks,
        "cover_url": data.get("image") or None,
        "keywords": keywords or None,
        "description": data.get("description") or None,
        "credit_text": data.get("creditText") or None,
        "copyright_notice": data.get("copyrightNotice") or data.get("license") or None,
        "tracks": tracks,
        "status": "done",
        "error_message": None,
    }


def main():
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("Faltan las variables CATALOG_SUPABASE_URL o CATALOG_SUPABASE_KEY.")

    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    response = supabase.table(TABLE_NAME).select("*").eq("status", "pending").execute()
    rows = response.data or []

    if not rows:
        print("No hay filas con status='pending' en test_bandcamp.")
        return

    print(f"Procesando {len(rows)} registros pendientes...")

    for row in rows:
        row_id = row["id"]
        artista = (row.get("query_artist") or "").strip()
        titulo = (row.get("query_title") or "").strip()
        print(f"-> Buscando: {artista} - {titulo}")

        try:
            url_encontrada = buscar_url_bandcamp(artista, titulo)
            if not url_encontrada:
                supabase.table(TABLE_NAME).update({
                    "status": "not_found",
                    "error_message": "No se encontró álbum coincidente en Bandcamp."
                }).eq("id", row_id).execute()
                print("   No encontrado.")
                continue

            payload = extraer_ficha_bandcamp(url_encontrada)
            supabase.table(TABLE_NAME).update(payload).eq("id", row_id).execute()
            print(f"   Guardado OK: {url_encontrada}")

        except Exception as e:
            supabase.table(TABLE_NAME).update({
                "status": "error",
                "error_message": str(e)
            }).eq("id", row_id).execute()
            print(f"   Error: {e}")

        time.sleep(2)


if __name__ == "__main__":
    main()
