#!/usr/bin/env python3
"""Native messaging host: bridges the Motrix extension to yt-dlp and ffmpeg."""
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request

LOG_DIR = os.path.expanduser("~/.cache/motrix-extension")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
MEDIA_EXT = re.compile(r"\.(mp4|webm|mkv|mp3|m4a|m3u8|ts|flv|avi|mov|wav|ogg)$", re.IGNORECASE)


def get_message():
    raw_length = sys.stdin.buffer.read(4)
    if len(raw_length) == 0:
        sys.exit(0)
    msg_length = struct.unpack('@I', raw_length)[0]
    message = sys.stdin.buffer.read(msg_length).decode('utf-8')
    return json.loads(message)


def encode_message(message_content):
    encoded_content = json.dumps(message_content).encode('utf-8')
    encoded_length = struct.pack('@I', len(encoded_content))
    return {'length': encoded_length, 'content': encoded_content}


def send_message(encoded_message):
    sys.stdout.buffer.write(encoded_message['length'])
    sys.stdout.buffer.write(encoded_message['content'])
    sys.stdout.buffer.flush()


def log(text):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, "host.log"), "a") as f:
        f.write(text + "\n")


def notify(title, body):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Motrix", title, body])
    print(f"{title}: {body}", flush=True)


def find_ytdlp():
    local_bin = os.path.expanduser("~/.local/bin/yt-dlp")
    return shutil.which("yt-dlp") or (local_bin if os.path.exists(local_bin) else "yt-dlp")


def safe_name(title, default="video"):
    """Title -> filename stem: no media extension, no characters a filesystem rejects."""
    stem = MEDIA_EXT.sub("", title or "")
    stem = "".join(c for c in stem if c not in '<>:"/\\|?*\n\r\t').strip().replace(" ", "_")
    return stem or default


def ytdlp_info(url):
    # "--" so a URL can never be read as a yt-dlp option
    res = subprocess.run([find_ytdlp(), "-J", "--no-playlist", "--", url],
                         capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"yt-dlp failed: {res.stderr.strip()}")
    return json.loads(res.stdout)


def is_direct(f):
    """A plain HTTP file aria2 can fetch, as opposed to an HLS/DASH manifest."""
    return bool(f.get("url")) and f.get("protocol") in ("http", "https")


def pick_audio(formats, video_ext):
    """Best audio-only stream that ffmpeg can mux into the video's container, or None."""
    if not shutil.which("ffmpeg"):
        return None
    want = "webm" if video_ext == "webm" else "m4a"
    candidates = [f for f in formats
                  if is_direct(f) and f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")
                  and (video_ext != "webm" or f.get("ext") == "webm")]  # webm cannot hold AAC
    if not candidates:
        return None
    best = max(candidates, key=lambda f: (f.get("language_preference") or -1,
                                          "drc" not in (f.get("format_id") or ""),
                                          f.get("ext") == want,
                                          f.get("abr") or 0))
    return {"url": best["url"], "ext": best["ext"]}


def video_formats(info):
    """Downloadable video formats, best first. Video-only ones carry the audio stream to merge in."""
    formats = info.get("formats") or []
    videos = [f for f in formats if f.get("vcodec") != "none" and f.get("url")]
    direct = [f for f in videos if is_direct(f)]
    # Sites that only serve HLS still get a list; those entries go to the background yt-dlp download.
    chosen = direct or [f for f in videos if (f.get("protocol") or "").startswith("m3u8")]

    result = []
    for f in chosen:
        height = f.get("height") or 0
        ext = f.get("ext") or "mp4"
        fps = f.get("fps")
        hls = not is_direct(f)
        has_audio = f.get("acodec") != "none"
        audio = None if has_audio or hls else pick_audio(formats, ext)

        label = f"{height}p" if height else "Video"
        if height and fps and fps > 30:
            label += f"{int(fps)}"
        if not (has_audio or audio or hls):
            label += " (No Sound)"
        label += f" .{ext}"

        result.append({
            "url": f["url"],
            "format_id": f.get("format_id"),
            "label": label,
            "height": height,
            "ext": ext,
            "has_audio": has_audio,
            "audio": audio,
            "hls": hls,
            "headers": f.get("http_headers") or info.get("http_headers") or {},
        })
    return sorted(result, key=lambda x: x["height"], reverse=True)


