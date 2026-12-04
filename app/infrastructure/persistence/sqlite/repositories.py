from __future__ import annotations

import dataclasses
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from app.domain.models.candidate import SearchProfile
from app.domain.models.enums import TaskStatus
from app.domain.models.identity import JobFingerprintSet
from app.domain.models.source import SourceConfig
from app.domain.models.tasks import BackgroundTask
from app.domain.services.fingerprints import to_signed64
from app.domain.services.hard_filters import apply_hard_filters
from app.domain.services.normalizer import normalize_title
from app.domain.services.search_query import fallback_expression, match_expressions
from app.infrastructure.persistence.sqlite.job_filters import compile_hard_filters
from app.shared.cpu import ESSENTIAL_EXECUTOR, UI_EXECUTOR, run_cpu

#: A search result's matched-text window.  ``snippet`` emphasises the
#: matched words and returns the head of the column when no window exists;
#: an empty body falls back to the start of the description.
_SNIPPET_SQL = (
    "COALESCE(NULLIF(trim(COALESCE("
    "snippet(jobs_fts, -1, '[', ']', ' … ', 12), '')), ''), "
    "substr(jobs.description_text, 1, 160)) AS snippet"
)


def _snippet_value(row: Any) -> str | None:
    """The snippet column of a search row, or ``None`` for other lists."""
    try:
        value = row["snippet"]
    except (IndexError, KeyError):
        return None
    return str(value) if value else None


def _is_fts_syntax_error(error: sqlite3.OperationalError) -> bool:
    """Whether FTS5 rejected one expression, rather than the database locking.

    Only a rejected expression may be retried with the plain-AND shape; a
    ``database is locked`` is a real failure and must surface.
    """
    message = str(error).lower()
    return "fts5:" in message or "syntax error" in message


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _exclusion(column: str, job_ids: Sequence[str] | None) -> tuple[str, list[str]]:
    """``column NOT IN (...)`` for suppressed/dismissed ids, or nothing."""
    wanted = [job_id for job_id in dict.fromkeys(job_ids or ()) if job_id]
    if not wanted:
        return "", []
    return f"{column} NOT IN ({','.join('?' for _ in wanted)})", wanted


def _feature_columns(features: Mapping[str, Any]) -> dict[str, Any]:
    """The indexed columns derived from a stored feature record."""
    experience = features.get("experience")
    if not isinstance(experience, Mapping):
        experience = {}

    def number(key: str) -> float | None:
        value = experience.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    return {
        "job_category": str(features.get("category") or "unknown"),
        "job_subcategory": str(features.get("subcategory") or "unknown"),
        "experience_min_years": number("min_years"),
        "experience_max_years": number("max_years"),
        "experience_leeway_years": number("leeway_years") or 0.0,
        "features_json": json.dumps(dict(features)),
        "features_version": str(features.get("version") or ""),
    }


