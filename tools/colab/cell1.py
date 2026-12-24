#@title 1. 安装依赖并自检 GPU（在子进程里试跑一次识别，避免把笔记本进程弄崩）
!pip -q install faster-whisper==1.1.1 pyrofork tgcrypto requests opencc-python-reimplemented "nvidia-cublas-cu12" "nvidia-cudnn-cu12==9.*"
!nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
import subprocess, sys, os
# 预载 pip 装的 CUDA 12 库（Colab 自带的 CUDA 版本可能和 ctranslate2 不一致）
PRELOAD = r'''
import ctypes, glob, os
_libs = []
for _d in glob.glob("/usr/local/lib/python3*/dist-packages/nvidia/*/lib"):
    _libs += [f for f in glob.glob(_d + "/lib*.so*") if any(k in f for k in ("cublas", "cudnn"))]
    os.environ["LD_LIBRARY_PATH"] = _d + ":" + os.environ.get("LD_LIBRARY_PATH", "")
_left = sorted(set(_libs))
for _ in range(6):
    _fail = []
    for _f in _left:
        try: ctypes.CDLL(_f, mode=ctypes.RTLD_GLOBAL)
        except OSError: _fail.append(_f)
    if len(_fail) == len(_left): break
    _left = _fail
'''
TEST = PRELOAD + r'''
import numpy as np
from faster_whisper import WhisperModel
m = WhisperModel("tiny", device="cuda", compute_type="float16")
list(m.transcribe(np.zeros(32000, dtype=np.float32))[0])
print("GPU_OK")
'''
def gpu_ok():
    r = subprocess.run([sys.executable, "-c", TEST], capture_output=True, text=True)
    print((r.stdout + r.stderr)[-500:]); return "GPU_OK" in r.stdout
if not gpu_ok():
    print("改装 ctranslate2 4.4.0 + cuDNN 8 后重试…")
    !pip -q install ctranslate2==4.4.0 "nvidia-cudnn-cu12==8.9.7.29"
    assert gpu_ok(), "GPU 仍不可用：请把上面的输出发给 Hark"
exec(PRELOAD)  # 当前笔记本进程也预载，第 3 格才能用
print("✅ GPU 可用")