def get_formats(msg):
    info = ytdlp_info(msg["url"])
    unique, seen = [], set()
    for f in video_formats(info):
        if f["label"] not in seen:
            seen.add(f["label"])
            unique.append(f)
    log(f"Returning {len(unique)} formats")
    return {"success": True, "formats": unique, "title": safe_name(info.get("title")),
            "headers": info.get("http_headers", {})}


def get_best(msg):
    info = ytdlp_info(msg["url"])
    videos = [f for f in video_formats(info) if not f["hls"]]
    if not videos:
        return {"success": False, "error": "No downloadable format found"}
    with_sound = [f for f in videos if f["has_audio"] or f["audio"]]
    # Sound first, then resolution; at equal height a pre-merged file needs no ffmpeg step.
    chosen = max(with_sound or videos, key=lambda f: (f["height"], f["has_audio"], f["ext"] == "mp4"))
    return {
        "success": True,
        "direct_url": chosen["url"],
        "filename": f"{safe_name(info.get('title'))}.{chosen['ext']}",
        "headers": chosen["headers"],
        "audio": chosen["audio"],
        "has_audio": bool(chosen["has_audio"] or chosen["audio"]),
    }


def resolve_redirect(msg):
    url = msg["url"]
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return {"success": True, "final_url": response.geturl()}
    except Exception as e:
        # Fall back to the original URL if HEAD fails
        return {"success": True, "final_url": url, "error": str(e)}


def get_linkedin_mp4(msg):
    """The logged-out HTML of a LinkedIn post carries the direct MP4 in a data-sources attribute."""
    post_url = msg.get("post_url") or msg["url"]
    req = urllib.request.Request(post_url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as response:
        page = response.read().decode("utf-8", "replace")
    match = re.search(r'data-sources="([^"]+)"', page)
    sources = json.loads(html.unescape(match.group(1))) if match else []
    src = next((s["src"] for s in sources if s.get("src")), None)
    if not src:
        log("LinkedIn: no video with data-sources in public HTML")
        return {"success": False, "error": "No video with data-sources found in public HTML"}
    return {"success": True, "direct_url": src,
            "filename": safe_name(msg.get("filename"), "linkedin_video") + ".mp4"}


def spawn_job(job):
    """Run a long task in a detached copy of this script, so it outlives the browser's host process."""
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, "jobs.log"), "a") as out:
        # The job travels in the environment, not argv: it can hold the RPC secret and argv shows in `ps`.
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--job"],
                         env={**os.environ, "MOTRIX_JOB": json.dumps(job)},
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=out, stderr=out)


def download_background(msg):
    """yt-dlp downloads and merges by itself: for HLS streams, which aria2 cannot assemble."""
    out_dir = msg.get("dir") or os.path.expanduser("~/Downloads/Videos")
    os.makedirs(out_dir, exist_ok=True)
    title = safe_name(msg.get("filename"))
    format_id = msg.get("format_id")
    spawn_job({
        "kind": "ytdlp",
        "url": msg["url"],
        "title": title,
        "format": f"{format_id}+ba/{format_id}/b" if format_id else "bv*+ba/b",
        # "%" would otherwise start a yt-dlp output-template field
        "out": os.path.join(out_dir, title.replace("%", "%%") + ".%(ext)s"),
        "referer": msg.get("referer"),
    })
    log(f"Started background download for {msg['url']} to {out_dir}")
    return {"success": True, "message": f"Started downloading to {out_dir} in the background!"}


def merge_when_done(msg):
    if not re.match(r"https?://", msg.get("rpc_url") or ""):
        return {"success": False, "error": "Invalid RPC URL"}
    if not shutil.which("ffmpeg"):
        return {"success": False, "error": "ffmpeg is not installed"}
    spawn_job({"kind": "merge", **{k: msg.get(k) for k in ("rpc_url", "secret", "video_gid", "audio_gid")}})
    return {"success": True}


