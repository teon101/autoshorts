# AutoShorts

Small Flask app that uploads your Shorts to YouTube at the times you pick.
Drop videos in, set title, visibility and time, and it posts them for you.

## Run it locally

```bash
cd yt-scheduler
pip install -r requirements.txt
cp .env.example .env   # fill the values, then export them in your shell
python app.py
```

Open http://localhost:5000 and press Connect YouTube.

## Environment variables

| Name | What it does |
| --- | --- |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | OAuth app from Google Cloud Console |
| `SECRET_KEY` | Signs login cookies and encrypts the stored YouTube token |
| `APP_PASSWORD` | Password for the app. Leave empty only on your own laptop |
| `DATA_DIR` | Folder for the database and video files. Use a persistent disk |
| `APP_TIMEZONE` | Fallback timezone, default `Africa/Lagos` |

The redirect URI registered in Google Cloud must be `https://<your-host>/oauth_callback`
(or `http://localhost:5000/oauth_callback` locally).

## Notes

- The queue lives in SQLite (`DATA_DIR/autoshorts.db`) and is reloaded on startup. Jobs that were
  due while the app was off go out as soon as it starts again.
- The server must be running at the scheduled time. A host that sleeps (like Render's free tier)
  will miss uploads until it wakes up, and a host without a persistent disk loses the queue on restart.
- Uploads are resumable and sent in 8 MB chunks, one at a time.
- Failed jobs show the reason and have a retry button. YouTube's default API quota allows
  roughly 6 uploads a day.
- Never commit `client_secrets.json`. It is in `.gitignore`.
