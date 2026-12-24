#!/usr/bin/env python3
"""OtterHub 字幕服务（运行在 InstaBox，和 FSB 同机）

  POST /jobs          {key, messageId, name, tgt}  排队（HMAC 鉴权，同 Worker）
  GET  /jobs/<key>    查询状态
  GET  /health

流程：本机 FSB 拉流 → ffmpeg 切 120 秒 mp3 段 → 逐段交给网盘 Worker（Workers AI Whisper）
      → 分批翻译 → 写回网盘 KV。一次只跑一个任务，避免同一 bot 并发拉流触发 FLOOD_WAIT。
只用标准库；不保存任何 Cloudflare 令牌。密钥 STREAM_SECRET 从环境变量读取（与 FSB 相同）。
"""
import base64, glob, hashlib, hmac, json, os, queue, shutil, subprocess, threading, time, traceback
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET = os.environ["STREAM_SECRET"]
DRIVE = os.environ.get("DRIVE_URL", "https://drive.golook.eu.org").rstrip("/")
FSB = os.environ.get("FSB_LOCAL", "http://127.0.0.1:8080").rstrip("/")
PORT = int(os.environ.get("PORT", "8091"))
WORK = os.environ.get("WORK_DIR", "/data/subs/jobs")
CHUNK = int(os.environ.get("CHUNK_SEC", "120"))
BATCH = 40
SKEW = 300
DEFAULT_SRC = os.environ.get("SRC_LANG", "")  # 空=自动识别

jobs = {}          # key -> dict(state, progress, ...)
q = queue.Queue()
lock = threading.Lock()


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), *a, flush=True)


