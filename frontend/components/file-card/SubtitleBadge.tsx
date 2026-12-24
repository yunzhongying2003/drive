"use client";

import { Captions } from "lucide-react";
import { cn } from "@/lib/utils";
import { FileItem } from "@shared/types";

/** 视频已有 AI 字幕时显示的小标记 */
export function SubtitleBadge({
  file,
  forceDark = false,
}: {
  file: FileItem;
  forceDark?: boolean;
}) {
  const sub = file.metadata?.subtitle;
  if (!file.name.startsWith("video:") || !sub) return null;
  return (
    <span
      title={`已有字幕（${sub.count} 条）`}
      className={cn(
        "inline-flex items-center gap-1 px-1.5 py-1 text-xs rounded border",
        forceDark
          ? "bg-emerald-500/30 text-white border-emerald-400/50"
          : "bg-emerald-500/15 text-emerald-600 dark:text-emerald-300 border-emerald-500/40"
      )}
    >
      <Captions className="h-3 w-3" />
      字幕
    </span>
  );
}
