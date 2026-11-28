import base64
import json
import re
import time
from urllib.parse import urljoin, urlparse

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


# ---------------------------------------------------------------------------
# Mirror / pilihan server per episode
# ---------------------------------------------------------------------------
def _b64decode(text: str) -> bytes:
    text = (text or "").strip()
    return base64.b64decode(text + "=" * (-len(text) % 4))


def decode_token(token: str) -> dict:
    """data-content berisi base64 dari JSON, mis. {"id":73672,"i":0,"q":"360p"}"""
    return json.loads(_b64decode(token).decode("utf-8"))


def parse_mirrors(html: str):
    soup = BeautifulSoup(html, "html.parser")
    mirrors = []
    for ul in soup.select(".mirrorstream ul"):
        cls = " ".join(ul.get("class") or [])
        m = re.search(r"m(\d{3,4}p)", cls)
        quality = m.group(1) if m else ""
        for a in ul.select("li a[data-content]"):
            token = (a.get("data-content") or "").strip()
            if not token:
                continue
            mirrors.append(
                {
                    "quality": quality,
                    "server": a.get_text(strip=True),
                    "token": token,
                    "default": a.get("data-default") == "true",
                }
            )
    return mirrors


def extract_ajax_info(html: str, base: str):
    """Cari URL admin-ajax dan dua 'action' dari script halaman episode."""
    um = re.search(r"https?://[^\"'\s]+/wp-admin/admin-ajax\.php", html)
    ajax_url = um.group(0) if um else base + "/wp-admin/admin-ajax.php"

    nonce_action = None
    mirror_action = None
    for body in re.findall(r"data\s*:\s*\{([^{}]*)\}", html):
        am = re.search(r"[\"']?action[\"']?\s*:\s*[\"']([^\"']+)[\"']", body)
        if not am:
            continue
        if re.search(r"[\"']?\b(id|nonce)\b[\"']?\s*:", body):
            mirror_action = mirror_action or am.group(1)
        else:
            nonce_action = nonce_action or am.group(1)

    # Fallback: ambil semua 'action' (berurutan) dari blok script mirror
    if not nonce_action or not mirror_action:
        blocks = [
            b
            for b in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
            if "__x__nonce" in b or "mirrorstream" in b
        ]
        seen = []
        for b in blocks:
            for a in re.findall(
                r"[\"']?action[\"']?\s*:\s*[\"']([A-Za-z0-9_\-]{8,})[\"']", b
            ):
                if a not in seen:
                    seen.append(a)
        if not nonce_action and seen:
            nonce_action = seen[0]
        if not mirror_action:
            for a in seen:
                if a != nonce_action:
                    mirror_action = a
                    break
    return ajax_url, nonce_action, mirror_action


@app.get("/mirrors")
async def get_mirrors(episode_url: str):
    """Daftar server (mirror) yang tersedia untuk satu episode."""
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
    mirrors = parse_mirrors(resp.text)
    return {"total": len(mirrors), "mirrors": mirrors}


@app.get("/mirror")
async def get_mirror(episode_url: str, token: str, debug: int = 0):
    """Ambil link player untuk satu server (token dari /mirrors)."""
    cfg = await get_config()
    try:
        info = decode_token(token)
    except Exception:
        raise HTTPException(status_code=400, detail="Token mirror tidak valid")

    base = cfg["source_url"].rstrip("/")
    try:
        async with httpx.AsyncClient(
            headers=build_headers(cfg), follow_redirects=True, timeout=25
        ) as client:
            page = await client.get(episode_url)
            if page.status_code != 200:
                raise HTTPException(
                    status_code=page.status_code,
                    detail=f"Sumber membalas HTTP {page.status_code}",
                )

            ajax_url, nonce_action, mirror_action = extract_ajax_info(page.text, base)
            nonce_action = cfg.get("ajax_nonce_action") or nonce_action
            mirror_action = cfg.get("ajax_mirror_action") or mirror_action

            if not nonce_action or not mirror_action:
                found = re.findall(r"action\W{1,4}([A-Za-z0-9_]{16,})", page.text)
                raise HTTPException(
                    status_code=502,
                    detail={
                        "message": "Action AJAX tidak ditemukan di halaman",
                        "ajax_url": ajax_url,
                        "nonce_action": nonce_action,
                        "mirror_action": mirror_action,
                        "action_candidates": found[:6],
                    },
                )

            pu = urlparse(str(page.url))
            ah = {
                "Referer": str(page.url),
                "Origin": f"{pu.scheme}://{pu.netloc}",
                "X-Requested-With": "XMLHttpRequest",
            }

            r1 = await client.post(ajax_url, data={"action": nonce_action}, headers=ah)
            try:
                nonce = (r1.json() or {}).get("data", "")
            except Exception:
                raise HTTPException(
                    status_code=502,
                    detail={"message": "Respons nonce bukan JSON", "status": r1.status_code, "preview": r1.text[:200]},
                )

            r2 = await client.post(
                ajax_url,
                data={
                    "id": info.get("id"),
                    "i": info.get("i"),
                    "q": info.get("q"),
                    "nonce": nonce,
                    "action": mirror_action,
                },
                headers=ah,
            )
            try:
                enc = (r2.json() or {}).get("data", "")
            except Exception:
                raise HTTPException(
                    status_code=502,
                    detail={"message": "Respons mirror bukan JSON", "status": r2.status_code, "preview": r2.text[:200]},
                )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Gagal mengambil mirror: {e}")

    try:
        html = _b64decode(enc).decode("utf-8", errors="ignore")
    except Exception:
        raise HTTPException(status_code=502, detail="Data mirror tidak bisa di-decode")

    soup = BeautifulSoup(html, "html.parser")
    video_src = soup.select_one("video source, video[src]")
    if video_src and video_src.get("src"):
        return {"type": "direct", "stream_url": video_src["src"]}

    iframe = soup.select_one("iframe[src]")
    if iframe and iframe.get("src"):
        src = iframe["src"]
        if src.startswith("//"):
            src = "https:" + src
        out = {"type": "iframe", "stream_url": src}
        if debug:
            out["debug"] = {"info": info, "ajax_url": ajax_url}
        return out

    raise HTTPException(
        status_code=404,
        detail={"message": "Player tidak ditemukan di data mirror", "preview": html[:200]},
    )
