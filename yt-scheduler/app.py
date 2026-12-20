import base64
import datetime as dt
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests as req
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from cryptography.fernet import Fernet, InvalidToken
from flask import (Flask, jsonify, redirect, render_template, request,
                   session, url_for)
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("autoshorts")

# ── Config ───────────────────────────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or BASE_DIR
UPLOAD_FOLDER = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "autoshorts.db")
DEFAULT_TZ = os.environ.get("APP_TIMEZONE", "Africa/Lagos")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
PRIVACY_OPTIONS = ("public", "unlisted", "private")
MAX_VIDEOS_PER_BATCH = 20
CHUNK_SIZE = 8 * 1024 * 1024  # resumable upload chunk, survives flaky connections

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def load_secret_key():
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    path = os.path.join(DATA_DIR, ".secret_key")
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(path, "w") as f:
        f.write(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


SECRET_KEY = load_secret_key()
FERNET = Fernet(base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest()))

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

scheduler = BackgroundScheduler(
    executors={"default": ThreadPoolExecutor(1)},  # one upload at a time, kind to hotspot data
    timezone="UTC",
)

# ── Database ─────────────────────────────────────────────────────────────────


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                video_path TEXT NOT NULL,
                title TEXT,
                description TEXT,
                tags TEXT,
                privacy TEXT DEFAULT 'public',
                run_at TEXT NOT NULL,
                schedule_time TEXT,
                status TEXT NOT NULL,
                error TEXT,
                progress INTEGER DEFAULT 0,
                attempts INTEGER DEFAULT 0,
                video_id TEXT,
                created_at TEXT
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                refresh_token TEXT
            )""")


def save_refresh_token(token):
    enc = FERNET.encrypt(token.encode()).decode()
    with db() as c:
        c.execute("INSERT OR REPLACE INTO account (id, refresh_token) VALUES (1, ?)", (enc,))


def get_refresh_token():
    with db() as c:
        row = c.execute("SELECT refresh_token FROM account WHERE id = 1").fetchone()
    if not row or not row["refresh_token"]:
        return None
    try:
        return FERNET.decrypt(row["refresh_token"].encode()).decode()
    except InvalidToken:
        return None  # SECRET_KEY changed, user has to reconnect


# ── Time helpers ─────────────────────────────────────────────────────────────


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def safe_tz(name):
    try:
        ZoneInfo(name)
        return name
    except Exception:
        return DEFAULT_TZ


def parse_local(value, tzname):
    """'2026-12-20T18:40' typed in the user's timezone -> aware UTC datetime."""
    naive = dt.datetime.strptime(value[:16], "%Y-%m-%dT%H:%M")
    return naive.replace(tzinfo=ZoneInfo(tzname)).astimezone(dt.timezone.utc)


# ── Google helpers ───────────────────────────────────────────────────────────


def client_config():
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    if client_id and client_secret:
        return client_id, client_secret
    path = os.path.join(BASE_DIR, "client_secrets.json")  # local dev only, gitignored
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
        cfg = data.get("web") or data.get("installed")
        return cfg["client_id"], cfg["client_secret"]
    raise RuntimeError("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET")


def generate_code_verifier():
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def generate_code_challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def get_redirect_uri():
    uri = url_for("oauth_callback", _external=True)
    if "localhost" not in uri and "127.0.0.1" not in uri and uri.startswith("http://"):
        uri = uri.replace("http://", "https://", 1)
    return uri