def sig_ok(h):
    try:
        ts = int(h.get("X-Subs-Ts", ""))
    except ValueError:
        return False
    if abs(time.time() - ts) > SKEW:
        return False
    exp = hmac.new(SECRET.encode(), f"subs:{ts}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(exp, h.get("X-Subs-Sig", ""))


def drive_headers(ctype="application/json"):
    ts = str(int(time.time()))
    # 必须带 UA：Cloudflare 会以 1010 拦截 Python 默认 UA
    return {"X-Subs-Ts": ts, "Content-Type": ctype, "User-Agent": "OtterHub-Subs/1.0",
            "X-Subs-Sig": hmac.new(SECRET.encode(), f"subs:{ts}".encode(), hashlib.sha256).hexdigest()}


def drive(method, path, data, ctype="application/json", timeout=300):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    for i in range(4):
        req = urllib.request.Request(DRIVE + path, data=body, method=method, headers=drive_headers(ctype))
        try:
            return json.load(urllib.request.urlopen(req, timeout=timeout))
        except urllib.error.HTTPError as e:
            msg = e.read()[:300].decode(errors="replace")
            if "daily free allocation" in msg:
                raise RuntimeError("今日 Workers AI 免费额度已用完（北京时间 08:00 重置）")
            if e.code in (424, 429, 500, 502, 503, 504) and i < 3:
                time.sleep(10 * (i + 1)); continue
            raise RuntimeError(f"{path} {e.code} {msg}")
        except (urllib.error.URLError, TimeoutError) as e:
            if i < 3:
                time.sleep(10 * (i + 1)); continue
            raise RuntimeError(f"{path} {e}")


def fsb_url(mid):
    exp = int(time.time()) + 6 * 3600
    sig = hmac.new(SECRET.encode(), f"{mid}:{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{FSB}/stream/{mid}?exp={exp}&sig={sig}"


def ts(t):
    ms = int(round(t * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def set_job(key, **kw):
    with lock:
        jobs.setdefault(key, {}).update(kw, updatedAt=int(time.time() * 1000))


def run(job):
    key, mid, tgt = job["key"], job["messageId"], job.get("tgt") or "zh"
    d = os.path.join(WORK, hashlib.sha1(key.encode()).hexdigest()[:16])
    shutil.rmtree(d, ignore_errors=True); os.makedirs(d)
    try:
        set_job(key, state="extracting", progress=0)
        t0 = time.time()
        p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-reconnect", "1",
                            "-reconnect_on_network_error", "1", "-reconnect_delay_max", "10",
                            "-i", fsb_url(mid), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k",
                            "-f", "segment", "-segment_time", str(CHUNK), os.path.join(d, "p_%04d.mp3")],
                           capture_output=True, text=True, timeout=3 * 3600)
        parts = sorted(glob.glob(os.path.join(d, "p_*.mp3")))
        if not parts:
            raise RuntimeError("抽音轨失败：" + (p.stderr or "")[-300:])
        log(key, f"音轨 {len(parts)} 段，用时 {time.time()-t0:.0f}s", (p.stderr or "")[-120:])

        segs, lang, offset = [], DEFAULT_SRC or None, 0.0
        for i, f in enumerate(parts):
            set_job(key, state="recognizing", progress=round(i / len(parts) * 80))
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f],
                                       capture_output=True, text=True).stdout.strip() or CHUNK)
            b64 = base64.b64encode(open(f, "rb").read())
            r = drive("POST", "/subs/internal/asr" + (f"?lang={lang}" if lang else ""), b64, "text/plain")
            # 记账：按 UTC 日（Workers AI 额度按 UTC 00:00 重置）累计送给 Whisper 的音频分钟数
            with open(os.path.join(os.path.dirname(WORK), "usage.log"), "a") as u:
                u.write(f"{time.strftime('%Y-%m-%d', time.gmtime())} {dur/60:.2f}\n")
            lang = lang or r.get("language")
            for s in r.get("segments", []):
                t = s["text"].strip()
                if len(segs) >= 2 and t == segs[-1]["src"] == segs[-2]["src"]:
                    continue  # 连续三次重复视为幻觉
                segs.append({"start": s["start"] + offset, "end": s["end"] + offset, "src": t})
            offset += dur
        if not segs:
            raise RuntimeError("没有识别到对白")

        out = [s["src"] for s in segs]
        if (lang or "") != tgt:
            out = []
            for i in range(0, len(segs), BATCH):
                set_job(key, state="translating", progress=80 + round(i / len(segs) * 18))
                r = drive("POST", "/subs/internal/translate",
                          {"lines": [s["src"] for s in segs[i:i + BATCH]], "src": lang, "tgt": tgt})
                out += r["lines"]
        srt = "".join(f"{n}\n{ts(s['start'])} --> {ts(s['end'])}\n{t.strip()}\n\n"
                      for n, (s, t) in enumerate(zip(segs, out), 1))
        drive("PUT", "/subs/internal/save/" + urllib.request.quote(key, safe=""),
              {"srt": srt, "count": len(segs), "lang": lang, "tgt": tgt})
        set_job(key, state="done", progress=100, count=len(segs), lang=lang, seconds=round(time.time() - t0))
        log(key, f"完成 {len(segs)} 句，{time.time()-t0:.0f}s")
    except Exception as e:
        log(key, "失败", e); traceback.print_exc()
        set_job(key, state="failed", error=str(e)[:300])
    finally:
        shutil.rmtree(d, ignore_errors=True)


def worker():
    while True:
        job = q.get()
        try:
            run(job)
        finally:
            q.task_done()


class H(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True, "queue": q.qsize()})
        if not sig_ok(self.headers):
            return self._json(403, {"error": "forbidden"})
        if self.path.startswith("/jobs/"):
            key = urllib.request.unquote(self.path[6:])
            with lock:
                j = jobs.get(key)
            return self._json(200, j or {"state": "none"})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not sig_ok(self.headers):
            return self._json(403, {"error": "forbidden"})
        if self.path != "/jobs":
            return self._json(404, {"error": "not found"})
        try:
            job = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            key, mid = str(job["key"]), int(job["messageId"])
        except Exception:
            return self._json(400, {"error": "bad request"})
        with lock:
            cur = jobs.get(key)
            busy = cur and cur.get("state") in ("queued", "extracting", "recognizing", "translating")
            if not busy:
                jobs[key] = {"state": "queued", "progress": 0, "name": job.get("name"), "updatedAt": int(time.time() * 1000)}
        if busy:
            return self._json(200, cur)
        q.put({"key": key, "messageId": mid, "tgt": job.get("tgt") or "zh"})
        log(key, "排队", job.get("name"))
        self._json(202, jobs[key])


if __name__ == "__main__":
    os.makedirs(WORK, exist_ok=True)
    threading.Thread(target=worker, daemon=True).start()
    log(f"字幕服务启动 :{PORT}，网盘 {DRIVE}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
