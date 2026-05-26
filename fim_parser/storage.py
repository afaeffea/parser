from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .env_loader import load_project_env


load_project_env()

# ── Backend selection ──────────────────────────────────────────────────────────
_DATABASE_URL: str = os.getenv("DATABASE_URL", "")
if _DATABASE_URL.startswith("postgres://"):
    _DATABASE_URL = "postgresql://" + _DATABASE_URL[len("postgres://"):]

_USE_PG: bool = bool(_DATABASE_URL)

if _USE_PG:
    import psycopg2
    import psycopg2.extras
else:
    import sqlite3  # type: ignore[import]
    _BASE_DIR = Path(__file__).resolve().parents[1]
    _DATA_DIR = _BASE_DIR / "data"
    _DATA_DIR.mkdir(exist_ok=True)
    _SQLITE_PATH = Path(
        os.getenv("AVIABZ_DB_PATH", str(_DATA_DIR / "aviabz.sqlite3"))
    ).resolve()


DEFAULT_TEMPLATES = [
    {
        "code": "fim2022",
        "name": "Стандартный профиль FIM 2022",
        "type": "Табличные симптомы",
        "description": (
            "Основной профиль извлечения. При включённой LLM-адаптации система сначала "
            "применяет этот профиль, а затем автоматически исправляет расхождения через "
            "LLM и обновляет профиль для следующих документов."
        ),
        "fields": [
            ("document_code", 1, True),
            ("title", 2, True),
            ("system_name", 3, True),
            ("alarm_text", 4, False),
            ("bsto_source", 5, False),
            ("bsto_index", 6, False),
            ("fault_short_name", 7, False),
            ("causes", 8, True),
            ("search_steps", 9, True),
        ],
    },
]


# ── Unified cursor / connection wrappers ───────────────────────────────────────

def _pg_sql(sql: str) -> str:
    """Replace SQLite ? placeholders with psycopg2 %s."""
    return sql.replace("?", "%s")


def _split_statements(sql: str) -> list[str]:
    return [s.strip() for s in sql.strip().split(";") if s.strip()]


class _UnifiedCursor:
    __slots__ = ("_cur",)

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount


