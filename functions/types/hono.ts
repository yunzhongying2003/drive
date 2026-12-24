import { FileMetadata } from "@shared/types";

export interface KVNamespace {
  get(key: string, options?: any): Promise<any>;
  put(key: string, value: any, options?: any): Promise<void>;
  delete(key: string): Promise<void>;
  list(options?: any): Promise<any>;
  getWithMetadata<T = unknown>(
    key: string
  ): Promise<{ value: any; metadata: T }>;
}

export interface R2Bucket {
  get(key: string): Promise<any>;
  put(key: string, value: any, options?: any): Promise<any>;
  delete(key: string): Promise<void>;
}

/** Cloudflare Workers AI binding（在 Pages Functions Bindings 面板中配置，变量名为 AI） */
export interface WorkersAI {
  run(model: string, inputs: Record<string, any>): Promise<any>;
}

export type Env = {
  oh_file_url: KVNamespace;
  oh_file_r2?: R2Bucket;
  JWT_SECRET?: string;
  PASSWORD?: string;
  API_TOKEN?: string;

  TG_CHAT_ID?: string;
  TG_BOT_TOKEN?: string;
  TG_WEBHOOK_SECRET?: string;

  /** FSB（TG-FileStreamBot）公网地址，如 https://xxx.instabox.sh；用于频道内 >20MB 文件的流式读取 */
  FSB_URL?: string;
  /** 与 FSB 的 STREAM_SECRET 相同，用于签名流式链接 */
  FSB_SECRET?: string;
  /** InstaBox 字幕服务地址（可选）；不配置时由 InstaBox 的 FSB_URL 推出（8080- → 8091-） */
  SUBS_URL?: string;
  /** Colab 批量生成字幕用的口令（Bearer），可选 */
  SUBS_BATCH_TOKEN?: string;

  /** Workers AI binding，可选；不配置时 AI 富化功能自动跳过 */
  AI?: WorkersAI;
};
