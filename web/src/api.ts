export type Condition = {
  field: "text" | "sender_id" | "attachment.extension";
  operator: "equals" | "contains";
  value: string | number;
};

export type Step =
  | { type: "telegram.send"; chat_id: number; text: string }
  | { type: "telegram.reply"; text: string }
  | { type: "telegram.forward"; chat_id: number };

export type Trigger =
  | { type: "telegram.message.received"; chat_id: number | null }
  | { type: "schedule.daily"; time: string; timezone: string }
  | { type: "manual" };

export type WorkflowSpec = {
  schema_version: 1;
  trigger: Trigger;
  conditions: Condition[];
  steps: Step[];
};

export type Workflow = {
  id: string;
  name: string;
  draft: WorkflowSpec;
  published_version: number | null;
  published_trigger?: string | null;
  next_run_at?: string | null;
  enabled: boolean;
};

export type WorkflowWrite = { name: string; spec: WorkflowSpec };

export type Chat = { id: number; title: string };

export type MessageEvent = {
  account_id: number;
  chat_id: number;
  message_id: number;
  sender_id: number | null;
  text: string;
  attachment_extension: string | null;
};

export type Run = {
  id: number;
  version: number;
  status: string;
  reason: string | null;
  step: number | null;
  attempts: number;
  created_at: string;
  source?: "telegram" | "schedule" | "manual";
  scheduled_for?: string | null;
};

export type PreviewResult = { matched: boolean; reason: string | null; steps: Step[] };

const RUN_ERRORS: Record<string, string> = {
  "Connect a Telegram account before queuing a run": "Сначала привяжите аккаунт Telegram к этой установке.",
  "Publish or enable the workflow before running it": "Опубликуйте сценарий или снимите его с паузы перед запуском.",
  "This workflow needs an incoming Telegram message": "Опубликованная версия запускается только входящим сообщением.",
};

function errorDetail(body: unknown): string {
  if (typeof body !== "object" || body === null) return "";
  const detail = "detail" in body ? body.detail : "error" in body ? body.error : null;
  if (typeof detail === "string") return Object.hasOwn(RUN_ERRORS, detail) ? RUN_ERRORS[detail] : detail;
  if (!Array.isArray(detail)) return "";
  return detail.map(({ loc, msg }) => {
    const field = Array.isArray(loc) ? loc.filter((part) => part !== "body").join(".") : "";
    return field ? `${field}: ${msg}` : String(msg);
  }).join("\n");
}

export function createApi(token: string) {
  async function request<T>(path: string, method = "GET", data?: unknown, signal?: AbortSignal): Promise<T> {
    let response: Response;
    try {
      response = await fetch(path, {
        method,
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/json",
          ...(data === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: data === undefined ? undefined : JSON.stringify(data),
        credentials: "omit",
        redirect: "error",
        cache: "no-store",
        signal,
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new Error("Не удалось связаться с локальным сервером. Проверьте, что он запущен.");
    }

    if (response.status === 401 || response.status === 403) {
      throw new Error("Доступ отклонён. Войдите с текущим токеном из файла panel-token.txt.");
    }

    const body: unknown = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = errorDetail(body);
      throw new Error(detail || `Сервер отклонил запрос (HTTP ${response.status}).`);
    }
    if (body === null) throw new Error("Сервер вернул неожиданный ответ.");
    return body as T;
  }

  const workflows = "/api/workflows";
  const workflow = (id: string) => `${workflows}/${encodeURIComponent(id)}`;

  return {
    list: (signal?: AbortSignal) => request<Workflow[]>(workflows, "GET", undefined, signal),
    status: (signal: AbortSignal) =>
      request<{ telegram_online: boolean }>("/api/status", "GET", undefined, signal),
    chats: (signal: AbortSignal) => request<Chat[]>("/api/chats", "GET", undefined, signal),
    save: (id: string | undefined, draft: WorkflowWrite) =>
      request<Workflow>(id === undefined ? workflows : workflow(id), id === undefined ? "POST" : "PUT", draft),
    publish: (id: string) => request<Workflow>(`${workflow(id)}/publish`, "POST"),
    pause: (id: string) => request<Workflow>(`${workflow(id)}/pause`, "POST"),
    run: (id: string) => request<Run>(`${workflow(id)}/run`, "POST"),
    runs: (id: string, signal: AbortSignal) =>
      request<Run[]>(`${workflow(id)}/runs`, "GET", undefined, signal),
    preview: (spec: WorkflowSpec, signal: AbortSignal, event?: MessageEvent) =>
      request<PreviewResult>("/api/preview", "POST", event === undefined ? { spec } : { spec, event }, signal),
    previewMessage: (spec: WorkflowSpec, chat_id: number, message_id: number, signal: AbortSignal) =>
      request<PreviewResult>("/api/preview-message", "POST", { spec, chat_id, message_id }, signal),
  };
}

export type Api = ReturnType<typeof createApi>;
