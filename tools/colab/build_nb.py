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
| `GEMINI_API_KEY` | 可选：只在打开 USE_API 时用 |
| `SENSENOVA_API_KEY` | 可选：只在打开 USE_API 时用 |

然后「全部运行」。中途断开没关系，重新运行会自动跳过已完成的视频。按 Colab 规定，运行期间请保持页面打开。"""),
code(open(__file__.rsplit("/",1)[0] + "/cell1.py" if "/" in __file__ else "cell1.py").read().rstrip("\n")),
code("""#@title 2. 设置
DRIVE = "https://drive.golook.eu.org"  #@param {type:"string"}
TARGET = "zh"  #@param ["zh"]
WHISPER_MODEL = "large-v3"  #@param ["large-v3", "large-v3-turbo"]
MAX_VIDEOS = 50  #@param {type:"integer"}
VAD_THRESHOLD = 0.35  #@param {type:"number"}
SEND_TO_TELEGRAM = True  #@param {type:"boolean"}
USE_API = False  #@param {type:"boolean"}
# 翻译默认全用本地模型（GPU）：日语 SakuraLLM GalTransl-4B，英语/韩语 Qwen3-4B-Instruct；首次用到时各下载约 3.3 GB。
# USE_API 打开后才会在本地失败时再试 Gemini / 日日新 / Workers AI。

from google.colab import userdata
def _get(k):
    try: return userdata.get(k)
    except Exception: return None  # 可选项没设也能跑
S = {k: _get(k) for k in ["TG_API_ID", "TG_API_HASH", "OTTER_BOT_TOKEN", "SUBS_BATCH_TOKEN", "GEMINI_API_KEY", "SENSENOVA_API_KEY"]}
H = {"Authorization": f"Bearer {S['SUBS_BATCH_TOKEN']}", "User-Agent": "OtterHub-Colab/1.0"}

import requests
r = requests.get(f"{DRIVE}/subs/internal/pending", headers=H, timeout=60)
r.raise_for_status()
P = r.json()
items = sorted(P["items"], key=lambda x: x["size"])[:MAX_VIDEOS]
print(f"视频 {P['total']} 部，已有字幕 {P['done']} 部，待处理 {len(P['items'])} 部；本次处理 {len(items)} 部")"""),
code("""#@title 3. 识别、翻译、保存（可中断，重跑会跳过已完成）
import os, re, sys, glob, subprocess, time, threading, queue, json
def gpu_ok():  # 有 GPU 且能正常响应
    try: return subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=20).stdout.strip().startswith("GPU")
    except Exception: return False
NO_GPU = "没有可用的 GPU（Colab 的 GPU 额度可能已用完），已停止。等额度恢复后，在「运行时 → 更改运行时类型」选 T4 GPU 再全部运行，会从没做完的那部继续。"
if not gpu_ok():
    raise SystemExit(NO_GPU)
# 再预载一次第 1 格装的 CUDA 12 库（会话重启后只跑这一格也不会报 libcublas.so.12 找不到）
import ctypes
_libs = []
for _d in glob.glob("/usr/local/lib/python3*/dist-packages/nvidia/*/lib"):
    _libs += [f for f in glob.glob(_d + "/lib*.so*") if any(k in f for k in ("cublas", "cudnn"))]
    os.environ["LD_LIBRARY_PATH"] = _d + ":" + os.environ.get("LD_LIBRARY_PATH", "")
if not _libs:
    raise RuntimeError("没找到 cuBLAS/cuDNN：请先运行第 1 格（会话重启后要从第 1 格开始）")
_left = sorted(set(_libs))
for _ in range(6):
    _fail = []
    for _f in _left:
        try: ctypes.CDLL(_f, mode=ctypes.RTLD_GLOBAL)
        except OSError: _fail.append(_f)
    if len(_fail) == len(_left): break
    _left = _fail
from faster_whisper import WhisperModel, BatchedInferencePipeline

print("加载识别模型（首次需下载约 3GB，几分钟）…", flush=True)
model = WhisperModel(WHISPER_MODEL, device="cuda", compute_type="float16")
pipe = BatchedInferencePipeline(model=model)
print("模型就绪", flush=True)
WORK = "/content/work"; os.makedirs(WORK, exist_ok=True)
import opencc; T2S = opencc.OpenCC("t2s")

