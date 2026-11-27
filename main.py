from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import httpx
from bs4 import BeautifulSoup

app = FastAPI(title="Wysnime API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

CONFIG_RAW_URL = "https://raw.githubusercontent.com/wysnew/wysnime-backend/main/config.json"

async def get_config():
    async with httpx.AsyncClient(timeout=10) as client:
        res = await client.get(CONFIG_RAW_URL)
        return res.json()

@app.get("/")
def root():
    return {"status": "Wysnime Backend Aktif", "source": "Otakudesu"}

# 1. Cari Anime di Otakudesu
@app.get("/search")
async def search_anime(q: str):
    cfg = await get_config()
    base_url = cfg["source_url"].rstrip("/")
    headers = {"User-Agent": cfg["user_agent"]}

    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=15) as client:
        resp = await client.get(f"{base_url}/?s={q}&post_type=anime")
        if resp.status_code != 200:
            raise HTTPException(status_code=resp.status_code, detail="Gagal mengakses web sumber")

        soup = BeautifulSoup(resp.text, "html.parser")
        results = []

        for item in soup.select("ul.chivsrc li"):
            link_tag = item.select_one("h2 a")
            img_tag = item.select_one("img")
            if link_tag:
                results.append({
                    "title": link_tag.get_text(strip=True),
                    "url": link_tag.get("href"),
                    "poster": img_tag.get("src") if img_tag else ""
                })

        return {"query": q, "total": len(results), "results": results}

# 2. Ambil Daftar Episode Anime
@app.get("/episodes")
async def get_episodes(url: str):
    cfg = await get_config()
    headers = {"User-Agent": cfg["user_agent"]}

    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=15) as client:
        resp = await client.get(url)
        soup = BeautifulSoup(resp.text, "html.parser")

        episodes = []
        for a in soup.select(".episodelist ul li a"):
            href = a.get("href", "")
            # Lewati link download batch agar hanya episode tontonan yang masuk
            if "/batch/" in href or not href:
                continue
            episodes.append({
                "title": a.get_text(strip=True),
                "url": href
            })

        return {"total": len(episodes), "episodes": episodes}

# 3. Ambil Link Video Player dari Halaman Episode
@app.get("/stream")
async def get_stream(episode_url: str):
    cfg = await get_config()
    headers = {
        "User-Agent": cfg["user_agent"],
        "Referer": cfg["source_url"]
    }

    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=15) as client:
        resp = await client.get(episode_url)
        soup = BeautifulSoup(resp.text, "html.parser")

        # Cek direct video (.mp4 / .m3u8) terlebih dahulu
        video_src = soup.select_one("video source")
        if video_src and video_src.get("src"):
            return {"type": "direct", "stream_url": video_src["src"]}

        # Cek iframe embed bawaan Otakudesu
        iframe = soup.select_one("#embed_holder iframe, .responsive-embed-stream iframe, iframe")
        if iframe and iframe.get("src"):
            src = iframe["src"]
            if src.startswith("//"):
                src = "https:" + src
            return {"type": "iframe", "stream_url": src}

        raise HTTPException(status_code=404, detail="Player video tidak ditemukan di halaman ini")
          
