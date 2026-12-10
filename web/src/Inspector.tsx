import { useEffect, useRef, useState, type FormEvent } from "react";
import type { Api, PreviewResult, Run } from "./api";
import {
  ACTION_TYPES, LOCAL_TIMEZONE, checkLength, describeReason, readId, readOptionalId, writeSpec, type Draft,
} from "./draft";
import { CHAT_SUGGESTIONS, Field } from "./EditorFields";

type TestFields = {
  source: "sample" | "telegram";
  chatId: string;
  messageId: string;
  senderId: string;
  text: string;
  extension: string;
};

const EMPTY_EVENT: TestFields = {
  source: "sample",
  chatId: "",
  messageId: "",
  senderId: "",
  text: "",
  extension: "",
};

type PreviewState = {
  draft: Draft;
  fields: TestFields;
} & (
  | { status: "loading" }
  | { status: "ready"; result: PreviewResult; chatId: number | null }
  | { status: "error"; message: string }
);

export function Preview({ api, draft }: { api: Api; draft: Draft }) {
  const [fields, setFields] = useState(EMPTY_EVENT);
  const [state, setState] = useState<PreviewState>();
  const pending = useRef<AbortController | null>(null);
  const current = state?.draft === draft && state.fields === fields ? state : undefined;
  const messageTrigger = draft.triggerType === "telegram.message.received";

  useEffect(() => () => pending.current?.abort(), []);

  function bind(key: Exclude<keyof TestFields, "source">) {
    return {
      value: fields[key],
      onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
        setFields({ ...fields, [key]: event.target.value }),
    };
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    pending.current?.abort();
    const request = new AbortController();
    pending.current = request;
    try {
      const spec = writeSpec(draft);
      setState({ draft, fields, status: "loading" });
      const chatId = spec.trigger.type === "telegram.message.received" ? readId(fields.chatId, "ID чата события") : null;
      let result: PreviewResult;
      if (chatId === null) {
        result = await api.preview(spec, request.signal);
      } else if (fields.source === "telegram") {
        result = await api.previewMessage(spec, chatId, readId(fields.messageId, "ID сообщения", true), request.signal);
      } else {
        result = await api.preview(spec, request.signal, {
          account_id: 1,
          chat_id: chatId,
          message_id: 1,
          sender_id: readOptionalId(fields.senderId, "ID отправителя"),
          text: checkLength(fields.text, "Текст события", 16384),
          attachment_extension: checkLength(fields.extension.trim(), "Расширение вложения", 255) || null,
        });
      }
      if (!request.signal.aborted) setState({ draft, fields, status: "ready", result, chatId });
    } catch (error) {
      if (!request.signal.aborted) {
        setState({ draft, fields, status: "error", message: (error as Error).message });
      }
    }
  }

  const controls = (
    <>
      <form onSubmit={submit} className="preview-form" autoComplete="off">
        {messageTrigger && <>
          <Field label="Источник сообщения">
            <select value={fields.source} onChange={(event) =>
              setFields({ ...fields, source: event.target.value === "telegram" ? "telegram" : "sample" })}>
              <option value="sample">Тестовое сообщение</option>
              <option value="telegram">Сообщение из Telegram</option>
            </select>
          </Field>
          <div className="event-ids">
            <Field label="ID чата события"><input required list={CHAT_SUGGESTIONS} {...bind("chatId")} /></Field>
            {fields.source === "telegram"
              ? <Field label="ID сообщения" hint="Число в конце ссылки на входящее сообщение.">
                <input required {...bind("messageId")} />
              </Field>
              : <Field label="ID отправителя"><input {...bind("senderId")} /></Field>}
          </div>
          {fields.source === "sample" && <>
            <Field label="Текст события"><textarea rows={3} {...bind("text")} /></Field>
            <Field label="Расширение вложения" hint="Без точки, например pdf."><input {...bind("extension")} /></Field>
          </>}
        </>}
        <button type="submit" className="button secondary" disabled={current?.status === "loading"}>
          {current?.status === "loading" ? "Проверка…" : "Проверить черновик"}
        </button>
      </form>
      {current?.status === "error" && <p className="notice error" role="alert">{current.message}</p>}
      <div aria-live="polite">
        {current?.status === "loading" && <p className="muted">Выполняется пробный запуск…</p>}
        {current?.status === "ready" && (
          <div className="preview-result">
            <strong>{current.result.matched ? "Сценарий сработал бы" : "Сценарий не сработал бы"}</strong>
            {current.result.reason && <p>{describeReason(current.result.reason)}</p>}
            {current.result.steps.length > 0 && (
              <ol className="planned-steps">
                {current.result.steps.map((step, index) => (
                  <li key={index}>
                    <strong>{ACTION_TYPES[step.type]}</strong>
                    <small>Чат: {"chat_id" in step ? step.chat_id : current.chatId}</small>
                    {"text" in step && <p className="message-text">{step.text}</p>}
                  </li>
                ))}
              </ol>
            )}
          </div>
        )}
      </div>
    </>
  );

  return (
    <section className="card inspector-card" aria-labelledby="preview-title">
      <div className="panel-title">
        <h2 id="preview-title">Пробный запуск</h2>
        <span className="chip">Без отправки</span>
      </div>
      <p className="muted">
        {messageTrigger
          ? "Проверьте черновик на тестовом или реальном сообщении. В Telegram ничего не отправится."
          : "Посмотрите, какие действия выполнит текущий черновик. В Telegram ничего не отправится."}
      </p>
      {messageTrigger ? (
        <details className="preview-details">
          <summary>Сообщение для проверки</summary>
          {controls}
        </details>
      ) : controls}
    </section>
  );
}