# ---- Telegram 下载：单独的进程（tgdl.py），领先识别最多 2 部 ----
import json as _json
TGDL = r'''# 独立进程：用 bot 从 Telegram 频道按顺序下载视频，最多领先 AHEAD 部。
# 用法：python tgdl.py items.json workdir；环境变量 TG_API_ID TG_API_HASH TG_BOT_TOKEN
# 产出：workdir/<messageId>.bin（下载完成后改名），失败写 workdir/<messageId>.err；日志打印到 stdout
import asyncio, glob, json, logging, os, sys, time

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
from pyrogram import Client

AHEAD = 2


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


async def main(items, work):
    log("连接 Telegram…")
    app = Client("dl", api_id=int(os.environ["TG_API_ID"]), api_hash=os.environ["TG_API_HASH"],
                 bot_token=os.environ["TG_BOT_TOKEN"], in_memory=True, no_updates=True)
    await asyncio.wait_for(app.start(), 120)
    me = await app.get_me()
    log(f"已连接 @{me.username}")
    for it in items:
        mid = it["messageId"]
        while len(glob.glob(f"{work}/*.bin")) + len(glob.glob(f"{work}/*.wav")) >= AHEAD:
            await asyncio.sleep(3)
        part, final = f"{work}/{mid}.part", f"{work}/{mid}.bin"
        for i in range(3):
            try:
                m = await app.get_messages(int(it["chatId"]), mid)
                if not (m and (m.video or m.document)):
                    raise RuntimeError("频道里找不到这条消息")
                t0, last = time.time(), [0.0]

                def prog(cur, total):
                    if time.time() - last[0] > 30:
                        last[0] = time.time()
                        log(f"⬇ {mid} {cur / 2**20:.0f}/{total / 2**20:.0f} MB")

                limit = 300 + it["size"] / (0.3 * 2**20)
                await asyncio.wait_for(app.download_media(m, file_name=part, progress=prog), limit)
                os.rename(part, final)
                log(f"✓ {mid} {it['size'] / 2**20:.0f} MB，{(it['size'] / 2**20) / max(time.time() - t0, 1):.1f} MB/s")
                break
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                log(f"✗ {mid} 第 {i + 1} 次：{msg[:200]}")
                wait = getattr(e, "value", None)
                await asyncio.sleep((int(wait) + 5) if isinstance(wait, int) else 15)
        else:
            open(f"{work}/{mid}.err", "w").write("下载失败")
    log("全部下载结束")
    await app.stop()


if __name__ == "__main__":
    asyncio.run(main(json.load(open(sys.argv[1])), sys.argv[2]))
'''
open("/content/tgdl.py", "w").write(TGDL)
for f in glob.glob(f"{WORK}/*"): os.remove(f)
_json.dump(items, open("/content/items.json", "w"))
env = dict(os.environ, TG_API_ID=S["TG_API_ID"], TG_API_HASH=S["TG_API_HASH"], TG_BOT_TOKEN=S["OTTER_BOT_TOKEN"])
dl_log = open("/content/tgdl.log", "w")
dl = subprocess.Popen([sys.executable, "/content/tgdl.py", "/content/items.json", WORK], env=env, stdout=dl_log, stderr=subprocess.STDOUT)
def tail(n=3):
    try: return "".join(open("/content/tgdl.log").readlines()[-n:]).rstrip()
    except Exception: return ""

def wait_download(it):
    mid, shown, t0 = it["messageId"], "", time.time()
    while True:
        if os.path.exists(f"{WORK}/{mid}.bin"): return f"{WORK}/{mid}.bin"
        if os.path.exists(f"{WORK}/{mid}.err"): raise RuntimeError("下载失败：" + tail(2))
        if dl.poll() is not None: raise RuntimeError("下载进程已退出：" + tail(5))
        t = tail(1)
        if t and t != shown: print("  " + t, flush=True); shown = t
        time.sleep(5)

def to_wav(src):
    dst = src + ".wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", dst], check=True)
    os.remove(src)
    return dst

