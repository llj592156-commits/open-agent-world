"""SQLite state for one benchmark card."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

FILE_NAME = "runs.sqlite3"


@contextmanager
def connection(directory: Path):
    # Only lifecycle initialization can create the database.
    uri = (directory / FILE_NAME).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        yield db


def initialize(directory: Path) -> None:
    with closing(sqlite3.connect(directory / FILE_NAME)) as db, db:
        db.executescript("""
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                question_id TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                model_name TEXT NOT NULL,
                status TEXT NOT NULL,
                passed INTEGER NOT NULL,
                score REAL NOT NULL,
                passed_count INTEGER NOT NULL,
                total_count INTEGER NOT NULL,
                judge_error_count INTEGER NOT NULL,
                result_json TEXT NOT NULL,
                workspace_dir TEXT NOT NULL,
                created_at TEXT NOT NULL,
                graded_at TEXT NOT NULL
            );
            CREATE INDEX runs_by_question ON runs (question_id, created_at DESC);
            CREATE TABLE judge_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                model TEXT NOT NULL,
                base_url TEXT NOT NULL,
                key_ref TEXT NOT NULL
            );
        """)


def set_judge_config(directory: Path, config: dict) -> None:
    with connection(directory) as db:
        db.execute(
            "INSERT OR REPLACE INTO judge_config VALUES (1, ?, ?, ?)",
            (config.get("judge_model", ""), config.get("judge_base_url", ""), config.get("judge_api_key", "")),
        )


def judge_config(directory: Path) -> tuple[str, str, str]:
    with connection(directory) as db:
        row = db.execute("SELECT model, base_url, key_ref FROM judge_config WHERE id = 1").fetchone()
    return (row["model"], row["base_url"], row["key_ref"]) if row else ("", "", "")


def save_run(directory: Path, run: dict, result: dict) -> None:
    with connection(directory) as db:
        db.execute("""
            INSERT INTO runs (
                run_id, question_id, agent_name, model_name, status, passed, score,
                passed_count, total_count, judge_error_count, result_json,
                workspace_dir, created_at, graded_at
            ) VALUES (
                :run_id, :question_id, :agent_name, :model_name, :status, :passed, :score,
                :passed_count, :total_count, :judge_error_count, :result_json,
                :workspace_dir, :created_at, :graded_at
            )
        """, {**run, "result_json": json.dumps(result, ensure_ascii=False, allow_nan=False)})


def _summary(row: sqlite3.Row) -> dict:
    summary = dict(row)
    summary["passed"] = bool(summary["passed"])
    return summary


def list_runs(directory: Path, question_id: str | None, limit: int, offset: int) -> list[dict]:
    with connection(directory) as db:
        rows = db.execute("""
            SELECT run_id, question_id, agent_name, model_name, status, passed, score,
                passed_count, total_count, judge_error_count, created_at, graded_at
            FROM runs WHERE ? IS NULL OR question_id = ?
            ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?
        """, (question_id, question_id, limit, offset)).fetchall()
    return [_summary(row) for row in rows]


def get_run(directory: Path, run_id: str) -> dict | None:
    with connection(directory) as db:
        row = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    data = _summary(row)
    data.update(json.loads(data.pop("result_json")))
    return data


def delete_run(directory: Path, run_id: str) -> None:
    with connection(directory) as db:
        db.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))


def run_count(directory: Path) -> int:
    with connection(directory) as db:
        return db.execute("SELECT count(*) FROM runs").fetchone()[0]


def leaderboard(directory: Path, question_ids: list[str]) -> list[dict]:
    # Roll up repeats once per question for the hosted-bank score. Mean score
    # still describes all attempts, including runs for questions since removed.
    with connection(directory) as db:
        rows = db.execute("""
            WITH per_question AS (
                SELECT agent_name, model_name, question_id, COUNT(*) AS attempts,
                    SUM(score) AS score_sum, MAX(score) AS best_score, MAX(passed) AS solved
                FROM runs WHERE status = 'graded'
                GROUP BY agent_name, model_name, question_id
            ), hosted AS (SELECT value AS question_id FROM json_each(?))
            SELECT agent_name, model_name, SUM(attempts) AS runs,
                SUM(solved) AS questions_solved,
                SUM(score_sum) / SUM(attempts) AS mean_score,
                COALESCE(SUM(CASE WHEN hosted.question_id IS NOT NULL THEN best_score ELSE 0 END)
                    / NULLIF((SELECT COUNT(*) FROM hosted), 0), 0.0) AS weighted_score
            FROM per_question LEFT JOIN hosted USING (question_id)
            GROUP BY agent_name, model_name
            ORDER BY weighted_score DESC, questions_solved DESC, mean_score DESC, agent_name, model_name
        """, (json.dumps(question_ids),)).fetchall()
    return [dict(row) for row in rows]
