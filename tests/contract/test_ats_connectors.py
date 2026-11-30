"""Contract: the SmartRecruiters, Workday and iCIMS connectors (M2)."""

from __future__ import annotations

import json

import pytest
from app.domain.models.common import Ok, PortError
from app.domain.models.context import CancellationToken, ExecutionContext
from app.domain.models.http import HttpRequest, HttpResponse
from app.domain.models.source import SourceConfig
from app.plugins.ats.icims import IcmsConnector
from app.plugins.ats.smartrecruiters import SmartRecruitersConnector
from app.plugins.ats.ultipro import UltiproConnector
from app.plugins.ats.workday import WorkdayConnector
from tests.support.fakes import FakeClock, FakeHttpClient, FakeStructuredLogger


def _ctx(http: FakeHttpClient) -> ExecutionContext:
    return ExecutionContext(
        task_id="contract", clock=FakeClock(), http=http, logger=FakeStructuredLogger(),
        cancel=CancellationToken(), deadline=None, config={},
    )


def _response(url: str, payload: dict) -> HttpResponse:
    return HttpResponse(
        status=200,
        url=url,
        headers={"content-type": "application/json"},
        body=json.dumps(payload).encode(),
        elapsed_ms=5,
    )


@pytest.mark.asyncio
async def test_smartrecruiters_lists_and_fetches_postings():
    list_url = "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100"
    detail_url = "https://api.smartrecruiters.com/v1/companies/acme/postings/101"
    http = FakeHttpClient(
        {
            list_url: _response(
                list_url,
                {
                    "content": [
                        {
                            "id": 101,
                            "name": "Platform Engineer",
                            "ref": "https://jobs.smartrecruiters.com/acme/101",
                            "releasedDate": "2026-01-01",
                        }
                    ],
                    "total": 1,
                },
            ),
            detail_url: _response(
                detail_url,
                {
                    "id": 101,
                    "name": "Platform Engineer",
                    "jobDescription": "<p>Build platforms</p>",
                    "typeOfEmployment": "FULLTIME",
                },
            ),
        }
    )
    connector = SmartRecruitersConnector()
    assert connector.matches("https://jobs.smartrecruiters.com/acme").matched is True

    source = SourceConfig(
        id="s1", url="https://jobs.smartrecruiters.com/acme", kind="ats",
        connector_id="ats.smartrecruiters", ats_tenant_key="acme",
    )
    refs = [ref async for ref in await connector.list_jobs(source, _ctx(http))]
    assert len(refs) == 1
    assert refs[0].source_posting_id == "101"

    result = await connector.fetch_job(refs[0], source, _ctx(http))
    assert isinstance(result, Ok)
    assert result.value.title == "Platform Engineer"
    assert result.value.body_text == "<p>Build platforms</p>"
    assert result.value.payload["typeOfEmployment"] == "FULLTIME"


@pytest.mark.asyncio
async def test_workday_lists_and_fetches_postings():
    host = "wd3.myworkdayjobs.com"
    list_url = f"https://{host}/wday/cxs/acme/acme/jobs"
    detail_url = f"https://{host}/wday/cxs/acme/acme/en-US/acme/Data-Engineer_R-123"
    http = FakeHttpClient(
        {
            list_url: _response(
                list_url,
                {
                    "jobPostings": [
                        {
                            "title": "Data Engineer",
                            "externalPath": "/en-US/acme/Data-Engineer_R-123",
                            "locationsText": "Berlin",
                        }
                    ],
                    "total": 1,
                },
            ),
            detail_url: _response(
                detail_url,
                {
                    "jobPostingInfo": {
                        "title": "Data Engineer",
                        "jobDescription": "<p>Own the models</p>",
                    }
                },
            ),
        }
    )
    connector = WorkdayConnector()
    assert connector.matches(f"https://{host}/en-US/acme").matched is True

    source = SourceConfig(
        id="s1", url=f"https://{host}/en-US/acme", kind="ats",
        connector_id="ats.workday", ats_tenant_key="acme",
    )
    refs = [ref async for ref in await connector.list_jobs(source, _ctx(http))]
    assert len(refs) == 1
    assert refs[0].url.endswith("/en-US/acme/Data-Engineer_R-123")

    result = await connector.fetch_job(refs[0], source, _ctx(http))
    assert isinstance(result, Ok)
    assert result.value.title == "Data Engineer"
    assert result.value.body_text == "<p>Own the models</p>"


def test_workday_board_url_uses_host_tenant_and_path_site():
    """The locale is not the tenant; the host subdomain is."""
    from app.plugins.ats.workday import _board_from_url

    for locale in ("en-US", "en-us", "fr-CA"):
        host, tenant, site = _board_from_url(
            f"https://acme.wd5.myworkdayjobs.com/{locale}/AcmeCareers"
        )
        assert host == "acme.wd5.myworkdayjobs.com"
        assert tenant == "acme"
        assert site == "AcmeCareers"

    # A site suffix picked up from an indexed URL must not reach CxS as
    # whitespace; both forms resolve to the same board.
    assert _board_from_url(
        "https://cdpqfiliales.wd10.myworkdayjobs.com/"
        "en-US/CDPQ-Infra%20"
    ) == ("cdpqfiliales.wd10.myworkdayjobs.com", "cdpqfiliales", "CDPQ-Infra")


