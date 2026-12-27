# 独立进程：用 bot 从 Telegram 频道按顺序下载视频，最多领先 AHEAD 部。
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
