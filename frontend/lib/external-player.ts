/**
 * 外部播放器唤起方式（按平台）。
 * 只是唤起协议：对应 App 没装时，桌面浏览器通常无反应，手机会提示无法打开。
 */
export type Platform = "android" | "ios" | "windows" | "mac" | "other";

export type PlayerOption = {
  id: string;
  label: string;
  /** 仅在有字幕时显示 */
  subOnly?: boolean;
  /** 返回要跳转的地址；返回 null 表示由调用方特殊处理（复制 / 下载播放列表）。sub 为外挂字幕链接 */
  build: (url: string, title: string, sub?: string) => string | null;
};

export function detectPlatform(): Platform {
  if (typeof navigator === "undefined") return "other";
  const ua = navigator.userAgent;
  if (/Android/i.test(ua)) return "android";
  // iPadOS 13+ 的 UA 伪装成 Mac，用触点数区分
  if (/iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1)) {
    return "ios";
  }
  if (/Windows/i.test(ua)) return "windows";
  if (/Macintosh|Mac OS X/i.test(ua)) return "mac";
  return "other";
}

/** Android intent：指定包名则直接用该 App 打开，不指定则弹系统选择器 */
function androidIntent(url: string, title: string, pkg?: string, sub?: string): string {
  const u = new URL(url);
  const scheme = u.protocol.replace(":", "");
  const rest = url.slice(u.protocol.length + 2); // 去掉 "https://"
  const parts = [
    "action=android.intent.action.VIEW",
    `scheme=${scheme}`,
    "type=video/*",
    `S.title=${encodeURIComponent(title)}`,
  ];
  if (pkg) parts.push(`package=${pkg}`);
  // VLC for Android 读取 subtitles_location；其他播放器忽略该参数
  if (sub) parts.push(`S.subtitles_location=${encodeURIComponent(sub)}`);
  return `intent://${rest}#Intent;${parts.join(";")};end`;
}

const COPY = "copy";
const M3U = "m3u";

export function playerOptions(platform: Platform): PlayerOption[] {
  const enc = encodeURIComponent;
  switch (platform) {
    case "android":
      return [
        { id: "android-chooser", label: "选择播放器…", build: (u, t, s) => androidIntent(u, t, undefined, s) },
        { id: "vlc", label: "VLC", build: (u, t, s) => androidIntent(u, t, "org.videolan.vlc", s) },
        { id: "mx", label: "MX Player", build: (u, t) => androidIntent(u, t, "com.mxtech.videoplayer.ad") },
        { id: COPY, label: "复制链接", build: () => null },
      ];
    case "ios":
      return [
        { id: "vlc", label: "VLC", build: (u, _t, s) => `vlc-x-callback://x-callback-url/stream?url=${enc(u)}${s ? `&sub=${enc(s)}` : ""}` },
        { id: "infuse", label: "Infuse", build: (u, _t, s) => `infuse://x-callback-url/play?url=${enc(u)}${s ? `&sub=${enc(s)}` : ""}` },
        { id: "nplayer", label: "nPlayer", build: (u) => `nplayer-${u}` },
        { id: COPY, label: "复制链接", build: () => null },
      ];
    case "windows":
      return [
        { id: "potplayer", label: "PotPlayer", build: (u) => `potplayer://${u}` },
        // PotPlayer 命令行支持 /sub="字幕地址"；经 potplayer:// 协议传参未逐版本验证，单列一项
        { id: "potplayer-sub", label: "PotPlayer（带字幕）", subOnly: true, build: (u, _t, s) => `potplayer://${u} /sub=${s}` },
        { id: M3U, label: "用默认播放器打开（VLC 等）", build: () => null },
        { id: COPY, label: "复制链接", build: () => null },
      ];
    case "mac":
      return [
        { id: "iina", label: "IINA", build: (u) => `iina://weblink?url=${enc(u)}` },
        { id: M3U, label: "用默认播放器打开（VLC 等）", build: () => null },
        { id: COPY, label: "复制链接", build: () => null },
      ];
    default:
      return [
        { id: M3U, label: "下载播放列表 (.m3u)", build: () => null },
        { id: COPY, label: "复制链接", build: () => null },
      ];
  }
}

/** 下载一个只含该视频的 .m3u，桌面系统会交给默认播放器（如 VLC）打开 */
export function downloadM3u(url: string, title: string) {
  const body = `#EXTM3U\n#EXTINF:-1,${title}\n${url}\n`;
  const blob = new Blob([body], { type: "audio/x-mpegurl" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${title.replace(/\.[^.]+$/, "") || "video"}.m3u`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
}

export const PLAYER_COPY = COPY;
export const PLAYER_M3U = M3U;

/** 链接是否即将过期（剩余不足 1 分钟） */
export function isLinkExpiring(expiresAt: number): boolean {
  return expiresAt < Date.now() + 60_000;
}

/** 跳转到唤起协议地址 */
export function openExternal(target: string) {
  window.location.assign(target);
}
