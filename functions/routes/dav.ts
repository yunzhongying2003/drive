import { Hono } from "hono";
import type { Env } from "../types/hono";
import type { FileMetadata } from "@shared/types";
import { hmacSha256Hex, safeEqual } from "@utils/sign";
import { failResponse } from "@utils/response";
import { FSB_TTL_SEC, LINK_TTL_SEC, playSecret, signPlay } from "./play";
import { getSub, requestSubtitle, SUB_PREFIX, subFileName, srtResponse, type SubMeta } from "./subs";

/**
 * 只读 WebDAV，供 OpenList（WebDav 驱动）等客户端挂载。
 *
 *   地址：https://<域名>/dav/
 *   认证：HTTP Basic，用户名任意，密码为 API_TOKEN（未配置时用 PASSWORD）
 *
 * 目录：/dav/图片/ /dav/音频/ /dav/视频/ /dav/文档/（回收站不展示）
 * 读取：GET/HEAD 一律 302——FSB 大文件跳 FSB 签名地址，其余跳 /play 签名链接。
 *       OpenList 关闭「Web 代理」时会把 302 地址直接交给浏览器/播放器，流量不经 OpenList 所在机器。
 * 额度：目录列表在 Cache API 缓存 DAV_LIST_TTL 秒，避免每次 PROPFIND 都消耗 KV list 额度。
 * 只读：写方法一律 405，不会产生任何 KV 写入。
 */
export const davRoutes = new Hono<{ Bindings: Env }>();

const DAV_LIST_TTL = 300;
const LIST_CACHE_ORIGIN = "https://otterhub-dav-cache.internal";

const FOLDERS: Record<string, string> = {
  图片: "img",
  音频: "audio",
  视频: "video",
  文档: "doc",
};

type Entry = {
  name: string;
  key: string;
  size: number;
  mtime: number;
  mime?: string;
};

function davPassword(env: Env): string {
  return env.API_TOKEN || env.PASSWORD || "";
}

function checkBasicAuth(env: Env, req: Request): boolean {
  const expected = davPassword(env);
  if (!expected) return false;
  const header = req.headers.get("Authorization") || "";
  const m = header.match(/^Basic\s+(.+)$/i);
  if (!m) return false;
  let decoded = "";
  try {
    decoded = new TextDecoder().decode(Uint8Array.from(atob(m[1]), (ch) => ch.charCodeAt(0)));
  } catch {
    return false;
  }
  const idx = decoded.indexOf(":");
  if (idx < 0) return false;
  return safeEqual(decoded.slice(idx + 1), expected);
}

function unauthorized(): Response {
  return new Response(JSON.stringify({ success: false, message: "Unauthorized" }), {
    status: 401,
    headers: {
      "Content-Type": "application/json",
      "WWW-Authenticate": 'Basic realm="OtterHub WebDAV", charset="UTF-8"',
    },
  });
}