def run_ytdlp_job(job):
    cmd = [find_ytdlp(), "-f", job["format"], "--merge-output-format", "mp4", "--no-playlist", "-o", job["out"]]
    if job.get("referer"):
        cmd += ["--add-headers", f"Referer:{job['referer']}"]
    # Browser cookies unlock login-only videos, but reading them fails outright when the user's
    # browser is not Chrome or its profile is locked, so retry without them.
    ok = any(subprocess.run(cmd + extra + ["--", job["url"]]).returncode == 0
             for extra in (["--cookies-from-browser", "chrome"], []))
    notify("Download finished" if ok else "Download failed", job["title"])


def rpc(job, method, *params):
    token = [f"token:{job['secret']}"] if job.get("secret") else []
    body = json.dumps({"jsonrpc": "2.0", "id": "merge", "method": method, "params": token + list(params)})
    req = urllib.request.Request(job["rpc_url"], body.encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)["result"]


def run_merge_job(job, poll=3):
    """Wait for the video and audio tasks in Motrix, then mux the audio into the video file."""
    paths = {}
    gids = (job["video_gid"], job["audio_gid"])
    # shortcut: gives up after 24h and loses track of a part that finishes while Motrix is being
    # restarted; persist jobs to disk if downloads that long or restarts mid-download matter.
    deadline = time.time() + 24 * 3600
    while len(paths) < 2:
        if time.time() > deadline:
            return notify("Merge gave up", "Video and audio did not finish within 24 hours")
        for gid in gids:
            if gid in paths:
                continue
            try:
                status = rpc(job, "aria2.tellStatus", gid, ["status", "files"])
            except urllib.error.HTTPError:  # aria2 answers 400 for a GID it no longer knows
                return notify("Merge cancelled", "A part of the video was removed from Motrix")
            except OSError:  # Motrix is not running right now; keep waiting
                break
            if status["status"] == "complete":
                paths[gid] = status["files"][0]["path"]
            elif status["status"] in ("error", "removed"):
                return notify("Merge cancelled", "A part of the video failed to download")
        if len(paths) < 2:
            time.sleep(poll)

    video, audio = paths[job["video_gid"]], paths[job["audio_gid"]]
    root, ext = os.path.splitext(video)
    tmp = f"{root}.merging{ext or '.mkv'}"
    res = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", video, "-i", audio,
                          "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", tmp])
    if res.returncode != 0:
        return notify("Merge failed", f"Video and audio were left unmerged next to {os.path.basename(video)}")
    # Replace the video in place, so the task Motrix lists keeps pointing at the finished file.
    os.replace(tmp, video)
    os.remove(audio)
    try:
        rpc(job, "aria2.removeDownloadResult", job["audio_gid"])
    except OSError:
        pass
    notify("Download finished", os.path.basename(video))


ACTIONS = {
    "get_best": get_best,
    "get_formats": get_formats,
    "resolve_redirect": resolve_redirect,
    "get_linkedin_mp4": get_linkedin_mp4,
    "download_hls_background": download_background,
}


def handle(msg):
    action = msg.get("action", "get_best")
    if action == "merge_when_done":
        return merge_when_done(msg)
    url = msg.get("url")
    # Page-controlled text reaches this point; only real web URLs may go on to yt-dlp or urllib.
    if not isinstance(url, str) or not re.match(r"https?://", url):
        return {"success": False, "error": "No valid http(s) URL provided"}
    if action not in ACTIONS:
        return {"success": False, "error": f"Unknown action: {action}"}
    log(f"Received action: {action}, url: {url}")
    return ACTIONS[action](msg)


def main():
    if sys.argv[1:] == ["--job"]:
        job = json.loads(os.environ["MOTRIX_JOB"])
        return (run_merge_job if job["kind"] == "merge" else run_ytdlp_job)(job)
    while True:
        message = get_message()
        try:
            reply = handle(message)
        except Exception as e:
            log(f"Exception: {e}")
            reply = {"success": False, "error": str(e)}
        send_message(encode_message(reply))


if __name__ == "__main__":
    main()
