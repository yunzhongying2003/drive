import { API_URL, unwrap } from "./config";

export type PlayLink = { url: string; expiresAt: number; fileName?: string };

/**
 * 换取外部播放器可用的限时免登录链接（12 小时有效）
 */
export async function getPlayLink(key: string): Promise<PlayLink> {
  return unwrap<PlayLink>(
    fetch(`${API_URL}/play/link/${encodeURIComponent(key)}`, { credentials: "include" }),
  );
}
