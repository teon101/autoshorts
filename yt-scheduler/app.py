from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials
from apscheduler.schedulers.background import BackgroundScheduler
import os, json, uuid, datetime, hashlib, base64, secrets, requests as req

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "yt-scheduler-secret-key")
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

UPLOAD_FOLDER = "uploads"
JOBS_FILE = "jobs.json"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

CLIENT_SECRETS_FILE = "client_secrets.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

scheduler = BackgroundScheduler()
scheduler.start()

# ── PKCE helpers ─────────────────────────────────────────────────────────────

def generate_code_verifier():
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()

def generate_code_challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

def load_client_secrets():
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    if client_id and client_secret:
        return {"client_id": client_id, "client_secret": client_secret}
    with open(CLIENT_SECRETS_FILE) as f:
        data = json.load(f)
    return data.get("web") or data.get("installed")

def get_redirect_uri():
    uri = url_for("oauth_callback", _external=True)
    if "localhost" not in uri and uri.startswith("http://"):
        uri = uri.replace("http://", "https://", 1)
    return uri

# ── Job helpers ───────────────────────────────────────────────────────────────

def load_jobs():
    if not os.path.exists(JOBS_FILE):
        return []
    with open(JOBS_FILE) as f:
        return json.load(f)

def save_jobs(jobs):
    with open(JOBS_FILE, "w") as f:
        json.dump(jobs, f, indent=2)

def upload_to_youtube(credentials_dict, video_path, title, description, tags):
    creds = Credentials(**credentials_dict)
    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": [t.strip() for t in tags.split(",") if t.strip()],
            "categoryId": "22"
        },
        "status": {"privacyStatus": "public"}
    }
    media = MediaFileUpload(video_path, chunksize=-1, resumable=True)
    insert_request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    insert_request.execute()
    print(f"[UPLOADED] {title}")

def schedule_upload(job):
    upload_to_youtube(
        job["credentials"],
        job["video_path"],
        job["title"],
        job["description"],
        job["tags"]
    )
    jobs = load_jobs()
    for j in jobs:
        if j["id"] == job["id"]:
            j["status"] = "done"
    save_jobs(jobs)

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/auth")
def auth():
    secrets_data = load_client_secrets()
    client_id = secrets_data["client_id"]

    code_verifier = generate_code_verifier()
    code_challenge = generate_code_challenge(code_verifier)

    session["code_verifier"] = code_verifier
    state = secrets.token_urlsafe(16)
    session["state"] = state

    redirect_uri = get_redirect_uri()
    session["redirect_uri"] = redirect_uri

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256"
    }

    from urllib.parse import urlencode
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)
    return redirect(auth_url)

@app.route("/oauth_callback")
def oauth_callback():
    code = request.args.get("code")
    secrets_data = load_client_secrets()

    token_response = req.post("https://oauth2.googleapis.com/token", data={
        "code": code,
        "client_id": secrets_data["client_id"],
        "client_secret": secrets_data["client_secret"],
        "redirect_uri": session["redirect_uri"],
        "grant_type": "authorization_code",
        "code_verifier": session["code_verifier"]
    })

    token_data = token_response.json()

    session["credentials"] = {
        "token": token_data["access_token"],
        "refresh_token": token_data.get("refresh_token"),
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": secrets_data["client_id"],
        "client_secret": secrets_data["client_secret"],
        "scopes": SCOPES
    }

    return redirect(url_for("index"))

@app.route("/status")
def status():
    return jsonify({"logged_in": "credentials" in session})

@app.route("/upload", methods=["POST"])
def upload():
    if "credentials" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    files = request.files.getlist("videos")
    titles = request.form.getlist("title")
    descriptions = request.form.getlist("description")
    tags_list = request.form.getlist("tags")
    times = request.form.getlist("schedule_time")

    jobs = load_jobs()

    for i, file in enumerate(files):
        job_id = str(uuid.uuid4())
        filename = f"{job_id}_{file.filename}"
        path = os.path.join(UPLOAD_FOLDER, filename)
        file.save(path)

        post_time = datetime.datetime.strptime(times[i], "%Y-%m-%dT%H:%M")

        job = {
            "id": job_id,
            "video_path": path,
            "title": titles[i],
            "description": descriptions[i],
            "tags": tags_list[i],
            "schedule_time": times[i],
            "status": "scheduled",
            "credentials": session["credentials"]
        }
        jobs.append(job)

        scheduler.add_job(
            schedule_upload,
            "date",
            run_date=post_time,
            args=[job],
            id=job_id
        )

    save_jobs(jobs)
    return jsonify({"message": f"{len(files)} video(s) scheduled!"})

@app.route("/jobs")
def get_jobs():
    return jsonify(load_jobs())

@app.route("/delete_job/<job_id>", methods=["DELETE"])
def delete_job(job_id):
    jobs = load_jobs()
    jobs = [j for j in jobs if j["id"] != job_id]
    save_jobs(jobs)
    try:
        scheduler.remove_job(job_id)
    except:
        pass
    return jsonify({"message": "Deleted"})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=False, host="0.0.0.0", port=port)