# ---- 识别 ----
BAD = re.compile(r"ご視聴ありがとうございました|チャンネル登録|字幕|Thank you for watching|请不吝点赞|订阅")
def load_wav(wav):
    # 自己读 16k 单声道 wav，避开 faster-whisper 调用新版 PyAV 时的 metadata_errors 报错
    import wave, numpy as np
    with wave.open(wav, "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

PUNCT = set("。！？!?…，,、；;")
def split_cues(words, max_chars=18, max_dur=5.0, gap=0.6):
    # 按词时间戳切成短字幕：遇到停顿、标点、过长或过久就断开
    cues, cur = [], []
    def flush():
        if cur:
            t = "".join(w.word for w in cur).strip()
            if t: cues.append({"start": cur[0].start, "end": cur[-1].end, "src": t})
        cur.clear()
    for w in words:
        if cur and (w.start - cur[-1].end > gap or w.end - cur[0].start > max_dur
                    or len("".join(x.word for x in cur).strip()) >= max_chars):
            flush()
        cur.append(w)
        if w.word.strip()[-1:] in PUNCT: flush()
    flush()
    merged = []  # 一两个字的碎片并回前一条
    for c in cues:
        if merged and len(c["src"]) <= 2 and c["start"] - merged[-1]["end"] < gap:
            merged[-1]["src"] += c["src"]; merged[-1]["end"] = c["end"]
        else:
            merged.append(c)
    return merged

ALLOWED = ["ja", "zh", "en", "ko", "ru", "es", "it", "fr", "de", "pt"]  # 只在这几种语言里选，避免误判成爪哇语、新挪威语之类
def transcribe(wav):
    audio = load_wav(wav)
    kw = dict(batch_size=8,  # T4 只有 15 GB，还要给本地翻译模型留显存
              vad_filter=True, word_timestamps=True, condition_on_previous_text=False,
              vad_parameters={"threshold": VAD_THRESHOLD, "min_silence_duration_ms": 500})
    segs, info = pipe.transcribe(audio, **kw)
    if info.language not in ALLOWED:
        probs = dict(info.all_language_probs or [])
        lang = max(ALLOWED, key=lambda l: probs.get(l, 0))
        print(f"  语言识别为 {info.language}，改按 {lang} 重新识别", flush=True)
        segs, info = pipe.transcribe(audio, language=lang, **kw)
    out = []
    for s in segs:
        if not s.text.strip() or BAD.search(s.text) or s.no_speech_prob > 0.8: continue
        for c in (split_cues(s.words) if s.words else [{"start": s.start, "end": s.end, "src": s.text.strip()}]):
            if len(out) >= 2 and c["src"] == out[-1]["src"] == out[-2]["src"]: continue
            out.append(c)
    return out, info.language

# ---- 翻译：Gemini 免费 API，失败回退网盘 Workers AI ----
GEM = "https://generativelanguage.googleapis.com/v1beta"
def pick_models():
    r = requests.get(f"{GEM}/models", params={"key": S["GEMINI_API_KEY"], "pageSize": 200}, timeout=30).json()
    names = [m["name"].split("/")[-1] for m in r.get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]
    # Flash-Lite 最快（每天约 500 次），用完或超时再换 Gemma（每天约 14,400 次，但常常慢）
    lite = [n for n in names if "flash-lite" in n and "preview" not in n][:1]
    gemma = sorted([n for n in names if n.startswith("gemma-4")], key=lambda n: "a4b" not in n)
    return (lite + gemma) or names[:1]
MODELS = pick_models() if USE_API and S.get("GEMINI_API_KEY") else []
if MODELS: print("在线备用模型：", MODELS[:3])
DEAD = set()  # 今天额度已用完的模型
SAFE = [{"category": c, "threshold": "BLOCK_NONE"} for c in
        ["HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT"]]
LANG = {"ja": "日语", "en": "英语", "ko": "韩语", "zh": "中文", "ru": "俄语", "es": "西班牙语",
        "it": "意大利语", "fr": "法语", "de": "德语", "pt": "葡萄牙语"}

NOTE = re.compile(r"\\s*[（(](?:Assuming|Note|注|Translation|译注)[^)）]*[)）]")
KANA = re.compile(r"[\\u3040-\\u30ff\\uac00-\\ud7af]")  # 假名、韩文：译文里出现就算没译
HAN = re.compile(r"[\\u4e00-\\u9fff]")
WORD = re.compile(r"[A-Za-z\\u00c0-\\u024f\\u0400-\\u04ff]{3,}")  # 拉丁、西里尔字母的单词

def parse(txt, n):
    got = {}
    for ln in txt.splitlines():
        m = re.match(r"^\\s*(\\d+)[.．、]\\s*(.*)$", ln)
        if m:
            t = re.split(r"\\s*(?:->|→|=>)\\s*", m.group(2).strip())[-1]  # 模型偶尔输出“原文 -> 译文”
            got[int(m.group(1))] = NOTE.sub("", t).strip(" *") or None
    return [got.get(i + 1) for i in range(n)]

def prompt_of(lines, src):
    return (f"把下面每一行{LANG.get(src, '')}字幕翻译成简体中文，保持编号与行数一一对应，只输出“编号. 译文”，不要重复原文，不要加任何说明。\\n\\n"
            + "\\n".join(f"{i+1}. {t}" for i, t in enumerate(lines)))

def retry_after(r, default):
    m = re.search(r'"retryDelay":\\s*"(\\d+)', r.text)
    return min(int(m.group(1)) + 1, 90) if m else default

FAILS = {}  # 失败原因计数，跑完打印
def why(k): FAILS[k] = FAILS.get(k, 0) + 1

def gemini_one(mdl, lines, src):
    if mdl in DEAD: return None
    for i in range(3):
        try:
            r = requests.post(f"{GEM}/models/{mdl}:generateContent", params={"key": S["GEMINI_API_KEY"]}, timeout=60,
                              json={"contents": [{"parts": [{"text": prompt_of(lines, src)}]}], "safetySettings": SAFE})
        except requests.RequestException:
            why(f"{mdl} 超时"); return None
        if r.status_code == 429:
            if "PerDay" in r.text or "per day" in r.text.lower():
                DEAD.add(mdl); why(f"{mdl} 日额度用完"); print(f"  {mdl} 今日额度用完", flush=True); return None
            why(f"{mdl} 每分钟限额"); time.sleep(retry_after(r, 20 * (i + 1))); continue
        if r.status_code != 200: why(f"{mdl} HTTP {r.status_code}"); return None
        try:
            c = r.json()["candidates"][0]
            return parse(c["content"]["parts"][0]["text"], len(lines))
        except Exception:
            fr = (r.json().get("candidates") or [{}])[0].get("finishReason") or r.json().get("promptFeedback", {}).get("blockReason")
            why(f"{mdl} 被拦截 {fr}"); return None
    return None

def sensenova(lines, src):
    if not S.get("SENSENOVA_API_KEY"): return None
    for i in range(3):
        try:
            r = requests.post("https://token.sensenova.cn/v1/chat/completions", timeout=90,
                              headers={"Authorization": f"Bearer {S['SENSENOVA_API_KEY']}"},
                              json={"model": "sensenova-6.8-flash-lite", "stream": False, "max_tokens": 4000,
                                    "thinking": {"type": "disabled"},  # 关掉思考：约 2 秒一批
                                    "messages": [{"role": "user", "content": prompt_of(lines, src)}]})
        except requests.RequestException:
            why("日日新 超时"); continue
        if r.status_code == 429: why("日日新 限额"); time.sleep(20 * (i + 1)); continue
        if r.status_code != 200: why(f"日日新 HTTP {r.status_code}"); return None
        try: return parse(r.json()["choices"][0]["message"]["content"], len(lines))
        except Exception: why("日日新 返回异常"); return None
    return None

# ---- 本地兜底：llama.cpp + SakuraLLM GalTransl-v4-4B（日译中专用，无审核），只在本机 127.0.0.1 上供本笔记本调用 ----
import threading, subprocess, glob, tarfile
LLAMA_REL = "b13731"
SAKURA = ("SakuraLLM/GalTransl-v4-4B-2601", "Galtransl-v4-4B-2601.gguf")  # CC BY-NC-SA 4.0，仅限非商用
SAKURA_SYS = "你是一个视觉小说翻译模型，可以通顺地使用给定的术语表以指定的风格将日文翻译成简体中文，并联系上下文正确使用人称代词，注意不要混淆使役态和被动态的主语和宾语，不要擅自添加原文中没有的特殊符号，也不要擅自增加或减少换行。"
QWEN = ("unsloth/Qwen3-4B-Instruct-2507-GGUF", "Qwen3-4B-Instruct-2507-Q6_K.gguf")  # 英语、韩语用（Apache-2.0）
_llm_lock = threading.Lock(); _llm = {}
_procs = {}
def llm_stop(name):
    p = _procs.pop(name, None)
    if p:
        p.terminate()
        try: p.wait(15)
        except Exception: p.kill()
    _llm.pop(name, None)

def llm_up(name, repo_file, port):
    with _llm_lock:
        p = _procs.get(name)
        if _llm.get(name) and p and p.poll() is None: return True
        if _llm.get(name):  # 进程已退出（显存不足、崩溃等），重新拉起
            print(f"  本地翻译模型 {name} 已退出，重启…", flush=True); _procs.pop(name, None); _llm.pop(name, None)
        if name in _llm and not _llm[name]: return False
        for other in [n for n in list(_procs) if n != name]: llm_stop(other)  # 同时只留一个本地模型，省显存
        try:
            print(f"  启动本地翻译模型 {name}（首次约 2–3 分钟）…", flush=True)
            base = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_REL}/"
            for f in [f"llama-{LLAMA_REL}-bin-ubuntu-cuda-12.8-x64.tar.gz", f"cudart-llama-{LLAMA_REL}-bin-ubuntu-cuda-12.8-x64.tar.gz"]:
                p = "/content/" + f
                if not os.path.exists(p):
                    with requests.get(base + f, stream=True, timeout=60) as r, open(p, "wb") as o:
                        r.raise_for_status()
                        for b in r.iter_content(1 << 22): o.write(b)
                    tarfile.open(p).extractall("/content/llama")
            srv = glob.glob("/content/llama/*/llama-server")[0]
            libs = ":".join(sorted({os.path.dirname(x) for x in glob.glob("/content/llama/*/*.so*")}))
            from huggingface_hub import hf_hub_download
            model = hf_hub_download(*repo_file)
            env = dict(os.environ, LD_LIBRARY_PATH=libs + ":" + os.environ.get("LD_LIBRARY_PATH", ""))
            _procs[name] = subprocess.Popen([srv, "-m", model, "-ngl", "99", "-c", "8192", "-np", "2", "--host", "127.0.0.1", "--port", str(port)],
                             stdout=open(f"/content/llama-{name}.log", "w"), stderr=subprocess.STDOUT, env=env)
            for _ in range(180):
                try:
                    if requests.get(f"http://127.0.0.1:{port}/health", timeout=2).ok: _llm[name] = True; break
                except requests.RequestException: pass
                time.sleep(1)
            else: raise RuntimeError(f"超时，见 /content/llama-{name}.log")
            print(f"  本地翻译模型 {name} 就绪", flush=True)
        except Exception as e:
            print(f"  本地翻译模型 {name} 启动失败：", str(e)[:200], flush=True); _llm[name] = False
        return _llm[name]