@pytest.mark.asyncio
async def test_workday_list_preserves_the_upstream_failure():
    """A 429 is reported as rate limiting, not an opaque connector failure."""
    from app.domain.models.common import Err

    class _RateLimitedHttp:
        async def send(self, req):  # noqa: ANN001, ANN202 - test double
            return Err(
                PortError(
                    code="http.rate_limited",
                    message="HTTP 429 from acme.wd5.myworkdayjobs.com",
                    retryable=True,
                    details={"status": 429, "host": "acme.wd5.myworkdayjobs.com"},
                )
            )

    source = SourceConfig(
        id="s1",
        url="https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers",
        kind="ats",
        connector_id="ats.workday",
        ats_tenant_key="acme",
    )
    with pytest.raises(PortError) as caught:
        async for _ in await WorkdayConnector().list_jobs(source, _ctx(_RateLimitedHttp())):
            pass

    assert caught.value.code == "http.rate_limited"
    assert "workday list failed" in caught.value.message
    assert "429" in caught.value.message
    assert caught.value.retryable is True
    assert caught.value.details["status"] == 429
    assert caught.value.details["url"].endswith("/wday/cxs/acme/AcmeCareers/jobs")


@pytest.mark.asyncio
async def test_icims_lists_postings_from_the_search_page():
    search_url = "https://careers.acme.icims.com/jobs/search?search=&limit=100"
    html = """
    <html><body>
      <ul>
        <li><a href="/job/12345/Software-Engineer">Software Engineer</a></li>
        <li><a href="/job/12346/Data-Engineer">Data Engineer</a></li>
        <li><a href="/about">About us</a></li>
      </ul>
    </body></html>
    """
    http = FakeHttpClient(
        {
            search_url: HttpResponse(
                status=200, url=search_url, headers={"content-type": "text/html"},
                body=html.encode(), elapsed_ms=5,
            )
        }
    )
    connector = IcmsConnector()
    assert connector.matches("https://careers.acme.icims.com/jobs").matched is True

    source = SourceConfig(
        id="s1", url="https://careers.acme.icims.com/jobs", kind="ats",
        connector_id="ats.icims",
    )
    refs = [ref async for ref in await connector.list_jobs(source, _ctx(http))]
    assert len(refs) == 2
    assert refs[0].url == "https://careers.acme.icims.com/job/12345/Software-Engineer"


@pytest.mark.asyncio
async def test_icims_lists_postings_from_an_iframe_portal():
    """Current portals render an outer shell; the list lives in the iframe."""
    shell_url = "https://careers-acme.icims.com/jobs/search?search=&limit=100&in_iframe=1"
    iframe_url = "https://careers-acme.icims.com/jobs/search?ss=1&in_iframe=1"
    shell = '<html><body><span id="icims_iframe_span"></span></body></html>'
    iframe = """
    <html><body>
      <a href="/jobs/search?pr=1&amp;in_iframe=1">Next</a>
      <a href="/jobs/intro?in_iframe=1">Intro</a>
      <a href="/jobs/login?loginOnly=1&amp;in_iframe=1">Login</a>
      <a href="/jobs/12345/software-engineer/job?in_iframe=1">Software Engineer</a>
      <a href="/jobs/12346/data-engineer/job?in_iframe=1">Data Engineer</a>
    </body></html>
    """
    http = FakeHttpClient(
        {
            shell_url: HttpResponse(
                status=200, url=shell_url, headers={"content-type": "text/html"},
                body=shell.encode(), elapsed_ms=5,
            ),
            iframe_url: HttpResponse(
                status=200, url=iframe_url, headers={"content-type": "text/html"},
                body=iframe.encode(), elapsed_ms=5,
            ),
        }
    )
    source = SourceConfig(
        id="s1", url="https://careers-acme.icims.com", kind="ats",
        connector_id="ats.icims",
    )

    refs = [ref async for ref in await IcmsConnector().list_jobs(source, _ctx(http))]

    assert [ref.url for ref in refs] == [
        "https://careers-acme.icims.com/jobs/12345/software-engineer/job?in_iframe=1",
        "https://careers-acme.icims.com/jobs/12346/data-engineer/job?in_iframe=1",
    ]


@pytest.mark.asyncio
async def test_icims_returns_the_job_page_html_for_the_pipeline():
    job_url = "https://careers.acme.icims.com/job/12345/Software-Engineer"
    html = """
    <html><head><script type="application/ld+json">
    {"@type":"JobPosting","title":"Software Engineer",
     "description":"Build the product."}
    </script></head><body></body></html>
    """
    http = FakeHttpClient(
        {
            job_url: HttpResponse(
                status=200, url=job_url, headers={"content-type": "text/html"},
                body=html.encode(), elapsed_ms=5,
            )
        }
    )
    connector = IcmsConnector()
    from app.domain.models.job import RawJobRef
    from app.domain.models.source import SourceConfig

    source = SourceConfig(id="s1", url="https://careers.acme.com/jobs", kind="ats", connector_id="ats.icims")
    result = await connector.fetch_job(
        RawJobRef(source_id="s1", url=job_url), source, _ctx(http)
    )
    assert isinstance(result, Ok)
    assert "Software Engineer" in (result.value.body_html or "")


