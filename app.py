"""CYBER X backend (Flask + yt-dlp) for Railway.

API used by templates/cyber_portal.html (frontend unchanged):
  POST /api/download        {url, media_type, format, is_playlist} -> {job_id}
  GET  /api/progress/<id>   Server-Sent Events: downloading | processing | completed | error
  GET  /api/file/<id>       the finished file (or a ZIP for playlists)
  GET  /healthz             health check

Job state is in memory -> run with ONE gunicorn worker (see Procfile / Dockerfile).

Optional environment variables
  ACCESS_PASSWORD     password-protect the whole site (HTTP Basic). ACCESS_USER defaults to "admin"
  ALLOWED_DOMAINS     comma list, e.g. "youtube.com,facebook.com"  (empty = any public site)
  RATE_LIMIT_PER_MIN  downloads one IP may start per minute (default 6, 0 = off)
  MAX_ACTIVE_JOBS     simultaneous downloads (default 2)
  MAX_PLAYLIST_ITEMS  (default 100)      MAX_FILESIZE_MB (default 2048)
  MAX_JOB_SIZE_MB     total per job (default 4096)      JOB_TTL_SECONDS (default 3600)
  DOWNLOAD_DIR        where files are stored (default /tmp/downloads)

Optional per-download cookies (the user's OWN cookies.txt, uploaded with explicit consent):
used once for that single job, only the cookies that belong to the site being downloaded are
kept, stored with 0600 permissions outside the job folder and deleted as soon as the job ends.

Use only media you own or have permission to download. DRM-protected services
(e.g. Spotify) are not supported and this code does not bypass DRM, sign-in or bot checks.
"""
import hmac
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import time
import uuid
import zipfile
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, Response, abort, jsonify, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix
from yt_dlp.utils import DownloadCancelled

# ------------------------------------------------------------------ config
BASE_DIR = Path(__file__).resolve().parent
PAGE = BASE_DIR / "templates" / "cyber_portal.html"


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def env_domains(name):
    return {d.strip().lower().lstrip(".") for d in os.environ.get(name, "").split(",") if d.strip()}


DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/tmp/downloads"))
COOKIE_DIR = DOWNLOAD_DIR / ".cookies"
MAX_ACTIVE_JOBS = env_int("MAX_ACTIVE_JOBS", 2)
MAX_PLAYLIST_ITEMS = env_int("MAX_PLAYLIST_ITEMS", 100)
JOB_TTL = env_int("JOB_TTL_SECONDS", 3600)
MAX_FILESIZE_MB = env_int("MAX_FILESIZE_MB", 2048)
MAX_JOB_SIZE_MB = env_int("MAX_JOB_SIZE_MB", 4096)
MIN_FREE_DISK_MB = env_int("MIN_FREE_DISK_MB", 500)
RATE_LIMIT_PER_MIN = env_int("RATE_LIMIT_PER_MIN", 6)
ACCESS_USER = os.environ.get("ACCESS_USER", "admin")
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD", "")
ALLOWED_DOMAINS = env_domains("ALLOWED_DOMAINS")

# DRM-protected music service: its audio is encrypted, so it can't be downloaded.
SPOTIFY_DOMAINS = {"spotify.com", "spotify.link", "spoti.fi", "scdn.co"}

COOKIE_MAX_BYTES = 512 * 1024
COOKIE_MAX_LINES = 300
# sign-in cookies for these sites live on more than one domain
COOKIE_FAMILIES = {
    "youtube.com": {"youtube.com", "google.com"},
    "youtu.be": {"youtube.com", "google.com"},
    "youtube-nocookie.com": {"youtube.com", "google.com"},
    "fb.watch": {"facebook.com"},
    "fb.com": {"facebook.com"},
    "instagr.am": {"instagram.com"},
    "t.co": {"x.com", "twitter.com"},
}