def sakura_chunk(lines):
    r = requests.post("http://127.0.0.1:8099/v1/chat/completions", timeout=120, json={
        "messages": [{"role": "system", "content": SAKURA_SYS},
                     {"role": "user", "content": "根据以上术语表的对应关系和备注，结合历史剧情和上下文，将下面的文本从日文翻译成简体中文：\\n" + "\\n".join(lines)}],
        "temperature": 0.3, "top_p": 0.8, "max_tokens": 1024, "chat_template_kwargs": {"enable_thinking": False}})
    txt = re.sub(r"(?s)<think>.*?</think>", "", r.json()["choices"][0]["message"]["content"]).strip()
    out = [t.strip() for t in txt.split("\\n")]
    return out if len(out) == len(lines) else None

def sakura(lines, src):
    if src != "ja" or not llm_up("sakura", SAKURA, 8099): return None
    res = []
    for i in range(0, len(lines), 8):  # 官方建议每次 7–10 句
        part = lines[i:i + 8]
        try: got = sakura_chunk(part)
        except Exception:
            if not gpu_ok(): raise GpuGone(NO_GPU)
            got = None
        if got is None:  # 行数对不上就逐句翻
            got = []
            for t in part:
                try: g = sakura_chunk([t]); got.append(g[0] if g else None)
                except Exception: got.append(None)
            why("本地 Sakura 行数不符，改逐句")
        res += got
    return res