def upload_to_youtube(job, on_progress):
    client_id, client_secret = client_config()
    refresh_token = get_refresh_token()
    if not refresh_token:
        raise RuntimeError("YouTube is not connected. Reconnect, then hit retry.")
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
    )
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {
        "snippet": {
            "title": (job["title"] or "Untitled")[:100],
            "description": (job["description"] or "")[:5000],
            "tags": [t.strip() for t in (job["tags"] or "").split(",") if t.strip()],
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": job["privacy"] if job["privacy"] in PRIVACY_OPTIONS else "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(job["video_path"], chunksize=CHUNK_SIZE, resumable=True)
    request_ = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request_.next_chunk(num_retries=5)
        if status:
            on_progress(int(status.progress() * 100))
    return response["id"]


def friendly_error(exc):
    text = str(exc)
    low = text.lower()
    if "quotaexceeded" in low or "quota" in low:
        return "YouTube daily upload quota reached. Hit retry tomorrow."
    if "invalid_grant" in low or "not connected" in low:
        return "YouTube login expired. Reconnect, then hit retry."
    if "uploadlimitexceeded" in low:
        return "YouTube upload limit reached for this channel. Try again later."
    return text[:300]


# ── Job runner ───────────────────────────────────────────────────────────────


def set_job(job_id, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    with db() as c:
        c.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))


def run_job(job_id):
    with db() as c:
        job = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job or job["status"] != "queued":
            return
        c.execute(
            "UPDATE jobs SET status='uploading', error=NULL, progress=0, attempts=attempts+1 WHERE id=?",
            (job_id,),
        )
    log.info("uploading %s (%s)", job["title"], job_id)
    last = {"t": 0}

    def on_progress(pct):
        if time.time() - last["t"] > 2 or pct >= 100:
            last["t"] = time.time()
            set_job(job_id, progress=pct)

    try:
        if not os.path.exists(job["video_path"]):
            raise RuntimeError("Video file is missing on the server. Remove this job and upload again.")
        video_id = upload_to_youtube(job, on_progress)
    except Exception as exc:  # noqa: BLE001
        log.exception("upload failed for %s", job_id)
        set_job(job_id, status="failed", error=friendly_error(exc))
        return
    set_job(job_id, status="done", progress=100, video_id=video_id, error=None)
    try:
        os.remove(job["video_path"])
    except OSError:
        pass
    log.info("uploaded %s -> %s", job["title"], video_id)


def enqueue(job_id, run_at):
    when = max(run_at, utcnow() + dt.timedelta(seconds=2))  # overdue jobs go out right away
    scheduler.add_job(
        run_job, "date", run_date=when, args=[job_id], id=job_id,
        replace_existing=True, misfire_grace_time=None,
    )


def boot():
    """Open the database, start the scheduler and put every pending job back in the queue."""
    init_db()
    if not APP_PASSWORD:
        log.warning("APP_PASSWORD is not set, the app is open to anyone who can reach it")
    scheduler.start()
    with db() as c:
        c.execute("UPDATE jobs SET status='queued' WHERE status='uploading'")  # interrupted by a restart
        rows = c.execute("SELECT id, run_at FROM jobs WHERE status='queued'").fetchall()
    for row in rows:
        enqueue(row["id"], dt.datetime.fromisoformat(row["run_at"]))
    log.info("restored %d queued job(s)", len(rows))


# ── Login gate ───────────────────────────────────────────────────────────────

_failed = {}  # ip -> [timestamps]


def too_many_attempts(ip):
    now = time.time()
    recent = [t for t in _failed.get(ip, []) if now - t < 600]
    _failed[ip] = recent
    return len(recent) >= 5


@app.before_request
def gate():
    if not APP_PASSWORD or request.endpoint in ("login", "static"):
        return None
    if session.get("authed"):
        return None
    if request.method != "GET" or request.path in ("/jobs", "/status"):
        return jsonify({"error": "Not logged in"}), 401
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PASSWORD:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if too_many_attempts(ip):
            error = "Too many tries. Wait a few minutes."
        elif secrets.compare_digest(request.form.get("password", ""), APP_PASSWORD):
            session["authed"] = True
            return redirect(url_for("index"))
        else:
            _failed.setdefault(ip, []).append(time.time())
            error = "Wrong password."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.pop("authed", None)
    return redirect(url_for("login") if APP_PASSWORD else url_for("index"))


# ── Routes ───────────────────────────────────────────────────────────────────


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/auth")
def auth():
    client_id, _ = client_config()
    verifier = generate_code_verifier()
    state = secrets.token_urlsafe(16)
    redirect_uri = get_redirect_uri()
    session.update(code_verifier=verifier, state=state, redirect_uri=redirect_uri)
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": generate_code_challenge(verifier),
        "code_challenge_method": "S256",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params))


