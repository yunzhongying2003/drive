"use client";

import { useEffect, useMemo, useState } from "react";
import { Captions, ExternalLink, Loader2 } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  generateSub,
  getPlayLink,
  getSubStatus,
  type PlayLink,
  type SubStatus,
} from "@/lib/api";
import {
  detectPlatform,
  downloadM3u,
  isLinkExpiring,
  openExternal,
  playerOptions,
  PLAYER_COPY,
  PLAYER_M3U,
} from "@/lib/external-player";

type Props = {
  fileKey: string;
  title: string;
  /** 唤起外部播放器前回调（如暂停网页内播放） */
  onLaunch?: () => void;
};

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // 非 HTTPS 或权限不足时的兜底
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
}

const JOB_TEXT: Record<string, string> = {
  queued: "排队中",
  extracting: "抽取音轨",
  recognizing: "识别中",
  translating: "翻译中",
  failed: "失败",
};

function subLabel(st: SubStatus | null): string {
  if (!st) return "字幕：查询中…";
  if (st.has) return `字幕：已生成（${st.meta?.count ?? 0} 句）`;
  const j = st.job;
  if (j && JOB_TEXT[j.state])
    return `字幕：${JOB_TEXT[j.state]}${j.progress ? ` ${j.progress}%` : ""}`;
  return "字幕：无";
}

export function ExternalPlayerMenu({ fileKey, title, onLaunch }: Props) {
  const platform = useMemo(() => detectPlatform(), []);
  const options = useMemo(() => playerOptions(platform), [platform]);
  // 按文件 key 记录结果，切换视频时自然失效，无需在 effect 里同步重置
  const [state, setState] = useState<{ key: string; link: PlayLink | null }>({
    key: "",
    link: null,
  });
  const link = state.key === fileKey ? state.link : null;
  const loading = state.key !== fileKey;

  const isVideo = fileKey.startsWith("video:");
  const [sub, setSub] = useState<{ key: string; st: SubStatus | null }>({
    key: "",
    st: null,
  });
  const subSt = sub.key === fileKey ? sub.st : null;

  // 字幕状态：生成中每 15 秒刷新一次，完成后重新取播放链接以拿到字幕地址
  useEffect(() => {
    if (!isVideo) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const st = await getSubStatus(fileKey);
        if (cancelled) return;
        setSub({ key: fileKey, st });
        const running =
          !st.has &&
          st.job &&
          !["none", "done", "failed"].includes(st.job.state);
        if (running) timer = setTimeout(poll, 15_000);
        else if (st.has && !link?.subUrl) {
          getPlayLink(fileKey)
            .then((l) => !cancelled && setState({ key: fileKey, link: l }))
            .catch(() => {});
        }
      } catch {
        /* 忽略：字幕状态不影响播放 */
      }
    };
    timer = setTimeout(poll, 1500);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fileKey, isVideo]);

  const handleGenerate = async (force: boolean) => {
    try {
      const r = await generateSub(fileKey, force);
      toast[r.queued ? "success" : "message"](
        r.queued
          ? "已开始生成字幕，几分钟后重新打开即可外挂"
          : r.reason || "未排队"
      );
      setSub({ key: fileKey, st: await getSubStatus(fileKey) });
    } catch (e: any) {
      toast.error(`生成字幕失败：${e.message || e}`);
    }
  };

  // 打开视频时预取链接：手机浏览器要求唤起 App 发生在点击的同步过程中
  useEffect(() => {
    let cancelled = false;
    getPlayLink(fileKey)
      .then((l) => {
        if (!cancelled) setState({ key: fileKey, link: l });
      })
      .catch((e) => {
        if (cancelled) return;
        setState({ key: fileKey, link: null });
        toast.error(`获取播放链接失败：${e.message || e}`);
      });
    return () => {
      cancelled = true;
    };
  }, [fileKey]);

  const handleSelect = async (
    id: string,
    build: (u: string, t: string, s?: string) => string | null
  ) => {
    if (!link || isLinkExpiring(link.expiresAt)) {
      toast.error("播放链接未就绪或已过期，请重新打开视频");
      return;
    }
    if (id === PLAYER_COPY) {
      await copyText(link.url);
      toast.success("已复制，12 小时内有效。链接免登录，请勿外传");
      return;
    }
    onLaunch?.();
    if (id === PLAYER_M3U) {
      downloadM3u(link.url, title);
      return;
    }
    const target = build(link.url, title, link.subUrl);
    if (target) openExternal(target);
  };

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          className="text-white hover:bg-white/20"
          title="用外部播放器打开"
        >
          {loading ? (
            <Loader2 className="h-5 w-5 animate-spin" />
          ) : (
            <ExternalLink className="h-5 w-5" />
          )}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="z-[60] min-w-48">
        <DropdownMenuLabel>用外部播放器打开</DropdownMenuLabel>
        <DropdownMenuSeparator />
        {options
          .filter((o) => !o.subOnly || link?.subUrl)
          .map((o) => (
            <DropdownMenuItem
              key={o.id}
              disabled={!link}
              onSelect={() => handleSelect(o.id, o.build)}
            >
              {o.label}
            </DropdownMenuItem>
          ))}
        {isVideo && (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuLabel className="flex items-center gap-1 text-xs font-normal text-muted-foreground">
              <Captions className="h-3.5 w-3.5" />
              {subLabel(subSt)}
            </DropdownMenuLabel>
            {link?.subUrl && (
              <DropdownMenuItem
                onSelect={async () => {
                  await copyText(link.subUrl!);
                  toast.success("已复制字幕链接，12 小时内有效");
                }}
              >
                复制字幕链接
              </DropdownMenuItem>
            )}
            {subSt &&
              !subSt.has &&
              !(
                subSt.job &&
                JOB_TEXT[subSt.job.state] &&
                subSt.job.state !== "failed"
              ) && (
                <DropdownMenuItem onSelect={() => handleGenerate(false)}>
                  生成字幕
                </DropdownMenuItem>
              )}
            {subSt?.has && (
              <DropdownMenuItem onSelect={() => handleGenerate(true)}>
                重新生成字幕
              </DropdownMenuItem>
            )}
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
