"""Business association with observations from the existing execution-source SDK.

Only desktop actions submit observations. They can interrupt unfinished work,
never accept results or turn an OAW Run into a completed news task.
"""
from datetime import datetime
from typing import Literal
from pydantic import Field, field_validator, model_validator
from .models import Strict, TaskRef

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}


def instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("运行时间必须包含时区")
    return parsed


class ObservedRun(Strict):
    run_id: str = Field(min_length=1, max_length=200)
    status: Literal["created", "running", "waiting", "succeeded", "failed", "cancelled", "interrupted"]
    started_at: str | None = Field(default=None, max_length=80)
    finished_at: str | None = Field(default=None, max_length=80)
    detail: str = Field(default="", max_length=1200)

    @field_validator("started_at", "finished_at")
    @classmethod
    def valid_time(cls, value):
        if value is not None:
            instant(value)
        return value

    @model_validator(mode="after")
    def valid_interval(self):
        if self.started_at and self.finished_at and instant(self.finished_at) < instant(self.started_at):
            raise ValueError("运行结束时间不能早于开始时间")
        return self


class TaskActivity(TaskRef):
    attempt: int = Field(ge=1)
    agent_activity_at: str | None = Field(default=None, max_length=80)


class ExecutionUpdate(Strict):
    agent_id: str = Field(min_length=1, max_length=200)
    complete: bool
    allow_automatic: bool
    runs: list[ObservedRun] = Field(max_length=10000)
    tasks: list[TaskActivity] = Field(max_length=100)

    @model_validator(mode="after")
    def unique_runs(self):
        if len({run.run_id for run in self.runs}) != len(self.runs):
            raise ValueError("运行编号不能重复")
        return self


class ExecutionBinding(TaskRef):
    attempt: int = Field(ge=1)
    run: ObservedRun


def candidates(task, runs):
    """Use a host-authenticated tool visit, never the latest Run or client clock."""
    if not task.get("agent_activity_at"):
        return []
    touched = instant(task["agent_activity_at"])
    return [run for run in runs if run.started_at and instant(run.started_at) <= touched
            and ((run.finished_at and touched <= instant(run.finished_at))
                 or (not run.finished_at and run.status not in TERMINAL))]


def apply(task, run, bound_by):
    task["execution"] = {"run_id": run.run_id, "attempt": task["attempt"],
                         "status": run.status, "detail": run.detail, "bound_by": bound_by}
    if task["status"] == "active" and run.status in TERMINAL:
        task["status"] = "interrupted"
        task["execution_message"] = ("Agent 已结束，但尚未提交完整业务结果，可恢复任务继续处理。"
                                     if run.status == "succeeded" else
                                     "Agent 运行已失败、取消或中断；已保存结果保留，可恢复任务。")
