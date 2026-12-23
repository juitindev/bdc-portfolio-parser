"""Tests for the MCP server: offline query functions plus one real stdio session."""
import asyncio
import csv
import sys

import pytest

from bdc_parser import mcp_server as m
from bdc_parser.paths import schedule_csv, top10_csv


def _csv_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def test_list_bdcs_reports_fdus_units_and_source():
    fdus = next(b for b in m.list_bdcs().bdcs if b.ticker == "FDUS")
    assert fdus.has_parsed_data is True
    assert fdus.units == "USD thousands"
    assert fdus.source.filing == "FY2025 10-K, accession 0001193125-26-076572"
    assert fdus.source.url == "https://www.sec.gov/Archives/edgar/data/1513363/000119312526076572/"


def test_top_holdings_matches_checked_in_top10():
    result = m.top_holdings("fdus", 10)
    expected = _csv_rows(top10_csv("FDUS"))
    assert len(result.companies) == len(expected) == 10
    for got, want in zip(result.companies, expected):
        assert got.rank == int(want["rank"])
        assert got.company_name == want["company_name"]
        assert got.industry == want["industry"]
        assert got.investment_category == want["investment_category"]
        assert got.total_fair_value == float(want["total_fair_value"])
        assert got.total_cost == float(want["total_cost"])
        assert got.num_investments == int(want["num_investments"])
        assert "; ".join(got.investment_types) == want["investment_types"]
    assert result.total_companies == 103
    assert result.portfolio_fair_value == 1324753


def test_get_company_partial_case_insensitive():
    result = m.get_company("FDUS", "INDUCTIVEhealth")
    assert result.company_name == "InductiveHealth Informatics, LLC"
    assert result.candidates == []
    assert len(result.investments) == 4
    assert result.total_fair_value == 38389


def test_get_company_returns_candidates_when_several_match():
    result = m.get_company("FDUS", "greenfiber")
    assert result.candidates == ["Applegate Greenfiber Intermediate Inc.", "US GreenFiber, LLC"]
    assert result.company_name is None
    assert result.investments == []


def test_get_company_exact_name_beats_longer_match(tmp_path, monkeypatch):
    path = tmp_path / "s.csv"
    header = ",".join(m.Holding.model_fields)
    commas = "," * (len(m.Holding.model_fields) - 1)
    path.write_text(f"{header}\nAcme{commas}\nAcme Two{commas}\n", encoding="utf-8")
    monkeypatch.setattr(m, "schedule_csv", lambda ticker: path)
    assert m.get_company("FDUS", "acme").company_name == "Acme"
    assert m.get_company("FDUS", "acm").candidates == ["Acme", "Acme Two"]


def test_blank_values_are_null_not_zero():
    result = m.get_company("FDUS", "US GreenFiber")
    assert [h.cost for h in result.investments] == [586, 1, 1023]
    assert [h.fair_value for h in result.investments] == [None, None, None]
    assert result.total_fair_value is None


def test_every_blank_cell_loads_as_none():
    for raw, holding in zip(_csv_rows(schedule_csv("FDUS")), m._load_holdings("FDUS"), strict=True):
        for field, value in holding.model_dump().items():
            assert (value is None) == (raw[field] == ""), (holding.company_name, field)


def test_search_combines_filters_and_sorts():
    result = m.search_holdings("FDUS", "healthcare", "first lien", 5000, 50)
    expected = [
        float(r["fair_value"]) for r in _csv_rows(schedule_csv("FDUS"))
        if "healthcare" in r["industry"].lower()
        and "first lien" in r["investment_type"].lower()
        and r["fair_value"] and float(r["fair_value"]) >= 5000
    ]
    assert expected
    assert [h.fair_value for h in result.holdings] == sorted(expected, reverse=True)
    assert result.matches_fair_value == sum(expected)


def test_search_without_filters_reports_full_count():
    result = m.search_holdings("FDUS", limit=3)
    assert len(result.holdings) == 3
    assert result.total_matches == 241
    assert result.matches_fair_value == 1324753