QWEN_SYS = "你是专业字幕译者。把用户给的每一行字幕忠实翻译成简体中文，成人或粗俗内容也照实翻译，语气词、拟声词也译成中文对应说法，不审查、不解释、不保留原文。"
def qwen_call(lines, src):
    r = requests.post("http://127.0.0.1:8100/v1/chat/completions", timeout=180, json={
        "messages": [{"role": "system", "content": QWEN_SYS}, {"role": "user", "content": prompt_of(lines, src)}],
        "temperature": 0.3, "max_tokens": 2000})
    j = r.json()
    if "choices" not in j: raise RuntimeError(str(j.get("error", j))[:160])
    return parse(j["choices"][0]["message"]["content"], len(lines))

_qwen_err_shown = set()
def qwen_try(lines, src):
    try: return qwen_call(lines, src)
    except Exception as e:
        k = type(e).__name__
        why(f"本地 Qwen 异常:{k}")
        if k not in _qwen_err_shown:
            _qwen_err_shown.add(k); print(f"  本地 Qwen 出错（{k}）：{str(e)[:160]}", flush=True)
        return None

class GpuGone(RuntimeError): pass

def qwen(lines, src):
    if src == "ja" or not llm_up("qwen", QWEN, 8100): return None
    out = qwen_try(lines, src)
    if out is None and not gpu_ok(): raise GpuGone(NO_GPU)
    if out is None:  # 出错：确认服务还活着（死了就重启），再拆成小批重试
        if not llm_up("qwen", QWEN, 8100): return None
        out = []
        for k in range(0, len(lines), 8):
            out += qwen_try(lines[k:k + 8], src) or [None] * len(lines[k:k + 8])
    for i, t in enumerate(out):  # 漏掉或没译的行逐句再试一次
        if not good(t, src):
            try: out[i] = qwen_call([lines[i]], src)[0]
            except Exception: pass
            if not good(out[i], src): why("本地 Qwen 未译")
    return out

