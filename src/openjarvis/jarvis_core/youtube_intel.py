"""YouTube Intelligence module for JARVIS 2.0 (powered by yt-dlp).

Provides real YouTube search and latest-video lookup by creator without
requiring a YouTube Data API key or brittle HTML scraping.
"""

from __future__ import annotations

from typing import Any

try:
    import yt_dlp
except ImportError:
    yt_dlp = None  # type: ignore[assignment]


def _ydl_opts(extract_flat: bool = True, playlistend: int | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": "in_playlist" if extract_flat else False,
        "socket_timeout": 12,
    }
    if playlistend is not None:
        opts["playlistend"] = playlistend
    return opts


def _norm_entry(entry: dict[str, Any]) -> dict[str, Any]:
    vid_id = str(entry.get("id") or "").strip()
    url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
    if vid_id and ("watch?v=" not in url and not url.startswith("https://www.youtube.com/watch")):
        url = f"https://www.youtube.com/watch?v={vid_id}"
    return {
        "id": vid_id,
        "title": str(entry.get("title") or "").strip(),
        "url": url,
        "channel": str(entry.get("channel") or entry.get("uploader") or "").strip(),
        "channel_url": str(entry.get("channel_url") or entry.get("uploader_url") or "").strip(),
        "duration": entry.get("duration"),
        "view_count": entry.get("view_count"),
        "upload_date": str(entry.get("upload_date") or "").strip(),
    }


def search_videos(query: str, max_results: int = 5) -> dict[str, Any]:
    """Search YouTube videos by query using yt-dlp."""
    if yt_dlp is None:
        return {"ok": False, "videos": [], "error": "yt-dlp is not installed."}
    q = (query or "").strip()
    if not q:
        return {"ok": False, "videos": [], "error": "Empty YouTube search query."}
    n = max(1, min(10, int(max_results)))
    try:
        with yt_dlp.YoutubeDL(_ydl_opts(extract_flat=True)) as ydl:
            info = ydl.extract_info(f"ytsearch{n}:{q}", download=False)
        entries = info.get("entries") or []
        videos = [_norm_entry(e) for e in entries if isinstance(e, dict) and e.get("id")]
        return {"ok": bool(videos), "query": q, "videos": videos}
    except Exception as e:
        return {"ok": False, "query": q, "videos": [], "error": str(e)}


def find_latest_video(creator: str) -> dict[str, Any]:
    """Resolve a creator's YouTube channel and return their truly newest uploaded video."""
    if yt_dlp is None:
        return {"ok": False, "error": "yt-dlp is not installed."}
    name = (creator or "").strip()
    if not name:
        return {"ok": False, "error": "Missing creator name."}

    try:
        # Step 1: Search for a video by the creator to get the exact verified channel URL
        with yt_dlp.YoutubeDL(_ydl_opts(extract_flat=True)) as ydl:
            search_info = ydl.extract_info(f"ytsearch5:{name}", download=False)
        entries = [e for e in (search_info.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            return {"ok": False, "error": f"Could not find YouTube creator '{name}'."}

        name_l = name.lower().replace(" ", "")
        best = None
        for e in entries:
            ch = str(e.get("channel") or e.get("uploader") or "").lower().replace(" ", "")
            if name_l in ch or ch in name_l:
                best = e
                break
        if best is None:
            best = entries[0]

        channel_url = str(best.get("channel_url") or best.get("uploader_url") or "").strip()
        if not channel_url and best.get("id"):
            # Resolve full metadata for exact channel_url
            with yt_dlp.YoutubeDL(_ydl_opts(extract_flat=False)) as ydl:
                full_v = ydl.extract_info(f"https://www.youtube.com/watch?v={best['id']}", download=False)
            channel_url = str(full_v.get("channel_url") or full_v.get("uploader_url") or "").strip()

        if channel_url:
            videos_tab = channel_url.rstrip("/")
            if not videos_tab.endswith("/videos"):
                videos_tab += "/videos"
            # Step 2: Fetch the channel's /videos tab (newest uploads appear FIRST!)
            with yt_dlp.YoutubeDL(_ydl_opts(extract_flat=True, playlistend=3)) as ydl:
                tab_info = ydl.extract_info(videos_tab, download=False)
            tab_entries = [e for e in (tab_info.get("entries") or []) if isinstance(e, dict) and e.get("id")]
            if tab_entries:
                latest = _norm_entry(tab_entries[0])
                if not latest["channel"]:
                    latest["channel"] = str(tab_info.get("channel") or tab_info.get("title") or name).replace(" - Videos", "").strip()
                return {"ok": True, "creator": name, "video": latest, "verified_source": "channel_videos_tab"}

        # Fallback: top search entry
        return {"ok": True, "creator": name, "video": _norm_entry(best), "verified_source": "search_fallback"}
    except Exception as e:
        return {"ok": False, "creator": name, "error": str(e)}
