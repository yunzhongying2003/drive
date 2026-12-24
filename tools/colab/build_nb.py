"""生成 OtterHub 批量字幕 Colab 笔记本（otterhub_subs_batch.ipynb）"""
import json

md = lambda s: {"cell_type": "markdown", "metadata": {}, "source": s}
code = lambda s: {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": s}

cells = [
md("""# OtterHub 历史视频批量字幕（Colab 免费 GPU）

流程：Otter bot 直接从 Telegram 存储频道下载 → ffmpeg 抽音轨 → faster-whisper（GPU）识别 → Gemini API 翻译（被拦时回退网盘 Workers AI）→ 写回网盘 KV，并把 .srt 作为回复发到视频下面备份。
**不经 InstaBox**，不占它的出站流量。

**使用前**：菜单「代码执行程序 → 更改运行时类型」选 **T4 GPU**；左侧 🔑「Secrets」里添加下面 5 项并打开「笔记本访问权限」：

| 名称 | 内容 |
|---|---|
| `TG_API_ID` / `TG_API_HASH` | my.telegram.org 申请的 API ID / Hash |
| `OTTER_BOT_TOKEN` | @golookdown_bot 的 token |
| `SUBS_BATCH_TOKEN` | 批量口令（与网盘环境变量相同） |
| `GEMINI_API_KEY` | aistudio.google.com 申请的免费 key |

然后「全部运行」。中途断开没关系，重新运行会自动跳过已完成的视频。按 Colab 规定，运行期间请保持页面打开。"""),
code("""#@title 1. 安装依赖并自检 GPU（在子进程里试载模型，避免把笔记本进程弄崩）
!pip -q install faster-whisper==1.1.1 pyrofork tgcrypto requests
!nvidia-smi --query-gpu=name,memory.total --format=csv
import subprocess, sys
TEST = "from faster_whisper import WhisperModel; WhisperModel('tiny', device='cuda', compute_type='float16'); print('GPU_OK')"
def gpu_ok():
    r = subprocess.run([sys.executable, "-c", TEST], capture_output=True, text=True)
    print((r.stdout + r.stderr)[-400:]); return "GPU_OK" in r.stdout
if not gpu_ok():
    print("GPU 库不兼容，改装 ctranslate2 4.4.0（cuDNN 8）后重试…")
    !pip -q install ctranslate2==4.4.0 nvidia-cudnn-cu12==8.9.7.29
    import os, glob
    libs = glob.glob("/usr/local/lib/python3*/dist-packages/nvidia/cudnn/lib")
    if libs:
        os.environ["LD_LIBRARY_PATH"] = libs[0] + ":" + os.environ.get("LD_LIBRARY_PATH", "")
        import ctypes  # 当前笔记本进程也预载 cuDNN 8，否则第 3 格加载模型时仍会崩
        for so in sorted(glob.glob(libs[0] + "/libcudnn*.so.8")):
            ctypes.CDLL(so, mode=ctypes.RTLD_GLOBAL)
    assert gpu_ok(), "GPU 仍不可用：请把上面的输出发给 Hark"
print("✅ GPU 可用")"""),
code("""#@title 2. 设置
DRIVE = "https://drive.golook.eu.org"  #@param {type:"string"}
TARGET = "zh"  #@param ["zh"]
WHISPER_MODEL = "large-v3"  #@param ["large-v3", "large-v3-turbo"]
MAX_VIDEOS = 50  #@param {type:"integer"}
VAD_THRESHOLD = 0.35  #@param {type:"number"}
SEND_TO_TELEGRAM = True  #@param {type:"boolean"}

from google.colab import userdata
S = {k: userdata.get(k) for k in ["TG_API_ID", "TG_API_HASH", "OTTER_BOT_TOKEN", "SUBS_BATCH_TOKEN", "GEMINI_API_KEY"]}
H = {"Authorization": f"Bearer {S['SUBS_BATCH_TOKEN']}", "User-Agent": "OtterHub-Colab/1.0"}

import requests
r = requests.get(f"{DRIVE}/subs/internal/pending", headers=H, timeout=60)
r.raise_for_status()
P = r.json()
items = sorted(P["items"], key=lambda x: x["size"])[:MAX_VIDEOS]
print(f"视频 {P['total']} 部，已有字幕 {P['done']} 部，待处理 {len(P['items'])} 部；本次处理 {len(items)} 部")"""),
code("""#@title 3. 识别、翻译、保存（可中断，重跑会跳过已完成）
import asyncio, os, re, subprocess, time, threading, queue, json, shutil
from pyrogram import Client
from faster_whisper import WhisperModel, BatchedInferencePipeline

print("加载识别模型（首次需下载约 3GB，几分钟）…", flush=True)
model = WhisperModel(WHISPER_MODEL, device="cuda", compute_type="float16")
pipe = BatchedInferencePipeline(model=model)
print("模型就绪", flush=True)
WORK = "/content/work"; os.makedirs(WORK, exist_ok=True)

# ---- Telegram 下载：pyrogram 跑在独立线程的事件循环里 ----
tgloop = asyncio.new_event_loop()
threading.Thread(target=tgloop.run_forever, daemon=True).start()
async def make_client():
    # 必须在 tgloop 里创建：pyrogram 在构造时记住当前事件循环，放在笔记本主循环里会卡死
    c = Client("otter", api_id=int(S["TG_API_ID"]), api_hash=S["TG_API_HASH"], bot_token=S["OTTER_BOT_TOKEN"],
               in_memory=True, no_updates=True)
    await c.start()
    return c, (await c.get_me()).username
# 注意：pyrogram 的方法只能在 tgloop 的协程里调用（直接在主线程调用会被它的同步包装塞进主循环）
tg, me = asyncio.run_coroutine_threadsafe(make_client(), tgloop).result(timeout=180)
print("Telegram 已连接：@" + me, flush=True)

def download(it):
    path = f"{WORK}/{it['messageId']}.bin"
    last = {"t": 0}
    def progress(cur, total):
        if time.time() - last["t"] > 30:
            last["t"] = time.time(); print(f"  ⬇ {it['name']}：{cur/2**20:.0f}/{total/2**20:.0f} MB", flush=True)
    async def go():
        m = await tg.get_messages(int(it["chatId"]), it["messageId"])
        if not (m and (m.video or m.document)): raise RuntimeError("频道里找不到这条消息")
        await tg.download_media(m, file_name=path, progress=progress)
    limit = 300 + it["size"] / (0.3 * 2**20)  # 按 0.3 MB/s 兜底，超时就重试
    for i in range(3):
        fut = asyncio.run_coroutine_threadsafe(go(), tgloop)
        try:
            print(f"  ⬇ 开始下载 {it['name']}（第 {i+1} 次）", flush=True)
            fut.result(timeout=limit)
            return path
        except Exception as e:
            fut.cancel()
            msg = str(e) or type(e).__name__; print("  下载重试", i + 1, msg[:160], flush=True)
            w = re.search(r"wait of (\\d+)", msg); time.sleep(int(w.group(1)) + 5 if w else 15)
    raise RuntimeError("下载失败")

def to_wav(src):
    dst = src + ".wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", dst], check=True)
    os.remove(src)
    return dst

# ---- 识别 ----
BAD = re.compile(r"ご視聴ありがとうございました|チャンネル登録|字幕|Thank you for watching|请不吝点赞|订阅")
def transcribe(wav):
    segs, info = pipe.transcribe(wav, batch_size=16, vad_filter=True,
                                 vad_parameters={"threshold": VAD_THRESHOLD, "min_silence_duration_ms": 500},
                                 condition_on_previous_text=False)
    out = []
    for s in segs:
        t = s.text.strip()
        if not t or BAD.search(t) or s.no_speech_prob > 0.8: continue
        if len(out) >= 2 and t == out[-1]["src"] == out[-2]["src"]: continue
        out.append({"start": s.start, "end": s.end, "src": t})
    return out, info.language

# ---- 翻译：Gemini 免费 API，失败回退网盘 Workers AI ----
GEM = "https://generativelanguage.googleapis.com/v1beta"
def pick_models():
    r = requests.get(f"{GEM}/models", params={"key": S["GEMINI_API_KEY"], "pageSize": 200}, timeout=30).json()
    names = [m["name"].split("/")[-1] for m in r.get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]
    prefer = [n for n in names if n.startswith("gemma-4")] + [n for n in names if "flash-lite" in n]
    return prefer or names[:1]
MODELS = pick_models(); print("翻译模型：", MODELS[:3])
SAFE = [{"category": c, "threshold": "BLOCK_NONE"} for c in
        ["HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT"]]
LANG = {"ja": "日语", "en": "英语", "ko": "韩语", "zh": "中文"}

def parse(txt, n):
    got = {}
    for ln in txt.splitlines():
        m = re.match(r"^\\s*(\\d+)[.．、]\\s*(.*)$", ln)
        if m: got[int(m.group(1))] = m.group(2).strip()
    return [got.get(i + 1) for i in range(n)]

def gemini(lines, src):
    prompt = (f"把下面每一行{LANG.get(src, '')}字幕翻译成简体中文，保持编号与行数一一对应，只输出“编号. 译文”。\\n\\n"
              + "\\n".join(f"{i+1}. {t}" for i, t in enumerate(lines)))
    for mdl in MODELS:
        for i in range(4):
            r = requests.post(f"{GEM}/models/{mdl}:generateContent", params={"key": S["GEMINI_API_KEY"]}, timeout=120,
                              json={"contents": [{"parts": [{"text": prompt}]}], "safetySettings": SAFE})
            if r.status_code == 429: time.sleep(20 * (i + 1)); continue
            if r.status_code != 200: break
            try:
                out = parse(r.json()["candidates"][0]["content"]["parts"][0]["text"], len(lines))
                if sum(x is not None for x in out) >= len(lines) * 0.8: return out
            except Exception: pass
            break
    return None

def worker_ai(lines, src):
    r = requests.post(f"{DRIVE}/subs/internal/translate", headers=H, json={"lines": lines, "src": src, "tgt": TARGET}, timeout=180)
    return r.json()["lines"] if r.ok else None

def translate(segs, src):
    out, fb = [], 0
    for i in range(0, len(segs), 40):
        lines = [s["src"] for s in segs[i:i + 40]]
        t = gemini(lines, src)
        if t is None: t = worker_ai(lines, src); fb += 1
        t = t or lines
        out += [x or y for x, y in zip(t, lines)]
    return out, fb

def send_backup(it, srt):
    # 把字幕作为回复发到视频消息下面备份；Otter bot 自己发的消息不会触发网盘 webhook，不会被重复登记
    base = os.path.splitext(it["name"] or str(it["messageId"]))[0]
    base = "".join("_" if ch in '\\\\/:*?"<>|' else ch for ch in base)
    path = f"{WORK}/{base}.zh.srt"
    with open(path, "w", encoding="utf-8-sig") as f: f.write(srt)
    async def go():
        await tg.send_document(int(it["chatId"]), path, reply_to_message_id=it["messageId"],
                               caption="AI 字幕（简体中文）", disable_notification=True)
    try:
        asyncio.run_coroutine_threadsafe(go(), tgloop).result(timeout=120)
        return True
    except Exception as e:
        print("  Telegram 备份失败：", str(e)[:120]); return False
    finally:
        os.remove(path)

def ts(t):
    ms = int(round(t * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"

# ---- 主循环：下载与识别重叠 ----
q = queue.Queue(maxsize=1)
def prefetch():
    for it in items:
        try: q.put((it, to_wav(download(it)), None))
        except Exception as e: q.put((it, None, e))
    q.put(None)
threading.Thread(target=prefetch, daemon=True).start()

ok = fail = 0
while (job := q.get()) is not None:
    it, wav, err = job; t0 = time.time()
    print(f"▶ {it['name']}（{it['size']/2**30:.2f} GB）")
    try:
        if err: raise err
        segs, lang = transcribe(wav)
        if not segs: raise RuntimeError("没有识别到对白")
        zh, fb = (translate(segs, lang) if lang != TARGET else ([s["src"] for s in segs], 0))
        srt = "".join(f"{n}\\n{ts(s['start'])} --> {ts(s['end'])}\\n{t}\\n\\n" for n, (s, t) in enumerate(zip(segs, zh), 1))
        r = requests.put(f"{DRIVE}/subs/internal/save/" + requests.utils.quote(it["key"], safe=""), headers=H,
                         json={"srt": srt, "count": len(segs), "lang": lang, "tgt": TARGET}, timeout=60)
        r.raise_for_status()
        tgok = send_backup(it, srt) if SEND_TO_TELEGRAM else False
        ok += 1; print(f"  ✓ {len(segs)} 句，{lang}，回退 Workers AI {fb} 批，{'已备份到 Telegram，' if tgok else ''}{time.time()-t0:.0f}s")
    except Exception as e:
        fail += 1; print("  ✗", str(e)[:200])
    finally:
        if wav and os.path.exists(wav): os.remove(wav)
print(f"完成 {ok} 部，失败 {fail} 部")"""),
]

nb = {"nbformat": 4, "nbformat_minor": 5, "cells": cells,
      "metadata": {"accelerator": "GPU", "colab": {"provenance": [], "gpuType": "T4"},
                   "kernelspec": {"name": "python3", "display_name": "Python 3"}}}
json.dump(nb, open("otterhub_subs_batch.ipynb", "w"), ensure_ascii=False, indent=1)
print("ok")
