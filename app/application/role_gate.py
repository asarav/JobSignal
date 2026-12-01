"""One role-family gate for every surface that reads stored match results.

The ranked feed, the Matches tab, saved jobs and the resume analyses all read
``matching_results``.  Keeping the candidate's role families in one loader and
the caps in :mod:`app.domain.services.role_family` means no surface can present
a security-guard or cook posting as a strong fit for an engineering profile.
"""

from __future__ import annotations

import json
from typing import Any

from app.domain.services.role_family import (
    candidate_role_families,
    capped_fit,
    role_verdict,
    titles_from_profile,
)


def _parsed_version(version: Any) -> dict[str, Any]:
    raw = version.get("parsed_json") if isinstance(version, dict) else None
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


async def load_role_families(
    uow: Any, profile_id: str = "default"
) -> frozenset[str]:
    """Families implied by the profile's own titles; empty when unknown."""
    overrides = await uow.resumes.get_overrides(profile_id)
    profile = await uow.resumes.get_profile(profile_id)
    version_id = (
        str(profile.get("active_resume_version_id") or "") if profile else ""
    )
    version = await uow.resumes.get_version(version_id) if version_id else None
    return candidate_role_families(
        titles_from_profile(overrides, _parsed_version(version))
    )


def gated_fit(fit: float | None, title: str, families: frozenset[str]) -> float | None:
    """Apply the role ceiling to one stored fit for any read surface."""
    return capped_fit(fit, role_verdict(title, families))


def role_tier(title: str, families: frozenset[str]) -> int:
    """Sort key: 0 = own family, 1 = adjacent/unknown, 2 = unrelated.

    Every ordered surface uses this so a capped adjacent role and an
    unclassifiable title can never outrank the candidate's own family on a
    higher raw fit.
    """
    verdict = role_verdict(title, families)
    if verdict.relevance is None:
        return 1
    return 0 if verdict.relevance >= 1.0 else 1 if verdict.adjacent else 2
