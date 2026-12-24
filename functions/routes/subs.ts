import { Hono } from "hono";
import type { Env } from "../types/hono";
import type { FileMetadata } from "@shared/types";
import { verifyJWT } from "@utils/auth";
import { fail, ok, failResponse } from "@utils/response";
import { hmacSha256Hex, safeEqual } from "@utils/sign";
import { LINK_TTL_SEC, playSecret } from "./play";

/**
 * AI 字幕（只用 Cloudflare + InstaBox）
 *
 * 流程：网盘（按钮或开播）→ InstaBox 字幕服务排队 → 服务在本机经 FSB 拉流、ffmpeg 切音频
 *       → 逐段 POST /subs/internal/asr（Workers AI Whisper）→ POST /subs/internal/translate
 *       → PUT /subs/internal/save/:key 写入 KV（每部视频一次写入）。
 *
 * 存储：KV 键 `sub:<视频 key>`，值为 SRT 文本，metadata 记录句数和语言。
 * 读取：/subs/file/:key/:exp/:sig/:name 免登录签名链接，供外部播放器外挂；WebDAV 列出同名 .srt。
 * 鉴权：
 *   - 网盘接口：登录 Cookie 或 API_TOKEN
 *   - InstaBox ↔ Worker：HMAC(FSB_SECRET, "subs:<ts>")，时间窗 5 分钟
 */
export const subsRoutes = new Hono<{ Bindings: Env }>();

export const SUB_PREFIX = "sub:";
const ASR_MODEL = "@cf/openai/whisper-large-v3-turbo";
const MT_MODEL = "@cf/google/gemma-4-26b-a4b-it";
const SKEW_SEC = 300;

export type SubMeta = {
  count: number;
  lang?: string;
  tgt: string;
  createdAt: number;
  size?: number;
};

const LANG_NAMES: Record<string, string> = {
  zh: "简体中文",
  ja: "日语",
  en: "英语",
  ko: "韩语",
};

async function isLoggedIn(env: Env, req: Request): Promise<boolean> {
  const authHeader = req.headers.get("Authorization");
  if (
    authHeader &&
    env.API_TOKEN &&
    authHeader.replace(/Bearer\s+/i, "") === env.API_TOKEN
  )
    return true;
  const token = req.headers.get("Cookie")?.match(/(?:^|;\s*)auth=([^;]+)/)?.[1];
  if (!token) return false;
  try {
    await verifyJWT(token, env.JWT_SECRET || env.PASSWORD || "secret");
    return true;
  } catch {
    return false;
  }
}

/** InstaBox 字幕服务地址：优先 SUBS_URL；否则由 InstaBox 的 FSB 地址推出（8080- 换成 8091-） */
export function subsServiceUrl(env: Env): string | null {
  if (env.SUBS_URL) return env.SUBS_URL.replace(/\/+$/, "");
  const fsb = env.FSB_URL?.replace(/\/+$/, "");
  if (fsb && /^https:\/\/8080-[a-z0-9]+\.instabox\.tech$/.test(fsb))
    return fsb.replace("https://8080-", "https://8091-");
  return null;
}

async function serviceHeaders(env: Env): Promise<Record<string, string>> {
  const ts = String(Math.floor(Date.now() / 1000));
  return {
    "X-Subs-Ts": ts,
    "X-Subs-Sig": await hmacSha256Hex(env.FSB_SECRET!, `subs:${ts}`),
    "Content-Type": "application/json",
  };
}

async function verifyService(env: Env, req: Request): Promise<boolean> {
  // Colab 批量脚本：Bearer SUBS_BATCH_TOKEN（独立口令，不暴露 FSB_SECRET）
  const bearer = (req.headers.get("Authorization") || "").replace(
    /^Bearer\s+/i,
    ""
  );
  if (env.SUBS_BATCH_TOKEN && bearer && safeEqual(bearer, env.SUBS_BATCH_TOKEN))
    return true;
  if (!env.FSB_SECRET) return false;
  const ts = Number(req.headers.get("X-Subs-Ts"));
  const sig = req.headers.get("X-Subs-Sig") || "";
  if (!Number.isFinite(ts) || Math.abs(Date.now() / 1000 - ts) > SKEW_SEC)
    return false;
  return safeEqual(await hmacSha256Hex(env.FSB_SECRET, `subs:${ts}`), sig);
}

