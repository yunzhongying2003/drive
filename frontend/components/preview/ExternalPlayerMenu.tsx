"use client";

import { useEffect, useMemo, useState } from "react";
import { ExternalLink, Loader2 } from "lucide-react";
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
import { getPlayLink, type PlayLink } from "@/lib/api";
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

  const handleSelect = async (id: string, build: (u: string, t: string) => string | null) => {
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
    const target = build(link.url, title);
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
          {loading ? <Loader2 className="h-5 w-5 animate-spin" /> : <ExternalLink className="h-5 w-5" />}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="z-[60] min-w-48">
        <DropdownMenuLabel>用外部播放器打开</DropdownMenuLabel>
        <DropdownMenuSeparator />
        {options.map((o) => (
          <DropdownMenuItem
            key={o.id}
            disabled={!link}
            onSelect={() => handleSelect(o.id, o.build)}
          >
            {o.label}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
