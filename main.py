import time
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Wysnime API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

CONFIG_RAW_URL = "https://raw.githubusercontent.com/wysnew/wysnime-backend/main/config.json"

DEFAULT_CONFIG = {
    "source_url": "https://otakudesu.blog",
    "user_agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
}

_config_cache = {"data": None, "ts": 0.0}
CONFIG_TTL = 300  # detik


async def get_config():
    """Ambil config dari GitHub, di-cache 5 menit, fallback ke default kalau gagal."""
    now = time.time()
    if _config_cache["data"] and now - _config_cache["ts"] < CONFIG_TTL:
        return _config_cache["data"]
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            res = await client.get(CONFIG_RAW_URL)
            res.raise_for_status()
            cfg = {**DEFAULT_CONFIG, **res.json()}
    except Exception:
        cfg = _config_cache["data"] or DEFAULT_CONFIG
    _config_cache["data"] = cfg
    _config_cache["ts"] = now
    return cfg


def build_headers(cfg, referer=None):
    return {
        "User-Agent": cfg["user_agent"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer or cfg["source_url"].rstrip("/") + "/",
    }


def parse_episodes(html: str, page_url: str):
    """Parse daftar episode dengan beberapa selector cadangan."""
    soup = BeautifulSoup(html, "html.parser")

    selectors = [
        ".episodelist ul li a",
        ".episodelist li a",
        "div.episodelist a",
        "#venkonten .episodelist a",
        'a[href*="/episode/"]',
    ]

    episodes, seen = [], set()
    used = None
    for sel in selectors:
        found = soup.select(sel)
        for a in found:
            href = (a.get("href") or "").strip()
            if not href or href.startswith("#"):
                continue
            href = urljoin(page_url, href)
            low = href.lower()
            # lewati batch / lengkap (paket download), cuma ambil episode tontonan
            if "/batch/" in low or "/lengkap/" in low:
                continue
            if href in seen:
                continue
            seen.add(href)
            episodes.append({"title": a.get_text(strip=True), "url": href})
        if episodes:
            used = sel
            break
    return episodes, used, soup


# ---------------------------------------------------------------------------
@app.get("/")
def root():
    return {"status": "Wysnime Backend Aktif", "source": "Otakudesu"}


# 1. Cari Anime
@app.get("/search")
async def search_anime(q: str):
    cfg = await get_config()
    base_url = cfg["source_url"].rstrip("/")

    async with httpx.AsyncClient(
        headers=build_headers(cfg), follow_redirects=True, timeout=15
    ) as client:
        resp = await client.get(
            f"{base_url}/", params={"s": q, "post_type": "anime"}
        )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=resp.status_code, detail="Gagal mengakses web sumber"
            )

        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        for item in soup.select("ul.chivsrc li"):
            link_tag = item.select_one("h2 a")
            img_tag = item.select_one("img")
            if link_tag:
                results.append(
                    {
                        "title": link_tag.get_text(strip=True),
                        "url": link_tag.get("href"),
                        "poster": img_tag.get("src") if img_tag else "",
                    }
                )
        return {"query": q, "total": len(results), "results": results}


# 2. Daftar Episode  (tambah &debug=1 untuk lihat apa yang diterima server)
@app.get("/episodes")
async def get_episodes(url: str, debug: int = 0):
    cfg = await get_config()

    try:
        async with httpx.AsyncClient(
            headers=build_headers(cfg), follow_redirects=True, timeout=20
        ) as client:
            resp = await client.get(url)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Gagal menghubungi sumber: {e}")

    if resp.status_code != 200:
        _s = BeautifulSoup(resp.text, "html.parser")
        raise HTTPException(
            status_code=resp.status_code,
            detail={
                "message": f"Sumber membalas HTTP {resp.status_code}",
                "page_title": _s.title.get_text(strip=True) if _s.title else "",
                "server": resp.headers.get("server", ""),
                "cf_ray": resp.headers.get("cf-ray", ""),
                "html_preview": resp.text[:300],
            },
        )

    episodes, used, soup = parse_episodes(resp.text, str(resp.url))

    out = {"total": len(episodes), "episodes": episodes}
    if debug or not episodes:
        title_tag = soup.title.get_text(strip=True) if soup.title else ""
        out["debug"] = {
            "http_status": resp.status_code,
            "final_url": str(resp.url),
            "html_length": len(resp.text),
            "page_title": title_tag,
            "selector_used": used,
            "count_episodelist_div": len(soup.select(".episodelist")),
            "count_links_with_episode": len(soup.select('a[href*="/episode/"]')),
            "html_preview": resp.text[:400],
        }
    return out


# 3. Link Video dari Halaman Episode
@app.get("/stream")
async def get_stream(episode_url: str):
    cfg = await get_config()

    try:
        async with httpx.AsyncClient(
            headers=build_headers(cfg), follow_redirects=True, timeout=20
        ) as client:
            resp = await client.get(episode_url)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Gagal menghubungi sumber: {e}")

    if resp.status_code != 200:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"Sumber membalas HTTP {resp.status_code}",
        )

    page_url = str(resp.url)
    soup = BeautifulSoup(resp.text, "html.parser")

    # 1) direct video
    video_src = soup.select_one("video source, video[src]")
    if video_src and video_src.get("src"):
        return {"type": "direct", "stream_url": urljoin(page_url, video_src["src"])}

    # 2) iframe embed bawaan
    iframe = soup.select_one(
        "#embed_holder iframe, .responsive-embed-stream iframe, iframe[src]"
    )
    if iframe and iframe.get("src"):
        src = iframe["src"]
        if src.startswith("//"):
            src = "https:" + src
        return {"type": "iframe", "stream_url": urljoin(page_url, src)}

    raise HTTPException(status_code=404, detail="Player video tidak ditemukan di halaman ini")
