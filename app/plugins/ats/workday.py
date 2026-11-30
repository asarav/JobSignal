"""Workday ATS connector (M2).

Workday boards are JavaScript applications, but they expose a CxS (candidate
experience services) JSON endpoint that the site itself uses:

- ``POST {host}/wday/cxs/{tenant}/{site}/jobs`` lists the postings,
- ``GET  {host}/wday/cxs/{tenant}/{site}{externalPath}`` returns one posting.

The host, tenant and site are taken from the board URL.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from urllib.parse import unquote

from app.domain.models.common import Ok, PortError, Result
from app.domain.models.context import ExecutionContext
from app.domain.models.http import HttpRequest
from app.domain.models.job import RawJob, RawJobRef
from app.domain.models.source import ConnectorCapabilities, MatchResult, PageSniff, SourceConfig
from app.plugins.ats.schema import listing_items

#: Workday board URLs begin with the locale (``en-US``, ``fr-CA``, ``ja``).
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2,4})?$")


class WorkdayConnector:
    id = "ats.workday"
    version = "1.0.0"
    capabilities = ConnectorCapabilities(
        list_jobs=True,
        get_job=True,
        network_hosts=("myworkdayjobs.com",),
    )

    def matches(self, url: str, sniff: PageSniff | None = None) -> MatchResult:
        lowered = url.lower()
        matched = "myworkdayjobs.com" in lowered or "myworkdaysite.com" in lowered
        return MatchResult(matched=matched, confidence=0.9 if matched else 0.0, ats_hint="workday")

    async def list_jobs(
        self, source: SourceConfig, ctx: ExecutionContext
    ) -> AsyncIterator[RawJobRef]:
        async def gen() -> AsyncIterator[RawJobRef]:
            host, tenant, site = _board(source)
            if not host:
                return
            url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
            response = await ctx.http.send(
                HttpRequest(
                    method="POST",
                    url=url,
                    json_body={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""},
                    headers={"content-type": "application/json"},
                )
            )
            if not isinstance(response, Ok):
                # Keep the upstream code (rate limited, server error, timeout,
                # robots refusal) instead of collapsing every cause into one
                # generic message the user cannot act on.
                error = response.error
                raise PortError(
                    code=error.code,
                    message=f"workday list failed: {error.message}",
                    retryable=error.retryable,
                    details={**dict(error.details), "url": url},
                )
            data = _json(response.value.body)
            for posting in listing_items(data, "jobPostings", ats="workday"):
                path = posting.get("externalPath") or ""
                yield RawJobRef(
                    source_id=source.id,
                    url=f"https://{host}{path}" if path else source.url,
                    source_posting_id=str(
                        posting.get("titleReqId") or posting.get("jobReqId") or path
                    ),
                    updated_at_hint=posting.get("postedOn"),
                )

        return gen()

    async def fetch_job(
        self, ref: RawJobRef, source: SourceConfig, ctx: ExecutionContext
    ) -> Result[RawJob, PortError]:
        host, tenant, site = _board(source)
        if not host:
            return Ok(RawJob(ref=ref, title=None, body_text=None, body_html=None, payload={}))
        path = _external_path(ref.url)
        url = f"https://{host}/wday/cxs/{tenant}/{site}{path}"
        response = await ctx.http.send(HttpRequest(method="GET", url=url))
        if not isinstance(response, Ok):
            return response
        data = _json(response.value.body)
        info = data.get("jobPostingInfo") if isinstance(data.get("jobPostingInfo"), dict) else data
        title = info.get("title")
        description = info.get("jobDescription")
        if not title or not description:
            # The CxS detail shape changed. Hand the public posting HTML to the
            # extraction pipeline (JSON-LD/static HTML) instead of returning an
            # empty posting that downstream would treat as a vanished job.
            page = await ctx.http.send(HttpRequest(method="GET", url=ref.url))
            if isinstance(page, Ok):
                html = page.value.body.decode("utf-8", errors="replace")
                return Ok(RawJob(ref=ref, title=None, body_text=None, body_html=html, payload={}))
            return page
        return Ok(
            RawJob(
                ref=ref,
                title=title,
                body_text=description,
                body_html=description,
                payload=info,
            )
        )


def _board(source: SourceConfig) -> tuple[str, str, str]:
    """Return ``(host, tenant, site)`` for a Workday board."""
    host, tenant, site = _board_from_url(source.url)
    if source.ats_tenant_key:
        tenant = source.ats_tenant_key
        site = site or tenant
    return host, tenant, site


def _board_from_url(url: str) -> tuple[str, str, str]:
    """Parse host, tenant and site out of a Workday board URL.

    The tenant is the host's subdomain (``{tenant}.wdN.myworkdayjobs.com``);
    the path carries the optional locale and the site.  Older code read the
    tenant from the path, which only worked while every source also carried
    ``ats_tenant_key``.  Some indexed URLs also end in an encoded space or
    newline, so the site is decoded and trimmed before it reaches CxS.
    """
    without_scheme = url.split("://", 1)[-1]
    host, _, path = without_scheme.partition("/")
    labels = host.split(".")
    tenant = labels[0] if labels else ""
    if re.fullmatch(r"wd\d+", tenant):
        tenant = ""
    segments = [segment for segment in path.split("/") if segment]
    # The first segment is the locale (en-US), then the site.
    if segments and _LOCALE_RE.match(segments[0]):
        segments = segments[1:]
    site = unquote(segments[0]).strip() if segments else ""
    if not tenant:
        tenant = site
    return host, tenant, site or tenant


def _external_path(url: str) -> str:
    """The path of a posting URL, without the CxS prefix."""
    without_scheme = url.split("://", 1)[-1]
    _, _, path = without_scheme.partition("/")
    return f"/{path}" if path else ""


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
