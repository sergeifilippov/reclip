import os
import uuid
import glob
import json
import subprocess
import time
import threading
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}

RETENTION_DAYS = float(os.environ.get("RECLIP_RETENTION_DAYS", "7"))  # 0 disables cleanup
CLEANUP_INTERVAL_SECONDS = 3600


def cleanup_downloads():
    """Delete downloaded files older than RETENTION_DAYS."""
    cutoff = time.time() - RETENTION_DAYS * 86400
    for entry in os.scandir(DOWNLOAD_DIR):
        if entry.is_file() and entry.stat().st_mtime < cutoff:
            try:
                os.remove(entry.path)
                print(f"cleanup: removed {entry.name}", flush=True)
            except OSError as error:
                print(f"cleanup: could not remove {entry.name}: {error}", flush=True)


def cleanup_loop():
    # Runs at startup and hourly; the container rarely restarts, so startup alone is not enough.
    while True:
        try:
            cleanup_downloads()
        except Exception as error:
            print(f"cleanup: failed: {error}", flush=True)
        time.sleep(CLEANUP_INTERVAL_SECONDS)


if RETENTION_DAYS > 0:
    threading.Thread(target=cleanup_loop, daemon=True).start()
else:
    print("cleanup: WARNING: RECLIP_RETENTION_DAYS is 0, downloads are never deleted and the disk may fill up", flush=True)


def parse_ytdlp_json(stdout):
    """Parse yt-dlp JSON output.

    With ``-j`` yt-dlp prints one JSON object per line. Some extractors
    emit multiple videos even with ``--no-playlist``, so stdout contains
    several objects and a plain ``json.loads`` raises "Extra data".
    Return the first valid object.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
    raise ValueError("yt-dlp returned no data")


APPLE_VIDEO_CODECS = {"h264", "hevc"}
APPLE_AUDIO_CODECS = {"aac", "mp3", "alac"}


def make_apple_compatible(path):
    """QuickTime and iOS only play H.264/HEVC with AAC in MP4. Sites often
    serve VP9/AV1/Opus, so re-encode only the streams that need it."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    )
    streams = [line.split(",")[:2] for line in probe.stdout.split()]
    video = next((name for name, kind in streams if kind == "video"), None)
    audio = next((name for name, kind in streams if kind == "audio"), None)
    video_ok = video is None or video in APPLE_VIDEO_CODECS
    audio_ok = audio is None or audio in APPLE_AUDIO_CODECS
    if video_ok and audio_ok and video != "hevc":
        return

    video_args = ["-c:v", "copy"] if video_ok else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    if video == "hevc":
        video_args += ["-tag:v", "hvc1"]  # QuickTime ignores HEVC tagged hev1
    audio_args = ["-c:a", "copy"] if audio_ok else ["-c:a", "aac", "-b:a", "192k"]
    converted = path + ".apple.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0?", "-map", "0:a:0?",
         *video_args, *audio_args, "-movflags", "+faststart", converted],
        capture_output=True, text=True, check=True, timeout=1800,
    )
    os.replace(converted, path)


def run_download(job_id, url, format_choice, format_id):
    job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    # Prefer H.264 + AAC so most downloads need no re-encode for Apple players.
    cmd = ["yt-dlp", "--no-playlist", "-o", out_template, "-S", "res,vcodec:h264,acodec:aac"]

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            job["status"] = "error"
            job["error"] = result.stderr.strip().split("\n")[-1]
            return

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not files:
            job["status"] = "error"
            job["error"] = "Download completed but no file was found"
            return

        if format_choice == "audio":
            target = [f for f in files if f.endswith(".mp3")]
            chosen = target[0] if target else files[0]
        else:
            target = [f for f in files if f.endswith(".mp4")]
            chosen = target[0] if target else files[0]
            make_apple_compatible(chosen)

        for f in files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        job["status"] = "done"
        job["file"] = chosen
        ext = os.path.splitext(chosen)[1]
        title = job.get("title", "").strip()
        # Sanitize title for filename
        if title:
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:100].strip()
            job["filename"] = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            job["filename"] = os.path.basename(chosen)
    except subprocess.TimeoutExpired:
        job["status"] = "error"
        job["error"] = "Download timed out (5 min limit)"
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)


@app.route("/")
def index():
    return render_template("index.html", retention_days=f"{RETENTION_DAYS:g}" if RETENTION_DAYS > 0 else None)  # None: cleanup off, page shows a disk-space warning


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = ["yt-dlp", "--no-playlist", "-j", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — keep best format per resolution
        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            if height and f.get("vcodec", "none") != "none":
                # Prefer H.264 per resolution (plays on Apple devices without re-encode), then bitrate.
                rank = (f.get("vcodec", "").startswith("avc1"), f.get("tbr") or 0)
                current = best_by_height.get(height)
                if current is None or rank > (current.get("vcodec", "").startswith("avc1"), current.get("tbr") or 0):
                    best_by_height[height] = f

        formats = []
        for height, f in best_by_height.items():
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
            })
        formats.sort(key=lambda x: x["height"], reverse=True)

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = ["yt-dlp", "--flat-playlist", "-J", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = [entry.get("url") for entry in entries if entry.get("url")]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid.uuid4().hex[:10]
    jobs[job_id] = {"status": "downloading", "url": url, "title": title}

    thread = threading.Thread(target=run_download, args=(job_id, url, format_choice, format_id))
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
    })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404
    if not os.path.exists(job["file"]):
        return jsonify({"error": "File expired and was cleaned up"}), 410
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)