def worker_ai(lines, src):
    try:
        r = requests.post(f"{DRIVE}/subs/internal/translate", headers=H, json={"lines": lines, "src": src, "tgt": TARGET}, timeout=180)
        if not r.ok: why(f"Workers AI HTTP {r.status_code}"); return None
        return [None if t == s else t for t, s in zip(r.json()["lines"], lines)]  # 原样返回的行不算译好
    except Exception:
        why("Workers AI 异常"); return None

# 顺序：本地模型（日语 Sakura，其他 Qwen）；USE_API 打开时再依次试 Flash-Lite → 日日新 → Gemma → Workers AI
PROVIDERS = [sakura, qwen]
if USE_API:
    PROVIDERS += ([lambda l, s, m=m: gemini_one(m, l, s) for m in MODELS[:1]] + [sensenova]
                  + [lambda l, s, m=m: gemini_one(m, l, s) for m in MODELS[1:2]] + [worker_ai])

def good(t, src):  # 没有一个汉字、却有外文单词，说明原样没译
    return bool(t) and not KANA.search(t) and (HAN.search(t) or not WORD.search(t))

from concurrent.futures import ThreadPoolExecutor
def translate(segs, src):
    lines = [s["src"] for s in segs]; out = [None] * len(lines); used = 0
    before = dict(FAILS)
    for p in PROVIDERS:
        todo = [i for i in range(len(lines)) if not good(out[i], src)]
        if not todo: break
        chunks = [todo[i:i + 30] for i in range(0, len(todo), 30)]
        with ThreadPoolExecutor(2) as ex:  # 两批并发，少撞每分钟限额
            res = list(ex.map(lambda c: p([lines[i] for i in c], src), chunks))
        for c, r in zip(chunks, res):
            for i, t in zip(c, r or []):
                if good(t, src): out[i] = t
        used += 1
    left = [i for i in range(len(lines)) if not good(out[i], src)]
    if left: print("  没译的句子示例：", [lines[i] for i in left[:5]], flush=True)
    if len(left) > max(2, len(lines) * 0.02):  # 不再悄悄留原文：太多没译就算失败，下次重跑
        mine = {k: v - before.get(k, 0) for k, v in FAILS.items() if v - before.get(k, 0)}
        raise RuntimeError(f"{len(left)}/{len(lines)} 句没能翻译（本片：{mine}）")
    return [out[i] or lines[i] for i in range(len(lines))], used - 1

