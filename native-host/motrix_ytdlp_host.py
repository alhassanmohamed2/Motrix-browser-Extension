#!/usr/bin/env python3
import sys
import json
import struct
import subprocess
import os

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

while True:
    try:
        received_message = get_message()
        if "url" in received_message:
            url = received_message["url"]
            action = received_message.get("action", "get_best")
            
            try:
                with open("/tmp/motrix_host.log", "a") as f:
                    f.write(f"Received action: {action}, url: {url}\n")
                
                import shutil
                yt_dlp_path = shutil.which("yt-dlp")
                if not yt_dlp_path:
                    import os
                    local_bin = os.path.expanduser("~/.local/bin/yt-dlp")
                    if os.path.exists(local_bin):
                        yt_dlp_path = local_bin
                    else:
                        yt_dlp_path = "yt-dlp"

                if action == "get_linkedin_mp4":
                    # Foogaro method: fetch the PUBLIC (logged-out) version of the LinkedIn post.
                    # The public SSR HTML contains a <video> tag with data-sources attribute
                    # holding the direct MP4 URL.
                    import requests as req_lib
                    from bs4 import BeautifulSoup
                    
                    post_url = received_message.get("post_url", url)
                    with open("/tmp/motrix_host.log", "a") as f:
                        f.write(f"Foogaro: Fetching public HTML for {post_url}\n")
                    
                    res = req_lib.get(post_url, headers={
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
                    })
                    soup = BeautifulSoup(res.text, features='html.parser')
                    videos = soup.find_all('video')
                    
                    if videos and videos[0].get('data-sources'):
                        import json as json_mod
                        sources = json_mod.loads(videos[0]['data-sources'])
                        mp4_url = sources[0]['src'] if sources else None
                        
                        if mp4_url:
                            # Build a nice filename from the URL
                            title = received_message.get("filename", "linkedin_video")
                            safe_title = "".join([c for c in title if c not in '<>:"/\\|?*\n\r\t']).rstrip()
                            safe_title = safe_title.replace(" ", "_")
                            if not safe_title: safe_title = "linkedin_video"
                            
                            with open("/tmp/motrix_host.log", "a") as f:
                                f.write(f"Foogaro: Found direct MP4: {mp4_url}\n")
                            
                            send_message(encode_message({
                                "success": True,
                                "direct_url": mp4_url,
                                "filename": f"{safe_title}.mp4"
                            }))
                        else:
                            send_message(encode_message({"success": False, "error": "No MP4 src found in data-sources"}))
                    else:
                        with open("/tmp/motrix_host.log", "a") as f:
                            f.write(f"Foogaro: No video with data-sources found. Videos found: {len(videos)}\n")
                        send_message(encode_message({"success": False, "error": "No video with data-sources found in public HTML"}))
                    continue

                if action == "download_hls_background":
                    import shlex
                    filename = received_message.get("filename", "linkedin_video")
                    format_id = received_message.get("format_id")
                    
                    # Remove existing extension if present so we don't get .mp4.mp4 or .mp3.mp4
                    import re
                    filename = re.sub(r'\.(mp4|webm|mkv|mp3|m4a|ts|flv|avi|mov|wav|ogg)$', '', filename, flags=re.IGNORECASE)
                        
                    safe_title = "".join([c for c in filename if c not in '<>:"/\\|?*\n\r\t']).rstrip()
                    safe_title = safe_title.replace(" ", "_")
                    if not safe_title: safe_title = "video"
                    
                    download_dir = os.path.expanduser("~/Downloads/Videos")
                    if not os.path.exists(download_dir):
                        os.makedirs(download_dir, exist_ok=True)
                    out_path = os.path.join(download_dir, f"{safe_title}.mp4")
                    
                    # If user selected a specific quality format_id, merge that with best audio.
                    # Otherwise, use the overall best video + best audio.
                    if format_id:
                        format_spec = f"{format_id}+ba/b"
                    else:
                        format_spec = "bv*+ba/b"
                        
                    # Run yt-dlp in the background to download and merge video+audio
                    # --merge-output-format mp4 = merge into mp4 container for max compatibility
                    cmd = f'{shlex.quote(yt_dlp_path)} --cookies-from-browser chrome -f {shlex.quote(format_spec)} --merge-output-format mp4 -o {shlex.quote(out_path)} {shlex.quote(url)}'
                    
                    # Start the process in the background, don't wait for it
                    log_file = open("/tmp/motrix_ytdlp_download.log", "a")
                    log_file.write(f"\n=== {safe_title} ===\nCmd: {cmd}\n")
                    log_file.flush()
                    subprocess.Popen(cmd, shell=True, start_new_session=True, stdout=log_file, stderr=log_file)
                    
                    with open("/tmp/motrix_host.log", "a") as f:
                        f.write(f"Started background download for {url} to {out_path}\n")
                        
                    send_message(encode_message({"success": True, "message": f"Started downloading to {out_path} in the background!"}))
                    continue
                    
                if action == "get_formats":
                    cmd = [yt_dlp_path, "-J", "--no-playlist", url]
                    res = subprocess.run(cmd, capture_output=True, text=True)
                    if res.returncode != 0:
                        send_message(encode_message({"success": False, "error": f"yt-dlp failed: {res.stderr.strip()}"}))
                        continue
                        
                    info = json.loads(res.stdout)
                    formats = []
                    for f in info.get("formats", []):
                        # Motrix/aria2 cannot merge video+audio.
                        # Pre-merged formats (both codecs exist) max out at 720p on YouTube.
                        if f.get("vcodec") != "none":
                            url = f.get("url", "")
                            if not url or "manifest" in url:
                                continue
                                
                            height = f.get("height", 0)
                            ext = f.get("ext", "mp4")
                            fps = f.get("fps")
                            has_audio = f.get("acodec") != "none"
                            
                            label = f"{height}p" if height else "Video"
                            if height and fps and fps > 30:
                                label += f"{int(fps)}"
                            
                            if not has_audio:
                                label += " (No Sound)"
                                
                            label += f" .{ext}"
                            
                            formats.append({
                                "url": f.get("url"),
                                "format_id": f.get("format_id"),
                                "label": label,
                                "height": height or 0,
                                "ext": ext
                            })
                    
                    formats = sorted(formats, key=lambda x: x["height"], reverse=True)
                    # Deduplicate
                    unique_formats = []
                    seen = set()
                    for f in formats:
                        if f["label"] not in seen:
                            seen.add(f["label"])
                            unique_formats.append(f)
                    
                    title = info.get('title', 'video')
                    illegal_chars = '<>:"/\\|?*\n\r\t'
                    safe_title = "".join([c for c in title if c not in illegal_chars]).rstrip()
                    safe_title = safe_title.replace(" ", "_")
                    if not safe_title: safe_title = "video"
                    
                    with open("/tmp/motrix_host.log", "a") as f:
                        f.write(f"Returning {len(unique_formats)} formats\n")
                        
                    send_message(encode_message({
                        "success": True,
                        "formats": unique_formats,
                        "title": safe_title,
                        "headers": info.get("http_headers", {})
                    }))
                    
                elif action == "resolve_redirect":
                    import urllib.request
                    # Add a modern User-Agent to prevent 403 Forbidden on CDNs (e.g. YouTube Shorts)
                    req = urllib.request.Request(url, method="HEAD", headers={
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
                    })
                    try:
                        with urllib.request.urlopen(req) as response:
                            final_url = response.geturl()
                            send_message(encode_message({"success": True, "final_url": final_url}))
                    except Exception as e:
                        # Fallback to the original URL if HEAD fails
                        send_message(encode_message({"success": True, "final_url": url, "error": str(e)}))
                    
                else:
                    # get_best: try to get a single format with both video+audio.
                    # YouTube no longer has pre-merged formats for most videos,
                    # so we fall back to best video-only (which Motrix can download, but without sound).
                    cmd = [yt_dlp_path, "-J", "--no-playlist", url]
                    res = subprocess.run(cmd, capture_output=True, text=True)
                    
                    if res.returncode != 0:
                        send_message(encode_message({"success": False, "error": f"yt-dlp failed: {res.stderr.strip()}"}))
                        continue
                        
                    info = json.loads(res.stdout)
                    
                    # Try to find a pre-merged format (has both video AND audio) — prefer mp4
                    best_merged = None
                    best_video_only = None
                    for f in info.get("formats", []):
                        has_video = f.get("vcodec") != "none" and f.get("vcodec") is not None
                        has_audio = f.get("acodec") != "none" and f.get("acodec") is not None
                        has_url = bool(f.get("url")) and "manifest" not in f.get("url", "")
                        if has_video and has_url:
                            if has_audio:
                                # Pre-merged format — ideal for Motrix
                                if best_merged is None or f.get("height", 0) > best_merged.get("height", 0):
                                    best_merged = f
                            else:
                                # Video-only — Motrix can download but no sound
                                if best_video_only is None or f.get("height", 0) > best_video_only.get("height", 0):
                                    best_video_only = f
                    
                    chosen = best_merged or best_video_only
                    if not chosen or not chosen.get("url"):
                        send_message(encode_message({"success": False, "error": "No downloadable format found"}))
                        continue
                    
                    direct_url = chosen.get('url')
                    title = info.get('title', 'video')
                    ext = chosen.get('ext', 'mp4')
                    
                    # Sanitize title (allow all characters except illegal filename ones)
                    illegal_chars = '<>:"/\\|?*\n\r\t'
                    safe_title = "".join([c for c in title if c not in illegal_chars]).rstrip()
                    safe_title = safe_title.replace(" ", "_")
                    if not safe_title:
                        safe_title = "video"
                    filename = f"{safe_title}.{ext}"
                    
                    headers = info.get('http_headers', {})
                    
                    send_message(encode_message({
                        "success": True, 
                        "direct_url": direct_url, 
                        "filename": filename,
                        "headers": headers,
                        "has_audio": best_merged is not None
                    }))
            except Exception as e:
                with open("/tmp/motrix_host.log", "a") as f:
                    f.write(f"Exception: {str(e)}\n")
                send_message(encode_message({"success": False, "error": str(e)}))
        else:
            send_message(encode_message({"success": False, "error": "No URL provided"}))
    except Exception as e:
        send_message(encode_message({"success": False, "error": str(e)}))
        sys.exit(1)
