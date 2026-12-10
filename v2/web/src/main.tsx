import { useEffect, useRef, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { createApi, type Api, type Chat, type Run, type Trigger, type Workflow } from "./api";
import { LOCAL_TIMEZONE, TRIGGER_TYPES, readDraft, writeSpec, type Draft } from "./draft";
import { CHAT_SUGGESTIONS, EditorFields, Field } from "./EditorFields";
import { Journal, Preview, formatRunDate } from "./Inspector";
import "./style.css";

type Session = { api: Api; workflows: Workflow[] };
type Operation = "save" | "publish" | "pause" | "run";

function Brand() {
  return (
    <div className="brand">
      <svg width="26" height="26" aria-hidden="true" viewBox="0 0 32 32" fill="none">
        <path d="M25 14a9.5 9.5 0 1 0-3.3 9.6M25 14v-5m0 5h-5" stroke="currentColor" strokeWidth="2.4"
          strokeLinecap="round" strokeLinejoin="round" />
      </svg>
      <span>Uroboros <span className="brand-version">2</span></span>
    </div>
  );
}

function Login({ onLogin }: { onLogin: (session: Session) => void }) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const tokenInput = useRef<HTMLInputElement>(null);

  useEffect(() => tokenInput.current?.focus(), []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const token = tokenInput.current?.value.trim();
    if (!token) {
      setError("Вставьте токен доступа.");
      tokenInput.current?.focus();
      return;
    }

    setError("");
    setLoading(true);
    try {
      const api = createApi(token);
      const workflows = await api.list();
      onLogin({ api, workflows });
    } catch (error) {
      setError((error as Error).message);
    } finally {
      if (tokenInput.current) {
        tokenInput.current.value = "";
        tokenInput.current.focus();
      }
      setLoading(false);
    }
  }

  return (
    <main className="login">
      <div className="card login-card">
        <Brand />
        <h1>Сценарии Telegram</h1>
        <p className="muted" id="token-help">
          Вставьте токен из файла <code>panel-token.txt</code>. Путь к файлу указан в выводе сервера в терминале.
        </p>
        <form onSubmit={submit} autoComplete="off">
          <Field label="Токен доступа">
            <input ref={tokenInput} type="password" autoComplete="off" autoCapitalize="off" spellCheck={false}
              required readOnly={loading} aria-describedby="token-help" />
          </Field>
          <button type="submit" className="button primary" disabled={loading}>
            {loading ? "Подключение…" : "Войти в панель"}
          </button>
          {error && <p className="notice error" role="alert">{error}</p>}
        </form>
      </div>
    </main>
  );
}

function WorkflowStatus({ workflow }: { workflow?: Workflow }) {
  if (!workflow || workflow.published_version === null) return <span className="chip">Черновик</span>;
  return (
    <span className={`chip ${workflow.enabled ? "active-chip" : "paused-chip"}`}>
      {workflow.enabled ? "Активен" : "На паузе"} · v{workflow.published_version}
    </span>
  );
}