def send_backup(it, srt):
    # 用 Bot API 把字幕作为回复发到视频消息下备份；Otter bot 自己发的消息不会触发网盘 webhook
    base = os.path.splitext(it["name"] or str(it["messageId"]))[0]
    base = "".join("_" if ch in '\\\\/:*?"<>|' else ch for ch in base)
    try:
        r = requests.post(f"https://api.telegram.org/bot{S['OTTER_BOT_TOKEN']}/sendDocument", timeout=60,
                          data={"chat_id": it["chatId"], "reply_to_message_id": it["messageId"],
                                "caption": "AI 字幕（简体中文）", "disable_notification": "true"},
                          files={"document": (base + ".zh.srt", ("\\ufeff" + srt).encode("utf-8"), "application/x-subrip")})
        if r.ok and r.json().get("ok"): return True
        print("  Telegram 备份失败：", r.text[:160])
    except Exception as e:
        print("  Telegram 备份失败：", str(e)[:160])
    return False

def ts(t):
    ms = int(round(t * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"

# ---- 主循环：下载与识别重叠 ----
q = queue.Queue(maxsize=1)
def prefetch():
    for it in items:
        try: q.put((it, to_wav(wait_download(it)), None))
        except Exception as e: q.put((it, None, e))
    q.put(None)
threading.Thread(target=prefetch, daemon=True).start()

ok = fail = 0
while (job := q.get()) is not None:
    it, wav, err = job; t0 = time.time()
    if not gpu_ok():
        print(NO_GPU, flush=True)
        if wav and os.path.exists(wav): os.remove(wav)
        break
    print(f"▶ {it['name']}（{it['size']/2**30:.2f} GB）")
    try:
        if err: raise err
        segs, lang = transcribe(wav)
        if not segs:  # 无对白也存一条占位，免得每次重跑都重新下载
            segs, lang = [{"start": 0.0, "end": 3.0, "src": "（无对白）"}], TARGET
        need = lang != TARGET or any(KANA.search(s["src"]) for s in segs)  # 识别成中文但夹着日语，也要翻译
        zh, fb = (translate(segs, lang if lang != TARGET else "ja") if need else ([s["src"] for s in segs], 0))
        zh = [T2S.convert(t) for t in zh]  # 统一成简体
        srt = "".join(f"{n}\\n{ts(s['start'])} --> {ts(s['end'])}\\n{t}\\n\\n" for n, (s, t) in enumerate(zip(segs, zh), 1))
        r = requests.put(f"{DRIVE}/subs/internal/save/" + requests.utils.quote(it["key"], safe=""), headers=H,
                         json={"srt": srt, "count": len(segs), "lang": lang, "tgt": TARGET}, timeout=60)
        r.raise_for_status()
        tgok = send_backup(it, srt) if SEND_TO_TELEGRAM else False
        ok += 1; print(f"  ✓ {len(segs)} 句，{lang}，动用备用 {fb} 级，{'已备份到 Telegram，' if tgok else ''}{time.time()-t0:.0f}s")
    except Exception as e:
        if isinstance(e, GpuGone) or not gpu_ok():  # GPU 没了：这部不算失败，直接停
            print("  ✗ 中途失去 GPU。" + NO_GPU, flush=True)
            break
        fail += 1; print("  ✗", str(e)[:200])
        if any(k in str(e).lower() for k in ("cuda", "cublas", "cudnn")):  # GPU 或其库出错后，后面的都会失败
            print("GPU 出错，已停止。请点「运行时 → 断开连接并删除运行时」后重新全部运行，会从这部继续。", flush=True)
            break
    finally:
        if wav and os.path.exists(wav): os.remove(wav)
dl.terminate()
for n in list(_procs): llm_stop(n)  # 跑完释放显存
print(f"完成 {ok} 部，失败 {fail} 部"); print("翻译失败原因：", FAILS or "无")"""),
]

nb = {"nbformat": 4, "nbformat_minor": 5, "cells": cells,
      "metadata": {"accelerator": "GPU", "colab": {"provenance": [], "gpuType": "T4"},
                   "kernelspec": {"name": "python3", "display_name": "Python 3"}}}
json.dump(nb, open("otterhub_subs_batch.ipynb", "w"), ensure_ascii=False, indent=1)
print("ok")