const RUN_LABELS: Record<string, string> = {
  succeeded: "Выполнен",
  skipped: "Пропущен",
  failed: "Ошибка",
  queued: "В очереди",
  sending: "Выполняется",
  cancelled: "Отменён",
  uncertain: "Требует проверки",
};

const SOURCE_LABELS: Record<NonNullable<Run["source"]>, string> = {
  telegram: "Входящее сообщение",
  schedule: "По расписанию",
  manual: "Вручную",
};

const dateFormat = new Intl.DateTimeFormat("ru", {
  dateStyle: "medium", timeStyle: "short", timeZone: LOCAL_TIMEZONE,
});

export function formatRunDate(value: string) {
  // SQLite emits a UTC timestamp without an offset. ISO timestamps already carry one.
  const normalized = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(value)
    ? `${value.replace(" ", "T")}Z`
    : value;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? value : dateFormat.format(date);
}

export function Journal({ api, workflowId, queuedRun }: { api: Api; workflowId?: string; queuedRun?: Run }) {
  const [runs, setRuns] = useState<Run[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(Boolean(workflowId));
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    if (workflowId === undefined) return;
    const request = new AbortController();
    setError("");
    setLoading(true);
    if (queuedRun !== undefined) {
      setRuns((current) => current.some(({ id }) => id === queuedRun.id) ? current : [queuedRun, ...current]);
    }
    api.runs(workflowId, request.signal).then(
      (data) => {
        if (request.signal.aborted) return;
        setRuns(data);
        setLoading(false);
      },
      (error: Error) => {
        if (request.signal.aborted) return;
        setError(error.message);
        setLoading(false);
      },
    );
    return () => request.abort();
  }, [api, workflowId, revision, queuedRun]);

  return (
    <section className="card inspector-card" aria-labelledby="journal-title">
      <div className="panel-title">
        <h2 id="journal-title">Журнал запусков</h2>
        {workflowId !== undefined && (
          <button type="button" className="button subtle" disabled={loading} onClick={() => {
            setError("");
            setLoading(true);
            setRevision(revision + 1);
          }}>Обновить</button>
        )}
      </div>
      {workflowId === undefined && <p className="muted">Журнал будет доступен после сохранения сценария.</p>}
      <div role="status">
        {loading && <p className="muted">Загрузка журнала…</p>}
        {!loading && !error && workflowId !== undefined && runs.length === 0 && (
          <p className="muted">Запусков пока нет.</p>
        )}
      </div>
      {error && <p className="notice error" role="alert">{error}</p>}
      {runs.length > 0 && (
        <ul className="run-list" aria-label="Последние запуски">
          {runs.map((run) => (
            <li key={run.id}>
              <div className="run-title">
                <strong>{Object.hasOwn(RUN_LABELS, run.status) ? RUN_LABELS[run.status] : run.status}</strong>
                <time dateTime={run.created_at}>{formatRunDate(run.created_at)}</time>
              </div>
              <small>Запуск №{run.id} · Версия {run.version}</small>
              {run.source && <small>Источник: {SOURCE_LABELS[run.source]}</small>}
              {run.scheduled_for && (
                <small>Запланирован на: <time dateTime={run.scheduled_for}>{formatRunDate(run.scheduled_for)}</time></small>
              )}
              {run.step != null && <small>Шаг {run.step} · Попыток: {run.attempts}</small>}
              {run.reason && <p>{describeReason(run.reason)}</p>}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
