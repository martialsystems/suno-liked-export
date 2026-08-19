#!/usr/bin/env python3
# Copyright (c) 2026 Martial Systems LLC. All rights reserved.
"""Export liked clips from one private Suno workspace as flat MP3s.

Personal backup of your own account. Not affiliated with Suno.

    python suno_liked.py probe                  # main-library likes (or a named workspace)
    python suno_liked.py probe --workspace WID  # only if you created a named workspace
    python suno_liked.py download --max 10      # dry run onto the stick
    python suno_liked.py download               # remaining tracks
    python suno_liked.py verify
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
DEFAULT_PROFILE = ROOT / ".profile"
DEFAULT_STATE = ROOT / "state"
DEFAULT_LIBRARY = Path.cwd() / "Liked"
API_BASE = "https://studio-api.prod.suno.com"
API_HOSTS = (
    "https://studio-api.prod.suno.com",
    "https://studio-api.suno.ai",
)
TOKEN_MAX_AGE_S = 45
MAX_PAGES = 500
PAGE_SIZE = 50
CLEAN_PROBE_STOPS = frozenset(
    {"empty_page", "has_more_false", "no_new_ids", "repeated_page"}
)
PAGE_DELAY_S = 1.0
DOWNLOAD_DELAY_S = 3.0
TINY_BYTES = 50 * 1024
EXPECTED_DEFAULT = 3500
LOGIN_TIMEOUT_S = 600
WORKSPACE_WAIT_S = 600
HEARTBEAT_S = 5
UUID_FILENAME_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.[^.]+$",
    re.I,
)
FAT32_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

FETCH_JS = """
async ({ url, token }) => {
  try {
    const r = await fetch(url, { headers: { Authorization: `Bearer ${token}` } });
    return { status: r.status, body: await r.text() };
  } catch (e) {
    return { status: 0, body: String(e) };
  }
}
"""

CLERK_TOKEN_JS = """
async () => {
  try { return await window.Clerk?.session?.getToken(); }
  catch (e) { return null; }
}
"""


def log(msg: str) -> None:
    print(msg, flush=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def page_index(value: Any, default: int = 1) -> int:
    """Parse a page index. None uses default; 0 is kept (0-based feeds)."""
    if value is None:
        return default
    return int(value)


def resolve_probe_workspace(
    cli_workspace: str | None,
    url_wid: str | None,
    wait_workspace: bool,
) -> tuple[str | None, str]:
    """Pick a library source. Default is main; never auto-pick a named workspace."""
    if cli_workspace:
        return cli_workspace, "cli"
    if url_wid:
        return url_wid, "url"
    if wait_workspace:
        return None, "wait"
    return "main", "default"


def probe_exit_code(stopped: str | None, gap: int) -> int:
    """0 only on a clean stop with |gap| below one page."""
    if stopped not in CLEAN_PROBE_STOPS:
        return 3
    if abs(gap) >= PAGE_SIZE:
        return 3
    return 0


def parse_workspace_arg(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("empty workspace id")
    from_url = workspace_id_from_browser_url(text)
    if from_url:
        return from_url
    if text.startswith("http://") or text.startswith("https://"):
        raise ValueError(f"no workspace id in URL: {text}")
    return text


def workspace_id_from_browser_url(url: str) -> str | None:
    """Extract a workspace id from a live suno.com URL, or None."""
    text = (url or "").strip()
    if not text:
        return None
    try:
        parsed = urllib.parse.urlparse(text)
    except Exception:
        return None
    values = urllib.parse.parse_qs(parsed.query).get("wid") or []
    if values and values[0].strip():
        return values[0].strip()
    path = parsed.path or ""
    m = re.search(r"/project/([^/?#]+)", path)
    if m and m.group(1).strip():
        return m.group(1).strip().rstrip("/")
    return None


def url_is_suno_app(url: str) -> bool:
    """True when the tab is the Suno app, not Google/Clerk handshake."""
    try:
        parsed = urllib.parse.urlparse(url or "")
    except Exception:
        return False
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "suno.com":
        return False
    blob = f"{parsed.path}?{parsed.query}".lower()
    if "handshake" in blob or "clerk_hs" in blob:
        return False
    return True


def acquire_probe_lock(state_dir: Path) -> Path | None:
    """Return the pidfile path, or None if another probe is still alive."""
    state_dir.mkdir(parents=True, exist_ok=True)
    pid_path = state_dir / "probe.pid"
    if pid_path.exists():
        try:
            old = int(pid_path.read_text(encoding="utf-8").strip())
        except ValueError:
            old = 0
        if old:
            try:
                os.kill(old, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                log(f"A probe may already be running (pid {old}). Do not rerun; watch that terminal.")
                return None
            else:
                log(f"A probe is already running (pid {old}). Do not rerun; watch that terminal.")
                return None
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    return pid_path


def fat32_name(title: str, clip_id: str, ext: str = ".mp3") -> str:
    """Build a FAT32-safe filename that still carries the full clip UUID."""
    t = unicodedata.normalize("NFC", title or "")
    t = "".join(ch for ch in t if not (0x0300 <= ord(ch) <= 0x036F))
    t = FAT32_BAD.sub("-", t)
    t = re.sub(r"\s+", " ", t).strip(" .")
    if not t:
        t = "untitled"
    suffix = f"-{clip_id}{ext}"
    max_base = 255 - len(suffix)
    if max_base < 1:
        return f"{clip_id}{ext}"[:255]
    t = t[:max_base].rstrip(" .") or "untitled"
    return t + suffix


def clip_id_from_filename(name: str) -> str | None:
    m = UUID_FILENAME_RE.search(name)
    return m.group(1).lower() if m else None


def unwrap_clip(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    clip = raw["clip"] if isinstance(raw.get("clip"), dict) and raw["clip"].get("id") else raw
    cid = clip.get("id") or clip.get("clip_id")
    if not cid:
        return None
    out = dict(clip)
    out["id"] = str(cid)
    return out


def extract_clips(data: Any) -> list[dict]:
    found: list[dict] = []
    if isinstance(data, list):
        source = data
    elif isinstance(data, dict):
        source = None
        for key in (
            "project_clips",
            "playlist_clips",
            "pinned_clips",
            "clips",
            "results",
            "items",
            "songs",
            "tracks",
        ):
            if isinstance(data.get(key), list):
                source = data[key]
                break
        if source is None and data.get("id"):
            source = [data]
        if source is None:
            source = []
    else:
        source = []
    for item in source:
        clip = unwrap_clip(item)
        if clip:
            found.append(clip)
    return found


def clip_is_liked(clip: dict) -> bool:
    if clip.get("is_liked") is True:
        return True
    reaction = clip.get("reaction")
    if isinstance(reaction, str) and reaction.upper() in {"L", "LIKE"}:
        return True
    if isinstance(reaction, dict):
        rtype = str(reaction.get("reaction_type") or reaction.get("type") or "")
        if rtype.upper() in {"L", "LIKE"}:
            return True
    vote = clip.get("vote") or (clip.get("metadata") or {}).get("vote")
    return vote in {"up", "like", "LIKE"}


def clip_to_track(clip: dict) -> dict:
    cid = str(clip["id"])
    md = clip.get("metadata") or {}
    audio = clip.get("audio_url") or f"https://cdn1.suno.ai/{cid}.mp3"
    return {
        "id": cid,
        "title": (clip.get("title") or "").strip() or f"untitled-{cid[:8]}",
        "audio_url": audio,
        "created_at": clip.get("created_at"),
        "liked": clip_is_liked(clip),
        "artist": (clip.get("display_name") or "").strip() or None,
        "image_url": clip.get("image_large_url") or clip.get("image_url"),
        "status": clip.get("status") or "complete",
        "duration": md.get("duration"),
    }


def stop_reason(
    page_ids: list[str],
    prev_ids: list[str] | None,
    has_more: Any,
    new_unique: int,
    page_index: int,
) -> str | None:
    if not page_ids:
        return "empty_page"
    if prev_ids is not None and page_ids == prev_ids:
        return "repeated_page"
    if has_more is False:
        return "has_more_false"
    if page_index > 0 and new_unique == 0:
        return "no_new_ids"
    return None


def score_strategy(page1: list[dict], page2: list[dict] | None) -> dict:
    ids1 = [c["id"] for c in page1]
    ids2 = [c["id"] for c in page2] if page2 is not None else []
    n = len(page1)
    liked_n = sum(1 for c in page1 if clip_is_liked(c))
    paginates = bool(ids2) and ids2 != ids1
    liked_ratio = (liked_n / n) if n else 0.0
    score = 0.0
    if n:
        score += 1.0
    if paginates:
        score += 3.0
    score += liked_ratio * 4.0
    score += min(n, PAGE_SIZE) / PAGE_SIZE
    return {
        "n": n,
        "liked_n": liked_n,
        "liked_ratio": liked_ratio,
        "paginates": paginates,
        "score": score,
        "page2_n": len(ids2),
    }


def summarize_tracks(tracks: list[dict]) -> dict:
    liked = [t for t in tracks if t.get("liked")]
    return {
        "count": len(tracks),
        "flagged_liked": len(liked),
        "first_title": tracks[0]["title"] if tracks else None,
        "last_title": tracks[-1]["title"] if tracks else None,
    }


def library_index(library: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    if not library.is_dir():
        return index
    for path in library.iterdir():
        if not path.is_file():
            continue
        if path.name.startswith("._") or path.name == "_manifest.json":
            continue
        if path.suffix.lower() not in {".mp3", ".m4a", ".wav", ".ogg"}:
            continue
        cid = clip_id_from_filename(path.name)
        if cid:
            index[cid] = path
    return index


def verify_library(manifest: dict, library: Path, tiny_bytes: int = TINY_BYTES) -> dict:
    tracks = manifest.get("tracks") or []
    wanted = {str(t["id"]).lower(): t for t in tracks if t.get("id")}
    on_disk = library_index(library)
    missing = sorted(cid for cid in wanted if cid not in on_disk)
    extra = sorted(cid for cid in on_disk if cid not in wanted)
    tiny: list[dict] = []
    ok: list[str] = []
    for cid, path in sorted(on_disk.items()):
        if cid not in wanted:
            continue
        size = path.stat().st_size
        if size < tiny_bytes:
            tiny.append({"id": cid, "path": str(path), "bytes": size})
        else:
            ok.append(cid)
    return {
        "wanted": len(wanted),
        "on_disk": len(on_disk),
        "ok": len(ok),
        "missing": missing,
        "tiny": tiny,
        "extra": extra,
        "library": str(library),
    }


def fallback_audio_url(clip_id: str, stored: str | None) -> list[str]:
    urls: list[str] = []
    if stored:
        urls.append(stored)
    default = f"https://cdn1.suno.ai/{clip_id}.mp3"
    if default not in urls:
        urls.append(default)
    return urls


# ---------------------------------------------------------------------------
# Session / API (Camoufox loaded lazily so unit tests stay import-safe)
# ---------------------------------------------------------------------------


class TokenCatcher:
    def __init__(self, page):
        self.page = page
        self.token = None
        self.ts = 0.0
        page.on("request", self._on_request)

    def _on_request(self, request):
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            self.token = auth[7:]
            self.ts = time.time()

    def fresh(self):
        if self.token and time.time() - self.ts < TOKEN_MAX_AGE_S:
            return self.token
        try:
            token = self.page.evaluate(CLERK_TOKEN_JS)
            if token:
                self.token = token
                self.ts = time.time()
                return token
        except Exception:
            pass
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=60_000)
        except Exception:
            pass
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.token and time.time() - self.ts < TOKEN_MAX_AGE_S:
                return self.token
            self.page.wait_for_timeout(500)
        return self.token


def _page_url(page) -> str:
    try:
        return page.url or ""
    except Exception:
        return ""


def ensure_logged_in(page, catcher: TokenCatcher, headless: bool) -> bool:
    """Wait until the tab is the Suno app and a Bearer token exists.

    A Clerk handshake can emit a Bearer token before Google login finishes.
    Treating that as logged-in closes the window mid-OAuth.
    """
    log("Keep this terminal open. The Camoufox window is the login browser.")
    log("Like counts appear only after a workspace is selected. Do not rerun.")
    try:
        page.goto("https://suno.com/me", wait_until="domcontentloaded", timeout=60_000)
    except Exception:
        pass
    timeout = 25 if headless else LOGIN_TIMEOUT_S
    deadline = time.time() + timeout
    last_beat = 0.0
    while time.time() < deadline:
        url = _page_url(page)
        ready = bool(catcher.token) and url_is_suno_app(url)
        now = time.time()
        if now - last_beat >= HEARTBEAT_S:
            last_beat = now
            left = int(deadline - now)
            log(f"  waiting for login ({left}s left). url={url or '(blank)'}")
        if ready:
            log("Login looks complete (Suno app + session token).")
            return True
        page.wait_for_timeout(1000)
    if headless:
        log("No session found. Run without --headless and log in to suno.com.")
    else:
        log("Timed out waiting for login. Finish Google/Suno login in the Camoufox window.")
    return False


def wait_for_workspace_id(page, catcher: TokenCatcher, host: str, listed: list[dict], timeout_s: int) -> tuple[str | None, list[dict]]:
    """Keep the browser open until the user opens a workspace or the list fills in."""
    log("No workspace selected yet. In the Camoufox window, open the 17k private workspace.")
    log("Leave this terminal running. Waiting for ?wid= in the URL...")
    deadline = time.time() + timeout_s
    last_beat = 0.0
    last_refresh = 0.0
    workspaces = list(listed)
    while time.time() < deadline:
        url = _page_url(page)
        wid = workspace_id_from_browser_url(url)
        if wid:
            log(f"Caught workspace from URL: {wid}")
            return wid, workspaces
        now = time.time()
        if now - last_refresh >= 20:
            last_refresh = now
            workspaces = list_workspaces(page, catcher, host)
            if workspaces:
                log(
                    f"Workspace list now has {len(workspaces)} entries; "
                    "still need you to open one (will not auto-select)."
                )
        if now - last_beat >= HEARTBEAT_S:
            last_beat = now
            left = int(deadline - now)
            log(f"  still waiting for a workspace ({left}s left). url={url or '(blank)'}")
        page.wait_for_timeout(1000)
    return None, workspaces


def api_fetch(page, catcher: TokenCatcher, url: str) -> dict:
    retries = 0
    while True:
        token = catcher.fresh()
        if not token:
            return {"status": 0, "body": "no token", "json": None}
        res = page.evaluate(FETCH_JS, {"url": url, "token": token})
        status = int(res.get("status") or 0)
        body = res.get("body") or ""
        if status == 429:
            retries += 1
            if retries > 6:
                return {"status": status, "body": body, "json": None}
            wait = 5 * retries
            log(f"  429 rate limit, waiting {wait}s...")
            page.wait_for_timeout(wait * 1000)
            continue
        parsed = None
        if body:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = None
        return {"status": status, "body": body, "json": parsed}


def first_ok_host(page, catcher: TokenCatcher) -> str | None:
    for host in API_HOSTS:
        res = api_fetch(page, catcher, f"{host}/api/project/me?page=1&show_trashed=true")
        if res["status"] == 200:
            return host
    return None


def list_workspaces(page, catcher: TokenCatcher, host: str) -> list[dict]:
    projects: list[dict] = []
    seen: set[str] = set()
    for show_trashed in ("true", "false"):
        for page_n in range(1, 51):
            url = (
                f"{host}/api/project/me?page={page_n}"
                f"&sort=created_at&show_trashed={show_trashed}"
            )
            res = api_fetch(page, catcher, url)
            if res["status"] != 200 or not isinstance(res["json"], dict):
                break
            batch = res["json"].get("projects") or res["json"].get("items") or []
            if not isinstance(batch, list) or not batch:
                break
            added = 0
            for proj in batch:
                if not isinstance(proj, dict):
                    continue
                pid = str(proj.get("id") or "")
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                projects.append(
                    {
                        "id": pid,
                        "name": proj.get("name") or pid,
                        "clip_count": proj.get("clip_count")
                        or proj.get("num_clips")
                        or proj.get("song_count"),
                        "is_current": bool(proj.get("is_current") or proj.get("selected")),
                        "trashed": bool(proj.get("is_trashed") or proj.get("trashed")),
                    }
                )
                added += 1
            if added == 0:
                break
            page.wait_for_timeout(int(PAGE_DELAY_S * 400))
    return projects


def project_url(host: str, workspace_id: str, page_n: int, extra: str) -> str:
    q = extra.strip("&")
    sep = "&" if q else ""
    return (
        f"{host}/api/project/{workspace_id}?{q}{sep}"
        f"page={page_n}&page_size={PAGE_SIZE}&limit={PAGE_SIZE}"
    )


def feed_url(host: str, page_n: int, liked_only: bool = True) -> str:
    liked = "is_liked=true&" if liked_only else ""
    return f"{host}/api/feed/v2?{liked}page={page_n}"


PROJECT_STRATEGIES: list[tuple[str, Callable[[str, str, int], str]]] = [
    (
        "project_is_liked",
        lambda host, wid, page: project_url(
            host, wid, page, "is_liked=true&hide_disliked=true&hide_gen_stems=true"
        ),
    ),
    (
        "project_liked",
        lambda host, wid, page: project_url(
            host, wid, page, "liked=true&hide_disliked=true&hide_gen_stems=true"
        ),
    ),
]

MAIN_STRATEGIES: list[tuple[str, Callable[[str, str, int], str]]] = [
    (
        "feed_v2_is_liked",
        lambda host, wid, page: feed_url(host, page, liked_only=True),
    ),
    (
        "feed_v1_is_liked",
        lambda host, wid, page: f"{host}/api/feed/?is_liked=true&page={page}",
    ),
    (
        "project_default_is_liked",
        lambda host, wid, page: project_url(
            host, "default", page, "is_liked=true&hide_gen_stems=true"
        ),
    ),
    (
        "project_default_liked",
        lambda host, wid, page: project_url(
            host, "default", page, "liked=true&hide_gen_stems=true"
        ),
    ),
]

STRATEGIES = PROJECT_STRATEGIES  # backward name for tests / resume lookup
FILTERED_STRATEGY_NAMES = {
    "project_is_liked",
    "project_liked",
    "feed_v2_is_liked",
    "feed_v1_is_liked",
    "project_default_is_liked",
    "project_default_liked",
}


def all_named_builders() -> dict[str, Callable[[str, str, int], str]]:
    out: dict[str, Callable[[str, str, int], str]] = {}
    for name, builder in PROJECT_STRATEGIES + MAIN_STRATEGIES:
        out[name] = builder
    out["project_unfiltered"] = lambda host, wid, page: project_url(
        host, wid, page, "hide_gen_stems=true"
    )
    out["feed_unfiltered"] = lambda host, wid, page: feed_url(host, page, liked_only=False)
    return out


def strategies_for(workspace_id: str | None) -> list[tuple[str, Callable[[str, str, int], str]]]:
    if not workspace_id or workspace_id == "main":
        return MAIN_STRATEGIES
    return PROJECT_STRATEGIES


def fetch_page_clips(page, catcher, url: str) -> tuple[list[dict], Any, int]:
    res = api_fetch(page, catcher, url)
    if res["status"] != 200:
        return [], None, res["status"]
    data = res["json"]
    has_more = data.get("has_more") if isinstance(data, dict) else None
    return extract_clips(data), has_more, res["status"]


def trial_pages(page, catcher, build_url) -> tuple[list[dict], list[dict] | None, int]:
    """Try 1-based pages, then 0-based if page 1 is empty."""
    p1, _, status = fetch_page_clips(page, catcher, build_url(1))
    start = 1
    if not p1:
        p0, _, _ = fetch_page_clips(page, catcher, build_url(0))
        if p0:
            p1 = p0
            start = 0
        elif status not in {200, 404}:
            return [], None, 1
    if not p1:
        return [], None, start
    p2, _, _ = fetch_page_clips(page, catcher, build_url(start + 1))
    return p1, p2 or None, start


def paginate_likes(
    page,
    catcher,
    build_url,
    *,
    start_page: int = 1,
    existing: dict[str, dict] | None = None,
    checkpoint_cb: Callable[[int, dict[str, dict]], None] | None = None,
    max_pages: int = MAX_PAGES,
) -> tuple[dict[str, dict], str | None, int]:
    tracks: dict[str, dict] = dict(existing or {})
    prev_ids: list[str] | None = None
    stopped = None
    last_page = start_page - 1
    for i, page_n in enumerate(range(start_page, start_page + max_pages)):
        last_page = page_n
        clips, has_more, status = fetch_page_clips(page, catcher, build_url(page_n))
        if status == 0:
            stopped = "no_token"
            break
        if status != 200 and not clips:
            stopped = f"http_{status}"
            break
        ids = [c["id"] for c in clips]
        new_unique = 0
        for clip in clips:
            track = clip_to_track(clip)
            cid = track["id"]
            if cid not in tracks:
                new_unique += 1
            tracks[cid] = track
        reason = stop_reason(ids, prev_ids, has_more, new_unique, i)
        log(
            f"  page {page_n}: +{len(clips)} new_unique={new_unique} "
            f"total={len(tracks)}"
            + (f" stop={reason}" if reason else "")
        )
        if checkpoint_cb and (page_n % 5 == 0 or reason):
            checkpoint_cb(page_n + 1, tracks)
        if reason:
            stopped = reason
            break
        prev_ids = ids
        page.wait_for_timeout(int(PAGE_DELAY_S * 1000))
    return tracks, stopped, last_page


def choose_strategy(
    page,
    catcher,
    host: str,
    workspace_id: str,
    strategies: list[tuple[str, Callable[[str, str, int], str]]] | None = None,
) -> dict:
    trials = []
    for name, builder in strategies or strategies_for(workspace_id):
        log(f"Trying strategy {name}...")
        p1, p2, start = trial_pages(
            page, catcher, lambda n, b=builder: b(host, workspace_id, n)
        )
        scored = score_strategy(p1, p2)
        scored["name"] = name
        scored["builder"] = builder
        scored["start_page"] = start
        scored["sample_ids"] = [c["id"] for c in p1[:3]]
        trials.append(scored)
        log(
            f"  {name}: n={scored['n']} liked={scored['liked_n']} "
            f"ratio={scored['liked_ratio']:.2f} paginates={scored['paginates']} "
            f"score={scored['score']:.2f}"
        )
        page.wait_for_timeout(int(PAGE_DELAY_S * 1000))

    usable = [t for t in trials if t["n"] > 0]
    if not usable:
        return {"name": None, "trials": trials, "builder": None, "start_page": 1}
    usable.sort(key=lambda t: (t["paginates"], t["liked_ratio"], t["score"]), reverse=True)
    winner = usable[0]
    return {
        "name": winner["name"],
        "builder": winner["builder"],
        "start_page": winner["start_page"],
        "score": winner,
        "trials": [{k: v for k, v in t.items() if k != "builder"} for t in trials],
    }


def compare_feed(
    page,
    catcher,
    host: str,
    max_pages: int = 3,
    *,
    start_page: int = 0,
    fetch_page: Callable[[int], tuple[list[dict], Any, int]] | None = None,
) -> dict:
    """Sample the account-wide feed starting at the winning strategy page index.

    Counts only pages that returned clips. A leading empty page 0 does not
    abort the rest of the sample when page 1 is the real start.
    """
    all_ids: list[str] = []
    has_more = None
    pages_with_clips = 0
    page_n = start_page
    attempts = 0
    extra = 1 if start_page == 0 else 0
    max_attempts = max_pages + extra

    def _fetch(n: int) -> tuple[list[dict], Any, int]:
        if fetch_page is not None:
            return fetch_page(n)
        return fetch_page_clips(page, catcher, feed_url(host, n))

    while attempts < max_attempts and pages_with_clips < max_pages:
        clips, has_more, status = _fetch(page_n)
        attempts += 1
        if status != 200:
            break
        if not clips:
            if page_n == 0 and pages_with_clips == 0:
                page_n += 1
                continue
            break
        pages_with_clips += 1
        for c in clips:
            all_ids.append(c["id"])
        if has_more is False:
            break
        page_n += 1
        if fetch_page is None:
            page.wait_for_timeout(int(PAGE_DELAY_S * 1000))
    return {
        "pages_sampled": pages_with_clips,
        "sample_count": len(set(all_ids)),
        "has_more": has_more,
        "note": "account-wide likes, not the download source",
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def state_paths(state_dir: Path) -> dict[str, Path]:
    return {
        "workspaces": state_dir / "workspaces.json",
        "manifest": state_dir / "liked-manifest.json",
        "progress": state_dir / "progress.json",
        "checkpoint": state_dir / "probe-checkpoint.json",
    }


def empty_progress() -> dict:
    return {"downloaded": {}, "failed": {}, "skipped": []}


def cmd_probe(args) -> int:
    state_dir = Path(args.state)
    paths = state_paths(state_dir)
    profile = Path(args.profile)
    profile.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    pidfile = acquire_probe_lock(state_dir)
    if pidfile is None:
        return 4

    workspace_id = parse_workspace_arg(args.workspace) if args.workspace else None
    if args.fresh and paths["checkpoint"].exists():
        paths["checkpoint"].unlink()

    log("=== probe running ===")
    log("Do not rerun this script. Page counts show up after a workspace is chosen.")

    try:
        return _cmd_probe_body(args, paths, profile, workspace_id)
    finally:
        try:
            if pidfile.exists() and pidfile.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pidfile.unlink()
        except OSError:
            pass


def _cmd_probe_body(args, paths: dict[str, Path], profile: Path, workspace_id: str | None) -> int:
    from camoufox.sync_api import Camoufox

    with Camoufox(
        headless=args.headless,
        persistent_context=True,
        user_data_dir=str(profile),
        humanize=True,
        window=(1440, 900),
    ) as ctx:
        page = ctx.new_page()
        catcher = TokenCatcher(page)
        if not ensure_logged_in(page, catcher, args.headless):
            return 1

        host = first_ok_host(page, catcher) or API_BASE
        log(f"API host: {host}")
        workspaces = list_workspaces(page, catcher, host)
        atomic_write_json(
            paths["workspaces"],
            {"collected_at": utc_now(), "host": host, "workspaces": workspaces},
        )
        if workspaces:
            log(f"Workspaces ({len(workspaces)}):")
            for ws in workspaces:
                mark = " *" if ws.get("is_current") else ""
                log(f"  {ws['id']}  clips={ws.get('clip_count')}  {ws['name']}{mark}")
        else:
            log("project/me returned 0 extra workspaces (that is normal for Main).")

        if not workspace_id:
            url_wid = workspace_id_from_browser_url(_page_url(page))
            workspace_id, reason = resolve_probe_workspace(
                None,
                url_wid,
                bool(getattr(args, "wait_workspace", False)),
            )
            if reason == "url":
                log(f"Using workspace from current URL: {workspace_id}")
            elif reason == "wait":
                workspace_id, workspaces = wait_for_workspace_id(
                    page, catcher, host, workspaces, WORKSPACE_WAIT_S
                )
                atomic_write_json(
                    paths["workspaces"],
                    {"collected_at": utc_now(), "host": host, "workspaces": workspaces},
                )
            else:
                log("Using main library likes (not a named workspace). Paging now.")

        if not workspace_id:
            log("Still no library source. Pass --workspace WID if you created one.")
            return 2

        names = {w["id"]: w.get("name") for w in workspaces}
        workspace_name = names.get(workspace_id) or (
            "Main library" if workspace_id == "main" else None
        )
        if workspace_id not in names and workspace_id != "main":
            log(f"Workspace {workspace_id} was not in /api/project/me; trying it anyway.")

        ck = {} if args.fresh else load_json(paths["checkpoint"], {})
        tracks: dict[str, dict] = {}
        strategy_name = None
        stopped = None
        builder = None

        if (
            ck
            and ck.get("workspace_id") == workspace_id
            and ck.get("tracks")
            and ck.get("strategy")
        ):
            tracks = {t["id"]: t for t in ck["tracks"]}
            strategy_name = ck["strategy"]
            start_page = page_index(ck.get("next_page"))
            log(f"Resuming checkpoint: {len(tracks)} tracks, strategy={strategy_name}, page={start_page}")
            builder = all_named_builders().get(strategy_name)
            if builder is None:
                log("Checkpoint strategy unknown; starting a fresh strategy trial.")
                tracks = {}
        else:
            start_page = 1

        if builder is None:
            choice = choose_strategy(page, catcher, host, workspace_id)
            trials_public = choice["trials"]
            start_page = page_index(choice.get("start_page"))
            if choice["builder"] is None:
                log("Liked-filter strategies returned nothing. Sweeping unfiltered (liked flags only).")
                builders = all_named_builders()
                if workspace_id == "main":
                    strategy_name = "feed_unfiltered"
                    builder = builders["feed_unfiltered"]
                else:
                    strategy_name = "project_unfiltered"
                    builder = builders["project_unfiltered"]
                start_page = 1
            else:
                strategy_name = choice["name"]
                builder = choice["builder"]
                log(f"Chosen strategy: {strategy_name} (start page {start_page})")
            atomic_write_json(
                Path(args.state) / "strategy-trial.json",
                {"collected_at": utc_now(), "workspace_id": workspace_id, "trials": trials_public},
            )
        else:
            trials_public = []

        def save_ck(next_page: int, current: dict[str, dict]) -> None:
            atomic_write_json(
                paths["checkpoint"],
                {
                    "workspace_id": workspace_id,
                    "workspace_name": workspace_name,
                    "strategy": strategy_name,
                    "next_page": next_page,
                    "host": host,
                    "tracks": list(current.values()),
                    "updated_at": utc_now(),
                },
            )

        tracks, stopped, last_page = paginate_likes(
            page,
            catcher,
            lambda n: builder(host, workspace_id, n),
            start_page=start_page,
            existing=tracks,
            checkpoint_cb=save_ck,
        )

        if args.compare_feed:
            feed_info = compare_feed(page, catcher, host, start_page=start_page)
            log(
                f"Feed comparison (account-wide, sample): "
                f"{feed_info['sample_count']} unique, has_more={feed_info['has_more']}"
            )
        else:
            feed_info = None

    all_tracks = list(tracks.values())
    liked_tracks = [t for t in all_tracks if t.get("liked")]
    # If the filter worked but omitted is_liked, every returned clip is a like.
    if strategy_name in FILTERED_STRATEGY_NAMES and not liked_tracks and all_tracks:
        log("API omitted is_liked flags; treating filtered results as likes.")
        for t in all_tracks:
            t["liked"] = True
        liked_tracks = all_tracks
    elif liked_tracks and len(liked_tracks) < len(all_tracks):
        log(
            f"Unfiltered or mixed page: keeping {len(liked_tracks)} liked "
            f"of {len(all_tracks)} seen."
        )
        all_tracks = liked_tracks

    all_tracks.sort(key=lambda t: t.get("created_at") or "")
    summary = summarize_tracks(all_tracks)
    gap = args.expected - summary["count"]
    manifest = {
        "collected_at": utc_now(),
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "strategy": strategy_name,
        "stopped": stopped,
        "expected": args.expected,
        "gap": gap,
        "feed_comparison": feed_info,
        **summary,
        "tracks": all_tracks,
    }
    atomic_write_json(paths["manifest"], manifest)
    if paths["checkpoint"].exists() and stopped in CLEAN_PROBE_STOPS:
        paths["checkpoint"].unlink()

    log(
        f"Manifest: {summary['count']} tracks "
        f"(flagged_liked={summary['flagged_liked']}, expected={args.expected}, gap={gap})"
    )
    if summary["first_title"]:
        log(f"First: {summary['first_title']}")
        log(f"Last:  {summary['last_title']}")
    log(f"Wrote {paths['manifest']}")
    rc = probe_exit_code(stopped, gap)
    if rc != 0:
        if stopped not in CLEAN_PROBE_STOPS:
            log(f"Probe did not stop cleanly (stopped={stopped!r}). Inspect the manifest.")
        else:
            log("Count is not near expected. Inspect the manifest before downloading.")
        return rc
    log("Count is in range. Next: python suno_liked.py download --max 10")
    return 0


def embed_id3(path: Path, track: dict, cover: bytes | None) -> None:
    from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TXXX
    from mutagen.mp3 import MP3

    audio = MP3(path, ID3=ID3)
    if audio.tags is None:
        audio.add_tags()
    title = (track.get("title") or "").strip()
    if title:
        audio.tags.setall("TIT2", [TIT2(encoding=3, text=title)])
    artist = (track.get("artist") or "").strip()
    if artist:
        audio.tags.setall("TPE1", [TPE1(encoding=3, text=artist)])
    audio.tags.setall("TALB", [TALB(encoding=3, text="Suno Liked")])
    audio.tags.setall(
        "TXXX",
        [TXXX(encoding=3, desc="suno_clip_id", text=track["id"])],
    )
    if cover:
        audio.tags.setall(
            "APIC",
            [APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover)],
        )
    audio.save()


def http_get(url: str, timeout: int = 180) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) SunoLikedExport/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read() if exc.fp else b""


def download_bytes(url: str, dest: Path, getter: Callable[[str], tuple[int, bytes]] | None = None) -> str:
    get = getter or http_get
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        status, body = get(url)
        if status != 200:
            return f"http_{status}"
        if len(body) < TINY_BYTES:
            return f"tiny_{len(body)}"
        tmp.write_bytes(body)
        tmp.replace(dest)
        return "ok"
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        return f"error:{exc}"


def cmd_download(args) -> int:
    state_dir = Path(args.state)
    paths = state_paths(state_dir)
    library = Path(args.library)
    if not paths["manifest"].exists():
        log(f"No manifest at {paths['manifest']}. Run probe first.")
        return 2
    if not library.parent.exists():
        log(f"Library parent missing: {library.parent} (is the flash drive mounted?)")
        return 2
    library.mkdir(parents=True, exist_ok=True)

    manifest = load_json(paths["manifest"], {})
    tracks = list(manifest.get("tracks") or [])
    if args.max:
        tracks = tracks[: args.max]
    progress = load_json(paths["progress"], empty_progress())
    on_disk = library_index(library)

    pending: list[dict] = []
    for track in tracks:
        cid = str(track["id"]).lower()
        if cid in progress.get("downloaded", {}) and Path(progress["downloaded"][cid]).exists():
            continue
        if cid in on_disk and on_disk[cid].stat().st_size >= TINY_BYTES:
            progress.setdefault("downloaded", {})[cid] = str(on_disk[cid])
            continue
        pending.append(track)

    delay_s = float(getattr(args, "delay", DOWNLOAD_DELAY_S))
    if delay_s < 0:
        delay_s = 0.0
    log(
        f"Download: {len(pending)} pending, {len(tracks) - len(pending)} already present, "
        f"delay={delay_s:.1f}s, dest={library}"
    )
    if not pending:
        atomic_write_json(paths["progress"], progress)
        _write_stick_manifest(library, manifest, ok=0, fail=0)
        return 0

    cover_getter = http_get
    ctx = None
    catcher = None
    page = None
    if args.refresh_urls:
        from camoufox.sync_api import Camoufox

        profile = Path(args.profile)
        profile.mkdir(parents=True, exist_ok=True)
        ctx_cm = Camoufox(
            headless=args.headless,
            persistent_context=True,
            user_data_dir=str(profile),
            humanize=True,
            window=(1440, 900),
        )
        ctx = ctx_cm.__enter__()
        page = ctx.new_page()
        catcher = TokenCatcher(page)
        if not ensure_logged_in(page, catcher, args.headless):
            ctx_cm.__exit__(None, None, None)
            return 1

    ok = fail = 0
    try:
        for i, track in enumerate(pending, 1):
            cid = str(track["id"])
            title = track.get("title") or cid
            fname = fat32_name(title, cid, ".mp3")
            dest = library / fname
            prefix = f"[{i}/{len(pending)}] {title}"
            result = None
            for url in fallback_audio_url(cid, track.get("audio_url")):
                result = download_bytes(url, dest)
                if result == "ok":
                    break
            if result != "ok" and ctx is not None:
                # Last resort: browser context request (same cookies as the site).
                last_err = result
                for url in fallback_audio_url(cid, track.get("audio_url")):
                    try:
                        resp = ctx.request.get(url, timeout=180_000)
                        if resp.status == 200 and len(resp.body()) >= TINY_BYTES:
                            dest.write_bytes(resp.body())
                            result = "ok"
                            break
                        last_err = f"browser_http_{resp.status}"
                    except Exception as exc:
                        last_err = f"browser:{exc}"
                if result != "ok":
                    result = last_err

            if result != "ok":
                fail += 1
                progress.setdefault("failed", {})[cid] = result or "unknown"
                log(f"{prefix}: FAIL {result}")
                atomic_write_json(paths["progress"], progress)
                time.sleep(delay_s)
                continue

            cover = None
            image_url = track.get("image_url")
            if image_url and not args.no_id3:
                try:
                    st, body = cover_getter(image_url)
                    if st == 200 and body:
                        cover = body
                except Exception:
                    cover = None
            if not args.no_id3:
                try:
                    embed_id3(dest, track, cover)
                except Exception as exc:
                    log(f"{prefix}: saved, ID3 failed ({exc})")

            progress.setdefault("downloaded", {})[cid.lower()] = str(dest)
            progress.get("failed", {}).pop(cid, None)
            progress.get("failed", {}).pop(cid.lower(), None)
            ok += 1
            log(f"{prefix}: ok ({dest.stat().st_size} bytes)")
            atomic_write_json(paths["progress"], progress)
            time.sleep(delay_s)
    finally:
        if ctx is not None:
            try:
                ctx_cm.__exit__(None, None, None)
            except Exception:
                pass

    _write_stick_manifest(library, manifest, ok=ok, fail=fail)
    log(f"Done: {ok} new, {fail} failed, progress at {paths['progress']}")
    return 1 if fail else 0


def _write_stick_manifest(library: Path, manifest: dict, ok: int, fail: int) -> None:
    atomic_write_json(
        library / "_manifest.json",
        {
            "copied_at": utc_now(),
            "workspace_id": manifest.get("workspace_id"),
            "workspace_name": manifest.get("workspace_name"),
            "expected": manifest.get("expected"),
            "count": manifest.get("count"),
            "downloaded_now": ok,
            "failed_now": fail,
            "tracks": [
                {
                    "id": t.get("id"),
                    "title": t.get("title"),
                    "created_at": t.get("created_at"),
                }
                for t in (manifest.get("tracks") or [])
            ],
        },
    )


def cmd_verify(args) -> int:
    paths = state_paths(Path(args.state))
    library = Path(args.library)
    if not paths["manifest"].exists():
        log(f"No manifest at {paths['manifest']}")
        return 2
    manifest = load_json(paths["manifest"], {})
    report = verify_library(manifest, library)
    report_path = Path(args.state) / "verify-report.json"
    atomic_write_json(report_path, report)
    log(
        f"wanted={report['wanted']} on_disk={report['on_disk']} ok={report['ok']} "
        f"missing={len(report['missing'])} tiny={len(report['tiny'])} extra={len(report['extra'])}"
    )
    if report["missing"][:10]:
        log("Missing (first 10): " + ", ".join(report["missing"][:10]))
    if report["tiny"][:5]:
        log("Tiny: " + ", ".join(t["id"] for t in report["tiny"][:5]))
    log(f"Wrote {report_path}")
    if report["missing"] or report["tiny"]:
        return 3
    if report["wanted"] == 0:
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Export liked Suno clips from Main or one named workspace"
    )
    p.add_argument("--profile", default=str(DEFAULT_PROFILE), help="Camoufox profile directory")
    p.add_argument("--state", default=str(DEFAULT_STATE), help="manifest / progress directory")
    p.add_argument(
        "--library",
        default=str(DEFAULT_LIBRARY),
        help="flat MP3 destination (default: ./Liked)",
    )
    p.add_argument("--headless", action="store_true", help="no browser window (after first login)")
    sub = p.add_subparsers(dest="cmd", required=True)

    probe = sub.add_parser("probe", help="list workspaces and/or build the liked manifest")
    probe.add_argument("--workspace", default="", help="workspace UUID or suno.com URL with ?wid=")
    probe.add_argument("--expected", type=int, default=EXPECTED_DEFAULT)
    probe.add_argument("--fresh", action="store_true", help="ignore probe checkpoint")
    probe.add_argument("--compare-feed", action="store_true", help="sample account-wide /feed/v2 likes")
    probe.add_argument(
        "--wait-workspace",
        action="store_true",
        help="if project/me is empty, wait for you to open a named workspace URL",
    )
    probe.set_defaults(func=cmd_probe)

    dl = sub.add_parser("download", help="download MP3s from the liked manifest")
    dl.add_argument("--max", type=int, default=0, help="limit (use 10 for the dry run)")
    dl.add_argument(
        "--delay",
        type=float,
        default=DOWNLOAD_DELAY_S,
        help="seconds to wait between downloads (default 3)",
    )
    dl.add_argument("--no-id3", action="store_true", help="skip title/cover tags")
    dl.add_argument("--refresh-urls", action="store_true", help="open Camoufox if CDN URLs fail")
    dl.set_defaults(func=cmd_download)

    ver = sub.add_parser("verify", help="compare manifest IDs to MP3s in --library")
    ver.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        log("Interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