function Workspace({ session, onLogout }: { session: Session; onLogout: () => void }) {
  const { api } = session;
  const [workflows, setWorkflows] = useState(session.workflows);
  const [selectedId, setSelectedId] = useState<string | undefined>(workflows[0]?.id);
  const [draft, setDraft] = useState(() => readDraft(workflows[0]));
  const [savedDraft, setSavedDraft] = useState(draft);
  const [editorKey, setEditorKey] = useState(0);
  const [operation, setOperation] = useState<Operation>();
  const pendingOperation = useRef(false);
  const [queuedRun, setQueuedRun] = useState<Run>();
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [chats, setChats] = useState<Chat[]>([]);
  const [chatError, setChatError] = useState("");
  const [telegramOnline, setTelegramOnline] = useState<boolean>();
  const editorHeading = useRef<HTMLHeadingElement>(null);
  const workflow = workflows.find(({ id }) => id === selectedId);
  const publishedTrigger = workflow?.published_trigger;
  const activeSchedule = workflow?.enabled && publishedTrigger === "schedule.daily";
  const hasActiveSchedules = workflows.some((item) => item.enabled && item.published_trigger === "schedule.daily");
  const canRun = workflow?.enabled && workflow.published_version !== null
    && (publishedTrigger === "schedule.daily" || publishedTrigger === "manual");
  const dirty = draft !== savedDraft;

  useEffect(() => {
    editorHeading.current?.focus();
  }, [editorKey]);

  useEffect(() => {
    const request = new AbortController();
    let wasOnline = false;
    let timer: number | undefined;
    async function refreshTelegram() {
      try {
        const status = await api.status(request.signal);
        if (request.signal.aborted) return;
        setTelegramOnline(status.telegram_online);
        if (status.telegram_online && !wasOnline) {
          const currentChats = await api.chats(request.signal);
          if (request.signal.aborted) return;
          setChats(currentChats);
        }
        wasOnline = status.telegram_online;
        setChatError("");
      } catch {
        if (!request.signal.aborted) {
          setTelegramOnline(undefined);
          wasOnline = false;
          setChatError("Не удалось обновить статус Telegram или список чатов.");
        }
      }
    }

    async function refreshSchedules() {
      if (!hasActiveSchedules) return;
      try {
        const latest = new Map((await api.list(request.signal)).map((item) => [item.id, item]));
        if (request.signal.aborted) return;
        setWorkflows((current) => current.map((item) => {
          if (!item.enabled || item.published_trigger !== "schedule.daily") return item;
          const updated = latest.get(item.id);
          if (!updated?.enabled || updated.published_version !== item.published_version
            || updated.next_run_at === item.next_run_at) return item;
          return { ...item, next_run_at: updated.next_run_at };
        }));
      } catch {
        // Keep the last known time during a temporary connection failure.
      }
    }

    async function refresh() {
      await Promise.all([refreshTelegram(), refreshSchedules()]);
      if (!request.signal.aborted) timer = window.setTimeout(() => void refresh(), 15000);
    }

    void refresh();
    return () => {
      request.abort();
      window.clearTimeout(timer);
    };
  }, [api, hasActiveSchedules]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  function canLeave() {
    return !pendingOperation.current
      && (!dirty || window.confirm("В черновике есть несохранённые изменения. Продолжить без сохранения?"));
  }

  function open(next?: Workflow) {
    if (next?.id === selectedId || !canLeave()) return;
    const nextDraft = readDraft(next);
    setSelectedId(next?.id);
    setDraft(nextDraft);
    setSavedDraft(nextDraft);
    setEditorKey((key) => key + 1);
    setError("");
    setFeedback("");
    setQueuedRun(undefined);
  }

  function updateWorkflow(updated: Workflow) {
    setWorkflows((current) => current.some(({ id }) => id === updated.id)
      ? current.map((item) => item.id === updated.id ? updated : item)
      : [...current, updated]);
    setSelectedId(updated.id);
  }

  async function mutate(next: Operation) {
    if (pendingOperation.current) return;
    if (next === "run" && (!canRun || selectedId === undefined)) return;
    pendingOperation.current = true;
    setOperation(next);
    setError("");
    setFeedback("");
    let id = selectedId;
    let savedBeforePublishing = false;
    try {
      if (next === "save" || (next === "publish" && (dirty || id === undefined))) {
        const name = draft.name.trim();
        if (!name) throw new Error("Введите название сценария.");
        const saved = await api.save(id, { name, spec: writeSpec(draft) });
        updateWorkflow(saved);
        id = saved.id;
        const normalized = name === draft.name ? draft : { ...draft, name };
        setDraft(normalized);
        setSavedDraft(normalized);
        savedBeforePublishing = next === "publish";
      }

      if (next === "publish" && id !== undefined) {
        const published = await api.publish(id);
        updateWorkflow(published);
        setFeedback(`Версия ${published.published_version} опубликована. Сценарий активен.`);
      } else if (next === "pause" && id !== undefined) {
        updateWorkflow(await api.pause(id));
        setFeedback("Сценарий поставлен на паузу.");
      } else if (next === "run" && id !== undefined) {
        const run = await api.run(id);
        setQueuedRun(run);
        setFeedback(`Запуск №${run.id} версии ${run.version} добавлен в очередь.`);
      } else {
        setFeedback("Черновик сохранён.");
      }
    } catch (error) {
      const prefix = savedBeforePublishing ? "Черновик сохранён, но публикация не удалась. " : "";
      setError(prefix + (error as Error).message);
    } finally {
      pendingOperation.current = false;
      setOperation(undefined);
    }
  }

  function submitEditor(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const { submitter } = event.nativeEvent as SubmitEvent;
    void mutate(submitter === document.getElementById("publish-workflow") ? "publish" : "save");
  }

  return (
    <>
      <a className="skip-link" href="#editor">К редактору сценария</a>
      <header className="app-header">
        <div className="header-inner">
          <Brand />
          <div className="button-row">
            <span className="local-label">
              {telegramOnline === undefined ? "Локальная панель"
                : telegramOnline ? "Telegram подключён" : "Telegram не подключён"}
            </span>
            <button type="button" className="button subtle" disabled={Boolean(operation)}
              onClick={() => { if (canLeave()) onLogout(); }}>Выйти</button>
          </div>
        </div>
      </header>

      <div className="workspace">
        <nav className="workflow-nav" aria-labelledby="workflow-list">
          <div className="panel-title">
            <h2 id="workflow-list">Сценарии</h2>
          </div>
          <button type="button" className="button secondary new-button"
            disabled={Boolean(operation) || selectedId === undefined} onClick={() => open()}>
            <span aria-hidden="true">+</span> Новый сценарий
          </button>
          <ul className="workflow-list">
            {selectedId === undefined && (
              <li className="workflow-item current-item"><strong aria-current="true">Новый сценарий</strong><WorkflowStatus /></li>
            )}
            {workflows.map((item) => (
              <li key={item.id}>
                <button type="button" className="workflow-item" aria-current={item.id === selectedId ? "true" : undefined}
                  disabled={Boolean(operation)} onClick={() => open(item)}>
                  <strong>{item.name || "Без названия"}</strong>
                  <WorkflowStatus workflow={item} />
                </button>
              </li>
            ))}
          </ul>
        </nav>

        <main className="main" aria-labelledby="editor">
          <div className="editor-header">
            <div className="editor-title">
              <div className="editor-status">
                <WorkflowStatus workflow={workflow} />
                {dirty && <span className="unsaved">Есть несохранённые изменения</span>}
              </div>
              <h1 id="editor" tabIndex={-1} ref={editorHeading}>
                {workflow ? workflow.name || "Без названия" : "Новый сценарий"}
              </h1>
              <p className="muted">
                {workflow?.enabled
                  ? `Опубликована версия ${workflow.published_version}. Правки вступят в силу после публикации.`
                  : "Настройте, когда сценарий должен срабатывать и что он будет делать."}
              </p>
              {publishedTrigger && Object.hasOwn(TRIGGER_TYPES, publishedTrigger) && (
                <p className="muted">Опубликованный триггер: {TRIGGER_TYPES[publishedTrigger as Trigger["type"]]}</p>
              )}
              {activeSchedule && (
                <p className="muted">
                  Следующий запуск: {workflow?.next_run_at
                    ? <><time dateTime={workflow.next_run_at}>{formatRunDate(workflow.next_run_at)}</time> ({LOCAL_TIMEZONE})</>
                    : "пока не запланирован"}
                </p>
              )}
            </div>
            <div className="button-row editor-buttons">
              {canRun && (
                <button type="button" className="button secondary" disabled={Boolean(operation)}
                  onClick={(event) => {
                    if (event.detail <= 1) void mutate("run");
                  }}>{operation === "run" ? "Добавление в очередь…" : "Запустить сейчас"}</button>
              )}
              {workflow?.enabled && (
                <button type="button" className="button subtle" disabled={Boolean(operation)}
                  onClick={() => void mutate("pause")}>{operation === "pause" ? "Пауза…" : "Поставить на паузу"}</button>
              )}
              <button type="submit" form="workflow-editor" className="button secondary" disabled={Boolean(operation)}>
                {operation === "save" ? "Сохранение…" : "Сохранить черновик"}
              </button>
              <button type="submit" form="workflow-editor" className="button primary" id="publish-workflow"
                disabled={Boolean(operation)}>{operation === "publish"
                  ? "Публикация…"
                  : dirty || !workflow ? "Сохранить и опубликовать" : "Опубликовать"}</button>
            </div>
          </div>

          <div role="status">{feedback && <p className="notice success">{feedback}</p>}</div>
          {error && <p className="notice error" role="alert">{error}</p>}
          <div role="status">{chatError && <p className="notice warning">{chatError}</p>}</div>
          <datalist id={CHAT_SUGGESTIONS}>
            {chats.map((chat) => <option key={chat.id} value={chat.id} label={chat.title} />)}
          </datalist>

          <div className="editor-layout" key={editorKey}>
            <form id="workflow-editor" aria-label="Редактор сценария" autoComplete="off" onSubmit={submitEditor}>
              <fieldset disabled={Boolean(operation)} className="editor-form">
                <div className="card name-card">
                  <Field label="Название сценария">
                    <input value={draft.name} required onChange={(event) => {
                      setDraft({ ...draft, name: event.target.value });
                      setFeedback("");
                    }} />
                  </Field>
                </div>
                <EditorFields draft={draft} onChange={(value) => {
                  setDraft(value);
                  setFeedback("");
                }} />
              </fieldset>
            </form>
            <aside className="inspector" aria-label="Проверка и история">
              <Preview api={api} draft={draft} />
              <Journal key={selectedId ?? "unsaved"} api={api} workflowId={selectedId} queuedRun={queuedRun} />
            </aside>
          </div>
        </main>
      </div>
    </>
  );
}

function App() {
  const [session, setSession] = useState<Session | null>(null);
  return session
    ? <Workspace session={session} onLogout={() => setSession(null)} />
    : <Login onLogin={setSession} />;
}

createRoot(document.getElementById("root")!).render(<App />);
