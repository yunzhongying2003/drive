# InstaBox 字幕服务

和 FSB 跑在同一台 InstaBox。网盘（按钮或开播）请求生成 → 本服务在本机经 FSB 拉流、ffmpeg 切 120 秒音频
→ 逐段交给网盘 Worker（Workers AI Whisper）→ 分批翻译 → 写回 KV `sub:<视频 key>`。
本机不保存任何 Cloudflare 令牌；与网盘之间用 HMAC(STREAM_SECRET, "subs:<ts>") 鉴权。

```bash
docker build -t otterhub-subs tools/subsvc
docker run -d --name subs --restart unless-stopped --network host \
  -e STREAM_SECRET=<与 FSB 相同> -e DRIVE_URL=https://drive.golook.eu.org \
  -v /data/subs:/data/subs otterhub-subs
```

公开 8091 端口后，网盘默认按 FSB 地址推出 `https://8091-<机器>.instabox.tech`，也可用环境变量 `SUBS_URL` 指定。
