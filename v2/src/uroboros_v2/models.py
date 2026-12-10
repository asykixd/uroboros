from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# JSON consumers must be able to round-trip the IDs exactly.
MAX_ID = 2**53 - 1
type ChatId = Annotated[int, Field(ge=-MAX_ID, le=MAX_ID)]
type PositiveId = Annotated[int, Field(gt=0, le=MAX_ID)]
type MessageId = Annotated[int, Field(gt=0, le=2**31 - 1)]
type OutgoingText = Annotated[str, Field(min_length=1, max_length=4096)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MessageEvent(Contract):
    account_id: PositiveId
    chat_id: ChatId
    message_id: MessageId
    sender_id: ChatId | None = None
    text: str = Field(default="", max_length=16384)
    attachment_extension: str | None = Field(default=None, max_length=255)


class Chat(Contract):
    id: ChatId
    title: str


class MessageTrigger(Contract):
    type: Literal["telegram.message.received"]
    chat_id: ChatId | None = None


class DailyTrigger(Contract):
    type: Literal["schedule.daily"]
    time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    timezone: str = Field(min_length=1, max_length=128)

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("use an IANA timezone such as Europe/Berlin or UTC") from None
        return value


class ManualTrigger(Contract):
    type: Literal["manual"]


type Trigger = Annotated[MessageTrigger | DailyTrigger | ManualTrigger, Field(discriminator="type")]


class Condition(Contract):
    field: Literal["text", "sender_id", "attachment.extension"]
    operator: Literal["equals", "contains"]
    value: Annotated[str, Field(min_length=1, max_length=4096)] | ChatId

    @model_validator(mode="after")
    def check_operand(self) -> "Condition":
        if self.field == "sender_id":
            if self.operator != "equals" or not isinstance(self.value, int):
                raise ValueError("sender_id requires an integer and the equals operator")
        elif not isinstance(self.value, str):
            raise ValueError("text and attachment conditions require strings")
        return self

    def matches(self, event: MessageEvent) -> bool:
        match self.field:
            case "sender_id":
                return event.sender_id == self.value
            case "text":
                actual = event.text
            case "attachment.extension":
                if event.attachment_extension is None:
                    return False
                actual = event.attachment_extension
        expected = str(self.value)
        if self.field == "attachment.extension":
            actual, expected = actual.casefold(), expected.casefold()
        return actual == expected if self.operator == "equals" else expected in actual


class Send(Contract):
    type: Literal["telegram.send"]
    chat_id: ChatId
    text: OutgoingText


class Reply(Contract):
    type: Literal["telegram.reply"]
    text: OutgoingText


class Forward(Contract):
    type: Literal["telegram.forward"]
    chat_id: ChatId


type Action = Annotated[Send | Reply | Forward, Field(discriminator="type")]


class WorkflowSpec(Contract):
    schema_version: Literal[1]
    trigger: Trigger
    conditions: list[Condition] = Field(default_factory=list, max_length=20)
    steps: list[Action] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def check_message_context(self) -> "WorkflowSpec":
        if not isinstance(self.trigger, MessageTrigger) and (
            self.conditions or any(not isinstance(action, Send) for action in self.steps)
        ):
            raise ValueError("scheduled and manual workflows only support send steps and no message conditions")
        return self


class Preview(Contract):
    matched: bool
    reason: str | None
    steps: list[Action]


def match_rule(spec: WorkflowSpec, event: MessageEvent | None) -> str | None:
    if not isinstance(spec.trigger, MessageTrigger):
        return "trigger_mismatch" if event is not None else None
    if event is None:
        return "message_required"
    if spec.trigger.chat_id is not None and spec.trigger.chat_id != event.chat_id:
        return "chat_mismatch"
    for index, condition in enumerate(spec.conditions, 1):
        if not condition.matches(event):
            return f"condition_{index}_not_matched"
    return None


def preview(spec: WorkflowSpec, event: MessageEvent | None = None) -> dict:
    reason = match_rule(spec, event)
    return Preview(matched=reason is None, reason=reason, steps=spec.steps if reason is None else []).model_dump()