VIDEO_HEIGHTS = {"best", "2160", "1440", "1080", "720", "480"}
AUDIO_CODECS = {"mp3", "m4a", "wav", "flac"}
JUNK_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp", ".json", ".jpg", ".jpeg", ".png",
                 ".webp", ".vtt", ".srt", ".description"}
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_URL_LEN = 2048

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1536 * 1024  # small JSON (+ an optional cookies.txt up to 512 KB)
# Railway sits behind one reverse proxy: trust exactly one X-Forwarded-* hop.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

JOBS = {}
LOCK = threading.Lock()
RATE = defaultdict(deque)
RATE_LOCK = threading.Lock()


# ----------------------------------------------------------------- helpers
def now():
    return time.time()


def update_job(job_id, **fields):
    with LOCK:
        job = JOBS.get(job_id)
        if job:
            job.update(fields)
            job["updated"] = now()


def fmt_speed(bps):
    if not bps:
        return "N/A"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1024 or unit == "GB/s":
            return f"{bps:.1f} {unit}"
        bps /= 1024


def fmt_eta(sec):
    if sec is None:
        return "N/A"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def host_matches(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def is_public_host(host):
    """Block localhost / private / internal network targets (SSRF protection)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            return False
    return True


def validate_url(url):
    """Return an error string, or None when the URL is acceptable."""
    if not url or len(url) > MAX_URL_LEN:
        return "Please enter a valid http(s) URL."
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return "Please enter a valid http(s) URL."
    if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
        return "Please enter a valid http(s) URL."
    if host_matches(host, SPOTIFY_DOMAINS):
        return ("Spotify is DRM-protected, so its songs can't be downloaded here. "
                "Use Spotify's own offline mode, or a source that offers a legal download.")
    if ALLOWED_DOMAINS and not host_matches(host, ALLOWED_DOMAINS):
        return "This website is not allowed on this server."
    if not is_public_host(host):
        return "This address can't be downloaded."
    return None


def clean_error(exc, used_cookies=False):
    msg = ANSI_RE.sub("", str(exc)).strip()
    msg = re.sub(r"^(ERROR:\s*)+", "", msg)
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        if used_cookies:
            msg = ("YouTube still asked for verification even with your cookies. Export a fresh cookies.txt "
                   "(private-window method) and try again. If it keeps failing, YouTube is blocking this "
                   "server's IP address, which cookies can't fix.")
        else:
            msg = ("YouTube is asking for bot verification from this server, so this link can't be "
                   "downloaded from here right now. Try another link or try again later.")
    elif "403" in low and "forbidden" in low:
        msg = ("The website refused the request from this server (HTTP 403 Forbidden). Many sites block "
               "cloud/server IP addresses, so this link can't be downloaded from here"
               + (", even with your cookies" if used_cookies else "")
               + ". Try another link, or run the app on your own PC.")
    elif re.search(r"\bdrm\b", low):
        msg = "This content is DRM-protected and can't be downloaded."
    elif "unsupported url" in low:
        msg = "This website or link type isn't supported."
    elif "ffmpeg" in low and ("not found" in low or "not installed" in low):
        msg = "FFmpeg is not installed on the server (needed for merging / audio conversion)."
    elif "private video" in low or "video unavailable" in low or "has been removed" in low:
        msg = "This video is private, removed or unavailable."
    elif re.search(r"\bage\b", low) and ("verif" in low or "restricted" in low or "confirm" in low):
        msg = "This content needs age verification or sign-in, which this server can't do."
    elif "login" in low or "sign in" in low or "members-only" in low or "premium" in low:
        msg = "This content requires you to be signed in, which this server can't do."
    elif "not available in your country" in low or "geo" in low and "restrict" in low:
        msg = "This content isn't available in the server's region."
    elif "unable to extract" in low:
        msg = "The website changed and this link can't be read right now. Redeploy to update yt-dlp, then retry."
    if len(msg) > 300:
        msg = msg[:297] + "..."
    return html.escape(msg)  # the frontend inserts errors with innerHTML


def safe_name(text, default="playlist"):
    text = re.sub(r"[^\w\- .]", "", text or "").strip()
    return text[:80] or default


def dir_size(path):
    total = 0
    try:
        for f in Path(path).rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def collect_files(job_dir):
    return sorted(p for p in Path(job_dir).iterdir()
                  if p.is_file() and p.suffix.lower() not in JUNK_SUFFIXES and p.suffix.lower() != ".zip")


# ---------------------------------------------------------------- cookies
def prepare_cookies(raw, host):
    """Validate an uploaded Netscape cookies.txt and keep ONLY the cookies that belong to
    the website being downloaded. Returns the cleaned file text; raises ValueError."""
    if len(raw.encode("utf-8", "ignore")) > COOKIE_MAX_BYTES:
        raise ValueError("The cookies file is too large (max 512 KB).")
    extra = set()
    for site, domains in COOKIE_FAMILIES.items():
        if host_matches(host, {site}):
            extra |= domains
    kept = []
    for line in raw.splitlines():
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue  # blank lines and comments
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, subdomains, path, secure, expiry, name, value = fields
        if domain.startswith("#HttpOnly_"):
            domain = domain[len("#HttpOnly_"):]
        domain = domain.lower().lstrip(".")
        if not re.fullmatch(r"[a-z0-9.-]+", domain) or "." not in domain:
            continue
        if subdomains.upper() not in ("TRUE", "FALSE") or secure.upper() not in ("TRUE", "FALSE"):
            continue
        if not path.startswith("/") or not re.fullmatch(r"\d{1,15}", expiry) or not name:
            continue
        if any(ord(ch) < 32 for ch in name + value + path):
            continue
        if not (host == domain or host.endswith("." + domain) or domain in extra):
            continue  # a cookie for some other website: never kept
        kept.append("\t".join(fields))
        if len(kept) >= COOKIE_MAX_LINES:
            break
    if not kept:
        raise ValueError("That cookies file has no cookies for this website. Export your cookies "
                         "while signed in to the site you want to download from.")
    return "# Netscape HTTP Cookie File\n" + "\n".join(kept) + "\n"


def write_cookie_file(job_id, text):
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(COOKIE_DIR, 0o700)
    path = COOKIE_DIR / f"{job_id}.txt"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


# ------------------------------------------------------------ yt-dlp job
class JobLogger:
    """Collects yt-dlp errors. With ignoreerrors (playlists) failures are not raised,
    so this is how the real reason is still shown when nothing could be downloaded."""

    def __init__(self):
        self.errors = []
        self.abort = None

    def reset(self):
        self.errors, self.abort = [], None

    def _scan(self, msg):
        if "larger than max-filesize" in str(msg):
            self.errors.append(f"The file is larger than this server's limit ({MAX_FILESIZE_MB} MB).")

    def debug(self, msg):
        self._scan(msg)

    def info(self, msg):
        self._scan(msg)

    def warning(self, msg):
        pass

    def error(self, msg):
        self.errors.append(str(msg))


def build_opts(job_id, job_dir, media_type, fmt, is_playlist, logger, thumbs=True, format_override=None,
               cookiefile=None):
    def progress_hook(d):
        info = d.get("info_dict") or {}
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            frac = min(done / total, 1.0) if total else 0.0
            streams = len(info.get("requested_formats") or []) or 1
            items = info.get("n_entries") or info.get("playlist_count") or 1
            check_size = False
            with LOCK:
                job = JOBS.get(job_id)
                if not job:
                    return
                overall = (job["_files_done"] + frac) / (items * streams) * 100
                job.update(status="downloading",
                           progress=round(max(job["progress"], min(overall, 99.0)), 1),
                           speed=fmt_speed(d.get("speed")), eta=fmt_eta(d.get("eta")),
                           updated=now())
                if now() - job["_size_check"] > 2:
                    job["_size_check"], check_size = now(), True
            if check_size and dir_size(job_dir) > MAX_JOB_SIZE_MB * 1024 * 1024:  # protect the disk
                logger.abort = f"This download is larger than the server limit ({MAX_JOB_SIZE_MB} MB)."
                raise DownloadCancelled(logger.abort)
        elif d.get("status") == "finished":
            with LOCK:
                job = JOBS.get(job_id)
                if job:
                    job["_files_done"] += 1

    def pp_hook(d):
        if d.get("status") in ("started", "processing"):
            update_job(job_id, status="processing")

    template = "%(autonumber)03d - %(title).120B.%(ext)s" if is_playlist else "%(title).150B [%(id)s].%(ext)s"
    opts = {
        "outtmpl": str(job_dir / template),
        "noplaylist": not is_playlist,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "windowsfilenames": True,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "socket_timeout": 30,
        "concurrent_fragment_downloads": 4,
        "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [pp_hook],
        "logger": logger,
    }
    if cookiefile:
        opts["cookiefile"] = str(cookiefile)
    if is_playlist:
        opts["playlistend"] = MAX_PLAYLIST_ITEMS
        opts["ignoreerrors"] = "only_download"  # skip unavailable items, keep going

    if media_type == "audio":
        pp = {"key": "FFmpegExtractAudio", "preferredcodec": fmt}
        if fmt == "mp3":
            pp["preferredquality"] = "320"
        opts["format"] = "bestaudio/best"
        pps = [pp, {"key": "FFmpegMetadata", "add_metadata": True}]  # title / artist / album tags
        if thumbs and fmt in ("mp3", "m4a", "flac"):  # cover art (not supported in WAV)
            opts["writethumbnail"] = True
            pps.insert(0, {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"})
            pps.append({"key": "EmbedThumbnail"})
        opts["postprocessors"] = pps
    else:
        if format_override:
            opts["format"] = format_override
        elif fmt == "best":
            opts["format"] = "bv*+ba/b"
        else:
            h = int(fmt)
            # chosen quality first, then whatever the site offers (many sites lack height info)
            opts["format"] = f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
        opts["format_sort"] = ["res", "ext:mp4:m4a"]
        opts["merge_output_format"] = "mp4"
    return opts


def retryable(media_type, text):
    low = text.lower()
    if media_type == "audio":
        return "thumbnail" in low or "postprocess" in low
    return "format is not available" in low


def run_job(job_id, url, media_type, fmt, is_playlist, cookie_path=None):
    job_dir = DOWNLOAD_DIR / job_id
    logger = JobLogger()
    # second attempt = safer settings (plain "best" file / no cover-art embedding)
    attempts = ([{"thumbs": True}, {"thumbs": False}] if media_type == "audio"
                else [{}, {"format_override": "best"}])
    try:
        info, files = None, []
        for n, extra in enumerate(attempts):
            last = n == len(attempts) - 1
            logger.reset()
            shutil.rmtree(job_dir, ignore_errors=True)
            job_dir.mkdir(parents=True, exist_ok=True)
            update_job(job_id, _files_done=0)
            try:
                with yt_dlp.YoutubeDL(build_opts(job_id, job_dir, media_type, fmt, is_playlist, logger,
                                          cookiefile=cookie_path, **extra)) as ydl:
                    info = ydl.extract_info(url, download=True)
            except Exception as exc:  # noqa: BLE001
                if logger.abort:
                    raise RuntimeError(logger.abort)
                if last or not retryable(media_type, str(exc)):
                    raise
                continue
            if logger.abort:
                raise RuntimeError(logger.abort)
            files = collect_files(job_dir)
            if files or last or not retryable(media_type, " ".join(logger.errors)):
                break

        if not files:
            raise RuntimeError(logger.errors[-1] if logger.errors else
                               "Nothing was downloaded (the items may be unavailable or restricted).")

        update_job(job_id, status="processing")
        if len(files) > 1:
            title = safe_name((info or {}).get("title"))
            final = job_dir / f"{title}.zip"
            with zipfile.ZipFile(final, "w", zipfile.ZIP_STORED) as zf:  # media is already compressed
                for f in files:
                    zf.write(f, arcname=f.name)
            for f in files:
                f.unlink(missing_ok=True)
        else:
            final = files[0]

        update_job(job_id, status="completed", progress=100.0, path=str(final), filename=final.name)
    except Exception as exc:  # noqa: BLE001 - report any failure to the UI
        update_job(job_id, status="error", error=clean_error(exc, used_cookies=bool(cookie_path)))
        shutil.rmtree(job_dir, ignore_errors=True)
    finally:
        if cookie_path:  # the user's cookies never outlive the job
            Path(cookie_path).unlink(missing_ok=True)


# ----------------------------------------------------------------- cleanup
def cleanup_loop():
    while True:
        time.sleep(300)
        cutoff = now() - JOB_TTL
        with LOCK:
            old = [jid for jid, j in JOBS.items()
                   if j["status"] in ("completed", "error") and j["updated"] < cutoff]
            for jid in old:
                JOBS.pop(jid, None)
        for jid in old:
            shutil.rmtree(DOWNLOAD_DIR / jid, ignore_errors=True)
        with RATE_LOCK:  # forget idle IPs
            for ip in [ip for ip, q in RATE.items() if not q or q[-1] < now() - 120]:
                RATE.pop(ip, None)


def startup_cleanup():
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = now() - JOB_TTL
    for child in DOWNLOAD_DIR.iterdir():  # leftovers from a previous deploy/volume
        try:
            if child.is_dir() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            pass


startup_cleanup()
shutil.rmtree(COOKIE_DIR, ignore_errors=True)  # leftovers of a crashed job
try:
    os.chdir(DOWNLOAD_DIR)  # libraries sometimes write temp files to the working dir; keep that writable
except OSError:
    pass
threading.Thread(target=cleanup_loop, daemon=True).start()
print("[cyber-x] yt-dlp", getattr(getattr(yt_dlp, "version", None), "__version__", "?"),
      "| password:", "ON" if ACCESS_PASSWORD else "off", "| rate limit/min:", RATE_LIMIT_PER_MIN, flush=True)


# ---------------------------------------------------------------- security
def rate_limited(ip):
    if RATE_LIMIT_PER_MIN <= 0:
        return False
    t = now()
    with RATE_LOCK:
        q = RATE[ip]
        while q and q[0] < t - 60:
            q.popleft()
        if len(q) >= RATE_LIMIT_PER_MIN:
            return True
        q.append(t)
    return False


@app.before_request
def require_password():
    if not ACCESS_PASSWORD or request.path == "/healthz":
        return None
    auth = request.authorization
    ok = bool(auth) and auth.type == "basic" \
        and hmac.compare_digest((auth.username or "").encode(), ACCESS_USER.encode()) \
        and hmac.compare_digest((auth.password or "").encode(), ACCESS_PASSWORD.encode())
    if not ok:
        return Response("Authentication required.", 401, {"WWW-Authenticate": 'Basic realm="CYBER X"'})
    return None


@app.after_request
def security_headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    h.setdefault("Content-Security-Policy", CSP)
    if request.is_secure:
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.path.startswith("/api/"):
        h.setdefault("Cache-Control", "no-store")
    return resp


def json_error(message, status):
    return jsonify(error=message), status


@app.errorhandler(404)
def not_found(_e):
    return json_error("Not found.", 404)


@app.errorhandler(405)
def bad_method(_e):
    return json_error("Method not allowed.", 405)


@app.errorhandler(413)
def too_large(_e):
    return json_error("Request too large.", 413)


@app.errorhandler(500)
def server_error(_e):
    return json_error("Internal server error.", 500)


# ------------------------------------------------------------------ routes
@app.get("/")
def index():
    return send_file(PAGE, mimetype="text/html")  # served as-is, no templating


@app.get("/favicon.ico")
def favicon():
    return Response(status=204)


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return json_error("Invalid request.", 400)
    url = data.get("url", "")
    media_type = data.get("media_type", "video")
    fmt = data.get("format", "best")
    is_playlist = data.get("is_playlist") is True
    if not all(isinstance(v, str) for v in (url, media_type, fmt)):
        return json_error("Invalid request.", 400)
    url, fmt = url.strip(), fmt.strip()

    cookies_raw = data.get("cookies")
    if cookies_raw is not None and not isinstance(cookies_raw, str):
        return json_error("Invalid request.", 400)
    if cookies_raw and data.get("cookies_consent") is not True:
        return json_error("Please give permission before your cookies can be used.", 400)

    if rate_limited(request.remote_addr or "unknown"):
        return json_error("Too many requests. Please wait a minute and try again.", 429)

    error = validate_url(url)
    if error:
        return json_error(error, 400)
    if media_type == "audio":
        if fmt not in AUDIO_CODECS:
            return json_error("Unsupported audio format.", 400)
    elif media_type == "video":
        if fmt not in VIDEO_HEIGHTS:
            return json_error("Unsupported video quality.", 400)
    else:
        return json_error("Unsupported media type.", 400)

    cookies_text = None
    if cookies_raw:
        try:
            cookies_text = prepare_cookies(cookies_raw, (urlparse(url).hostname or "").lower().rstrip("."))
        except ValueError as exc:
            return json_error(str(exc), 400)
    del cookies_raw, data  # don't hold on to the raw upload

    if shutil.disk_usage(DOWNLOAD_DIR).free < MIN_FREE_DISK_MB * 1024 * 1024:
        return json_error("Server storage is almost full. Please try again later.", 503)

    job_id = uuid.uuid4().hex
    with LOCK:
        active = sum(1 for j in JOBS.values() if j["status"] in ("downloading", "processing"))
        if active >= MAX_ACTIVE_JOBS:
            return json_error("Server is busy with other downloads. Please try again in a minute.", 429)
        JOBS[job_id] = {"status": "downloading", "progress": 0.0, "speed": "N/A", "eta": "N/A",
                        "path": None, "filename": None, "error": None,
                        "_files_done": 0, "_size_check": 0.0, "created": now(), "updated": now()}

    cookie_path = None
    if cookies_text:
        try:
            cookie_path = write_cookie_file(job_id, cookies_text)
        except OSError:
            with LOCK:
                JOBS.pop(job_id, None)
            return json_error("Could not prepare your cookies on the server.", 500)
    threading.Thread(target=run_job, args=(job_id, url, media_type, fmt, is_playlist, cookie_path),
                     daemon=True).start()
    return jsonify(job_id=job_id)


def public_view(job_id):
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            return None
        status = job["status"]
        if status == "completed":
            return {"status": "completed", "download_url": f"/api/file/{job_id}",
                    "filename": html.escape(job["filename"] or "download")}
        if status == "error":
            return {"status": "error", "error": job["error"] or "Unknown error."}
        return {"status": status, "progress": job["progress"], "speed": job["speed"], "eta": job["eta"]}


@app.get("/api/progress/<job_id>")
def api_progress(job_id):
    if not JOB_ID_RE.match(job_id) or public_view(job_id) is None:
        return json_error("Job not found.", 404)

    def stream():
        last, last_beat = None, now()
        while True:
            snap = public_view(job_id)
            if snap is None:
                yield f"data: {json.dumps({'status': 'error', 'error': 'Job expired.'})}\n\n"
                return
            payload = json.dumps(snap)
            if payload != last:
                yield f"data: {payload}\n\n"
                last, last_beat = payload, now()
            elif now() - last_beat > 15:
                yield ": keepalive\n\n"  # stops proxies closing an idle stream
                last_beat = now()
            if snap["status"] in ("completed", "error"):
                return
            time.sleep(0.5)

    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/file/<job_id>")
def api_file(job_id):
    if not JOB_ID_RE.match(job_id):
        abort(404)
    with LOCK:
        job = JOBS.get(job_id)
        path = job["path"] if job and job["status"] == "completed" else None
    if not path or not Path(path).is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=Path(path).name)


if __name__ == "__main__":  # local use only; Railway uses gunicorn
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=env_int("PORT", 5000), threaded=True)