export async function getSub(
  env: Env,
  key: string
): Promise<{ value: string; metadata: SubMeta } | null> {
  const r = await env.oh_file_url.getWithMetadata<SubMeta>(SUB_PREFIX + key);
  return r?.value ? (r as { value: string; metadata: SubMeta }) : null;
}

export async function signSub(
  env: Env,
  key: string,
  exp: number
): Promise<string> {
  return hmacSha256Hex(playSecret(env), `sub:${key}:${exp}`);
}

/** 字幕文件名：视频文件名去掉扩展名 + .srt（播放器按同名自动加载） */
export function subFileName(videoName: string): string {
  return videoName.replace(/\.[^.\/]+$/, "") + ".srt";
}

export async function subLink(
  env: Env,
  origin: string,
  key: string,
  videoName: string
): Promise<string> {
  const exp = Math.floor(Date.now() / 1000) + LINK_TTL_SEC;
  const sig = await signSub(env, key, exp);
  return `${origin}/subs/file/${encodeURIComponent(key)}/${exp}/${sig}/${encodeURIComponent(subFileName(videoName))}`;
}

export function srtResponse(srt: string, method = "GET"): Response {
  const body = srt.startsWith("\uFEFF") ? srt : "\uFEFF" + srt;
  return new Response(method === "HEAD" ? null : body, {
    headers: {
      "Content-Type": "application/x-subrip; charset=utf-8",
      "Cache-Control": "private, max-age=300",
      "Access-Control-Allow-Origin": "*",
    },
  });
}

/**
 * 请 InstaBox 字幕服务排队生成。已有字幕或服务不可用时直接返回。
 * 不写 KV：排队状态只保存在 InstaBox 服务内存里。
 */
export async function requestSubtitle(
  env: Env,
  key: string,
  meta: FileMetadata,
  opts: { tgt?: string; force?: boolean } = {}
): Promise<{ queued: boolean; reason?: string; job?: any }> {
  if (!meta.tgStream)
    return { queued: false, reason: "仅支持经 FSB 存放的视频" };
  if (!env.FSB_SECRET) return { queued: false, reason: "FSB_SECRET 未配置" };
  const base = subsServiceUrl(env);
  if (!base) return { queued: false, reason: "字幕服务地址未配置" };
  // 节流：同一视频 10 分钟内只请求一次（WebDAV 拖动进度会产生大量 GET）
  const throttle = new Request(
    `https://otterhub-subs.internal/req/${encodeURIComponent(key)}`
  );
  let cache: Cache | null = null;
  try {
    cache = await caches.open("otterhub-subs");
    if (!opts.force && (await cache.match(throttle)))
      return { queued: false, reason: "刚请求过" };
  } catch {
    cache = null;
  }
  if (!opts.force && (await getSub(env, key)))
    return { queued: false, reason: "已有字幕" };
  await cache
    ?.put(
      throttle,
      new Response("1", { headers: { "Cache-Control": "max-age=600" } })
    )
    .catch(() => {});
  try {
    const r = await fetch(`${base}/jobs`, {
      method: "POST",
      headers: await serviceHeaders(env),
      body: JSON.stringify({
        key,
        messageId: meta.tgStream.messageId,
        name: meta.fileName,
        tgt: opts.tgt || "zh",
      }),
    });
    const job = await r.json().catch(() => null);
    if (!r.ok)
      return { queued: false, reason: `字幕服务返回 ${r.status}`, job };
    return { queued: true, job };
  } catch (e: any) {
    return { queued: false, reason: `字幕服务不可达：${e?.message || e}` };
  }
}

// ---------------- 网盘侧（需登录） ----------------

subsRoutes.get("/status/:key", async (c) => {
  if (!(await isLoggedIn(c.env, c.req.raw)))
    return fail(c, "Unauthorized", 401);
  const key = c.req.param("key");
  const sub = await getSub(c.env, key);
  let job: any = null;
  const base = subsServiceUrl(c.env);
  if (!sub && base && c.env.FSB_SECRET) {
    try {
      const r = await fetch(`${base}/jobs/${encodeURIComponent(key)}`, {
        headers: await serviceHeaders(c.env),
      });
      if (r.ok) job = await r.json();
    } catch {
      /* 服务休眠或不可达时只返回 KV 状态 */
    }
  }
  return ok(c, { has: !!sub, meta: sub?.metadata ?? null, job });
});

