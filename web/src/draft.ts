import type { Condition, Step, Trigger, Workflow, WorkflowSpec } from "./api";

type ConditionRow = Omit<Condition, "value"> & { key: number; value: string };
type ActionRow = { key: number; type: Step["type"]; chatId: string; text: string };

export type Draft = {
  name: string;
  triggerType: Trigger["type"];
  chatId: string;
  scheduleTime: string;
  scheduleTimezone: string;
  conditions: ConditionRow[];
  actions: ActionRow[];
};

export const LOCAL_TIMEZONE = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

export const TRIGGER_TYPES: Record<Trigger["type"], string> = {
  "telegram.message.received": "Новое входящее сообщение",
  "schedule.daily": "Ежедневно по расписанию",
  manual: "Ручной запуск",
};

export const CONDITION_FIELDS: Record<Condition["field"], string> = {
  text: "Текст сообщения",
  sender_id: "ID отправителя",
  "attachment.extension": "Расширение вложения",
};

export const ACTION_TYPES: Record<Step["type"], string> = {
  "telegram.reply": "Ответить на сообщение",
  "telegram.send": "Отправить сообщение в чат",
  "telegram.forward": "Переслать сообщение в чат",
};

export function readDraft(workflow: Workflow | undefined): Draft {
  const trigger = workflow?.draft.trigger;
  return {
    name: workflow?.name ?? "",
    triggerType: trigger?.type ?? "telegram.message.received",
    chatId: trigger?.type === "telegram.message.received" ? String(trigger.chat_id ?? "") : "",
    scheduleTime: trigger?.type === "schedule.daily" ? trigger.time : "09:00",
    scheduleTimezone: trigger?.type === "schedule.daily" ? trigger.timezone : LOCAL_TIMEZONE,
    conditions: workflow?.draft.conditions.map((condition, key) => ({
      ...condition,
      key,
      value: String(condition.value),
    })) ?? [],
    actions: workflow?.draft.steps.map((step, key) => ({
      key,
      type: step.type,
      chatId: "chat_id" in step ? String(step.chat_id) : "",
      text: "text" in step ? step.text : "",
    })) ?? [],
  };
}

export function readId(value: string, label: string, positive = false): number {
  const raw = value.trim();
  const id = Number(raw);
  if (!/^[+-]?[0-9]+$/.test(raw) || !Number.isSafeInteger(id) || (positive && id <= 0)) {
    const requirement = positive ? "положительное целое число" : "целое число";
    throw new Error(`${label}: введите ${requirement} от Telegram (до 9 007 199 254 740 991 по модулю).`);
  }
  return id;
}

export function readOptionalId(value: string, label: string): number | null {
  return value.trim() ? readId(value, label) : null;
}

export function checkLength(value: string, label: string, max: number, min = 0): string {
  if (value.length < min) throw new Error(`${label}: заполните поле.`);
  if (value.length > max && [...value].length > max) {
    throw new Error(`${label}: максимум ${max} символов.`);
  }
  return value;
}

export function writeSpec(draft: Draft): WorkflowSpec {
  if (draft.actions.length === 0) throw new Error("Добавьте хотя бы одно действие.");

  let trigger: Trigger;
  switch (draft.triggerType) {
    case "telegram.message.received":
      trigger = { type: draft.triggerType, chat_id: readOptionalId(draft.chatId, "Когда · ID чата") };
      break;
    case "schedule.daily": {
      if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(draft.scheduleTime)) {
        throw new Error("Когда · время запуска: введите время в формате ЧЧ:ММ.");
      }
      const timezone = draft.scheduleTimezone.trim();
      if (!timezone) throw new Error("Когда · часовой пояс: введите название, например Europe/Moscow или UTC.");
      trigger = { type: draft.triggerType, time: draft.scheduleTime, timezone };
      break;
    }
    case "manual":
      trigger = { type: draft.triggerType };
  }

  const messageTrigger = trigger.type === "telegram.message.received";
  if (!messageTrigger && draft.actions.some(({ type }) => type !== "telegram.send")) {
    throw new Error("Для ручного запуска и расписания доступна только отправка сообщения в чат.");
  }

  return {
    schema_version: 1,
    trigger,
    conditions: (messageTrigger ? draft.conditions : []).map(({ field, operator, value }, index) => {
      const label = `Условие ${index + 1} · ${CONDITION_FIELDS[field]}`;
      return {
        field,
        operator,
        value: field === "sender_id" ? readId(value, label) : checkLength(value, label, 4096, 1),
      };
    }),
    steps: draft.actions.map(({ type, chatId, text }, index) => {
      const label = `Действие ${index + 1}`;
      switch (type) {
        case "telegram.reply":
          return { type, text: checkLength(text, `${label} · текст ответа`, 4096, 1) };
        case "telegram.send":
          return {
            type,
            chat_id: readId(chatId, `${label} · ID чата назначения`),
            text: checkLength(text, `${label} · текст сообщения`, 4096, 1),
          };
        case "telegram.forward":
          return { type, chat_id: readId(chatId, `${label} · ID чата назначения`) };
      }
    }),
  };
}

export function describeReason(reason: string): string {
  if (reason === "chat_mismatch") return "ID чата не совпал с указанным в разделе «Когда».";
  if (reason === "paused") return "Сценарий поставлен на паузу.";
  if (reason === "schedule_missed") return "Запланированное время прошло. Этот запуск пропущен.";
  if (reason === "interrupted") return "Работа была прервана. Результат отправки неизвестен.";
  if (reason === "delivery_unknown") return "Результат отправки неизвестен.";
  if (reason === "flood_wait") return "Telegram ограничил частоту отправки.";
  if (reason === "telegram_chat_unresolved") return "Чат недоступен подключённому аккаунту.";
  if (reason === "ChatForwardsRestrictedError") return "Telegram запрещает пересылку из этого чата.";
  const condition = /^condition_(\d+)_not_matched$/.exec(reason);
  return condition ? `Условие ${condition[1]} не выполнено.` : reason;
}