def test_search_no_match_lists_valid_values():
    result = m.search_holdings("FDUS", industry="space mining")
    assert result.holdings == [] and result.matches_fair_value is None
    assert "Healthcare Services" in result.hint and "Warrant" in result.hint


@pytest.mark.parametrize("ticker", ["NOPE", "", "../fdus", "fdus_schedule_full.csv"])
@pytest.mark.parametrize("call", [
    m.top_holdings,
    m.search_holdings,
    lambda t: m.get_company(t, "acme"),
])
def test_unknown_ticker_is_rejected_before_any_path_is_built(call, ticker, monkeypatch):
    monkeypatch.setattr(m, "schedule_csv", lambda t: pytest.fail("path built from raw input"))
    with pytest.raises(m.QueryError, match="Available: .*FDUS"):
        call(ticker)


@pytest.mark.parametrize("limit", [0, -1, m.MAX_LIMIT + 1])
def test_limit_is_capped(limit):
    with pytest.raises(m.QueryError, match="between 1 and 50"):
        m.top_holdings("FDUS", limit)
    with pytest.raises(m.QueryError, match="between 1 and 50"):
        m.search_holdings("FDUS", limit=limit)


@pytest.mark.parametrize("name,message", [("  ", "must not be empty"), ("zzz", "No FDUS portfolio")])
def test_get_company_bad_name(name, message):
    with pytest.raises(m.QueryError, match=message):
        m.get_company("FDUS", name)


def test_missing_data(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "schedule_csv", lambda t: tmp_path / "none.csv")
    assert not any(b.has_parsed_data for b in m.list_bdcs().bdcs)
    with pytest.raises(m.QueryError, match="bdc-parse schedule FDUS"):
        m.top_holdings("FDUS")


def test_units_are_not_assumed_for_new_profiles():
    assert m._units("MAIN") == m.UNKNOWN_UNITS


def test_query_functions_print_nothing(capsys):
    m.list_bdcs()
    m.top_holdings("FDUS")
    m.get_company("FDUS", "pfanstiehl")
    m.search_holdings("FDUS")
    assert capsys.readouterr().out == ""


def test_main_explains_missing_sdk(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "mcp.server", None)
    assert m.main() == 1
    captured = capsys.readouterr()
    assert captured.out == "" and ".[mcp]" in captured.err


@pytest.mark.skipif(sys.version_info < (3, 11), reason="the MCP SDK needs Python 3.11+")
def test_real_server_over_stdio(tmp_path):
    pytest.importorskip("mcp", reason='needs the mcp extra: pip install -e ".[dev,mcp]"')
    from mcp import Client, StdioServerParameters

    # A foreign working directory, because that is how desktop hosts launch it.
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bdc_parser.mcp_server"], cwd=tmp_path)

    async def session():
        async with Client(params) as client:
            tools = (await client.list_tools()).tools
            ok = await client.call_tool("top_holdings", {"ticker": "FDUS", "limit": 1})
            bad_ticker = await client.call_tool("top_holdings", {"ticker": "NOPE"})
            bad_limit = await client.call_tool("top_holdings", {"ticker": "FDUS", "limit": 999})
            nulls = await client.call_tool("get_company", {"ticker": "FDUS", "name": "US GreenFiber"})
            return tools, ok, bad_ticker, bad_limit, nulls

    tools, ok, bad_ticker, bad_limit, nulls = asyncio.run(asyncio.wait_for(session(), 60))

    assert {t.name for t in tools} == {"list_bdcs", "top_holdings", "get_company", "search_holdings"}
    assert all(t.description and t.output_schema and t.annotations.read_only_hint for t in tools)
    assert not ok.is_error
    assert ok.structured_content["units"] == "USD thousands"
    assert ok.structured_content["companies"][0]["company_name"] == "Pfanstiehl, Inc."
    assert ok.structured_content["companies"][0]["total_fair_value"] == 40995
    assert bad_ticker.is_error and "Available: FDUS" in bad_ticker.content[0].text
    assert bad_limit.is_error
    assert nulls.structured_content["investments"][0]["fair_value"] is None
