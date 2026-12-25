"""Persistent Chrome Browser Automation & Task Verification Engine (JARVIS 2.0).

Uses Playwright with the user's installed Google Chrome (``channel="chrome"``)
and a persistent profile at ``~/.openjarvis/browser_profile`` so YouTube,
Netflix, and WhatsApp Web logins persist safely across sessions.

All Playwright work runs on a single dedicated worker thread so sync
Playwright never collides with FastAPI's asyncio loop.

Security & honesty guarantees:
- Respects DRM, authentication, and subscription boundaries.
- Never sends WhatsApp messages without explicit confirmation.
- Never guesses a WhatsApp contact when multiple similar matches exist.
- Never claims a video/movie is playing unless URL/DOM verification succeeds.
"""

from __future__ import annotations

import concurrent.futures
import queue
import threading
import time
import urllib.parse
from typing import Any, Callable

from openjarvis.jarvis_core.config import OJ_DIR
from openjarvis.jarvis_core.memory_db import log_activity

BROWSER_PROFILE_DIR = OJ_DIR / "browser_profile"


class BrowserController:
    """Thread-safe singleton wrapping a single persistent Playwright Chrome context."""

    def __init__(self) -> None:
        self._cmd_q: queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future[Any]] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pw = None
        self._ctx = None
        self._pages: dict[str, Any] = {}  # logical tab name -> Page

        # Active contextual state for resolving "it" / follow-up commands
        self.context: dict[str, Any] = {
            "active_platform": "",
            "active_url": "",
            "active_title": "",
            "youtube_video_id": "",
            "youtube_title": "",
            "youtube_channel": "",
            "netflix_title": "",
            "whatsapp_draft_contact": "",
            "whatsapp_draft_text": "",
            "last_sources": [],
        }

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._worker_loop, name="jarvis-browser", daemon=True)
            self._thread.start()

    def _worker_loop(self) -> None:
        while True:
            item = self._cmd_q.get()
            if item is None:
                break
            fn, fut = item
            try:
                res = fn()
                fut.set_result(res)
            except Exception as exc:
                fut.set_exception(exc)

    def _run(self, fn: Callable[[], Any], timeout: float = 45.0) -> Any:
        self._ensure_worker()
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._cmd_q.put((fn, fut))
        return fut.result(timeout=timeout)

    def _ensure_context(self):
        if self._ctx is not None:
            try:
                _ = self._ctx.pages
                return self._ctx
            except Exception:
                self._ctx = None
                self._pages.clear()
        import socket
        import subprocess
        from playwright.sync_api import sync_playwright

        BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        if self._pw is None:
            self._pw = sync_playwright().start()

        def _cdp_ready() -> bool:
            try:
                with socket.create_connection(("127.0.0.1", 9222), timeout=0.6):
                    return True
            except OSError:
                return False

        if not _cdp_ready():
            import ctypes
            import ctypes.wintypes as wintypes

            class _STARTUPINFOW(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                    ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
                ]

            class _PROCESS_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
                ]

            chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
            cmd_line = (
                f'"{chrome_exe}" --remote-debugging-port=9222 '
                f'--user-data-dir="{BROWSER_PROFILE_DIR}" '
                '--no-first-run --no-default-browser-check --start-maximized --new-window "https://www.youtube.com"'
            )
            si = _STARTUPINFOW()
            si.cb = ctypes.sizeof(si)
            si.lpDesktop = "WinSta0\\Default"
            si.dwFlags = 1  # STARTF_USESHOWWINDOW
            si.wShowWindow = 3  # SW_MAXIMIZE
            pi = _PROCESS_INFORMATION()
            ok = ctypes.windll.kernel32.CreateProcessW(
                None, cmd_line, None, None, False, 0x00000200, None, None, ctypes.byref(si), ctypes.byref(pi)
            )
            if not ok:
                subprocess.Popen(
                    [
                        chrome_exe,
                        "--remote-debugging-port=9222",
                        f"--user-data-dir={BROWSER_PROFILE_DIR}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--start-maximized",
                        "--new-window",
                        "https://www.youtube.com",
                    ],
                    close_fds=True,
                )
            for _ in range(24):
                if _cdp_ready():
                    break
                time.sleep(0.25)

        if _cdp_ready():
            browser = self._pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
            self._ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            return self._ctx

        # Fallback if CDP port was unavailable
        self._ctx = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(BROWSER_PROFILE_DIR),
            channel="chrome",
            headless=False,
            no_viewport=True,
            args=["--autoplay-policy=no-user-gesture-required", "--start-maximized"],
        )
        return self._ctx

    def _get_page(self, slot: str):
        ctx = self._ensure_context()
        page = self._pages.get(slot)
        if page is not None:
            try:
                if not page.is_closed():
                    return page
            except Exception:
                pass
        # Reuse blank initial tab when possible
        for p in ctx.pages:
            try:
                if p.url in ("about:blank", "chrome://newtab/", "") and p not in self._pages.values():
                    self._pages[slot] = p
                    return p
            except Exception:
                pass
        page = ctx.new_page()
        self._pages[slot] = page
        return page

    def get_context(self) -> dict[str, Any]:
        return dict(self.context)

    # ------------------------------------------------------------------
    # Generic safe navigation
    # ------------------------------------------------------------------
    def open_url(self, url: str, slot: str = "web") -> dict[str, Any]:
        def _do():
            page = self._get_page(slot)
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.bring_to_front()
            except Exception:
                pass
            title = ""
            try:
                title = page.title()
            except Exception:
                pass
            self.context["active_platform"] = slot
            self.context["active_url"] = page.url
            self.context["active_title"] = title
            log_activity("browser_open", page.url, "ok", title[:120])
            return {"ok": True, "verified": True, "url": page.url, "title": title}

        return self._run(_do)

    # ------------------------------------------------------------------
    # YouTube Playback & Verification
    # ------------------------------------------------------------------
    def youtube_play(self, url: str, expected_id: str = "", expected_title: str = "", channel: str = "") -> dict[str, Any]:
        def _do():
            page = self._get_page("youtube")
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.bring_to_front()
            except Exception:
                pass
            # Give player a moment to mount
            try:
                page.wait_for_selector("video", timeout=10000)
            except Exception:
                pass
            time.sleep(1.0)
            # Ensure playback starts if paused
            play_state = page.evaluate(
                """() => {
                    const v = document.querySelector('video');
                    if (!v) return { hasVideo: false, paused: null, title: document.title };
                    if (v.paused) { v.play().catch(() => {}); }
                    return { hasVideo: true, paused: v.paused, muted: v.muted, title: document.title, href: location.href };
                }"""
            )
            cur_url = page.url
            title = str(play_state.get("title") or expected_title or "").replace(" - YouTube", "").strip()
            verified = bool(
                play_state.get("hasVideo")
                and ("watch?v=" in cur_url)
                and (not expected_id or expected_id in cur_url)
            )
            self.context.update({
                "active_platform": "youtube",
                "active_url": cur_url,
                "active_title": title,
                "youtube_video_id": expected_id,
                "youtube_title": title,
                "youtube_channel": channel,
            })
            log_activity("youtube_play", cur_url, "ok" if verified else "partial", title[:120])
            return {
                "ok": True,
                "verified": verified,
                "url": cur_url,
                "title": title,
                "channel": channel,
                "has_video": bool(play_state.get("hasVideo")),
            }

        return self._run(_do)

    def youtube_control(self, action: str) -> dict[str, Any]:
        act = (action or "").lower().strip()

        def _do():
            page = self._pages.get("youtube")
            if page is None or page.is_closed():
                return {"ok": False, "verified": False, "message": "No YouTube video is currently open, Boss."}
            try:
                page.bring_to_front()
            except Exception:
                pass
            if act == "pause":
                res = page.evaluate(
                    """() => { const v = document.querySelector('video'); if (!v) return { ok:false }; v.pause(); return { ok:true, paused:v.paused }; }"""
                )
                return {"ok": bool(res.get("ok")), "verified": bool(res.get("paused")), "action": "pause"}
            if act in ("resume", "play"):
                res = page.evaluate(
                    """() => { const v = document.querySelector('video'); if (!v) return { ok:false }; v.play().catch(()=>{}); return { ok:true, paused:v.paused }; }"""
                )
                return {"ok": bool(res.get("ok")), "verified": not bool(res.get("paused")), "action": "resume"}
            if act in ("fullscreen", "full_screen"):
                # Try YouTube fullscreen button first (works cleanly with user activation policy)
                try:
                    btn = page.locator("button.ytp-fullscreen-button").first
                    if btn.count() > 0:
                        btn.click(timeout=3000)
                    else:
                        page.keyboard.press("f")
                except Exception:
                    page.keyboard.press("f")
                time.sleep(0.4)
                is_fs = page.evaluate("() => Boolean(document.fullscreenElement)")
                return {"ok": True, "verified": bool(is_fs), "action": "fullscreen"}
            if act == "exit_fullscreen":
                try:
                    is_fs = page.evaluate("() => { if (document.fullscreenElement) { document.exitFullscreen().catch(()=>{}); return true; } return false; }")
                    if is_fs:
                        time.sleep(0.3)
                except Exception:
                    page.keyboard.press("Escape")
                still_fs = page.evaluate("() => Boolean(document.fullscreenElement)")
                return {"ok": True, "verified": not bool(still_fs), "action": "exit_fullscreen"}
            if act == "next":
                old_url = page.url
                try:
                    btn = page.locator("a.ytp-next-button").first
                    if btn.count() > 0:
                        btn.click(timeout=3000)
                    else:
                        page.keyboard.press("Shift+N")
                except Exception:
                    page.keyboard.press("Shift+N")
                time.sleep(1.5)
                new_url = page.url
                new_title = page.title().replace(" - YouTube", "").strip()
                self.context["active_url"] = new_url
                self.context["active_title"] = new_title
                self.context["youtube_title"] = new_title
                return {"ok": True, "verified": new_url != old_url, "url": new_url, "title": new_title, "action": "next"}
            if act == "mute":
                res = page.evaluate("""() => { const v = document.querySelector('video'); if (!v) return { ok:false }; v.muted = true; return { ok:true, muted:v.muted }; }""")
                return {"ok": bool(res.get("ok")), "verified": bool(res.get("muted")), "action": "mute"}
            if act == "unmute":
                res = page.evaluate("""() => { const v = document.querySelector('video'); if (!v) return { ok:false }; v.muted = false; return { ok:true, muted:v.muted }; }""")
                return {"ok": bool(res.get("ok")), "verified": not bool(res.get("muted")), "action": "unmute"}
            return {"ok": False, "verified": False, "message": f"Unsupported YouTube control '{act}'."}

        return self._run(_do)

    # ------------------------------------------------------------------
    # Netflix Search & Play (respects auth & DRM — never bypasses!)
    # ------------------------------------------------------------------
    def netflix_action(self, title: str = "", action: str = "play") -> dict[str, Any]:
        act = (action or "play").lower().strip()
        q = (title or "").strip()

        def _do():
            page = self._get_page("netflix")
            if act == "continue_watching":
                target_url = "https://www.netflix.com/browse"
            elif q:
                target_url = "https://www.netflix.com/search?q=" + urllib.parse.quote(q)
            else:
                target_url = "https://www.netflix.com/browse"

            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.bring_to_front()
            except Exception:
                pass
            time.sleep(2.0)

            cur_url = page.url.lower()
            if "/login" in cur_url or "signin" in cur_url:
                log_activity("netflix", q or act, "needs_login")
                return {
                    "ok": False,
                    "needs_login": True,
                    "verified": False,
                    "url": page.url,
                    "message": "Boss, please sign in to Netflix in the Chrome window I opened, then ask me again.",
                }

            self.context["active_platform"] = "netflix"
            self.context["active_url"] = page.url

            if act in ("continue_watching", "browse"):
                return {
                    "ok": True,
                    "verified": True,
                    "url": page.url,
                    "message": "Netflix is open in Chrome, Boss. Ready for you to continue watching.",
                }

            # Inspect real search result cards
            results = page.evaluate(
                """() => {
                    const out = [];
                    const seen = new Set();
                    const links = document.querySelectorAll('a[href*="/watch/"], a[href*="/title/"], .title-card a, [data-uia*="title-card"] a');
                    for (const a of links) {
                        const href = a.href || '';
                        const aria = (a.getAttribute('aria-label') || a.innerText || '').trim();
                        if (!aria || !href || seen.has(aria.toLowerCase())) continue;
                        seen.add(aria.toLowerCase());
                        out.push({ title: aria, href });
                        if (out.length >= 8) break;
                    }
                    return out;
                }"""
            )
            if not results:
                log_activity("netflix_search", q, "not_found")
                return {
                    "ok": False,
                    "verified": True,
                    "url": page.url,
                    "candidates": [],
                    "message": f"Boss, I searched Netflix for '{q}', but it doesn't appear to be available in your Netflix catalogue.",
                }

            if act in ("search", "genre"):
                names = [r["title"] for r in results[:5]]
                return {
                    "ok": True,
                    "verified": True,
                    "url": page.url,
                    "candidates": names,
                    "message": f"Here's what I found on Netflix for '{q}': {', '.join(names)}.",
                }

            # Play mode: pick exact match or clearly ask if ambiguous
            ql = q.lower()
            exact = [r for r in results if r["title"].lower() == ql]
            close = [r for r in results if ql in r["title"].lower()]
            chosen = exact[0] if exact else (close[0] if len(close) == 1 else (results[0] if len(results) == 1 else None))

            if chosen is None:
                names = [r["title"] for r in (close or results)[:4]]
                return {
                    "ok": False,
                    "ambiguous": True,
                    "verified": True,
                    "url": page.url,
                    "candidates": names,
                    "message": f"I found a few matches for '{q}' on Netflix, Boss: {', '.join(names)}. Which one would you like?",
                }

            page.goto(chosen["href"], wait_until="domcontentloaded", timeout=25000)
            time.sleep(2.0)
            # Click Play button if landed on title detail modal
            clicked_play = False
            try:
                play_btn = page.locator('a[data-uia*="play-button"], button[data-uia*="play-button"], button:has-text("Play")').first
                if play_btn.count() > 0:
                    play_btn.click(timeout=4000)
                    clicked_play = True
                    time.sleep(1.5)
            except Exception:
                pass
            playing = "/watch/" in page.url.lower()
            self.context["active_url"] = page.url
            self.context["netflix_title"] = chosen["title"]
            self.context["active_title"] = chosen["title"]
            log_activity("netflix_play", chosen["title"], "ok" if playing else "opened", page.url)
            if playing:
                return {
                    "ok": True,
                    "verified": True,
                    "title": chosen["title"],
                    "url": page.url,
                    "message": f"Playing {chosen['title']} on Netflix, Boss.",
                }
            return {
                "ok": True,
                "verified": clicked_play,
                "title": chosen["title"],
                "url": page.url,
                "message": f"I opened {chosen['title']} on Netflix, Boss. Press Play if playback didn't start automatically.",
            }

        return self._run(_do, timeout=50.0)

    # ------------------------------------------------------------------
    # WhatsApp Web Drafting & Confirmation-Gated Sending
    # ------------------------------------------------------------------
    def whatsapp_draft(self, contact_query: str, message_text: str) -> dict[str, Any]:
        cq = (contact_query or "").strip()
        msg = (message_text or "").strip()

        def _do():
            page = self._get_page("whatsapp")
            if "web.whatsapp.com" not in (page.url or ""):
                page.goto("https://web.whatsapp.com", wait_until="domcontentloaded", timeout=30000)
            try:
                page.bring_to_front()
            except Exception:
                pass
            # Wait briefly for either chat search box or QR canvas
            logged_in = False
            for _ in range(16):
                has_search = page.locator('#side [contenteditable="true"]').count() > 0
                if has_search:
                    logged_in = True
                    break
                time.sleep(0.5)
            if not logged_in:
                log_activity("whatsapp_draft", cq, "needs_login")
                return {
                    "ok": False,
                    "needs_login": True,
                    "verified": False,
                    "draft_text": msg,
                    "recipient": cq,
                    "message": "Boss, please scan the QR code to log in to WhatsApp Web in Chrome, then tell me again. Here is your drafted message ready: " + msg,
                }

            # Search contact cleanly
            search_box = page.locator('#side [contenteditable="true"]').first
            search_box.click()
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            search_box.fill(cq)
            time.sleep(1.2)

            # Inspect visible contact matches
            matches = page.evaluate(
                """() => {
                    const out = [];
                    const seen = new Set();
                    const spans = document.querySelectorAll('#pane-side span[title]');
                    for (const sp of spans) {
                        const t = (sp.getAttribute('title') || '').trim();
                        if (!t || seen.has(t.toLowerCase())) continue;
                        seen.add(t.toLowerCase());
                        out.push(t);
                        if (out.length >= 6) break;
                    }
                    return out;
                }"""
            )
            cql = cq.lower()
            exact = [m for m in matches if m.lower() == cql]
            contains = [m for m in matches if cql in m.lower()]
            candidates = exact or contains

            if not candidates:
                log_activity("whatsapp_draft", cq, "not_found")
                return {
                    "ok": False,
                    "verified": True,
                    "draft_text": msg,
                    "message": f"Boss, I couldn't find a WhatsApp contact matching '{cq}'.",
                }
            if len(candidates) > 1 and not exact:
                return {
                    "ok": False,
                    "ambiguous": True,
                    "verified": True,
                    "candidates": candidates[:5],
                    "draft_text": msg,
                    "message": f"I found multiple WhatsApp contacts matching '{cq}', Boss: {', '.join(candidates[:5])}. Which one should I message?",
                }

            recipient = candidates[0]
            page.locator(f'#pane-side span[title="{recipient}"]').first.click(timeout=5000)
            time.sleep(0.8)

            # Fill composer WITHOUT sending!
            composer = page.locator('footer [contenteditable="true"]').first
            composer.click(timeout=5000)
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            composer.type(msg, delay=10)
            time.sleep(0.3)

            self.context["active_platform"] = "whatsapp"
            self.context["whatsapp_draft_contact"] = recipient
            self.context["whatsapp_draft_text"] = msg
            log_activity("whatsapp_draft", recipient, "ok", msg[:120])
            return {
                "ok": True,
                "verified": True,
                "recipient": recipient,
                "draft_text": msg,
                "message": f"Your message to {recipient} is typed and ready in WhatsApp Web, Boss. Shall I send it?",
            }

        return self._run(_do, timeout=50.0)

    def whatsapp_send_confirmed(self, expected_recipient: str, expected_text: str) -> dict[str, Any]:
        """ONLY call after explicit user confirmation token approval."""
        def _do():
            page = self._pages.get("whatsapp")
            if page is None or page.is_closed():
                return {"ok": False, "message": "WhatsApp Web tab is no longer open, Boss."}
            try:
                page.bring_to_front()
            except Exception:
                pass
            composer = page.locator('footer [contenteditable="true"]').first
            current_text = (composer.inner_text() or "").strip()
            if not current_text:
                composer.click(timeout=4000)
                composer.type(expected_text, delay=8)
            page.keyboard.press("Enter")
            time.sleep(1.0)
            after_text = (composer.inner_text() or "").strip()
            sent = len(after_text) == 0
            self.context["whatsapp_draft_contact"] = ""
            self.context["whatsapp_draft_text"] = ""
            log_activity("whatsapp_send", expected_recipient, "ok" if sent else "partial", expected_text[:120])
            return {
                "ok": sent,
                "verified": sent,
                "message": (
                    f"Message sent to {expected_recipient}, Boss."
                    if sent
                    else f"I tried pressing Send for {expected_recipient}, Boss, please double-check WhatsApp Web."
                ),
            }

        return self._run(_do)

    def whatsapp_read_unread(self) -> dict[str, Any]:
        def _do():
            page = self._get_page("whatsapp")
            if "web.whatsapp.com" not in (page.url or ""):
                page.goto("https://web.whatsapp.com", wait_until="domcontentloaded", timeout=30000)
            has_search = False
            for _ in range(12):
                if page.locator('#side [contenteditable="true"]').count() > 0:
                    has_search = True
                    break
                time.sleep(0.5)
            if not has_search:
                return {
                    "ok": False,
                    "needs_login": True,
                    "message": "Boss, please log in to WhatsApp Web in Chrome first so I can check unread messages.",
                }
            rows = page.evaluate(
                """() => {
                    const out = [];
                    const items = document.querySelectorAll('#pane-side [role="listitem"]');
                    for (const el of items) {
                        const badge = el.querySelector('span[aria-label*="unread"]');
                        if (!badge) continue;
                        const titleEl = el.querySelector('span[title]');
                        const name = titleEl ? titleEl.getAttribute('title') : 'Unknown';
                        const preview = (el.innerText || '').replace(/\\n+/g, ' | ').slice(0, 140);
                        out.push({ name, preview });
                        if (out.length >= 6) break;
                    }
                    return out;
                }"""
            )
            if not rows:
                return {"ok": True, "verified": True, "unread": [], "message": "No unread WhatsApp chats right now, Boss."}
            return {"ok": True, "verified": True, "unread": rows}

        return self._run(_do, timeout=40.0)


# Shared singleton instance
browser_ctrl = BrowserController()