subsRoutes.post("/generate/:key", async (c) => {
  if (!(await isLoggedIn(c.env, c.req.raw)))
    return fail(c, "Unauthorized", 401);
  const key = c.req.param("key");
  const item = await c.env.oh_file_url.getWithMetadata<FileMetadata>(key);
  if (!item?.metadata) return fail(c, "File not found", 404);
  const body = await c.req.json().catch(() => ({}) as any);
  const res = await requestSubtitle(c.env, key, item.metadata, {
    tgt: body?.tgt,
    force: !!body?.force,
  });
  return ok(c, res);
});

// ---------------- 外部播放器读取（签名，免登录） ----------------

subsRoutes.on(["GET", "HEAD"], "/file/:key/:exp/:sig/:name", async (c) => {
  const key = c.req.param("key");
  const exp = Number(c.req.param("exp"));
  if (!playSecret(c.env) || !Number.isFinite(exp) || exp < Date.now() / 1000)
    return failResponse("Forbidden", 403);
  if (!safeEqual(await signSub(c.env, key, exp), c.req.param("sig")))
    return failResponse("Forbidden", 403);
  const sub = await getSub(c.env, key);
  if (!sub) return failResponse("Subtitle not found", 404);
  return srtResponse(sub.value, c.req.method);
});

// ---------------- InstaBox 字幕服务回调（HMAC） ----------------

/** 请求体为音频（mp3）的 base64 文本，直接透传给 Whisper，Worker 不做编解码以省 CPU */
subsRoutes.post("/internal/asr", async (c) => {
  if (!(await verifyService(c.env, c.req.raw)))
    return failResponse("Forbidden", 403);
  if (!c.env.AI) return failResponse("AI binding 未配置", 503);
  const audio = (await c.req.text()).trim();
  if (!audio) return failResponse("empty audio", 400);
  const lang = c.req.query("lang");
  try {
    const r = await c.env.AI.run(ASR_MODEL, {
      audio,
      vad_filter: true,
      ...(lang ? { language: lang } : {}),
    });
    const segments = (r?.segments || [])
      .map((s: any) => ({
        start: s.start,
        end: s.end,
        text: String(s.text || "").trim(),
      }))
      .filter((s: any) => s.text);
    return c.json({
      language: r?.transcription_info?.language,
      duration: r?.transcription_info?.duration,
      segments,
    });
  } catch (e: any) {
    return c.json({ error: String(e?.message || e) }, 424); // 不用 502：Cloudflare 会把 502 正文替换掉
  }
});

subsRoutes.post("/internal/translate", async (c) => {
  if (!(await verifyService(c.env, c.req.raw)))
    return failResponse("Forbidden", 403);
  if (!c.env.AI) return failResponse("AI binding 未配置", 503);
  const { lines, src, tgt } = (await c.req.json()) as {
    lines: string[];
    src?: string;
    tgt: string;
  };
  if (!Array.isArray(lines) || lines.length === 0 || lines.length > 80)
    return failResponse("lines 需 1–80 行", 400);
  const numbered = lines
    .map((t, i) => `${i + 1}. ${t.replace(/\n/g, " ")}`)
    .join("\n");
  const prompt =
    `把下面每一行${LANG_NAMES[src || ""] || ""}字幕翻译成${LANG_NAMES[tgt] || tgt}，保持编号和行数一一对应，` +
    `只输出译文，格式为“编号. 译文”。\n\n${numbered}`;
  try {
    const r = await c.env.AI.run(MT_MODEL, {
      messages: [{ role: "user", content: prompt }],
      max_tokens: 4096,
      chat_template_kwargs: { enable_thinking: false },
    });
    const txt: string = r?.response || r?.choices?.[0]?.message?.content || "";
    const got = new Map<number, string>();
    for (const ln of txt.split("\n")) {
      const m = ln.trim().match(/^(\d+)[.．、]\s*(.*)$/);
      if (m) got.set(Number(m[1]), m[2]);
    }
    return c.json({ lines: lines.map((t, i) => got.get(i + 1) || t) });
  } catch (e: any) {
    return c.json({ error: String(e?.message || e) }, 424); // 不用 502：Cloudflare 会把 502 正文替换掉
  }
});

/** 在视频元数据上记下「有字幕」，文件卡片据此显示标记（多 1 次 KV 写，已标且相同则跳过） */
async function markVideo(
  env: Env,
  key: string,
  value: string | null,
  md: FileMetadata,
  sub: SubMeta
) {
  const flag = { count: sub.count, lang: sub.lang };
  if (
    md.subtitle &&
    md.subtitle.count === flag.count &&
    md.subtitle.lang === flag.lang
  )
    return;
  try {
    await env.oh_file_url.put(key, value ?? "", {
      metadata: { ...md, subtitle: flag },
    });
  } catch (e) {
    console.warn("mark subtitle failed", key, e); // 元数据超 1024 字节等：只影响卡片标记，不影响字幕本身
  }
}

