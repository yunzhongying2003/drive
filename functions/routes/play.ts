import { Hono } from "hono";
import type { Env } from "../types/hono";
import { verifyJWT } from "@utils/auth";
import { DBAdapterFactory } from "@utils/db-adapter";
import { fail, ok, failResponse } from "@utils/response";
import { hmacSha256Hex, safeEqual } from "@utils/sign";
import { getSub, requestSubtitle, subLink } from "./subs";

/**
 * 外部播放器（VLC / PotPlayer / MX Player / Infuse 等）用的免登录播放链接。
 *
 * 外部播放器拿不到网页登录 Cookie，所以由已登录的网页先换取一个限时签名链接：
 *   GET /play/link/:key           （需登录）→ { url, expiresAt }
 *   GET /play/:key/:exp/:sig/:name（免登录，签名校验）
 * 经 FSB 存放的大文件直接 302 到 FSB 签名地址（不经 Worker 中转，播放器直连）；
 * 其余文件由 Worker 读取并透传 Range。
 */
export const playRoutes = new Hono<{ Bindings: Env }>();

export const LINK_TTL_SEC = 12 * 3600;
export const FSB_TTL_SEC = 6 * 3600;

/**
 * 登录校验。不用 authMiddleware：它按后缀（.png/.json 等）放行公共路径，
 * 若文件名恰好以这些后缀结尾，会让未登录请求也拿到签名链接。
 */
async function isLoggedIn(env: Env, req: Request): Promise<boolean> {
  const authHeader = req.headers.get("Authorization");
  if (authHeader && env.API_TOKEN && authHeader.replace(/Bearer\s+/i, "") === env.API_TOKEN) {
    return true;
  }
  const token = req.headers.get("Cookie")?.match(/(?:^|;\s*)auth=([^;]+)/)?.[1];
  if (!token) return false;
  try {
    await verifyJWT(token, env.JWT_SECRET || env.PASSWORD || "secret");
    return true;
  } catch {
    return false;
  }
}

export function playSecret(env: Env): string {
  return env.JWT_SECRET || env.PASSWORD || "";
}

export async function signPlay(env: Env, key: string, exp: number): Promise<string> {
  return hmacSha256Hex(playSecret(env), `play:${key}:${exp}`);
}

playRoutes.get("/link/:key", async (c) => {
  if (!(await isLoggedIn(c.env, c.req.raw))) return fail(c, "Unauthorized", 401);
  const key = c.req.param("key");
  if (!playSecret(c.env)) return fail(c, "JWT_SECRET / PASSWORD 未配置", 500);

  const db = DBAdapterFactory.getAdapter(c.env);
  const item = await db.getFileMetadataWithValue?.(key);
  if (!item?.metadata) return fail(c, "File not found", 404);

  const exp = Math.floor(Date.now() / 1000) + LINK_TTL_SEC;
  const sig = await signPlay(c.env, key, exp);
  // 末段带文件名，便于播放器显示标题、识别格式
  const name = encodeURIComponent(item.metadata.fileName || key);
  const origin = new URL(c.req.url).origin;
  const url = `${origin}/play/${encodeURIComponent(key)}/${exp}/${sig}/${name}`;

  // 字幕：已有则附上外挂链接；视频还没有字幕时，开播即在后台排队生成（不阻塞返回）
  let subUrl: string | undefined;
  if (key.startsWith("video:")) {
    if (await getSub(c.env, key)) {
      subUrl = await subLink(c.env, origin, key, item.metadata.fileName || key);
    } else if (item.metadata.tgStream) {
      const job = requestSubtitle(c.env, key, item.metadata).catch(() => null);
      try {
        c.executionCtx.waitUntil(job);
      } catch {
        await job;
      }
    }
  }

  return ok(c, { url, expiresAt: exp * 1000, fileName: item.metadata.fileName, subUrl });
});

playRoutes.get("/:key/:exp/:sig/:name", async (c) => {
  const key = c.req.param("key");
  const exp = Number(c.req.param("exp"));
  const sig = c.req.param("sig");

  if (!playSecret(c.env) || !Number.isFinite(exp)) {
    return failResponse("Forbidden", 403);
  }
  if (exp < Math.floor(Date.now() / 1000)) {
    return failResponse("Link expired", 403);
  }
  const expected = await signPlay(c.env, key, exp);
  if (!safeEqual(expected, sig)) {
    return failResponse("Forbidden", 403);
  }

  const db = DBAdapterFactory.getAdapter(c.env);
  const item = await db.getFileMetadataWithValue?.(key);
  if (!item?.metadata) return failResponse("File not found", 404);

  // FSB 大文件：重定向到 FSB 签名地址，播放器直连
  const stream = item.metadata.tgStream;
  if (stream && c.env.FSB_URL && c.env.FSB_SECRET) {
    const base = c.env.FSB_URL.replace(/\/+$/, "");
    const fsbExp = Math.floor(Date.now() / 1000) + FSB_TTL_SEC;
    const fsbSig = await hmacSha256Hex(c.env.FSB_SECRET, `${stream.messageId}:${fsbExp}`);
    return new Response(null, {
      status: 302,
      headers: {
        Location: `${base}/stream/${stream.messageId}?exp=${fsbExp}&sig=${fsbSig}`,
        "Cache-Control": "no-store",
      },
    });
  }

  const resp = await db.get(key, c.req.raw);
  const headers = new Headers(resp.headers);
  headers.set("Cache-Control", "private, no-store, max-age=0");
  headers.set("Accept-Ranges", "bytes");
  return new Response(resp.body, { status: resp.status, headers });
});