@app.route("/oauth_callback")
def oauth_callback():
    if request.args.get("error"):
        return f"Google sign-in failed: {request.args['error']}", 400
    expected_state = session.pop("state", None)
    if not expected_state or request.args.get("state") != expected_state:
        return "Sign-in session expired or invalid. Go back and press Connect YouTube again.", 400
    client_id, client_secret = client_config()
    resp = req.post(TOKEN_URI, data={
        "code": request.args.get("code"),
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": session.get("redirect_uri"),
        "grant_type": "authorization_code",
        "code_verifier": session.get("code_verifier"),
    }, timeout=30)
    data = resp.json()
    if not resp.ok or not data.get("refresh_token"):
        log.error("token exchange failed: %s", data.get("error"))
        return "Could not get a YouTube login token. Remove the app at myaccount.google.com/permissions and connect again.", 400
    save_refresh_token(data["refresh_token"])
    return redirect(url_for("index"))


@app.route("/status")
def status():
    return jsonify({
        "logged_in": bool(get_refresh_token()),
        "password_enabled": bool(APP_PASSWORD),
    })


@app.route("/upload", methods=["POST"])
def upload():
    if not get_refresh_token():
        return jsonify({"error": "Connect YouTube first"}), 401
    files = [f for f in request.files.getlist("videos") if f and f.filename]
    if not files:
        return jsonify({"error": "No videos selected"}), 400
    if len(files) > MAX_VIDEOS_PER_BATCH:
        return jsonify({"error": f"Max {MAX_VIDEOS_PER_BATCH} videos per batch"}), 400

    titles = request.form.getlist("title")
    descriptions = request.form.getlist("description")
    tags_list = request.form.getlist("tags")
    times = request.form.getlist("schedule_time")
    privacies = request.form.getlist("privacy")
    tzname = safe_tz(request.form.get("tz") or DEFAULT_TZ)

    def pick(values, i, default=""):
        return values[i] if i < len(values) else default

    created = 0
    for i, file in enumerate(files):
        job_id = str(uuid.uuid4())
        name = secure_filename(file.filename) or "video.mp4"
        path = os.path.join(UPLOAD_FOLDER, f"{job_id}_{name}")
        file.save(path)

        local_time = pick(times, i)
        try:
            run_at = parse_local(local_time, tzname)
        except ValueError:
            run_at = utcnow() + dt.timedelta(minutes=10)
            local_time = run_at.astimezone(ZoneInfo(tzname)).strftime("%Y-%m-%dT%H:%M")
        privacy = pick(privacies, i, "public")
        if privacy not in PRIVACY_OPTIONS:
            privacy = "public"

        with db() as c:
            c.execute(
                """INSERT INTO jobs (id, video_path, title, description, tags, privacy,
                                     run_at, schedule_time, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)""",
                (job_id, path, pick(titles, i, name)[:100], pick(descriptions, i),
                 pick(tags_list, i), privacy, run_at.isoformat(), local_time,
                 utcnow().isoformat()),
            )
        enqueue(job_id, run_at)
        created += 1
    return jsonify({"message": f"{created} video(s) scheduled!"})


@app.route("/jobs")
def get_jobs():
    with db() as c:
        rows = c.execute(
            """SELECT id, title, schedule_time, status, error, progress, video_id, privacy
               FROM jobs ORDER BY run_at, created_at"""
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/retry/<job_id>", methods=["POST"])
def retry_job(job_id):
    with db() as c:
        job = c.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            return jsonify({"error": "Job not found"}), 404
        if job["status"] != "failed":
            return jsonify({"error": "Only failed jobs can be retried"}), 409
        c.execute("UPDATE jobs SET status='queued', error=NULL, progress=0 WHERE id=?", (job_id,))
    enqueue(job_id, utcnow())
    return jsonify({"message": "Retrying"})


@app.route("/delete_job/<job_id>", methods=["DELETE"])
def delete_job(job_id):
    with db() as c:
        job = c.execute("SELECT video_path, status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            return jsonify({"message": "Deleted"})
        if job["status"] == "uploading":
            return jsonify({"error": "Uploading right now, wait for it to finish"}), 409
        c.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    try:
        scheduler.remove_job(job_id)
    except Exception:  # noqa: BLE001
        pass
    try:
        os.remove(job["video_path"])
    except OSError:
        pass
    return jsonify({"message": "Deleted"})


if __name__ == "__main__":
    boot()
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=False, host="0.0.0.0", port=port)