subsRoutes.put("/internal/save/:key", async (c) => {
  if (!(await verifyService(c.env, c.req.raw)))
    return failResponse("Forbidden", 403);
  const key = c.req.param("key");
  const { srt, count, lang, tgt } = (await c.req.json()) as {
    srt: string;
    count: number;
    lang?: string;
    tgt: string;
  };
  if (typeof srt !== "string" || !srt.trim())
    return failResponse("empty srt", 400);
  const item = await c.env.oh_file_url.getWithMetadata<FileMetadata>(key);
  if (!item?.metadata) return failResponse("File not found", 404);
  const clean = srt.replace(/^\uFEFF/, "");
  // size 为带 BOM 的 UTF-8 字节数，供 WebDAV 报告文件大小
  const meta: SubMeta = {
    count: count || 0,
    lang,
    tgt: tgt || "zh",
    createdAt: Date.now(),
    size: new TextEncoder().encode(clean).length + 3,
  };
  await c.env.oh_file_url.put(SUB_PREFIX + key, clean, { metadata: meta });
  await markVideo(c.env, key, item.value, item.metadata, meta);
  // 让 WebDAV 视频目录缓存失效，新字幕立即可见
  try {
    const cache = await caches.open("otterhub-dav");
    await cache.delete(
      new Request("https://otterhub-dav-cache.internal/video")
    );
  } catch {
    /* ignore */
  }
  return ok(c, { saved: true });
});

/** 待生成列表：经 FSB 存放、还没有字幕的视频（2 次 KV list）。供 Colab 批量脚本使用 */
subsRoutes.get("/internal/pending", async (c) => {
  if (!(await verifyService(c.env, c.req.raw)))
    return failResponse("Forbidden", 403);
  const listAll = async (prefix: string) => {
    const out: { name: string; metadata?: any }[] = [];
    let cursor: string | undefined;
    do {
      const r = await c.env.oh_file_url.list({ prefix, limit: 1000, cursor });
      out.push(...r.keys);
      cursor = r.list_complete ? undefined : r.cursor;
    } while (cursor);
    return out;
  };
  const [videos, subs] = await Promise.all([
    listAll("video:"),
    listAll(SUB_PREFIX),
  ]);
  const has = new Set(subs.map((k) => k.name.slice(SUB_PREFIX.length)));
  const items = videos
    .filter((k) => k.metadata?.tgStream && !has.has(k.name))
    .map((k) => ({
      key: k.name,
      name: k.metadata.fileName,
      size: k.metadata.fileSize || 0,
      chatId: String(k.metadata.tgStream.chatId || c.env.TG_CHAT_ID || ""),
      messageId: k.metadata.tgStream.messageId,
    }));
  return c.json({ total: videos.length, done: has.size, items });
});

/** 一次性补标：给已有字幕但元数据未标记的视频补上 subtitle（每部 1 次写）。?dry=1 只统计 */
subsRoutes.post("/internal/sync-flags", async (c) => {
  if (!(await verifyService(c.env, c.req.raw)))
    return failResponse("Forbidden", 403);
  const dry = c.req.query("dry") === "1";
  let cursor: string | undefined;
  const subs: { name: string; metadata?: any }[] = [];
  do {
    const r = await c.env.oh_file_url.list({
      prefix: SUB_PREFIX,
      limit: 1000,
      cursor,
    });
    subs.push(...r.keys);
    cursor = r.list_complete ? undefined : r.cursor;
  } while (cursor);
  let marked = 0,
    already = 0,
    missing = 0;
  for (const s of subs) {
    const key = s.name.slice(SUB_PREFIX.length);
    const item = await c.env.oh_file_url.getWithMetadata<FileMetadata>(key);
    if (!item?.metadata) {
      missing++;
      continue;
    }
    const m = s.metadata as SubMeta;
    if (
      item.metadata.subtitle?.count === m.count &&
      item.metadata.subtitle?.lang === m.lang
    ) {
      already++;
      continue;
    }
    if (!dry) await markVideo(c.env, key, item.value, item.metadata, m);
    marked++;
  }
  return c.json({ subs: subs.length, marked, already, missing, dry });
});
