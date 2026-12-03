"""Tests for the native host. Run: python3 -m unittest discover test"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

HOST = os.path.join(os.path.dirname(__file__), "..", "native-host", "motrix_ytdlp_host.py")
sys.path.insert(0, os.path.dirname(HOST))
import motrix_ytdlp_host as host  # noqa: E402

V = "https://cdn.example/v"
INFO = {"title": "My: Video 100%", "formats": [
    {"format_id": "sb0", "url": V + "sb", "protocol": "mhtml", "vcodec": "none", "acodec": "none"},
    {"format_id": "140", "url": V + "140", "protocol": "https", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 129},
    {"format_id": "251", "url": V + "251", "protocol": "https", "vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160},
    {"format_id": "18", "url": V + "18", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "height": 360},
    {"format_id": "137", "url": V + "137", "protocol": "https", "vcodec": "avc1", "acodec": "none", "ext": "mp4", "height": 1080},
    {"format_id": "248", "url": V + "248", "protocol": "https", "vcodec": "vp9", "acodec": "none", "ext": "webm", "height": 1080},
    {"format_id": "96", "url": V + "/manifest/index.m3u8", "protocol": "m3u8_native", "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "height": 2160},
]}


def formats_by_id(ffmpeg=True):
    with mock.patch.object(host.shutil, "which", return_value="/usr/bin/ffmpeg" if ffmpeg else None):
        return {f["format_id"]: f for f in host.video_formats(INFO)}


class Formats(unittest.TestCase):
    def test_video_only_formats_get_a_container_compatible_audio(self):
        f = formats_by_id()
        self.assertEqual(f["137"]["audio"], {"url": V + "140", "ext": "m4a"})
        self.assertEqual(f["248"]["audio"], {"url": V + "251", "ext": "webm"})
        self.assertEqual(f["137"]["label"], "1080p .mp4")
        self.assertIsNone(f["18"]["audio"])  # already has sound

    def test_manifests_are_left_out_when_direct_files_exist(self):
        self.assertNotIn("96", formats_by_id())
        self.assertNotIn("sb0", formats_by_id())

    def test_without_ffmpeg_video_only_is_labelled_silent(self):
        f = formats_by_id(ffmpeg=False)
        self.assertIsNone(f["137"]["audio"])
        self.assertEqual(f["137"]["label"], "1080p (No Sound) .mp4")

    def test_get_best_prefers_resolution_once_sound_can_be_merged(self):
        with mock.patch.object(host, "ytdlp_info", return_value=INFO):
            with mock.patch.object(host.shutil, "which", return_value="/usr/bin/ffmpeg"):
                best = host.get_best({"url": "https://youtube.com/watch?v=x"})
                self.assertEqual((best["direct_url"], best["filename"]), (V + "137", "My_Video_100%.mp4"))
                self.assertEqual(best["audio"]["ext"], "m4a")
            with mock.patch.object(host.shutil, "which", return_value=None):
                self.assertEqual(host.get_best({"url": "https://youtube.com/watch?v=x"})["direct_url"], V + "18")

    def test_safe_name(self):
        self.assertEqual(host.safe_name('a/b: c?.mp4'), "ab_c")
        self.assertEqual(host.safe_name("", "fallback"), "fallback")


class Boundary(unittest.TestCase):
    def test_option_like_url_never_reaches_ytdlp(self):
        with mock.patch.object(host.subprocess, "run") as run:
            for url in ("--exec=touch /tmp/pwned", "file:///etc/passwd", None, 5):
                self.assertFalse(host.handle({"action": "get_formats", "url": url})["success"])
            run.assert_not_called()

    def test_native_messaging_framing_round_trip(self):
        body = json.dumps({"action": "get_formats", "url": "-x"}).encode()
        out = subprocess.run([sys.executable, HOST], input=struct.pack("@I", len(body)) + body,
                             capture_output=True, timeout=30).stdout
        self.assertEqual(struct.unpack("@I", out[:4])[0], len(out) - 4)
        self.assertFalse(json.loads(out[4:])["success"])

    def test_background_download_escapes_percent_and_keeps_format(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(host, "spawn_job") as spawn:
            host.handle({"action": "download_hls_background", "url": "https://x.test/a.m3u8",
                         "filename": "100% real.mp4", "format_id": "96", "dir": tmp})
            job = spawn.call_args[0][0]
            self.assertEqual(job["out"], os.path.join(tmp, "100%%_real.%(ext)s"))
            self.assertEqual(job["format"], "96+ba/96/b")


class FakeAria2(BaseHTTPRequestHandler):
    """Reports each GID as active on its first poll and complete afterwards."""
    files, polls, calls = {}, {}, []

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAria2.calls.append(req)
        token, gid = req["params"][0], req["params"][1]
        if token != "token:s3cret" or gid not in self.files:
            return self.reply(400, {"error": {"code": 1, "message": "Unauthorized"}})
        self.polls[gid] = self.polls.get(gid, 0) + 1
        status = "complete" if self.polls[gid] > 1 else "active"
        self.reply(200, {"result": {"status": status, "files": [{"path": self.files[gid]}]}})

    def reply(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class Merge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.video = os.path.join(self.tmp, "clip.mp4")
        self.audio = os.path.join(self.tmp, "clip.audio.m4a")
        quiet = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi"]
        subprocess.run(quiet + ["-i", "testsrc=d=1:s=64x64:r=5", "-pix_fmt", "yuv420p", self.video], check=True)
        subprocess.run(quiet + ["-i", "sine=d=1", "-c:a", "aac", self.audio], check=True)
        FakeAria2.files, FakeAria2.polls, FakeAria2.calls = {"v1": self.video, "a1": self.audio}, {}, []
        self.server = HTTPServer(("127.0.0.1", 0), FakeAria2)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.job = {"rpc_url": f"http://127.0.0.1:{self.server.server_port}/jsonrpc", "secret": "s3cret",
                    "video_gid": "v1", "audio_gid": "a1"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp)

    def streams(self):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", self.video],
                             capture_output=True, text=True).stdout
        return sorted(out.split())

    def test_merges_audio_into_the_video_file_once_both_complete(self):
        with mock.patch.object(host, "notify") as notify:
            host.run_merge_job(self.job, poll=0.01)
        self.assertEqual(self.streams(), ["audio", "video"])
        self.assertEqual(os.listdir(self.tmp), ["clip.mp4"])  # audio part and temp file are gone
        self.assertEqual(notify.call_args[0], ("Download finished", "clip.mp4"))
        self.assertEqual(FakeAria2.calls[-1]["method"], "aria2.removeDownloadResult")

    def test_stops_when_a_part_was_removed_from_motrix(self):
        with mock.patch.object(host, "notify") as notify:
            host.run_merge_job({**self.job, "audio_gid": "gone"}, poll=0.01)
        self.assertEqual(notify.call_args[0][0], "Merge cancelled")
        self.assertEqual(self.streams(), ["video"])
        self.assertTrue(os.path.exists(self.audio))


if __name__ == "__main__":
    unittest.main()