@pytest.mark.asyncio
async def test_connector_posts_the_workday_search_body():
    """The Workday listing uses a POST body; the connector must send it."""
    list_url = "https://wd3.myworkdayjobs.com/wday/cxs/acme/acme/jobs"
    http = FakeHttpClient({list_url: _response(list_url, {"jobPostings": []})})
    connector = WorkdayConnector()
    source = SourceConfig(
        id="s1", url="https://wd3.myworkdayjobs.com/en-US/acme", kind="ats",
        connector_id="ats.workday", ats_tenant_key="acme",
    )

    refs = [ref async for ref in await connector.list_jobs(source, _ctx(http))]
    assert refs == []
    request = http.sent[0]
    assert isinstance(request, HttpRequest)
    assert request.method == "POST"
    assert request.json_body is not None
    assert request.json_body["limit"] == 20


ULTIPRO_BASE = (
    "https://recruiting.ultipro.com/ACME01/JobBoard/"
    "6b442184-52a5-4635-8db5-5aa4bed2a563"
)


async def test_ultipro_lists_and_fetches_postings():
    """UKG Pro lists via LoadSearchResults and embeds the detail JSON in HTML."""
    list_url = f"{ULTIPRO_BASE}/JobBoardView/LoadSearchResults"
    detail_url = f"{ULTIPRO_BASE}/OpportunityDetail?opportunityId=abc"
    detail_html = """
    <html><body><script>
      var opportunity = new US.Opportunity.CandidateOpportunityDetail({
        "Id":"abc","Title":"Platform Engineer","FullTime":true,
        "Description":"<p>Build {platforms} and \\"tools\\".</p>",
        "Locations":[{"LocalizedName":null,"Address":{"City":"Austin",
          "State":{"Code":"TX"},"Country":{"Name":"United States"}}}],
        "PostedDate":"2026-11-01T00:00:00Z","RequisitionNumber":"REQ-7"
      });
    </script></body></html>
    """
    http = FakeHttpClient(
        {
            list_url: _response(
                list_url,
                {
                    "opportunities": [
                        {
                            "Id": "abc",
                            "Title": "Platform Engineer",
                            "PostedDate": "2026-11-01T00:00:00Z",
                            "Locations": [
                                {
                                    "LocalizedName": "Acme",
                                    "Address": {
                                        "City": "Austin",
                                        "State": {"Code": "TX"},
                                        "Country": {"Name": "United States"},
                                    },
                                }
                            ],
                        }
                    ],
                    "totalCount": 1,
                },
            ),
            detail_url: HttpResponse(
                status=200, url=detail_url, headers={"content-type": "text/html"},
                body=detail_html.encode(), elapsed_ms=5,
            ),
        }
    )
    connector = UltiproConnector()
    assert connector.matches(ULTIPRO_BASE).matched is True

    source = SourceConfig(
        id="s1", url=ULTIPRO_BASE, kind="ats", connector_id="ats.ultipro",
    )
    refs = [ref async for ref in await connector.list_jobs(source, _ctx(http))]
    assert len(refs) == 1
    assert refs[0].source_posting_id == "abc"
    assert refs[0].url == detail_url
    assert refs[0].updated_at_hint == "2026-11-01T00:00:00Z"

    request = http.sent[0]
    assert request.method == "POST"
    assert request.json_body is not None
    assert request.json_body["opportunitySearch"]["Skip"] == 0  # type: ignore[index]

    result = await connector.fetch_job(refs[0], source, _ctx(http))
    assert isinstance(result, Ok)
    assert result.value.title == "Platform Engineer"
    # Braces and quotes inside the description do not break the JSON parser.
    assert "Build {platforms}" in (result.value.body_text or "")
    assert result.value.payload["employmentType"] == "FULL_TIME"
    assert result.value.payload["locations"] == ["Austin, TX"]
    assert result.value.payload["requisitionNumber"] == "REQ-7"


def test_classifier_maps_ukg_pro_urls_to_the_connector():
    from app.domain.services.classifier import classify_url

    connector_id, confidence = classify_url(ULTIPRO_BASE)

    assert connector_id == "ats.ultipro"
    assert confidence == 0.9


def test_ultipro_only_matches_job_board_urls():
    connector = UltiproConnector()
    assert connector.matches("https://www.ultipro.com/pricing").matched is False
    assert connector.matches("https://recruiting.ultipro.com/ACME01").matched is False


async def test_ultipro_rejects_a_source_without_a_board_id():
    source = SourceConfig(
        id="s1", url="https://recruiting.ultipro.com/ACME01", kind="ats",
        connector_id="ats.ultipro",
    )
    with pytest.raises(PortError):
        [ref async for ref in await UltiproConnector().list_jobs(source, _ctx(FakeHttpClient()))]
