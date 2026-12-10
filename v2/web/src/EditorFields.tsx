import { useRef, type ReactNode } from "react";
import type { Condition, Step } from "./api";
import { ACTION_TYPES, CONDITION_FIELDS, TRIGGER_TYPES, type Draft } from "./draft";

export const CHAT_SUGGESTIONS = "telegram-chats";

export function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
      {hint && <small>{hint}</small>}
    </label>
  );
}

function Stage({ number, title, caption, children }: {
  number: string;
  title: string;
  caption?: string;
  children: ReactNode;
}) {
  return (
    <section className="stage" aria-labelledby={`stage-${number}`}>
      <span className="stage-number" aria-hidden="true">{number}</span>
      <div className="card stage-body">
        <h3 id={`stage-${number}`}>{title}</h3>
        {caption && <p className="muted">{caption}</p>}
        {children}
      </div>
    </section>
  );
}

function replace<T>(rows: T[], index: number, item: T): T[] {
  return rows.map((row, position) => position === index ? item : row);
}

function move<T>(rows: T[], from: number, to: number): T[] {
  const ordered = [...rows];
  [ordered[from], ordered[to]] = [ordered[to], ordered[from]];
  return ordered;
}

export function EditorFields({ draft, onChange }: { draft: Draft; onChange: (draft: Draft) => void }) {
  const nextRow = useRef(Math.max(draft.conditions.length, draft.actions.length));
  const focusRow = useRef<number | null>(null);
  const addCondition = useRef<HTMLButtonElement>(null);
  const addAction = useRef<HTMLButtonElement>(null);
  const setConditions = (conditions: Draft["conditions"]) => onChange({ ...draft, conditions });
  const setActions = (actions: Draft["actions"]) => onChange({ ...draft, actions });
  const messageTrigger = draft.triggerType === "telegram.message.received";
  const actionTypes = Object.entries(ACTION_TYPES).filter(([type]) => messageTrigger || type === "telegram.send");

  function changeTrigger(triggerType: Draft["triggerType"]) {
    if (triggerType === "telegram.message.received") {
      onChange({ ...draft, triggerType });
      return;
    }

    const actions = draft.actions.filter(({ type }) => type === "telegram.send");
    const removesMessageRules = draft.conditions.length > 0 || actions.length !== draft.actions.length;
    if (removesMessageRules && !window.confirm(
      "Условия, ответы и пересылки доступны только для входящих сообщений. Удалить их из черновика и сменить триггер?",
    )) return;
    onChange({ ...draft, triggerType, conditions: [], actions });
  }

  function focusAddedRow(key: number, element: HTMLSelectElement | null) {
    if (element && key === focusRow.current) {
      focusRow.current = null;
      element.focus();
    }
  }

  return (
    <div className="stages">
      <Stage number="01" title="Когда">
        <Field label="Триггер">
          <select value={draft.triggerType} onChange={(event) => changeTrigger(event.target.value as Draft["triggerType"])}>
            {Object.entries(TRIGGER_TYPES).map(([type, label]) => <option key={type} value={type}>{label}</option>)}
          </select>
        </Field>
        {messageTrigger && (
          <Field label="ID исходного чата" hint="Оставьте пустым, чтобы принимать сообщения из любого чата.">
            <input list={CHAT_SUGGESTIONS} value={draft.chatId}
              onChange={(event) => onChange({ ...draft, chatId: event.target.value })} />
          </Field>
        )}
        {draft.triggerType === "schedule.daily" && <>
          <Field label="Местное время запуска">
            <input type="time" required value={draft.scheduleTime}
              onChange={(event) => onChange({ ...draft, scheduleTime: event.target.value })} />
          </Field>
          <Field label="Часовой пояс" hint="Название IANA, например Europe/Moscow или UTC.">
            <input required value={draft.scheduleTimezone} spellCheck={false}
              onChange={(event) => onChange({ ...draft, scheduleTimezone: event.target.value })} />
          </Field>
        </>}
        {draft.triggerType === "manual" && (
          <p className="muted">Опубликуйте сценарий, чтобы запускать его кнопкой «Запустить сейчас».</p>
        )}
      </Stage>

      {messageTrigger ? <Stage number="02" title="Условия" caption="Все добавленные условия должны выполняться.">
        {draft.conditions.length === 0 && <p className="empty-row">Условий нет.</p>}
        {draft.conditions.map((row, index) => (
          <fieldset className="row" key={row.key}>
            <legend>Условие {index + 1}</legend>
            <div className="condition-fields">
              <Field label="Поле">
                <select ref={(element) => focusAddedRow(row.key, element)} value={row.field} onChange={(event) => {
                  const field = event.target.value as Condition["field"];
                  const changes = field === "sender_id" || row.field === "sender_id"
                    ? { operator: "equals" as const, value: "" }
                    : {};
                  setConditions(replace(draft.conditions, index, { ...row, field, ...changes }));
                }}>
                  {Object.entries(CONDITION_FIELDS).map(([field, label]) => <option key={field} value={field}>{label}</option>)}
                </select>
              </Field>
              <Field label="Сравнение">
                <select value={row.operator} onChange={(event) => {
                  const operator = event.target.value as Condition["operator"];
                  setConditions(replace(draft.conditions, index, { ...row, operator }));
                }}>
                  <option value="equals">Равно</option>
                  {row.field !== "sender_id" && <option value="contains">Содержит</option>}
                </select>
              </Field>
              <Field label="Значение">
                <input required value={row.value} onChange={(event) =>
                  setConditions(replace(draft.conditions, index, { ...row, value: event.target.value }))
                } />
              </Field>
            </div>
            <button type="button" className="button subtle" aria-label={`Удалить условие ${index + 1}`}
              onClick={() => {
                setConditions(draft.conditions.filter((_, position) => position !== index));
                requestAnimationFrame(() => addCondition.current?.focus());
              }}>
              Удалить
            </button>
          </fieldset>
        ))}
        <button type="button" ref={addCondition} className="button secondary" disabled={draft.conditions.length >= 20}
          onClick={() => {
            const key = nextRow.current++;
            focusRow.current = key;
            setConditions([...draft.conditions, { key, field: "text", operator: "contains", value: "" }]);
          }}>
          <span aria-hidden="true">+</span> Добавить условие
        </button>
      </Stage> : <Stage number="02" title="Условия">
        <p className="empty-row">Условия доступны только для входящих сообщений.</p>
      </Stage>}

      <Stage number="03" title="Действия" caption="Шаги выполняются по порядку, сверху вниз.">
        {draft.actions.length === 0 && <p className="empty-row">Добавьте хотя бы одно действие.</p>}
        {draft.actions.map((row, index) => (
          <fieldset className="row" key={row.key}>
            <legend>Действие {index + 1}</legend>
            <Field label="Тип действия">
              <select ref={(element) => focusAddedRow(row.key, element)} value={row.type} onChange={(event) => {
                const type = event.target.value as Step["type"];
                setActions(replace(draft.actions, index, { ...row, type }));
              }}>
                {actionTypes.map(([type, label]) => <option key={type} value={type}>{label}</option>)}
              </select>
            </Field>
            {row.type !== "telegram.reply" && (
              <Field label="ID чата назначения">
                <input required list={CHAT_SUGGESTIONS} value={row.chatId} onChange={(event) =>
                  setActions(replace(draft.actions, index, { ...row, chatId: event.target.value }))
                } />
              </Field>
            )}
            {row.type !== "telegram.forward" && (
              <Field label={row.type === "telegram.reply" ? "Текст ответа" : "Текст сообщения"}>
                <textarea required rows={3} value={row.text} onChange={(event) =>
                  setActions(replace(draft.actions, index, { ...row, text: event.target.value }))
                } />
              </Field>
            )}
            <div className="button-row">
              <button type="button" className="button subtle" disabled={index === 0}
                aria-label={`Переместить действие ${index + 1} выше`}
                onClick={() => setActions(move(draft.actions, index, index - 1))}>↑ Выше</button>
              <button type="button" className="button subtle" disabled={index === draft.actions.length - 1}
                aria-label={`Переместить действие ${index + 1} ниже`}
                onClick={() => setActions(move(draft.actions, index, index + 1))}>↓ Ниже</button>
              <button type="button" className="button subtle" aria-label={`Удалить действие ${index + 1}`}
                onClick={() => {
                  setActions(draft.actions.filter((_, position) => position !== index));
                  requestAnimationFrame(() => addAction.current?.focus());
                }}>Удалить</button>
            </div>
          </fieldset>
        ))}
        <button type="button" ref={addAction} className="button secondary" disabled={draft.actions.length >= 20}
          onClick={() => {
            const key = nextRow.current++;
            focusRow.current = key;
            const type = messageTrigger ? "telegram.reply" : "telegram.send";
            setActions([...draft.actions, { key, type, chatId: "", text: "" }]);
          }}>
          <span aria-hidden="true">+</span> Добавить действие
        </button>
      </Stage>
    </div>
  );
}