class UnifiedConnection:
    """Wraps sqlite3.Connection or psycopg2 connection with a common API."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Any = ()) -> _UnifiedCursor:
        if _USE_PG:
            cur = self._raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(_pg_sql(sql), list(params) if params else [])
        else:
            cur = self._raw.execute(sql, params)
        return _UnifiedCursor(cur)

    def executemany(self, sql: str, params_seq: Any) -> None:
        rows = list(params_seq)
        if not rows:
            return
        if _USE_PG:
            cur = self._raw.cursor()
            psycopg2.extras.execute_batch(cur, _pg_sql(sql), rows)
        else:
            self._raw.executemany(sql, rows)

    def executescript(self, sql: str) -> None:
        """Execute multiple DDL statements (used only in init_storage)."""
        if _USE_PG:
            cur = self._raw.cursor()
            for stmt in _split_statements(sql):
                cur.execute(stmt)
        else:
            self._raw.executescript(sql)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()


class ManagedConnection:
    def __init__(self, conn: UnifiedConnection) -> None:
        self._conn = conn

    def __enter__(self) -> UnifiedConnection:
        return self._conn

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()
        return False


_SQLITE_INITIALIZED = False


def _ensure_sqlite_journal(raw: Any) -> None:
    """Apply WAL + busy_timeout pragmas exactly once per process to allow
    dashboard reads while the worker thread writes metadata/history rows."""
    global _SQLITE_INITIALIZED
    if _SQLITE_INITIALIZED:
        return
    try:
        raw.execute("PRAGMA journal_mode = WAL")
        raw.execute("PRAGMA synchronous = NORMAL")
    except Exception:
        # Older SQLite may reject these; safe to ignore — defaults still work.
        pass
    _SQLITE_INITIALIZED = True


def get_connection() -> ManagedConnection:
    if _USE_PG:
        raw = psycopg2.connect(_DATABASE_URL)
    else:
        raw = sqlite3.connect(_SQLITE_PATH, timeout=30.0)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        raw.execute("PRAGMA busy_timeout = 5000")
        _ensure_sqlite_journal(raw)
    return ManagedConnection(UnifiedConnection(raw))


# ── DDL ────────────────────────────────────────────────────────────────────────

_DDL_PG = """
CREATE TABLE IF NOT EXISTS documents (
    id SERIAL PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    filepath TEXT NOT NULL,
    status TEXT NOT NULL,
    section_code TEXT DEFAULT '',
    template_code TEXT DEFAULT '',
    llm_analysis_enabled INTEGER NOT NULL DEFAULT 0,
    pages_count INTEGER,
    file_size INTEGER,
    works_count INTEGER NOT NULL DEFAULT 0,
    exman_rows INTEGER NOT NULL DEFAULT 0,
    op_rows INTEGER NOT NULL DEFAULT 0,
    parse_success INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS templates (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    description TEXT DEFAULT '',
    parser_profile_json TEXT NOT NULL DEFAULT '',
    source_job_id TEXT DEFAULT '',
    source_filename TEXT DEFAULT '',
    aircraft_family TEXT DEFAULT '',
    profile_version INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS template_fields (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL,
    field_name TEXT NOT NULL,
    field_order INTEGER NOT NULL,
    is_required INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rules (
    id SERIAL PRIMARY KEY,
    document_id INTEGER NOT NULL,
    template_id INTEGER,
    step_number TEXT NOT NULL,
    condition_text TEXT NOT NULL,
    result_text TEXT NOT NULL,
    action_text TEXT NOT NULL,
    reference_text TEXT NOT NULL,
    alarm_text TEXT NOT NULL DEFAULT '',
    bsto_source TEXT NOT NULL DEFAULT '',
    bsto_index TEXT NOT NULL DEFAULT '',
    fault_short_name TEXT NOT NULL DEFAULT '',
    system_name TEXT NOT NULL DEFAULT '',
    documentation_text TEXT NOT NULL DEFAULT '',
    work_name TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS processing_history (
    id SERIAL PRIMARY KEY,
    document_id INTEGER NOT NULL UNIQUE,
    template_id INTEGER,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rules_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    csv_exported INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
)
"""

_DDL_SQLITE = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    filepath TEXT NOT NULL,
    status TEXT NOT NULL,
    section_code TEXT DEFAULT '',
    template_code TEXT DEFAULT '',
    llm_analysis_enabled INTEGER NOT NULL DEFAULT 0,
    pages_count INTEGER,
    file_size INTEGER,
    works_count INTEGER NOT NULL DEFAULT 0,
    exman_rows INTEGER NOT NULL DEFAULT 0,
    op_rows INTEGER NOT NULL DEFAULT 0,
    parse_success INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    description TEXT DEFAULT '',
    parser_profile_json TEXT NOT NULL DEFAULT '',
    source_job_id TEXT DEFAULT '',
    source_filename TEXT DEFAULT '',
    aircraft_family TEXT DEFAULT '',
    profile_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS template_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL,
    field_name TEXT NOT NULL,
    field_order INTEGER NOT NULL,
    is_required INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL,
    template_id INTEGER,
    step_number TEXT NOT NULL,
    condition_text TEXT NOT NULL,
    result_text TEXT NOT NULL,
    action_text TEXT NOT NULL,
    reference_text TEXT NOT NULL,
    alarm_text TEXT NOT NULL DEFAULT '',
    bsto_source TEXT NOT NULL DEFAULT '',
    bsto_index TEXT NOT NULL DEFAULT '',
    fault_short_name TEXT NOT NULL DEFAULT '',
    system_name TEXT NOT NULL DEFAULT '',
    documentation_text TEXT NOT NULL DEFAULT '',
    work_name TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS processing_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL UNIQUE,
    template_id INTEGER,
    processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    rules_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    csv_exported INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
)
"""


def init_storage() -> None:
    with get_connection() as connection:
        connection.executescript(_DDL_PG if _USE_PG else _DDL_SQLITE)
        ensure_rules_schema(connection)
        ensure_templates_schema(connection)
        ensure_default_templates(connection)


def ensure_default_templates(connection: UnifiedConnection) -> None:
    connection.execute("DELETE FROM templates WHERE code IN ('fim2010', 'autoadapt')")

    fim2022 = next((t for t in DEFAULT_TEMPLATES if t["code"] == "fim2022"), None)
    if fim2022:
        connection.execute(
            "UPDATE templates SET name = ?, description = ? WHERE code = 'fim2022'",
            (fim2022["name"], fim2022["description"]),
        )

    for template in DEFAULT_TEMPLATES:
        existing = connection.execute(
            "SELECT id FROM templates WHERE code = ?",
            (template["code"],),
        ).fetchone()
        if existing is not None:
            continue

        connection.execute(
            "INSERT INTO templates(code, name, type, description) VALUES (?, ?, ?, ?)",
            (template["code"], template["name"], template["type"], template["description"]),
        )
        template_id = connection.execute(
            "SELECT id FROM templates WHERE code = ?",
            (template["code"],),
        ).fetchone()["id"]
        connection.executemany(
            "INSERT INTO template_fields(template_id, field_name, field_order, is_required) VALUES (?, ?, ?, ?)",
            [
                (template_id, field_name, field_order, int(is_required))
                for field_name, field_order, is_required in template["fields"]
            ],
        )


def table_column_names(connection: UnifiedConnection, table_name: str) -> set[str]:
    if _USE_PG:
        rows = connection.execute(
            "SELECT column_name AS name FROM information_schema.columns WHERE table_name = ?",
            (table_name,),
        ).fetchall()
        return {str(row["name"]) for row in rows}

    rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row["name"]) for row in rows}


def ensure_table_columns(
    connection: UnifiedConnection,
    table_name: str,
    required_columns: dict[str, str],
) -> None:
    existing_columns = table_column_names(connection, table_name)
    for column_name, column_type in required_columns.items():
        if column_name in existing_columns:
            continue
        connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")


def ensure_rules_schema(connection: UnifiedConnection) -> None:
    required_columns = {
        "alarm_text": "TEXT NOT NULL DEFAULT ''",
        "bsto_source": "TEXT NOT NULL DEFAULT ''",
        "bsto_index": "TEXT NOT NULL DEFAULT ''",
        "fault_short_name": "TEXT NOT NULL DEFAULT ''",
        "system_name": "TEXT NOT NULL DEFAULT ''",
        "documentation_text": "TEXT NOT NULL DEFAULT ''",
        "work_name": "TEXT NOT NULL DEFAULT ''",
        "sort_order": "INTEGER NOT NULL DEFAULT 0",
    }
    ensure_table_columns(connection, "rules", required_columns)


def ensure_templates_schema(connection: UnifiedConnection) -> None:
    required_columns = {
        "parser_profile_json": "TEXT NOT NULL DEFAULT ''",
        "source_job_id": "TEXT DEFAULT ''",
        "source_filename": "TEXT DEFAULT ''",
        "aircraft_family": "TEXT DEFAULT ''",
        "profile_version": "INTEGER NOT NULL DEFAULT 0",
    }
    ensure_table_columns(connection, "templates", required_columns)


def create_document_record(
    *,
    job_id: str,
    filename: str,
    filepath: str,
    status: str,
    template_code: str,
    llm_analysis_enabled: bool,
    file_size: int,
    pages_count: int | None,
) -> None:
    with get_connection() as connection:
        connection.execute(
            """
            INSERT INTO documents(
                job_id, filename, filepath, status, template_code,
                llm_analysis_enabled, file_size, pages_count
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                filename = excluded.filename,
                filepath = excluded.filepath,
                status = excluded.status,
                template_code = excluded.template_code,
                llm_analysis_enabled = excluded.llm_analysis_enabled,
                file_size = excluded.file_size,
                pages_count = excluded.pages_count,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                job_id,
                filename,
                filepath,
                status,
                template_code,
                int(llm_analysis_enabled),
                file_size,
                pages_count,
            ),
        )


def update_document_record(job_id: str, **fields: Any) -> None:
    if not fields:
        return

    columns = []
    values: list[Any] = []
    for key, value in fields.items():
        columns.append(f"{key} = ?")
        values.append(value)
    columns.append("updated_at = CURRENT_TIMESTAMP")
    values.append(job_id)

    with get_connection() as connection:
        connection.execute(
            f"UPDATE documents SET {', '.join(columns)} WHERE job_id = ?",
            values,
        )


def fetch_templates(
    connection: UnifiedConnection,
    *,
    code: str | None = None,
) -> list[dict[str, Any]]:
    sql = """
        SELECT
            t.id,
            t.code,
            t.name,
            t.type,
            t.description,
            t.parser_profile_json,
            t.source_job_id,
            t.source_filename,
            t.aircraft_family,
            t.profile_version,
            t.created_at
        FROM templates t
    """
    params: tuple[Any, ...] = ()
    if code is not None:
        sql += " WHERE t.code = ?"
        params = (code,)
    sql += """
        ORDER BY
            CASE t.code
                WHEN 'fim2022' THEN 0
                WHEN 'autoadapt' THEN 1
                ELSE 2
            END,
            t.id
    """

    template_rows = connection.execute(sql, params).fetchall()
    if not template_rows:
        return []

    template_map: dict[int, dict[str, Any]] = {}
    templates: list[dict[str, Any]] = []
    for row in template_rows:
        item = dict(row)
        item["fields"] = []
        item["fields_count"] = 0
        template_map[item["id"]] = item
        templates.append(item)

    placeholders = ", ".join("?" for _ in template_map)
    field_rows = connection.execute(
        f"""
        SELECT
            template_id,
            field_name,
            field_order,
            is_required
        FROM template_fields
        WHERE template_id IN ({placeholders})
        ORDER BY template_id, field_order, id
        """,
        tuple(template_map),
    ).fetchall()

    for row in field_rows:
        template = template_map.get(int(row["template_id"]))
        if template is None:
            continue
        template["fields"].append(
            {
                "name": row["field_name"],
                "order": int(row["field_order"]),
                "required": bool(row["is_required"]),
            }
        )

    for template in templates:
        template["fields_count"] = len(template["fields"])

    return templates


def create_template(
    name: str,
    *,
    type: str = "LLM-адаптация",
    description: str = "",
    code: str | None = None,
    field_names: list[str] | None = None,
    parser_profile: dict[str, Any] | None = None,
    source_job_id: str = "",
    source_filename: str = "",
    aircraft_family: str = "",
    profile_version: int = 0,
) -> str:
    import time as _time
    template_code = code or f"saved_{int(_time.time())}"
    parser_profile_json = (
        json.dumps(parser_profile, ensure_ascii=False)
        if isinstance(parser_profile, dict) and parser_profile
        else ""
    )
    with get_connection() as connection:
        existing = connection.execute(
            "SELECT id FROM templates WHERE code = ?", (template_code,)
        ).fetchone()
        if existing is not None:
            return template_code
        connection.execute(
            """
            INSERT INTO templates(
                code, name, type, description, parser_profile_json,
                source_job_id, source_filename, aircraft_family, profile_version
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                template_code,
                name,
                type,
                description,
                parser_profile_json,
                source_job_id,
                source_filename,
                aircraft_family,
                int(profile_version or 0),
            ),
        )
        if field_names:
            template_id = connection.execute(
                "SELECT id FROM templates WHERE code = ?", (template_code,)
            ).fetchone()["id"]
            connection.executemany(
                "INSERT INTO template_fields(template_id, field_name, field_order, is_required) VALUES (?, ?, ?, ?)",
                [(template_id, fn, i, 1) for i, fn in enumerate(field_names, 1)],
            )
    return template_code


def list_templates() -> list[dict[str, Any]]:
    with get_connection() as connection:
        return fetch_templates(connection)


def get_template(code: str) -> dict[str, Any] | None:
    with get_connection() as connection:
        templates = fetch_templates(connection, code=code)
    return templates[0] if templates else None


def count_templates() -> int:
    with get_connection() as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM templates").fetchone()
    return int(row["total"]) if row else 0


def normalize_template_field_names(field_names: list[str]) -> list[str]:
    unique_names: list[str] = []
    seen: set[str] = set()
    for raw_name in field_names:
        field_name = str(raw_name or "").strip()
        if not field_name or field_name in seen:
            continue
        seen.add(field_name)
        unique_names.append(field_name)
    return unique_names


def update_template(
    code: str,
    *,
    name: str,
    type: str,
    description: str,
    field_names: list[str] | None = None,
) -> bool:
    with get_connection() as connection:
        template = connection.execute(
            "SELECT id FROM templates WHERE code = ?",
            (code,),
        ).fetchone()
        if template is None:
            return False

        cleaned_field_names = (
            normalize_template_field_names(field_names)
            if field_names is not None
            else None
        )
        if field_names is not None and not cleaned_field_names:
            return False

        connection.execute(
            "UPDATE templates SET name = ?, type = ?, description = ? WHERE code = ?",
            (name, type, description, code),
        )

        if cleaned_field_names is not None:
            existing_fields = connection.execute(
                """
                SELECT field_name, is_required
                FROM template_fields
                WHERE template_id = ?
                ORDER BY field_order, id
                """,
                (template["id"],),
            ).fetchall()
            required_by_name = {
                str(row["field_name"]): int(row["is_required"])
                for row in existing_fields
            }

            connection.execute(
                "DELETE FROM template_fields WHERE template_id = ?",
                (template["id"],),
            )
            connection.executemany(
                """
                INSERT INTO template_fields(template_id, field_name, field_order, is_required)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        template["id"],
                        field_name,
                        index,
                        required_by_name.get(field_name, 1),
                    )
                    for index, field_name in enumerate(cleaned_field_names, start=1)
                ],
            )

    return True


def delete_template(code: str) -> bool:
    with get_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM templates WHERE code = ?",
            (code,),
        )
    return cursor.rowcount > 0


def list_documents(limit: int | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT
            d.job_id,
            d.filename,
            d.filepath,
            d.status,
            d.section_code,
            d.template_code,
            d.llm_analysis_enabled,
            d.pages_count,
            d.file_size,
            d.works_count,
            d.exman_rows,
            d.op_rows,
            d.parse_success,
            d.created_at,
            d.updated_at,
            t.name AS template_name,
            h.rules_count,
            h.csv_exported,
            h.processed_at
        FROM documents d
        LEFT JOIN templates t ON t.code = d.template_code
        LEFT JOIN processing_history h ON h.document_id = d.id
        ORDER BY COALESCE(h.processed_at, d.updated_at, d.created_at) DESC
    """
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)

    with get_connection() as connection:
        rows = connection.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def list_processing_history(limit: int | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT
            d.job_id,
            d.filename,
            d.status,
            d.template_code,
            d.llm_analysis_enabled,
            t.name AS template_name,
            h.rules_count,
            h.csv_exported,
            h.processed_at
        FROM processing_history h
        JOIN documents d ON d.id = h.document_id
        LEFT JOIN templates t ON t.id = h.template_id
        ORDER BY h.processed_at DESC, h.id DESC
    """
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)

    with get_connection() as connection:
        rows = connection.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def replace_rules_for_job(job_id: str, rules: list[dict[str, str]], template_code: str) -> None:
    with get_connection() as connection:
        document = connection.execute(
            "SELECT id FROM documents WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if document is None:
            return

        template = connection.execute(
            "SELECT id FROM templates WHERE code = ?",
            (template_code,),
        ).fetchone()
        template_id = template["id"] if template else None

        connection.execute("DELETE FROM rules WHERE document_id = ?", (document["id"],))
        connection.executemany(
            """
            INSERT INTO rules(
                document_id, template_id,
                step_number, condition_text, result_text, action_text, reference_text,
                alarm_text, bsto_source, bsto_index, fault_short_name,
                system_name, documentation_text, work_name, sort_order
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    document["id"],
                    template_id,
                    rule.get("step_number", ""),
                    rule.get("condition_text", ""),
                    rule.get("result_text", ""),
                    rule.get("action_text", ""),
                    rule.get("reference_text", ""),
                    rule.get("alarm_text", ""),
                    rule.get("bsto_source", ""),
                    rule.get("bsto_index", ""),
                    rule.get("fault_short_name", ""),
                    rule.get("system_name", ""),
                    rule.get("documentation_text", ""),
                    rule.get("work_name", ""),
                    int(rule.get("sort_order", index)),
                )
                for index, rule in enumerate(rules, start=1)
            ],
        )


def list_rules(job_id: str, limit: int | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT
            r.id,
            r.step_number,
            r.condition_text,
            r.result_text,
            r.action_text,
            r.reference_text,
            r.alarm_text,
            r.bsto_source,
            r.bsto_index,
            r.fault_short_name,
            r.system_name,
            r.documentation_text,
            r.work_name,
            r.sort_order
        FROM rules r
        JOIN documents d ON d.id = r.document_id
        WHERE d.job_id = ?
        ORDER BY r.sort_order, r.id
    """
    params: list[Any] = [job_id]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)

    with get_connection() as connection:
        rows = connection.execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


def update_rule(job_id: str, rule_id: int, **fields: Any) -> bool:
    allowed_fields = {
        "step_number", "condition_text", "result_text", "action_text",
        "reference_text", "alarm_text", "bsto_source", "bsto_index",
        "fault_short_name", "system_name", "documentation_text",
        "work_name", "sort_order",
    }
    updates = {key: value for key, value in fields.items() if key in allowed_fields}
    if not updates:
        return False

    columns = [f"{column} = ?" for column in updates]
    with get_connection() as connection:
        cursor = connection.execute(
            f"""
            UPDATE rules
            SET {", ".join(columns)}
            WHERE document_id = (SELECT id FROM documents WHERE job_id = ?)
              AND id = ?
            """,
            list(updates.values()) + [job_id, rule_id],
        )
    return cursor.rowcount > 0


def delete_rule(job_id: str, rule_id: int) -> bool:
    with get_connection() as connection:
        cursor = connection.execute(
            """
            DELETE FROM rules
            WHERE document_id = (SELECT id FROM documents WHERE job_id = ?)
              AND id = ?
            """,
            (job_id, rule_id),
        )
    return cursor.rowcount > 0


def record_processing_history(
    *,
    job_id: str,
    template_code: str,
    rules_count: int,
    status: str,
    csv_exported: bool,
) -> None:
    with get_connection() as connection:
        document = connection.execute(
            "SELECT id FROM documents WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if document is None:
            return

        template = connection.execute(
            "SELECT id FROM templates WHERE code = ?",
            (template_code,),
        ).fetchone()
        template_id = template["id"] if template else None

        existing = connection.execute(
            "SELECT id FROM processing_history WHERE document_id = ?",
            (document["id"],),
        ).fetchone()

        if existing is None:
            # First write — set processed_at to now
            connection.execute(
                """
                INSERT INTO processing_history(document_id, template_id, rules_count, status, csv_exported)
                VALUES (?, ?, ?, ?, ?)
                """,
                (document["id"], template_id, rules_count, status, int(csv_exported)),
            )
        else:
            # Record already exists — update fields but preserve the original processed_at
            connection.execute(
                """
                UPDATE processing_history
                SET template_id = ?, rules_count = ?, status = ?, csv_exported = ?
                WHERE document_id = ?
                """,
                (template_id, rules_count, status, int(csv_exported), document["id"]),
            )

def normalize_proxy(proxy: str) -> str:
    """Convert any proxy format to scheme://user:pass@host:port."""
    proxy = proxy.strip()
    if not proxy:
        return proxy

    scheme = "http"
    rest = proxy
    if "://" in proxy:
        scheme, rest = proxy.split("://", 1)
        # Strip possible user@host leftover from a previous bad normalization
        if "@" in rest:
            return proxy  # already correct canonical form

    parts = rest.split(":")
    if len(parts) == 2:
        # host:port
        return f"{scheme}://{parts[0]}:{parts[1]}"
    if len(parts) == 4:
        # host:port:user:pass  (common copy-paste format)
        host, port, user, password = parts
        return f"{scheme}://{user}:{password}@{host}:{port}"
    if len(parts) == 3:
        # host:port:user — rare, return best-effort
        host, port, user = parts
        return f"{scheme}://{user}@{host}:{port}"
    return proxy


def delete_document(job_id: str) -> bool:
    with get_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM documents WHERE job_id = ?",
            (job_id,),
        )
    return cursor.rowcount > 0


def get_setting(key: str, default: str = "") -> str:
    with get_connection() as connection:
        row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_setting(key: str, value: str) -> None:
    with get_connection() as connection:
        connection.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_all_settings(keys: list[str] | None = None) -> dict[str, str]:
    with get_connection() as connection:
        if keys is not None:
            placeholders = ", ".join("?" for _ in keys)
            rows = connection.execute(
                f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
                keys,
            ).fetchall()
        else:
            rows = connection.execute("SELECT key, value FROM settings").fetchall()
    return {row["key"]: row["value"] for row in rows}