class SqliteSettingsRepository:
    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn
        self._now = clock_now

    async def get(self, key: str) -> Mapping[str, object] | None:
        cur = await self._conn.execute(
            "SELECT value_json FROM app_settings WHERE key = ?", (key,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        data = json.loads(row[0])
        return data if isinstance(data, dict) else {"value": data}

    async def get_all(self) -> Mapping[str, Mapping[str, object]]:
        cur = await self._conn.execute("SELECT key, value_json FROM app_settings")
        rows = await cur.fetchall()
        result: dict[str, Mapping[str, object]] = {}
        for key, raw in rows:
            data = json.loads(raw)
            result[str(key)] = data if isinstance(data, dict) else {"value": data}
        return result

    async def put(
        self, key: str, value: Mapping[str, object], *, schema_version: int = 1
    ) -> None:
        now = self._now().strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = json.dumps(dict(value), sort_keys=True)
        await self._conn.execute(
            """
            INSERT INTO app_settings(key, value_json, schema_version, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value_json = excluded.value_json,
              schema_version = excluded.schema_version,
              updated_at = excluded.updated_at
            """,
            (key, payload, schema_version, now),
        )


class SqliteTaskRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    def _row(self, row: aiosqlite.Row) -> BackgroundTask:
        return BackgroundTask(
            id=row["id"],
            type=row["type"],
            status=TaskStatus(row["status"]),
            priority=row["priority"],
            params=json.loads(row["params_json"] or "{}"),
            progress=json.loads(row["progress_json"] or "{}"),
            error=json.loads(row["error_json"]) if row["error_json"] else None,
            created_at=_parse_dt(row["created_at"]),
            started_at=_parse_dt(row["started_at"]),
            finished_at=_parse_dt(row["finished_at"]),
            parent_task_id=row["parent_task_id"],
        )

    async def add(self, task: BackgroundTask) -> None:
        await self._save(task, insert=True)

    async def save(self, task: BackgroundTask) -> None:
        await self._save(task, insert=False)

    async def _save(self, task: BackgroundTask, *, insert: bool) -> None:
        def fmt(dt: datetime | None) -> str | None:
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None

        values = (
            task.type,
            task.status.value,
            task.priority,
            json.dumps(dict(task.params), sort_keys=True),
            json.dumps(dict(task.progress), sort_keys=True),
            json.dumps(dict(task.error), sort_keys=True) if task.error else None,
            fmt(task.created_at) or "",
            fmt(task.started_at),
            fmt(task.finished_at),
            task.parent_task_id,
            task.id,
        )
        if insert:
            await self._conn.execute(
                """
                INSERT INTO background_tasks(
                  type, status, priority, params_json, progress_json, error_json,
                  created_at, started_at, finished_at, parent_task_id, id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
        else:
            await self._conn.execute(
                """
                UPDATE background_tasks SET
                  type=?, status=?, priority=?, params_json=?, progress_json=?,
                  error_json=?, created_at=?, started_at=?, finished_at=?, parent_task_id=?
                WHERE id=?
                """,
                values,
            )

    async def get(self, task_id: str) -> BackgroundTask | None:
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT * FROM background_tasks WHERE id = ?", (task_id,)
        )
        row = await cur.fetchone()
        return self._row(row) if row else None

    async def list(
        self, *, status: str | None = None, limit: int = 50
    ) -> Sequence[BackgroundTask]:
        self._conn.row_factory = aiosqlite.Row
        if status:
            cur = await self._conn.execute(
                "SELECT * FROM background_tasks WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            )
        else:
            cur = await self._conn.execute(
                "SELECT * FROM background_tasks ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return [self._row(r) for r in await cur.fetchall()]

    async def mark_interrupted(self) -> int:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = await self._conn.execute(
            "UPDATE background_tasks SET status = ?, finished_at = ? "
            "WHERE status IN (?, ?)",
            ("interrupted", now, "queued", "running"),
        )
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


class SqlitePluginStateRepository:
    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn
        self._now = clock_now

    def _ts(self) -> str:
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def upsert_plugin(
        self,
        plugin_id: str,
        kind: str,
        version: str,
        api_version: str,
        *,
        enabled: bool = True,
        health: Mapping[str, object] | None = None,
    ) -> None:
        health_json = json.dumps(dict(health or {}), sort_keys=True)
        await self._conn.execute(
            """
            INSERT INTO plugin_registry(
                plugin_id, kind, version, api_version, enabled, health_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plugin_id) DO UPDATE SET
              kind=excluded.kind,
              version=excluded.version,
              api_version=excluded.api_version,
              health_json=excluded.health_json,
              updated_at=excluded.updated_at
            """,
            (plugin_id, kind, version, api_version, 1 if enabled else 0, health_json, self._ts()),
        )

    async def list_plugins(self) -> Sequence[Mapping[str, object]]:
        cur = await self._conn.execute(
            "SELECT plugin_id, kind, version, api_version, enabled, health_json "
            "FROM plugin_registry"
        )
        rows = await cur.fetchall()
        items: list[dict[str, object]] = []
        for plugin_id, kind, version, api_version, enabled, health_json in rows:
            items.append(
                {
                    "plugin_id": plugin_id,
                    "kind": kind,
                    "version": version,
                    "api_version": api_version,
                    "enabled": bool(enabled),
                    "health": json.loads(health_json or "{}"),
                }
            )
        return items

    async def set_enabled(self, plugin_id: str, enabled: bool) -> None:
        await self._conn.execute(
            "UPDATE plugin_registry SET enabled = ?, updated_at = ? WHERE plugin_id = ?",
            (1 if enabled else 0, self._ts(), plugin_id),
        )

    async def get_health(self, plugin_id: str) -> Mapping[str, object]:
        cur = await self._conn.execute(
            "SELECT health_json FROM plugin_registry WHERE plugin_id = ?", (plugin_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return {}
        return json.loads(row[0] or "{}")

    async def set_health(self, plugin_id: str, health: Mapping[str, object]) -> None:
        await self._conn.execute(
            "UPDATE plugin_registry SET health_json = ?, updated_at = ? WHERE plugin_id = ?",
            (json.dumps(dict(health), sort_keys=True), self._ts(), plugin_id),
        )

    async def set_health_many(
        self, health_by_plugin: Mapping[str, Mapping[str, object]]
    ) -> None:
        if not health_by_plugin:
            return
        stamp = self._ts()
        await self._conn.executemany(
            "UPDATE plugin_registry SET health_json = ?, updated_at = ? WHERE plugin_id = ?",
            [
                (json.dumps(dict(health), sort_keys=True), stamp, plugin_id)
                for plugin_id, health in health_by_plugin.items()
            ],
        )

    async def get_config(self, plugin_id: str) -> Mapping[str, object] | None:
        cur = await self._conn.execute(
            "SELECT config_json FROM plugin_config WHERE plugin_id = ?", (plugin_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        data = json.loads(row[0])
        return data if isinstance(data, dict) else {"value": data}

    async def set_config(self, plugin_id: str, config: Mapping[str, object]) -> None:
        await self._conn.execute(
            """
            INSERT INTO plugin_config(plugin_id, config_json, config_schema_version, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(plugin_id) DO UPDATE SET
              config_json = excluded.config_json,
              updated_at = excluded.updated_at
            """,
            (plugin_id, json.dumps(dict(config), sort_keys=True), self._ts()),
        )


class SqliteCompanyRepository:
    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now

    def _ts(self):
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def upsert(self, company_id, canonical_name, **fields):
        normalized = str(fields.get("normalized_name") or canonical_name.lower())
        domains = fields.get("domains", [])
        ats_tenants = fields.get("ats_tenants", [])
        aliases = fields.get("aliases", [])
        notes = fields.get("notes")
        website = fields.get("website")
        # A crawl can race the scheduler for the same company. Do the upsert
        # in one statement so the loser updates instead of failing UNIQUE.
        await self._conn.execute(
            """
            INSERT INTO companies(
              id, canonical_name, normalized_name, domains_json,
              ats_tenants_json, aliases_json, notes, website, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
              canonical_name = excluded.canonical_name,
              normalized_name = excluded.normalized_name,
              domains_json = excluded.domains_json,
              ats_tenants_json = excluded.ats_tenants_json,
              aliases_json = excluded.aliases_json,
              notes = excluded.notes,
              website = excluded.website
            """,
            (
                company_id,
                canonical_name,
                normalized,
                json.dumps(list(domains) if isinstance(domains, (list, tuple)) else []),
                json.dumps(list(ats_tenants) if isinstance(ats_tenants, (list, tuple)) else []),
                json.dumps(list(aliases) if isinstance(aliases, (list, tuple)) else []),
                notes,
                website,
                self._ts(),
            ),
        )

    async def get(self, company_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def find_by_name(self, normalized_name):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT id FROM companies WHERE normalized_name = ?", (normalized_name,))
        row = await cur.fetchone()
        return str(row["id"]) if row else None

    async def list(self):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM companies ORDER BY canonical_name")
        return [dict(r) for r in await cur.fetchall()]


class SqliteJobRepository:
    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now
        self._has_feature_columns: bool | None = None

    async def _supports_features(self) -> bool:
        """Whether the applied schema has the 0026 feature columns."""
        if self._has_feature_columns is None:
            cur = await self._conn.execute("PRAGMA table_info(jobs)")
            self._has_feature_columns = "job_category" in {
                str(row[1]) for row in await cur.fetchall()
            }
        return self._has_feature_columns

    async def _write_features(
        self, job_id: str, feature_values: Mapping[str, object]
    ) -> None:
        await self._conn.execute(
            """UPDATE jobs SET job_category=?, job_subcategory=?,
                 experience_min_years=?, experience_max_years=?,
                 experience_leeway_years=?, features_json=?, features_version=?
               WHERE id=?""",
            (
                feature_values["job_category"],
                feature_values["job_subcategory"],
                feature_values["experience_min_years"],
                feature_values["experience_max_years"],
                feature_values["experience_leeway_years"],
                feature_values["features_json"],
                feature_values["features_version"],
                job_id,
            ),
        )

    def _ts(self):
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def upsert(self, job_id, *, company_id, source_id, job, content_hash=None, updated_at_hint=None):
        from app.domain.models.job import NormalizedJob

        if isinstance(job, NormalizedJob):
            title = job.title
            normalized_title = job.normalized_title
            title_family = job.title_family
            description_text = job.description_text
            description_html = job.description_html
            locations = [dataclasses.asdict(loc) for loc in job.locations]
            workplace_type = job.workplace_type.value
            employment_type = job.employment_type.value
            seniority = job.seniority.value
            salary = dataclasses.asdict(job.salary) if job.salary else None
            posted_at = job.posted_at.strftime("%Y-%m-%dT%H:%M:%SZ") if job.posted_at else None
            source_posting_id = job.source_posting_id
            canonical_url = job.canonical_url
            original_urls = list(job.original_urls)
            features = dict(job.features)
            department = job.department or str(features.get("department") or "") or None
            required_skills = list(job.required_skills)
            preferred_skills = list(job.preferred_skills)
            extraction_status = job.extraction_status.value
            extraction_confidence = job.extraction_confidence
            requirements = dict(job.requirements)
            requirements_hash = str(requirements.get("analysis_hash") or "")
            field_confidence = dict(job.field_confidence)
            provenance = [dataclasses.asdict(p) for p in job.provenance]
            posting_status = job.posting_status_hint.value
            fetched_at = job.fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            title = getattr(job, "title", "")
            normalized_title = normalize_title(str(title))
            title_family = None
            description_text = getattr(job, "description_text", "")
            description_html = None
            locations = []
            workplace_type = getattr(job, "workplace_type", "unknown")
            if hasattr(workplace_type, "value"):
                workplace_type = workplace_type.value
            employment_type = getattr(job, "employment_type", "unknown")
            if hasattr(employment_type, "value"):
                employment_type = employment_type.value
            seniority = getattr(job, "seniority", "unknown")
            if hasattr(seniority, "value"):
                seniority = seniority.value
            salary = None
            posted_at = None
            source_posting_id = None
            canonical_url = getattr(job, "canonical_url", None) or ""
            original_urls = []
            features = dict(getattr(job, "features", {}) or {})
            if not features:
                requirements_payload = getattr(job, "requirements", {})
                if isinstance(requirements_payload, Mapping):
                    candidate = requirements_payload.get("features")
                    if isinstance(candidate, Mapping):
                        features = dict(candidate)
            department = str(features.get("department") or "") or None
            required_skills = list(getattr(job, "required_skills", []))
            preferred_skills = list(getattr(job, "preferred_skills", []))
            extraction_status = "complete"
            extraction_confidence = 1.0
            requirements = dict(getattr(job, "requirements", {}) or {})
            requirements_hash = str(requirements.get("analysis_hash") or "")
            field_confidence = {}
            provenance = []
            posting_status = getattr(job, "posting_status", "active")
            if hasattr(posting_status, "value"):
                posting_status = posting_status.value
            fetched_at = self._ts()

        feature_values = _feature_columns(features)
        now = self._ts()
        if updated_at_hint is None:
            updated_at_hint = getattr(job, "updated_at_hint", None)
        cur = await self._conn.execute("SELECT id FROM jobs WHERE canonical_url = ?", (canonical_url,))
        existing = await cur.fetchone()
        if existing is None:
            await self._conn.execute(
                """INSERT INTO jobs(id, company_id, title, normalized_title, title_family,
                  description_text, description_html, locations_json, workplace_type,
                  employment_type, seniority, salary_json, posted_at, source_id,
                  source_posting_id, canonical_url, original_urls_json, department,
                  required_skills_json, preferred_skills_json,
                  extraction_status, extraction_confidence, field_confidence_json,
                  provenance_json, posting_status, content_hash, first_seen_at,
                  last_seen_at, fetched_at, updated_at_hint, requirements_json,
                  requirements_hash, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO NOTHING""",
                (job_id, company_id, title, normalized_title, title_family, description_text, description_html,
                 json.dumps(locations), workplace_type, employment_type, seniority, json.dumps(salary) if salary else None,
                 posted_at, source_id, source_posting_id, canonical_url, json.dumps(original_urls), department,
                 json.dumps(required_skills), json.dumps(preferred_skills),
                 extraction_status, extraction_confidence, json.dumps(field_confidence),
                 json.dumps(provenance, default=str), posting_status, content_hash, now, now, fetched_at,
                 updated_at_hint, json.dumps(requirements), requirements_hash,
                 now, now),
            )
        else:
            await self._conn.execute(
                """UPDATE jobs SET company_id=?, title=?, normalized_title=?, title_family=?,
                  description_text=?, description_html=?, locations_json=?, workplace_type=?,
                  employment_type=?, seniority=?, salary_json=?, posted_at=?, source_id=?,
                  source_posting_id=?, original_urls_json=?, department=?,
                  required_skills_json=?, preferred_skills_json=?,
                  extraction_status=?, extraction_confidence=?, field_confidence_json=?,
                  provenance_json=?, posting_status=?, content_hash=?, last_seen_at=?,
                  fetched_at=?, updated_at_hint=?, requirements_json=?, requirements_hash=?,
                  updated_at=?
                WHERE canonical_url=?""",
                (company_id, title, normalized_title, title_family, description_text, description_html,
                 json.dumps(locations), workplace_type, employment_type, seniority, json.dumps(salary) if salary else None,
                 posted_at, source_id, source_posting_id, json.dumps(original_urls), department,
                 json.dumps(required_skills), json.dumps(preferred_skills),
                 extraction_status, extraction_confidence, json.dumps(field_confidence),
                 json.dumps(provenance, default=str), posting_status, content_hash, now,
                 fetched_at, updated_at_hint, json.dumps(requirements), requirements_hash, now, canonical_url),
            )
        if features and await self._supports_features():
            await self._write_features(job_id, feature_values)

    async def get(self, job_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        row = await cur.fetchone()
        return self._row(row) if row else None

    async def update_requirements(
        self,
        job_id: str,
        requirements: Mapping[str, object],
        requirements_hash: str,
        *,
        required_skills: Sequence[str] = (),
        preferred_skills: Sequence[str] = (),
        version: str = "",
        features: Mapping[str, object] | None = None,
    ) -> None:
        """Persist a fresh analyzer result without touching the posting body."""
        if features is None:
            candidate = requirements.get("features")
            feature_data = dict(candidate) if isinstance(candidate, Mapping) else {}
        else:
            feature_data = dict(features)
        feature_values = _feature_columns(feature_data)
        department = str(feature_data.get("department") or "") or None
        await self._conn.execute(
            """UPDATE jobs SET requirements_json=?, requirements_hash=?,
                 required_skills_json=?, preferred_skills_json=?,
                 department=?, job_category=?, job_subcategory=?,
                 experience_min_years=?, experience_max_years=?,
                 experience_leeway_years=?, features_json=?, features_version=?,
                 requirements_version=?, updated_at=?
               WHERE id=?""",
            (
                json.dumps(dict(requirements)),
                requirements_hash,
                json.dumps(list(required_skills)),
                json.dumps(list(preferred_skills)),
                department,
                feature_values["job_category"],
                feature_values["job_subcategory"],
                feature_values["experience_min_years"],
                feature_values["experience_max_years"],
                feature_values["experience_leeway_years"],
                feature_values["features_json"],
                feature_values["features_version"],
                version,
                self._ts(),
                job_id,
            ),
        )

    async def find_by_canonical_url(self, canonical_url):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT id FROM jobs WHERE canonical_url = ?", (canonical_url,))
        row = await cur.fetchone()
        return str(row["id"]) if row else None

    async def find_by_source_posting(self, source_id, source_posting_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT id FROM jobs WHERE source_id = ? AND source_posting_id = ?",
            (source_id, source_posting_id),
        )
        row = await cur.fetchone()
        return str(row["id"]) if row else None

    async def list(
        self, *, company_id=None, source_id=None, limit=50, offset=0, exclude_job_ids=None
    ):
        self._conn.row_factory = aiosqlite.Row
        clauses = []
        params = []
        if company_id:
            clauses.append("company_id = ?")
            params.append(company_id)
        if source_id:
            clauses.append("source_id = ?")
            params.append(source_id)
        exclusion, excluded = _exclusion("id", exclude_job_ids)
        if exclusion:
            clauses.append(exclusion)
            params.extend(excluded)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.extend([limit, offset])
        cur = await self._conn.execute(
            f"SELECT * FROM jobs{where} ORDER BY last_seen_at DESC, id LIMIT ? OFFSET ?",
            tuple(params),
        )
        return [self._row(r) for r in await cur.fetchall()]

    async def list_for_sources(self, source_ids, *, limit=50):
        """Up to ``limit`` postings per source in one query per 500 sources."""
        self._conn.row_factory = aiosqlite.Row
        grouped: dict[str, list[dict[str, object]]] = {
            str(source_id): [] for source_id in source_ids
        }
        wanted = [source_id for source_id in dict.fromkeys(source_ids) if source_id]
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = await self._conn.execute(
                f"SELECT * FROM jobs WHERE source_id IN ({placeholders}) "
                "ORDER BY source_id, last_seen_at DESC",
                tuple(chunk),
            )
            for row in await cur.fetchall():
                bucket = grouped.setdefault(str(row["source_id"]), [])
                if len(bucket) < limit:
                    bucket.append(self._row(row))
        return grouped

    async def clear_provenance_note(self, job_id, note):
        """Remove ``note`` from every provenance entry of a job."""
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT provenance_json FROM jobs WHERE id = ?", (job_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return False
        try:
            entries = json.loads(row["provenance_json"] or "[]")
        except ValueError:
            return False
        if not isinstance(entries, list):
            return False
        changed = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            notes = entry.get("notes")
            if isinstance(notes, list) and note in notes:
                entry["notes"] = [value for value in notes if value != note]
                changed = True
        if not changed:
            return False
        await self._conn.execute(
            "UPDATE jobs SET provenance_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(entries, default=str), self._ts(), job_id),
        )
        return True

    async def _search_with(self, fts_query, *, limit, offset, exclude_job_ids):
        exclusion, excluded = _exclusion("jobs.id", exclude_job_ids)
        where = "jobs_fts MATCH ?" + (f" AND {exclusion}" if exclusion else "")
        cur = await self._conn.execute(
            "SELECT jobs.*, "
            + _SNIPPET_SQL
            + " FROM jobs_fts JOIN jobs ON jobs.rowid = jobs_fts.rowid "
            f"WHERE {where} "
            # Title and company decide relevance more than body prose; the
            # fourth weight covers extracted requirements (FTS5 column order).
            "ORDER BY bm25(jobs_fts, 8.0, 1.0, 4.0, 1.5), jobs.rowid "
            "LIMIT ? OFFSET ?",
            (fts_query, *excluded, limit, offset),
        )
        return [self._row(r) for r in await cur.fetchall()]

    async def search(self, query, *, limit=50, offset=0, exclude_job_ids=None):
        self._conn.row_factory = aiosqlite.Row
        strict, relaxed = match_expressions(query)
        if not strict:
            return []

        async def run(fts_query: str):
            """Run one expression, retrying once with the plain-AND shape."""
            try:
                return await self._search_with(
                    fts_query, limit=limit, offset=offset, exclude_job_ids=exclude_job_ids
                )
            except sqlite3.OperationalError as error:
                # A NEAR() or other syntax the installed SQLite rejects must
                # degrade to a search that still returns rows.
                if not _is_fts_syntax_error(error):
                    raise
                fallback = fallback_expression(query)
                if not fallback or fallback == fts_query:
                    return []
                try:
                    return await self._search_with(
                        fallback,
                        limit=limit,
                        offset=offset,
                        exclude_job_ids=exclude_job_ids,
                    )
                except sqlite3.OperationalError as retry_error:
                    if not _is_fts_syntax_error(retry_error):
                        raise
                    return []

        rows = await run(strict)
        # "python kafka" should still show python roles when no posting names
        # both.  The fallback only runs when the strict query returned nothing.
        if not rows and relaxed:
            rows = await run(relaxed)
        return rows

    async def filtered_page(
        self,
        filters,
        *,
        query=None,
        source_id=None,
        company_id=None,
        limit=50,
        offset=0,
        exclude_job_ids=None,
        order_by_posted=False,
    ):
        """Return ``(page, total)`` for hard filters, counted by SQLite.

        Filters that depend on data not stored on a job row fall back to the
        exhaustive Python scan, keeping the fast path from changing semantics.
        """
        compiled = compile_hard_filters(filters)
        if compiled is None:
            return await self._filtered_scan(
                filters,
                query=query,
                source_id=source_id,
                company_id=company_id,
                limit=limit,
                offset=offset,
                exclude_job_ids=exclude_job_ids,
                order_by_posted=order_by_posted,
            )

        conditions, params = compiled
        if source_id:
            conditions.append("jobs.source_id = ?")
            params.append(source_id)
        if company_id:
            conditions.append("jobs.company_id = ?")
            params.append(company_id)
        exclusion, excluded = _exclusion("jobs.id", exclude_job_ids)
        if exclusion:
            conditions.append(exclusion)
            params.extend(excluded)

        base_conditions = list(conditions)
        base_params = list(params)

        async def page_with(fts_query: str | None):
            page_conditions = list(base_conditions)
            page_params = list(base_params)
            if fts_query is not None:
                from_sql = "FROM jobs_fts JOIN jobs ON jobs.rowid = jobs_fts.rowid"
                page_conditions.insert(0, "jobs_fts MATCH ?")
                page_params.insert(0, fts_query)
                order = (
                    "ORDER BY bm25(jobs_fts, 8.0, 1.0, 4.0, 1.5), jobs.rowid"
                )
            else:
                from_sql = "FROM jobs"
                order = (
                    "ORDER BY COALESCE(jobs.posted_at, jobs.first_seen_at) DESC, "
                    "jobs.id"
                    if order_by_posted
                    else "ORDER BY jobs.last_seen_at DESC, jobs.id"
                )
            where = (
                " WHERE " + " AND ".join(page_conditions)
                if page_conditions
                else ""
            )
            self._conn.row_factory = aiosqlite.Row
            count_cur = await self._conn.execute(
                f"SELECT COUNT(*) {from_sql}{where}", tuple(page_params)
            )
            count_row = await count_cur.fetchone()
            total = int(count_row[0]) if count_row else 0
            select_sql = (
                f"SELECT jobs.*, {_SNIPPET_SQL} "
                if fts_query is not None
                else "SELECT jobs.* "
            )
            page_cur = await self._conn.execute(
                f"{select_sql}{from_sql}{where} {order} LIMIT ? OFFSET ?",
                (*page_params, limit, offset),
            )
            # Decoding 2,000 job rows (each with several JSON columns) is CPU
            # work; doing it inline held the IPC reader while the shell polled
            # status.
            raw_rows = await page_cur.fetchall()
            return await run_cpu(
                UI_EXECUTOR, lambda: [self._row(r) for r in raw_rows]
            ), total

        if query:
            strict, relaxed = match_expressions(query)
            if not strict:
                return [], 0

            async def page_search(fts_query: str):
                """Page one expression, retrying once with the plain-AND shape."""
                try:
                    return await page_with(fts_query)
                except sqlite3.OperationalError as error:
                    if not _is_fts_syntax_error(error):
                        raise
                    fallback = fallback_expression(query)
                    if not fallback or fallback == fts_query:
                        return [], 0
                    try:
                        return await page_with(fallback)
                    except sqlite3.OperationalError as retry_error:
                        if not _is_fts_syntax_error(retry_error):
                            raise
                        return [], 0

            rows, total = await page_search(strict)
            if total == 0 and relaxed:
                rows, total = await page_search(relaxed)
            return rows, total
        return await page_with(None)

    async def _filtered_scan(
        self,
        filters,
        *,
        query=None,
        source_id=None,
        company_id=None,
        limit=50,
        offset=0,
        exclude_job_ids=None,
        order_by_posted=False,
    ):
        """Exhaustive, bounded-memory fallback for Python-only filters."""
        page = []
        total = 0
        scan_offset = 0
        while True:
            if query:
                batch = await self.search(
                    query, limit=500, offset=scan_offset, exclude_job_ids=exclude_job_ids
                )
            else:
                batch = await self.list(
                    source_id=source_id,
                    company_id=company_id,
                    limit=500,
                    offset=scan_offset,
                    exclude_job_ids=exclude_job_ids,
                )
            if not batch:
                break
            excluded_set = set(exclude_job_ids or ())
            for row in apply_hard_filters(batch, filters):
                if source_id and row.get("source_id") != source_id:
                    continue
                if company_id and row.get("company_id") != company_id:
                    continue
                if excluded_set and row.get("id") in excluded_set:
                    continue
                if total >= offset and len(page) < limit:
                    page.append(row)
                total += 1
            if len(batch) < 500:
                break
            scan_offset += len(batch)
        if order_by_posted:
            page.sort(
                key=lambda row: str(
                    row.get("posted_at") or row.get("first_seen_at") or ""
                ),
                reverse=True,
            )
        return page, total

    def _row(self, row: aiosqlite.Row) -> dict[str, object]:
        """Return the job with its JSON columns decoded."""
        return {
            "id": row["id"],
            "company_id": row["company_id"],
            "title": row["title"],
            "normalized_title": row["normalized_title"],
            "title_family": row["title_family"],
            "description_text": row["description_text"],
            "description_html": row["description_html"],
            "locations": json.loads(row["locations_json"] or "[]"),
            "workplace_type": row["workplace_type"],
            "employment_type": row["employment_type"],
            "seniority": row["seniority"],
            "salary": json.loads(row["salary_json"]) if row["salary_json"] else None,
            "posted_at": row["posted_at"],
            "source_id": row["source_id"],
            "source_posting_id": row["source_posting_id"],
            "canonical_url": row["canonical_url"],
            "original_urls": json.loads(row["original_urls_json"] or "[]"),
            "snippet": _snippet_value(row),
            "department": row["department"],
            "job_category": row["job_category"],
            "job_subcategory": row["job_subcategory"],
            "experience_min_years": row["experience_min_years"],
            "experience_max_years": row["experience_max_years"],
            "experience_leeway_years": row["experience_leeway_years"],
            "features": json.loads(row["features_json"] or "{}"),
            "features_version": row["features_version"],
            "required_skills": json.loads(row["required_skills_json"] or "[]"),
            "preferred_skills": json.loads(row["preferred_skills_json"] or "[]"),
            "requirements": json.loads(row["requirements_json"] or "{}"),
            "requirements_hash": row["requirements_hash"],
            "extraction_status": row["extraction_status"],
            "extraction_confidence": row["extraction_confidence"],
            "field_confidence": json.loads(row["field_confidence_json"] or "{}"),
            "provenance": json.loads(row["provenance_json"] or "[]"),
            "posting_status": row["posting_status"],
            "content_hash": row["content_hash"],
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
            "fetched_at": row["fetched_at"],
            "updated_at_hint": row["updated_at_hint"],
        }

    async def count(self, *, exclude_job_ids=None, first_seen_after=None):
        exclusion, excluded = _exclusion("id", exclude_job_ids)
        clauses = [exclusion] if exclusion else []
        params: list[Any] = list(excluded)
        if first_seen_after is not None:
            clauses.append("first_seen_at > ?")
            params.append(first_seen_after.strftime("%Y-%m-%dT%H:%M:%SZ"))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = await self._conn.execute(
            f"SELECT COUNT(*) FROM jobs{where}", tuple(params)
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def skill_document_frequencies(self) -> dict[str, int]:
        """Count distinct postings per skill across the stored corpus."""
        cur = await self._conn.execute(
            """
            SELECT value AS skill, COUNT(DISTINCT job_id) AS documents
            FROM (
              SELECT id AS job_id, required_skills_json AS skills FROM jobs
              UNION ALL
              SELECT id AS job_id, preferred_skills_json AS skills FROM jobs
            ), json_each(skills)
            GROUP BY value
            """
        )
        rows = await cur.fetchall()
        return {str(row[0]): int(row[1]) for row in rows if row[0] is not None}

    async def recent_description_texts(
        self, *, since: datetime, limit: int = 2000
    ) -> list[str]:
        """Descriptions from the recent-posting pool, newest first."""
        cutoff = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = await self._conn.execute(
            """
            SELECT description_text
            FROM jobs
            WHERE first_seen_at >= ?
              AND description_text IS NOT NULL
              AND length(trim(description_text)) > 0
            -- rowid is insertion order: newest postings without sorting 27k
            -- rows, and the cutoff still enforces the recent window.
            ORDER BY rowid DESC
            LIMIT ?
            """,
            (cutoff, max(1, int(limit))),
        )
        return [str(row[0]) for row in await cur.fetchall() if row[0]]

    async def mark_not_seen(self, source_id, seen_ids, cutoff, threshold=2, min_spacing_hours=24):

        ts = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
        # All jobs for this source.
        cur = await self._conn.execute(
            "SELECT id FROM jobs WHERE source_id = ?", (source_id,)
        )
        all_ids = [r[0] for r in await cur.fetchall()]
        missing = [jid for jid in all_ids if jid not in (seen_ids or [])]
        removed_count = 0
        for jid in missing:
            # record a not_seen observation
            await self._conn.execute(
                "INSERT INTO job_observations(id, job_id, source_id, observed_at, posting_status, details_json) VALUES (?,?,?,?,?,?)",
                (str(__import__("uuid").uuid4()), jid, source_id, ts, "not_seen", "{}"),
            )
            # count consecutive trailing not_seen observations
            cur2 = await self._conn.execute(
                "SELECT observed_at, posting_status FROM job_observations WHERE job_id = ? ORDER BY observed_at DESC",
                (jid,),
            )
            rows = await cur2.fetchall()
            streak = 0
            first_ts = None
            last_ts = None
            for r in rows:
                if r[1] == "not_seen":
                    streak += 1
                    if first_ts is None:
                        first_ts = r[0]
                    last_ts = r[0]
                else:
                    break
            if streak >= threshold and first_ts and last_ts:
                # spacing check
                try:
                    t_first = __import__("datetime").datetime.fromisoformat(first_ts.replace("Z", "+00:00"))
                    t_last = __import__("datetime").datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
                    if abs((t_first - t_last).total_seconds()) >= min_spacing_hours * 3600:
                        await self._conn.execute(
                            "UPDATE jobs SET posting_status='removed', last_seen_at=? WHERE id=?",
                            (ts, jid),
                        )
                        removed_count += 1
                except ValueError:
                    pass
        await self._conn.commit()
        return removed_count

    async def add_relation(self, job_id, related_job_id, relation, confidence=1.0, evidence=None, created_by="user"):
        import datetime
        import json
        import uuid

        await self._conn.execute(
            "INSERT INTO job_relations(id, job_id, related_job_id, relation, confidence, evidence_json, created_at, created_by) VALUES (?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), job_id, related_job_id, relation, float(confidence),
             json.dumps(list(evidence or [])),
             datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
             created_by),
        )
        await self._conn.commit()

    async def list_relations(self, job_id):
        import aiosqlite
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT * FROM job_relations WHERE job_id=? OR related_job_id=?", (job_id, job_id)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def remove_relation(self, job_id, related_job_id, relation):
        """Remove a relation in either direction (merge/unmerge pairs)."""
        cur = await self._conn.execute(
            "DELETE FROM job_relations WHERE relation=? AND "
            "((job_id=? AND related_job_id=?) OR (job_id=? AND related_job_id=?))",
            (relation, job_id, related_job_id, related_job_id, job_id),
        )
        return cur.rowcount or 0

    async def relation_job_ids(self):
        """Every job id that appears on either side of a relation."""
        cur = await self._conn.execute(
            "SELECT job_id FROM job_relations UNION "
            "SELECT related_job_id FROM job_relations"
        )
        return [str(row[0]) for row in await cur.fetchall()]

    async def list_by_ids(self, job_ids):
        self._conn.row_factory = aiosqlite.Row
        wanted = [str(job_id) for job_id in dict.fromkeys(job_ids) if job_id]
        if not wanted:
            return []
        out: list[dict[str, object]] = []
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = await self._conn.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders})", tuple(chunk)
            )
            out.extend(self._row(row) for row in await cur.fetchall())
        return out

    async def saved_page(
        self,
        *,
        view="ready",
        query=None,
        sort="rank",
        limit=25,
        offset=0,
        profile_id="default",
    ):
        """Saved jobs with filters, ordering and counts applied in SQL."""
        self._conn.row_factory = aiosqlite.Row
        where = ["s.state = 'saved'"]
        values: list[object] = []
        if view == "ready":
            where.append("NOT EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id)")
        text = (query or "").strip().lower()
        if text:
            where.append(
                "(lower(j.title) LIKE ? OR lower(COALESCE(c.canonical_name, '')) LIKE ?)"
            )
            like = f"%{text}%"
            values.extend([like, like])
        clause = " AND ".join(where)
        if sort == "newest":
            order = "COALESCE(j.posted_at, j.first_seen_at, '') DESC, j.title"
            order_values: list[object] = []
        elif sort == "company":
            order = "lower(COALESCE(c.canonical_name, '')), j.title"
            order_values = []
        else:
            order = (
                "COALESCE((SELECT m.fit_score FROM matching_results m "
                "WHERE m.job_id = j.id AND m.candidate_profile_id = ? "
                "ORDER BY m.evaluated_at DESC LIMIT 1), -1) DESC, j.title"
            )
            order_values = [profile_id]
        base = (
            "FROM jobs j "
            "JOIN job_user_state s ON s.job_id = j.id "
            "LEFT JOIN companies c ON c.id = j.company_id "
            f"WHERE {clause}"
        )
        cur = await self._conn.execute(
            "SELECT COUNT(*) " + base, tuple(values)
        )
        total_row = await cur.fetchone()
        total = int(total_row[0]) if total_row is not None else 0
        cur = await self._conn.execute(
            "SELECT j.*, c.canonical_name AS company_name, "
            "EXISTS (SELECT 1 FROM applications a WHERE a.job_id = j.id) AS tracked "
            + base
            + f" ORDER BY {order} LIMIT ? OFFSET ?",
            tuple(values + order_values + [int(limit), int(offset)]),
        )
        rows: list[dict[str, object]] = []
        for row in await cur.fetchall():
            data = self._row(row)
            data["tracked"] = bool(row["tracked"])
            data["company_name"] = row["company_name"]
            rows.append(data)
        return rows, total

    async def touch(self, job_id, seen_at):
        """Refresh ``last_seen_at`` for a repost/alias hit."""
        await self._conn.execute(
            "UPDATE jobs SET last_seen_at=? WHERE id=?",
            (seen_at.strftime("%Y-%m-%dT%H:%M:%SZ"), job_id),
        )


class SqliteObservationRepository:
    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now

    async def add(self, *, job_id, source_id, observed_at, posting_status, details=None):
        await self._conn.execute(
            "INSERT INTO job_observations(id, job_id, source_id, observed_at, posting_status, details_json) VALUES (?,?,?,?,?,?)",
            (str(uuid.uuid4()), job_id, source_id, observed_at.strftime("%Y-%m-%dT%H:%M:%SZ"), posting_status, json.dumps(dict(details or {}), sort_keys=True)),
        )

    async def list_for_job(self, job_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM job_observations WHERE job_id = ? ORDER BY observed_at DESC", (job_id,))
        return [dict(r) for r in await cur.fetchall()]


class SqliteCrawlRunRepository:
    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now

    def _ts(self):
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def create(self, run_id, source_id, started_at):
        await self._conn.execute(
            "INSERT INTO crawl_runs(id, source_id, status, started_at, stats_json) VALUES (?,?,?,?,?)",
            (run_id, source_id, "running", started_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "{}"),
        )

    async def finish(self, run_id, *, status, finished_at, stats, error=None):
        await self._conn.execute(
            "UPDATE crawl_runs SET status=?, finished_at=?, stats_json=?, error=? WHERE id=?",
            (status, finished_at.strftime("%Y-%m-%dT%H:%M:%SZ"), json.dumps(dict(stats)), error, run_id),
        )

    async def get(self, run_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM crawl_runs WHERE id = ?", (run_id,))
        row = await cur.fetchone()
        return self._row(row) if row else None

    async def list(self, *, source_id=None, limit=50):
        self._conn.row_factory = aiosqlite.Row
        if source_id:
            cur = await self._conn.execute("SELECT * FROM crawl_runs WHERE source_id = ? ORDER BY started_at DESC LIMIT ?", (source_id, limit))
        else:
            cur = await self._conn.execute("SELECT * FROM crawl_runs ORDER BY started_at DESC LIMIT ?", (limit,))
        return [self._row(r) for r in await cur.fetchall()]

    async def last_started_by_source(self):
        cur = await self._conn.execute(
            "SELECT source_id, MAX(started_at) FROM crawl_runs GROUP BY source_id"
        )
        rows = await cur.fetchall()
        return {str(row[0]): str(row[1]) for row in rows if row[1] is not None}

    async def latest_start(self, source_id: str) -> str | None:
        """One source's last attempt, served by ``idx_crawl_runs_source``.

        The per-source scheduler asks this on every tick; a full GROUP BY made
        each tick cost more as the run history grew.
        """
        cur = await self._conn.execute(
            "SELECT MAX(started_at) FROM crawl_runs WHERE source_id = ?", (source_id,)
        )
        row = await cur.fetchone()
        return str(row[0]) if row and row[0] is not None else None

    async def status_snapshot(self):
        """Latest run, running count and that run's error in one read."""
        cur = await self._conn.execute(
            """
            SELECT
              (SELECT started_at FROM crawl_runs
                ORDER BY started_at DESC LIMIT 1) AS started_at,
              (SELECT finished_at FROM crawl_runs
                ORDER BY started_at DESC LIMIT 1) AS finished_at,
              (SELECT COUNT(*) FROM crawl_runs WHERE status = 'running') AS running,
              -- The latest run's own error, not the latest error ever
              -- recorded: a failure from days ago must not outlive the pass
              -- that replaced it (the status line showed a stale
              -- plugin.circuit_open error long after the crawls recovered).
              (SELECT error FROM crawl_runs
                ORDER BY started_at DESC LIMIT 1) AS last_error
            """
        )
        row = await cur.fetchone()
        if row is None:
            return None, 0, None
        latest = (
            {"started_at": row["started_at"], "finished_at": row["finished_at"]}
            if row["started_at"] is not None
            else None
        )
        return latest, int(row["running"]), row["last_error"]

    async def count_running(self) -> int:
        cur = await self._conn.execute(
            "SELECT COUNT(*) FROM crawl_runs WHERE status = 'running'"
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def latest_error(self) -> str | None:
        """The most recent failure recorded on a run, for the status line."""
        cur = await self._conn.execute(
            "SELECT error FROM crawl_runs WHERE error IS NOT NULL "
            "ORDER BY started_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
        return str(row[0]) if row and row[0] else None

    async def mark_interrupted(self) -> int:
        """Close crawl runs that were running when the worker stopped."""
        cur = await self._conn.execute(
            "UPDATE crawl_runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'",
            (self._now().strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        return cur.rowcount or 0

    def _row(self, row: aiosqlite.Row) -> dict[str, object]:
        """Return the run with decoded stats (the column is ``stats_json``)."""
        return {
            "id": row["id"],
            "source_id": row["source_id"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "stats": json.loads(row["stats_json"] or "{}"),
            "error": row["error"],
        }


# ---------------------------------------------------------------------------
# M1 discovery repositories
# ---------------------------------------------------------------------------


#: The Sources page: one index range on ``idx_sources_page`` (archived_at,
#: discovered, created_at, id) yields the 500 rows in display order, with no
#: sort.  Only the columns the screen renders are selected: the extraction
#: limits and the tenant key are crawl-path data, and decoding 500 of them on
#: every visit was measurable on a 59k catalogue.
SOURCE_PAGE_SQL = """
    SELECT id, url, kind, company_id, connector_id, enabled,
           extraction_order, schedule_json, catalog, discovered
    FROM sources WHERE archived_at IS NULL
    ORDER BY discovered ASC, created_at ASC, id ASC LIMIT ?
"""

#: One row, served by the covering ``idx_sources_archived`` index.
SOURCE_PAGE_COUNT_SQL = "SELECT COUNT(*) FROM sources WHERE archived_at IS NULL"

#: The per-source scheduler only needs the id and the schedule mapping.  The
#: partial ``idx_sources_scheduling`` index (migration 0021) holds exactly the
#: enabled working set in this order, so every source edit resyncs from a
#: bounded index page instead of materialising the working set's full rows.
SOURCE_SCHEDULING_SQL = """
    SELECT id, schedule_json
    FROM sources INDEXED BY idx_sources_scheduling
    WHERE archived_at IS NULL AND enabled = 1 AND catalog = 0
    ORDER BY discovered ASC, created_at ASC, id ASC LIMIT ?
"""

#: Registry totals for a status poll.  Each number is an index range rather
#: than a scan of the catalogue: the working set and the catalogue are seeks on
#: ``idx_sources_catalog(catalog, enabled, archived_at)``, and the whole-table
#: total is a plain count over the narrow ``idx_sources_archived`` entries.
#: A single CASE aggregate over the 59k rows cost 3.5x more, because every row
#: paid for three expression evaluations.
#:
#: ``catalog`` is CHECK-constrained to 0/1 (migration 0020), so ``active`` plus
#: ``catalogue`` is exactly the live enabled total; the repository returns it as
#: ``enabled`` rather than scanning a third time.
SOURCE_COUNTS_SQL = """
    SELECT
      (SELECT COUNT(*) FROM sources) AS total,
      (SELECT COUNT(*) FROM sources
        WHERE catalog = 0 AND enabled = 1 AND archived_at IS NULL) AS active,
      (SELECT COUNT(*) FROM sources
        WHERE catalog = 1 AND enabled = 1 AND archived_at IS NULL) AS catalogue
"""
#: Status needs the counts plus the "ever crawled" working-set figure; adding
#: the fourth aggregate here avoids a second round trip on every cold poll.
SOURCE_STATUS_SQL = """
    SELECT
      (SELECT COUNT(*) FROM sources) AS total,
      (SELECT COUNT(*) FROM sources
        WHERE catalog = 0 AND enabled = 1 AND archived_at IS NULL) AS active,
      (SELECT COUNT(*) FROM sources
        WHERE catalog = 1 AND enabled = 1 AND archived_at IS NULL) AS catalogue,
      (SELECT COUNT(*) FROM sources s
        WHERE s.archived_at IS NULL AND s.enabled = 1 AND s.catalog = 0
          AND EXISTS (SELECT 1 FROM crawl_runs r WHERE r.source_id = s.id)) AS started,
      (SELECT COUNT(*) FROM jobs) AS postings
"""


class SqliteSourceRepository:
    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn
        self._now = clock_now

    def _ts(self) -> str:
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def add(self, source: SourceConfig) -> None:
        await self._conn.execute(
            """
            INSERT INTO sources(id, url, kind, company_id, connector_id, ats_tenant_key,
              enabled, extraction_order, limits_json, schedule_json, catalog, discovered,
              created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source.id,
                source.url,
                source.kind,
                source.company_id,
                source.connector_id,
                source.ats_tenant_key,
                1 if source.enabled else 0,
                json.dumps(list(source.extraction_order)),
                json.dumps(dict(source.limits)),
                json.dumps(dict(source.schedule)),
                1 if source.catalog else 0,
                1 if source.discovered else 0,
                self._ts(),
                self._ts(),
            ),
        )

    async def get(self, source_id: str) -> SourceConfig | None:
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        return self._row(row)

    async def list(
        self,
        *,
        enabled_only: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        catalog_only: bool = False,
    ) -> Sequence[SourceConfig]:
        self._conn.row_factory = aiosqlite.Row
        # An archived source is history: its jobs and runs stay, it is just no
        # longer scheduled, listed or crawled.  Discovery asks for them only to
        # avoid registering a board the user already removed.
        if archived_only:
            query = "SELECT * FROM sources WHERE archived_at IS NOT NULL"
        elif include_archived:
            query = "SELECT * FROM sources WHERE 1 = 1"
        else:
            query = "SELECT * FROM sources WHERE archived_at IS NULL"
        if enabled_only:
            query += " AND enabled = 1"
        if catalog_only:
            query += " AND catalog = 0"
        cur = await self._conn.execute(query)
        return [self._row(r) for r in await cur.fetchall()]

    async def identities(self) -> list[tuple[str, str | None, str | None]]:
        """(url, connector_id, tenant) for every board, archived included."""
        cur = await self._conn.execute(
            "SELECT url, connector_id, ats_tenant_key FROM sources"
        )
        rows = [
            (str(row[0]), row[1], row[2]) for row in await cur.fetchall()
        ]
        await cur.close()
        return rows

    async def page(self, *, limit: int = 500) -> tuple[Sequence[SourceConfig], int]:
        """The first page of sources for the UI, manual boards first.

        Rendering tens of thousands of seed boards was never useful; the page
        is what the Sources screen shows and the ordering is decided in SQL.
        """
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(SOURCE_PAGE_SQL, (int(limit),))
        raw_rows = await cur.fetchall()
        rows = await run_cpu(
            ESSENTIAL_EXECUTOR,
            lambda: [
                SourceConfig(
                    id=row["id"],
                    url=row["url"],
                    kind=row["kind"],
                    company_id=row["company_id"],
                    connector_id=row["connector_id"],
                    enabled=bool(row["enabled"]),
                    extraction_order=tuple(
                        json.loads(row["extraction_order"] or "[]")
                    ),
                    schedule=json.loads(row["schedule_json"] or "{}"),
                    catalog=bool(row["catalog"]),
                    discovered=bool(row["discovered"]),
                )
                for row in raw_rows
            ]
        )
        total = await self._conn.execute(SOURCE_PAGE_COUNT_SQL)
        count_row = await total.fetchone()
        await total.close()
        await cur.close()
        return rows, int(count_row[0]) if count_row else 0

    async def scheduling(self, limit: int) -> list[tuple[str, dict[str, object]]]:
        """Ids and schedules of the enabled working set, manual boards first.

        The scheduler never reads the row's limits, extraction order or tenant
        key, so a resync after a source edit must not decode them for every
        board in the working set.
        """
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(SOURCE_SCHEDULING_SQL, (int(limit),))
        rows = await cur.fetchall()
        await cur.close()
        return [
            (str(row["id"]), dict(json.loads(row["schedule_json"] or "{}")))
            for row in rows
        ]

    async def counts(self) -> dict[str, int]:
        """Registry totals as index ranges (status polls use this)."""
        cur = await self._conn.execute(SOURCE_COUNTS_SQL)
        row = await cur.fetchone()
        await cur.close()
        if row is None:
            return {"total": 0, "enabled": 0, "active": 0, "catalogue": 0}
        active = int(row["active"])
        catalogue = int(row["catalogue"])
        return {
            "total": int(row["total"]),
            # Every live enabled board is in exactly one of the two ranges.
            "enabled": active + catalogue,
            "active": active,
            "catalogue": catalogue,
        }

    async def active_started(self) -> int:
        """Active boards that have had at least one crawl attempt."""
        cur = await self._conn.execute(
            """
            SELECT COUNT(*) FROM sources s
            WHERE s.archived_at IS NULL AND s.enabled = 1 AND s.catalog = 0
              AND EXISTS (SELECT 1 FROM crawl_runs r WHERE r.source_id = s.id)
            """
        )
        row = await cur.fetchone()
        await cur.close()
        return int(row[0]) if row else 0

    async def status_totals(self) -> tuple[dict[str, int], int]:
        cur = await self._conn.execute(SOURCE_STATUS_SQL)
        row = await cur.fetchone()
        await cur.close()
        if row is None:
            return {"total": 0, "enabled": 0, "active": 0, "catalogue": 0}, 0
        active = int(row["active"])
        catalogue = int(row["catalogue"])
        return (
            {
                "total": int(row["total"]),
                "enabled": active + catalogue,
                "active": active,
                "catalogue": catalogue,
                "postings": int(row["postings"]),
            },
            int(row["started"]),
        )

    async def due_page(
        self, limit: int, *, never_started_only: bool = False
    ) -> Sequence[tuple[SourceConfig, str | None]]:
        """Active boards ordered stalest-first, selected in SQL.

        Returns each board with its last attempt so the caller can apply the
        board's own interval without a second query.  The join is served by
        ``idx_crawl_runs_source(source_id, started_at)``.
        """
        self._conn.row_factory = aiosqlite.Row
        clause = " AND r.last_at IS NULL" if never_started_only else ""
        cur = await self._conn.execute(
            f"""
            SELECT s.*, r.last_at FROM sources s
            LEFT JOIN (
              SELECT source_id, MAX(started_at) AS last_at
              FROM crawl_runs GROUP BY source_id
            ) r ON r.source_id = s.id
            WHERE s.archived_at IS NULL AND s.enabled = 1 AND s.catalog = 0{clause}
            ORDER BY COALESCE(r.last_at, '') ASC
            LIMIT ?
            """,
            (int(limit),),
        )
        rows = [(self._row(r), r["last_at"]) for r in await cur.fetchall()]
        await cur.close()
        return rows

    async def activate_catalog(self, limit: int) -> int:
        """Promote the best catalogue boards into the crawl working set."""
        cur = await self._conn.execute(
            """
            UPDATE sources SET catalog = 0, updated_at = ?
            WHERE id IN (
              SELECT id FROM sources
              WHERE archived_at IS NULL AND enabled = 1 AND catalog = 1
                AND json_extract(schedule_json, '$.probe_status') = 'hiring'
              ORDER BY COALESCE(json_extract(schedule_json, '$.observed_postings'), 0) DESC,
                       created_at ASC
              LIMIT ?
            )
            """,
            (self._ts(), int(limit)),
        )
        await cur.close()
        return cur.rowcount or 0

    async def set_enabled(self, source_id: str, enabled: bool) -> None:
        await self._conn.execute(
            "UPDATE sources SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, self._ts(), source_id),
        )

    async def save(self, source: SourceConfig) -> None:
        await self._conn.execute(
            """
            UPDATE sources SET url=?, kind=?, company_id=?, connector_id=?, ats_tenant_key=?,
              enabled=?, extraction_order=?, limits_json=?, schedule_json=?,
              catalog=?, discovered=?, updated_at=?
            WHERE id=?
            """,
            (
                source.url,
                source.kind,
                source.company_id,
                source.connector_id,
                source.ats_tenant_key,
                1 if source.enabled else 0,
                json.dumps(list(source.extraction_order)),
                json.dumps(dict(source.limits)),
                json.dumps(dict(source.schedule)),
                1 if source.catalog else 0,
                1 if source.discovered else 0,
                self._ts(),
                source.id,
            ),
        )

    async def save_many(self, sources: Sequence[SourceConfig]) -> None:
        """One UPDATE per batch; tiering can touch a thousand boards a pass."""
        if not sources:
            return
        stamp = self._ts()
        rows = [
            (
                source.url,
                source.kind,
                source.company_id,
                source.connector_id,
                source.ats_tenant_key,
                1 if source.enabled else 0,
                json.dumps(list(source.extraction_order)),
                json.dumps(dict(source.limits)),
                json.dumps(dict(source.schedule)),
                1 if source.catalog else 0,
                1 if source.discovered else 0,
                stamp,
                source.id,
            )
            for source in sources
        ]
        await self._conn.executemany(
            """
            UPDATE sources SET url=?, kind=?, company_id=?, connector_id=?, ats_tenant_key=?,
              enabled=?, extraction_order=?, limits_json=?, schedule_json=?,
              catalog=?, discovered=?, updated_at=?
            WHERE id=?
            """,
            rows,
        )

    async def delete(self, source_id: str) -> None:
        """Archive the source; deleting the row would orphan its history."""
        await self._conn.execute(
            "UPDATE sources SET archived_at = ?, enabled = 0, updated_at = ? WHERE id = ?",
            (self._ts(), self._ts(), source_id),
        )

    def _row(self, row: aiosqlite.Row) -> SourceConfig:
        return SourceConfig(
            id=row["id"],
            url=row["url"],
            kind=row["kind"],
            company_id=row["company_id"],
            connector_id=row["connector_id"],
            ats_tenant_key=row["ats_tenant_key"],
            enabled=bool(row["enabled"]),
            extraction_order=tuple(json.loads(row["extraction_order"] or "[]")),
            limits=json.loads(row["limits_json"] or "{}"),
            schedule=json.loads(row["schedule_json"] or "{}"),
            archived=row["archived_at"] is not None,
            catalog=bool(row["catalog"]),
            discovered=bool(row["discovered"]),
        )


class SqliteCrawlEventRepository:
    """Append-only log of crawl outcomes that are not counts (spec §6.6)."""

    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn
        self._now = clock_now

    async def record(
        self,
        *,
        run_id: str,
        at: Any,
        level: str,
        code: str,
        message: str,
        url: str | None = None,
        plugin_id: str | None = None,
        data: Any = None,
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO crawl_events(
              id, crawl_run_id, at, level, code, message, url, plugin_id, data_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"evt_{uuid.uuid4().hex[:16]}",
                run_id,
                at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                level,
                code,
                message,
                url,
                plugin_id,
                json.dumps(dict(data or {})),
            ),
        )

    async def list_for_run(
        self, run_id: str, *, limit: int = 200
    ) -> Sequence[Mapping[str, Any]]:
        cur = await self._conn.execute(
            "SELECT * FROM crawl_events WHERE crawl_run_id = ? ORDER BY at, id LIMIT ?",
            (run_id, limit),
        )
        return [dict(row) for row in await cur.fetchall()]


class SqliteDedupRepository:
    """Fingerprint history and repost events (spec §7.2 / §7.4)."""

    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn
        self._now = clock_now

    def _ts(self) -> str:
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def add_fingerprint(
        self,
        job_id: str,
        fingerprint: JobFingerprintSet,
        *,
        snapshot_id: str | None,
        created_at: datetime,
    ) -> None:
        # (job_id, created_at) is the primary key and created_at has second
        # resolution, so a job that reaches the writer twice in one second - two
        # sources in the same batch, or a board listing a posting twice - used to
        # fail the whole crawl with a UNIQUE violation. Keep the newest set for
        # that second instead of aborting.
        await self._conn.execute(
            """
            INSERT INTO job_fingerprints(
              job_id, snapshot_id, desc_exact_hash, desc_simhash64, desc_minhash,
              title_key, location_key, algo_version, created_at, ats_key, url_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, created_at) DO UPDATE SET
              snapshot_id = excluded.snapshot_id,
              desc_exact_hash = excluded.desc_exact_hash,
              desc_simhash64 = excluded.desc_simhash64,
              desc_minhash = excluded.desc_minhash,
              title_key = excluded.title_key,
              location_key = excluded.location_key,
              algo_version = excluded.algo_version,
              ats_key = excluded.ats_key,
              url_key = excluded.url_key
            """,
            (
                job_id,
                snapshot_id,
                fingerprint.desc_exact_hash,
                to_signed64(fingerprint.desc_simhash64),
                json.dumps(list(fingerprint.desc_minhash)).encode("utf-8"),
                fingerprint.title_key,
                fingerprint.location_key,
                "fingerprints.v1",
                created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                fingerprint.ats_key,
                fingerprint.url_key,
            ),
        )

    async def candidate_fingerprints(
        self, company_id: str, *, limit: int = 200
    ) -> Sequence[Mapping[str, object]]:
        """Each recent job of the company with its latest fingerprint."""
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            """
            SELECT jf.job_id, jf.desc_exact_hash, jf.desc_simhash64,
                   jf.desc_minhash, jf.title_key, jf.location_key,
                   jf.ats_key, jf.url_key, j.canonical_url, j.company_id,
                   j.title_family, j.department, j.salary_json, j.posted_at,
                   j.source_posting_id, j.source_id, j.required_skills_json,
                   j.preferred_skills_json
            FROM job_fingerprints AS jf
            JOIN jobs AS j ON j.id = jf.job_id
            WHERE j.company_id = ?
              AND jf.created_at = (
                SELECT MAX(created_at) FROM job_fingerprints WHERE job_id = jf.job_id
              )
            ORDER BY jf.created_at DESC
            LIMIT ?
            """,
            (company_id, limit),
        )
        return [dict(row) for row in await cur.fetchall()]

    async def add_repost_event(
        self,
        *,
        job_id: str,
        previous_alias_id: str | None,
        new_alias_id: str | None,
        detected_at: datetime,
        repost_class: str,
        confidence: float,
        url_changed: bool = False,
        ats_id_changed: bool = False,
        posted_date_reset: bool = False,
        material: bool = False,
        evidence: Sequence[str] = (),
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO repost_events(
              id, job_id, previous_alias_id, new_alias_id, detected_at, class,
              confidence, url_changed, ats_id_changed, posted_date_reset,
              material, evidence_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"repost_{uuid.uuid4().hex[:12]}",
                job_id,
                previous_alias_id,
                new_alias_id,
                detected_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                repost_class,
                float(confidence),
                1 if url_changed else 0,
                1 if ats_id_changed else 0,
                1 if posted_date_reset else 0,
                1 if material else 0,
                json.dumps(list(evidence)),
            ),
        )

    async def list_repost_events(
        self, job_id: str
    ) -> Sequence[Mapping[str, object]]:
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT * FROM repost_events WHERE job_id = ? ORDER BY detected_at DESC",
            (job_id,),
        )
        return [dict(row) for row in await cur.fetchall()]

    async def count_repost_events(
        self, job_ids: Sequence[str]
    ) -> Mapping[str, int]:
        """Repost counts for a batch of jobs: analytics only needs the number."""
        wanted = [str(value) for value in job_ids if value]
        if not wanted:
            return {}
        placeholders = ", ".join("?" * len(wanted))
        cur = await self._conn.execute(
            "SELECT job_id, COUNT(*) FROM repost_events "
            f"WHERE job_id IN ({placeholders}) GROUP BY job_id",
            tuple(wanted),
        )
        return {str(job_id): int(count) for job_id, count in await cur.fetchall()}


class SqliteSnapshotRepository:
    """Append-only snapshots: one row per observed content change."""

    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now

    async def add(self, *, job_id, content_hash, snapshot, created_at):
        await self._conn.execute(
            "INSERT INTO job_snapshots(id, job_id, content_hash, snapshot_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                f"snap_{uuid.uuid4().hex[:12]}",
                job_id,
                content_hash,
                json.dumps(dict(snapshot), sort_keys=True, default=str),
                created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )

    async def list_for_job(self, job_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT * FROM job_snapshots WHERE job_id = ? ORDER BY created_at DESC",
            (job_id,),
        )
        return [dict(r) for r in await cur.fetchall()]


class SqliteAliasRepository:
    """Alternative URLs that point at the same job."""

    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now

    async def add(self, *, job_id, alias_url, alias_source_id, created_at):
        await self._conn.execute(
            "INSERT OR IGNORE INTO job_aliases(id, job_id, alias_url, alias_source_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                f"alias_{uuid.uuid4().hex[:12]}",
                job_id,
                alias_url,
                alias_source_id,
                created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )

    async def find_by_url(self, alias_url):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT job_id FROM job_aliases WHERE alias_url = ?", (alias_url,)
        )
        row = await cur.fetchone()
        return str(row["job_id"]) if row else None

    async def remove(self, job_id, alias_url):
        cur = await self._conn.execute(
            "DELETE FROM job_aliases WHERE job_id = ? AND alias_url = ?",
            (job_id, alias_url),
        )
        return bool(cur.rowcount)

    async def list_for_job(self, job_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute(
            "SELECT * FROM job_aliases WHERE job_id = ? ORDER BY created_at DESC", (job_id,)
        )
        return [dict(r) for r in await cur.fetchall()]


class SqliteSearchProfileRepository:
    def __init__(self, conn, clock_now):
        self._conn = conn
        self._now = clock_now

    def _ts(self):
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    def _row(self, row):
        self._conn.row_factory = aiosqlite.Row
        return SearchProfile(
            id=row["id"],
            name=row["name"],
            candidate_profile_id=row["candidate_profile_id"] or "",
            scoring_config_id=row["scoring_config_id"],
            ranking_policy=row["ranking_policy"],
            hard_filters=json.loads(row["hard_filters_json"] or "{}"),
            preferences=json.loads(row["preferences_json"] or "{}"),
        )

    async def add(self, profile):
        now = self._ts()
        await self._conn.execute(
            "INSERT INTO search_profiles(id, name, candidate_profile_id, scoring_config_id, "
            "ranking_policy, hard_filters_json, preferences_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                profile.id,
                profile.name,
                profile.candidate_profile_id,
                profile.scoring_config_id,
                profile.ranking_policy,
                json.dumps(dict(profile.hard_filters), sort_keys=True),
                json.dumps(dict(profile.preferences), sort_keys=True),
                now,
                now,
            ),
        )

    async def get(self, profile_id):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM search_profiles WHERE id = ?", (profile_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        return self._row(row)

    async def list(self):
        self._conn.row_factory = aiosqlite.Row
        cur = await self._conn.execute("SELECT * FROM search_profiles ORDER BY name")
        rows = await cur.fetchall()
        return [self._row(r) for r in rows]

    async def save(self, profile):
        now = self._ts()
        await self._conn.execute(
            "UPDATE search_profiles SET name=?, candidate_profile_id=?, scoring_config_id=?, "
            "ranking_policy=?, hard_filters_json=?, preferences_json=?, updated_at=? "
            "WHERE id=?",
            (
                profile.name,
                profile.candidate_profile_id,
                profile.scoring_config_id,
                profile.ranking_policy,
                json.dumps(dict(profile.hard_filters), sort_keys=True),
                json.dumps(dict(profile.preferences), sort_keys=True),
                now,
                profile.id,
            ),
        )

    async def delete(self, profile_id):
        await self._conn.execute("DELETE FROM search_profiles WHERE id = ?", (profile_id,))
