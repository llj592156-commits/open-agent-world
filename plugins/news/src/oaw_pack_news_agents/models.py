"""Business inputs; no model configuration or role prompts live in this Pack."""
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

TZ = timezone(timedelta(hours=8))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LibraryConfig(Strict):
    description: str = Field(default="", max_length=2000)


class SourceConfig(Strict):
    source: Literal["aiera", "qbitai"] = "aiera"
    limit: int = Field(default=20, ge=1, le=100)


class MailConfig(Strict):
    host: str = Field(default="", max_length=253)
    port: int = Field(default=465, ge=1, le=65535)
    security: Literal["ssl", "starttls"] = "ssl"
    username: str = Field(default="", max_length=320)
    sender: str = Field(default="", max_length=320)
    recipients: list[str] = Field(default_factory=list, max_length=50)
    secret_ref: str = Field(default="NEWS_SMTP_PASSWORD", pattern=r"^[A-Z][A-Z0-9_]{0,100}$")

    @field_validator("host", "username", "sender", "recipients")
    @classmethod
    def headers(cls, value):
        values = value if isinstance(value, list) else [value]
        if any(any(c in item for c in "\r\n\x00") for item in values):
            raise ValueError("配置中不允许换行或 NUL")
        return value


class Window(Strict):
    start: str
    end: str

    def bounds(self):
        first, last = date.fromisoformat(self.start), date.fromisoformat(self.end)
        if last < first or (last - first).days > 30:
            raise ValueError("日期范围应在 1 到 31 天内，结束日期包含在范围内")
        return datetime.combine(first, time(), TZ), datetime.combine(last + timedelta(days=1), time(), TZ)

    @model_validator(mode="after")
    def valid(self):
        self.bounds()
        return self


class Collect(Window):
    source_ids: list[str] = Field(min_length=1, max_length=20)
    request_id: str = Field(min_length=8, max_length=100)


class CreateTask(Window):
    kind: Literal["analysis", "digest"]
    agent_id: str = Field(min_length=1, max_length=200)
    article_ids: list[str] = Field(default_factory=list, max_length=500)
    batch_id: str | None = None
    pending_only: bool = True
    request_id: str = Field(min_length=8, max_length=100)


class PrepareDigest(Window):
    """The invoking Agent is supplied by the host, never by model arguments."""


class PrepareAnalysis(Window):
    """Only pending articles; callers cannot reset attempts or select an owner."""


class DeleteSelection(Strict):
    scope: Literal["selected", "all"] = "selected"
    article_ids: list[str] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def explicit_selection(self):
        if (self.scope == "selected" and not self.article_ids) or (self.scope == "all" and self.article_ids):
            raise ValueError("请选择要删除的文章，或明确使用 scope=all 清空整个新闻库")
        return self


class DeleteArticles(DeleteSelection):
    expected_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class TaskRef(Strict):
    task_id: str = Field(min_length=1, max_length=100)


class ReadTask(TaskRef):
    mode: Literal["page", "pending"] = "page"
    offset: int = Field(default=0, ge=0, le=500)
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def pending_has_no_offset(self):
        if self.mode == "pending" and self.offset != 0:
            raise ValueError("pending 模式由新闻库选择待处理文章，请不要传非零 offset；普通分页请使用 mode=page")
        return self


class ReadArticle(TaskRef):
    article_id: str
    offset: int = Field(default=0, ge=0)
    length: int = Field(default=12000, ge=1, le=20000, description="Maximum body characters; actual chunk also respects the response-size budget. Follow next_read until read_complete=true.")


class Analysis(Strict):
    article_id: str
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    keywords: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]] = Field(min_length=3, max_length=5)
    importance_score: int = Field(ge=1, le=5)
    importance_reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]

    @field_validator("keywords")
    @classmethod
    def unique_keywords(cls, value):
        unique = list(dict.fromkeys(value))
        if len(unique) < 3:
            raise ValueError("关键词去重后至少需要三个")
        return unique


class SubmitAnalysis(TaskRef):
    results: list[Analysis] = Field(min_length=1, max_length=20)


class AnalysisEnvelope(TaskRef):
    # The advertised schema remains SubmitAnalysis. Validate each item separately
    # in the handler so one malformed model result cannot discard valid siblings.
    results: list[Any] = Field(min_length=1, max_length=20)


class Subject(Strict):
    article_id: str
    company: str = Field(default="", max_length=80)
    model: str = Field(default="", max_length=80)


class Subjects(TaskRef):
    subjects: list[Subject] = Field(min_length=1, max_length=500)


class Development(Strict):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    detail: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=300)]
    article_ids: list[str] = Field(min_length=1, max_length=500)


class SubmitSection(TaskRef):
    section_id: str
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=200)]
    developments: list[Development] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def topic_length(self):
        if len(self.summary) + sum(len(item.detail) for item in self.developments) > 1600:
            raise ValueError("专题摘要与具体进展总长度不得超过 1600 字")
        return self


class FinishDigest(TaskRef):
    headline: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
    overview: Annotated[str, StringConstraints(strip_whitespace=True, min_length=20, max_length=800)]


class PreviewMail(Strict):
    library_id: str
    report_id: str


class SendMail(Strict):
    preview_id: str
    request_id: str = Field(min_length=8, max_length=100)
