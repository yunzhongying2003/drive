import { API_URL, unwrap } from "./config";

export type PlayLink = { url: string; expiresAt: number; fileName?: string; subUrl?: string };

/**
 * 换取外部播放器可用的限时免登录链接（12 小时有效）。
 * 视频已有 AI 字幕时附带 subUrl；还没有时，后端会在后台排队生成。
 */
export async function getPlayLink(key: string): Promise<PlayLink> {
  return unwrap<PlayLink>(
    fetch(`${API_URL}/play/link/${encodeURIComponent(key)}`, { credentials: "include" }),
  );
}

export type SubJob = {
  state: "none" | "queued" | "extracting" | "recognizing" | "translating" | "done" | "failed";
  progress?: number;
  count?: number;
  error?: string;
};
export type SubStatus = { has: boolean; meta: { count: number; lang?: string } | null; job: SubJob | null };

export async function getSubStatus(key: string): Promise<SubStatus> {
  return unwrap<SubStatus>(
    fetch(`${API_URL}/subs/status/${encodeURIComponent(key)}`, { credentials: "include" }),
  );
}

export async function generateSub(key: string, force = false): Promise<{ queued: boolean; reason?: string }> {
  return unwrap(
    fetch(`${API_URL}/subs/generate/${encodeURIComponent(key)}`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force }),
    }),
  );
}
