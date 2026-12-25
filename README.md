# MediaMint

MediaMint is a YouTube Video & Shorts downloader web app built with a FastAPI + `yt-dlp` backend and a Tailwind CSS + vanilla JavaScript glassmorphism frontend.

## Project Structure

```text
MediaMint/
├── backend/
│   ├── main.py
│   ├── downloader.py
│   ├── requirements.txt
│   └── downloads/
├── frontend/
│   ├── index.html
│   └── assets/
│       ├── css/style.css
│       ├── js/app.js
│       └── images/
└── README.md
```

## How to Run

### 1. Activate the Virtual Environment & Install Dependencies

From the `MediaMint/` root directory:

- **Windows (PowerShell):**
  ```powershell
  # Skip if venv/ already exists
  python -m venv venv
  .\venv\Scripts\Activate.ps1
  pip install -r backend/requirements.txt
  ```
- **macOS / Linux:**
  ```bash
  python3 -m venv venv
  source venv/bin/activate
  pip install -r backend/requirements.txt
  ```

> **Prerequisite:** Make sure `ffmpeg` is installed and available on your `PATH` (required to merge MP4 streams and extract MP3 audio).

### 2. Start the FastAPI Backend

```bash
cd backend
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

- API health check: `http://127.0.0.1:8000/api/health`
- Interactive API docs: `http://127.0.0.1:8000/docs`

### 3. Open the Frontend

Serve `frontend/` locally (recommended for clipboard Paste support):

```bash
python -m http.server 4173 --bind 127.0.0.1 --directory frontend
```

Then open `http://127.0.0.1:4173/` in your browser (or open `frontend/index.html` directly).

## Configuration (Environment Variables)

Set these before starting `uvicorn` when hosting outside the default local ports:

| Variable | Default | Purpose |
| --- | --- | --- |
| `MEDIAMINT_ALLOWED_ORIGINS` | Local dev ports (`4173`, `5500`, `3000`, `8000`) + `null` | Comma-separated CORS origins allowed by the backend |
| `MEDIAMINT_API_BASE_URL` | *(empty — relative paths)* | Optional base URL prepended to returned `progress_url`, `file_url`, and `download_url` values |
| `MEDIAMINT_INFO_RATE_LIMIT` | `20` | Max `/api/info` requests per IP per window |
| `MEDIAMINT_DOWNLOAD_RATE_LIMIT` | `6` | Max `/api/download` requests per IP per window |
| `MEDIAMINT_RATE_WINDOW_SECONDS` | `60` | Sliding rate-limit window duration in seconds |
| `MEDIAMINT_MAX_CONCURRENT_INFO` | `4` | Max simultaneous `/api/info` lookups |
| `MEDIAMINT_MAX_CONCURRENT_DOWNLOADS` | `3` | Max simultaneous active download jobs |
| `MEDIAMINT_DOWNLOAD_TTL_SECONDS` | `3600` | Seconds before completed/orphaned download folders are purged |
| `MEDIAMINT_CLEANUP_INTERVAL_SECONDS` | `300` | Background cleanup sweep interval in seconds |

Example (PowerShell):

```powershell
$env:MEDIAMINT_ALLOWED_ORIGINS = "https://your-frontend.example"
$env:MEDIAMINT_API_BASE_URL = "https://your-api.example"
```

> **Note:** The vanilla JS frontend has no build step to read OS env vars; update `API_BASE_URL` at the top of `frontend/assets/js/app.js` if you deploy the backend to a different host or port. The built-in rate/concurrency guards are single-process in-memory limits—use a reverse proxy or shared store (e.g. Redis) for multi-worker production deployments.

## Troubleshooting

- **`yt-dlp` extraction failures or missing formats:** YouTube changes its APIs frequently. Activate your virtual environment, run `pip install --upgrade yt-dlp`, and restart `uvicorn`.
- **`ffmpeg` not found (`503` error):** Confirm it is on your `PATH` with `ffmpeg -version`. Install it via `winget install Gyan.FFmpeg` (Windows), `brew install ffmpeg` (macOS), or `sudo apt install ffmpeg` (Debian/Ubuntu), then open a new terminal and restart `uvicorn`.
- **Shorts URL rejected or wrong quality:** Paste a specific link such as `https://www.youtube.com/shorts/<video_id>`, `https://youtu.be/<video_id>`, or `https://www.youtube.com/watch?v=<video_id>` (the bare `/shorts` feed page has no video ID). Vertical Shorts map resolution by their short side (e.g. `1080×1920` appears as `1080p`).

## Disclaimer

MediaMint is intended strictly for personal, educational, or authorized use. Respect copyright laws, content creators' rights, and YouTube's Terms of Service—only download videos or Shorts that you own or have explicit permission to download.