function xmlEscape(s: string): string {
  return s.replace(/[<>&'"]/g, (ch) =>
    ({ "<": "&lt;", ">": "&gt;", "&": "&amp;", "'": "&apos;", '"': "&quot;" })[ch]!,
  );
}

function encodePath(parts: string[]): string {
  return "/dav/" + parts.map(encodeURIComponent).join("/");
}

/** 同目录重名时在扩展名前加 key 片段，保证名称唯一且稳定 */
function uniqueName(fileName: string, key: string, used: Set<string>): string {
  let name = (fileName || key).replace(/[\/\\]/g, "_");
  if (used.has(name)) {
    const dot = name.lastIndexOf(".");
    const tag = ` (${key.split(":").pop()!.replace(/\.[^.]*$/, "").slice(-8)})`;
    name = dot > 0 ? name.slice(0, dot) + tag + name.slice(dot) : name + tag;
  }
  used.add(name);
  return name;
}

function isComplete(meta: FileMetadata): boolean {
  const ci = meta.chunkInfo;
  if (!ci) return true;
  return (ci.uploadedIndices?.length ?? 0) >= ci.total;
}

async function listFolder(env: Env, type: string, ctx?: { waitUntil(p: Promise<any>): void }): Promise<Entry[]> {
  const cache = await caches.open("otterhub-dav");
  const cacheKey = new Request(`${LIST_CACHE_ORIGIN}/${type}`);
  const hit = await cache.match(cacheKey);
  if (hit) return (await hit.json()) as Entry[];

  const raw: { key: string; meta: FileMetadata }[] = [];
  let cursor: string | undefined;
  do {
    const res = await env.oh_file_url.list({ prefix: `${type}:`, limit: 1000, cursor });
    for (const k of res.keys as { name: string; metadata?: FileMetadata }[]) {
      if (k.metadata && isComplete(k.metadata)) raw.push({ key: k.name, meta: k.metadata });
    }
    cursor = res.list_complete ? undefined : res.cursor;
  } while (cursor);

  raw.sort((a, b) => (a.meta.uploadedAt || 0) - (b.meta.uploadedAt || 0));
  const used = new Set<string>();
  const entries: Entry[] = raw.map(({ key, meta }) => ({
    name: uniqueName(meta.fileName, key, used),
    key,
    size: meta.fileSize || 0,
    mtime: meta.uploadedAt || 0,
    mime: meta.tgStream?.mimeType,
  }));

  if (type === "video") {
    // 同名 .srt：AI 字幕存在 KV `sub:<视频 key>`，列在对应视频旁边，播放器按同名自动加载
    const subs = new Map<string, SubMeta>();
    let sc: string | undefined;
    do {
      const res = await env.oh_file_url.list({ prefix: SUB_PREFIX, limit: 1000, cursor: sc });
      for (const k of res.keys as { name: string; metadata?: SubMeta }[]) subs.set(k.name.slice(SUB_PREFIX.length), k.metadata || ({} as SubMeta));
      sc = res.list_complete ? undefined : res.cursor;
    } while (sc);
    for (const e of [...entries]) {
      const m = subs.get(e.key);
      if (!m) continue;
      entries.push({ name: uniqueName(subFileName(e.name), SUB_PREFIX + e.key, used), key: SUB_PREFIX + e.key, size: m.size || 0, mtime: m.createdAt || e.mtime, mime: "application/x-subrip" });
    }
  }

  const put = cache.put(
    cacheKey,
    new Response(JSON.stringify(entries), {
      headers: { "Content-Type": "application/json", "Cache-Control": `max-age=${DAV_LIST_TTL}` },
    }),
  );
  if (ctx) ctx.waitUntil(put);
  else await put;
  return entries;
}

function propResponse(href: string, opts: { dir: boolean; name: string; size?: number; mtime?: number; mime?: string }): string {
  const date = new Date(opts.mtime || 0).toUTCString();
  return [
    "<D:response>",
    `<D:href>${xmlEscape(href)}</D:href>`,
    "<D:propstat><D:prop>",
    `<D:displayname>${xmlEscape(opts.name)}</D:displayname>`,
    opts.dir
      ? "<D:resourcetype><D:collection/></D:resourcetype>"
      : `<D:resourcetype/><D:getcontentlength>${opts.size ?? 0}</D:getcontentlength>` +
        (opts.mime ? `<D:getcontenttype>${xmlEscape(opts.mime)}</D:getcontenttype>` : ""),
    `<D:getlastmodified>${date}</D:getlastmodified>`,
    "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>",
    "</D:response>",
  ].join("");
}

function multistatus(parts: string[]): Response {
  const body = `<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">${parts.join("")}</D:multistatus>`;
  return new Response(body, {
    status: 207,
    headers: { "Content-Type": 'application/xml; charset="utf-8"', "Cache-Control": "no-store" },
  });
}

function splitPath(pathname: string): string[] {
  return pathname
    .replace(/^\/dav\/?/, "")
    .split("/")
    .filter(Boolean)
    .map((p) => decodeURIComponent(p));
}

async function fileRedirect(env: Env, origin: string, entry: Entry, meta: FileMetadata | null): Promise<Response> {
  const stream = meta?.tgStream;
  if (stream && env.FSB_URL && env.FSB_SECRET) {
    const base = env.FSB_URL.replace(/\/+$/, "");
    const exp = Math.floor(Date.now() / 1000) + FSB_TTL_SEC;
    const sig = await hmacSha256Hex(env.FSB_SECRET, `${stream.messageId}:${exp}`);
    return new Response(null, {
      status: 302,
      headers: { Location: `${base}/stream/${stream.messageId}?exp=${exp}&sig=${sig}`, "Cache-Control": "no-store" },
    });
  }
  if (!playSecret(env)) return failResponse("JWT_SECRET / PASSWORD 未配置", 500);
  const exp = Math.floor(Date.now() / 1000) + LINK_TTL_SEC;
  const sig = await signPlay(env, entry.key, exp);
  const url = `${origin}/play/${encodeURIComponent(entry.key)}/${exp}/${sig}/${encodeURIComponent(entry.name)}`;
  return new Response(null, { status: 302, headers: { Location: url, "Cache-Control": "no-store" } });
}

davRoutes.all("*", async (c) => {
  const req = c.req.raw;
  const method = req.method.toUpperCase();

  if (method === "OPTIONS") {
    return new Response(null, {
      status: 200,
      headers: { DAV: "1", Allow: "OPTIONS, PROPFIND, GET, HEAD", "MS-Author-Via": "DAV" },
    });
  }
  if (!checkBasicAuth(c.env, req)) return unauthorized();

  const url = new URL(req.url);
  const parts = splitPath(url.pathname);
  const ctx = (() => {
    try {
      return c.executionCtx;
    } catch {
      return undefined;
    }
  })();

  if (method === "PROPFIND") {
    const depth = req.headers.get("Depth") ?? "1";
    const deep = depth !== "0";

    if (parts.length === 0) {
      const out = [propResponse("/dav/", { dir: true, name: "OtterHub" })];
      if (deep) for (const name of Object.keys(FOLDERS)) out.push(propResponse(encodePath([name]) + "/", { dir: true, name }));
      return multistatus(out);
    }

    const type = FOLDERS[parts[0]];
    if (!type) return failResponse("Not found", 404);

    if (parts.length === 1) {
      const out = [propResponse(encodePath([parts[0]]) + "/", { dir: true, name: parts[0] })];
      if (deep) {
        const entries = await listFolder(c.env, type, ctx);
        for (const e of entries) {
          out.push(propResponse(encodePath([parts[0], e.name]), { dir: false, name: e.name, size: e.size, mtime: e.mtime, mime: e.mime }));
        }
      }
      return multistatus(out);
    }

    if (parts.length === 2) {
      const entry = (await listFolder(c.env, type, ctx)).find((e) => e.name === parts[1]);
      if (!entry) return failResponse("Not found", 404);
      return multistatus([
        propResponse(encodePath(parts), { dir: false, name: entry.name, size: entry.size, mtime: entry.mtime, mime: entry.mime }),
      ]);
    }
    return failResponse("Not found", 404);
  }

  if (method === "GET" || method === "HEAD") {
    if (parts.length < 2) {
      return new Response("OtterHub WebDAV（只读）", { headers: { "Content-Type": "text/plain; charset=utf-8" } });
    }
    const type = FOLDERS[parts[0]];
    if (!type || parts.length !== 2) return failResponse("Not found", 404);
    const entry = (await listFolder(c.env, type, ctx)).find((e) => e.name === parts[1]);
    if (!entry) return failResponse("Not found", 404);
    if (entry.key.startsWith(SUB_PREFIX)) {
      const sub = await getSub(c.env, entry.key.slice(SUB_PREFIX.length));
      if (!sub) return failResponse("Not found", 404);
      return srtResponse(sub.value, method);
    }
    const item = await c.env.oh_file_url.getWithMetadata<FileMetadata>(entry.key);
    if (!item?.metadata) return failResponse("Not found", 404);
    // 开播即生成：视频还没有字幕时，后台请 InstaBox 排队（HEAD 不触发）
    if (method === "GET" && type === "video" && item.metadata.tgStream) {
      const job = requestSubtitle(c.env, entry.key, item.metadata).catch(() => null);
      if (ctx) ctx.waitUntil(job);
    }
    return fileRedirect(c.env, url.origin, entry, item.metadata);
  }

  return new Response(JSON.stringify({ success: false, message: "只读 WebDAV，不支持该操作" }), {
    status: 405,
    headers: { "Content-Type": "application/json", Allow: "OPTIONS, PROPFIND, GET, HEAD" },
  });
});
