"""Read-only MCP server over the parsed Schedule of Investments CSVs.

Two layers:

- Query functions (`list_bdcs`, `top_holdings`, `get_company`,
  `search_holdings`): plain Python, no MCP import, unit-testable.
- `build_server()`: wraps those four functions as MCP tools.

The MCP SDK is an optional extra that needs Python 3.11+, so it is imported
inside `build_server()`; the query functions work without it.

stdout belongs to the MCP stdio protocol. Nothing in this module may print to it.
"""
from __future__ import annotations

import csv
import re
import sys
from collections import defaultdict
from contextlib import contextmanager
from typing import Annotated

from pydantic import BaseModel, Field

from bdc_parser.paths import schedule_csv
from bdc_parser.profiles import available_profiles, load_profile

MAX_LIMIT = 50
DEFAULT_LIMIT = 10

# BDCs report in different units (MAIN uses actual dollars), so units are
# recorded per ticker and never assumed for a newly added profile.
UNITS_BY_TICKER = {"FDUS": "USD thousands"}
UNKNOWN_UNITS = "not recorded for this BDC; check the source filing"

_ACCESSION = re.compile(r"\b\d{10}-\d{2}-\d{6}\b")


class QueryError(ValueError):
    """A problem the caller can fix; the message is safe to show them."""


# --- Result models ---------------------------------------------------------

Amount = Annotated[
    float | None,
    Field(description="In the result's `units`. null = no value in the filing (a dash), not a parsed 0."),
]


class Source(BaseModel):
    """The SEC filing the numbers come from."""
    bdc_name: str
    cik: str
    filing: str | None = Field(description="Fiscal year, form and accession number")
    url: str | None = Field(description="SEC EDGAR folder for the filing")


class BDCInfo(BaseModel):
    ticker: str
    has_parsed_data: bool = Field(description="false = the other tools will return an error for this ticker")
    units: str
    source: Source


class BDCList(BaseModel):
    bdcs: list[BDCInfo]


class Holding(BaseModel):
    """One investment row of the Schedule of Investments."""
    company_name: str
    industry: str | None
    investment_category: str | None = Field(description="Control, Affiliate or Non-control/Non-affiliate")
    investment_type: str | None
    rate_spread_floor: str | None = Field(description="As written in the filing, e.g. (S+7.00%) / (1.00%)")
    rate_cash_pik: str | None = Field(description="Cash rate / PIK rate, as written in the filing")
    investment_date: str | None
    maturity_date: str | None
    principal_amount: Amount
    cost: Amount
    fair_value: Amount


class RankedCompany(BaseModel):
    rank: int
    company_name: str
    industry: str | None
    investment_category: str | None
    total_fair_value: Amount
    total_cost: Amount
    pct_of_portfolio: float | None = Field(description="Share of the BDC's total fair value, in percent")
    num_investments: int
    investment_types: list[str]


class TopHoldings(BaseModel):
    ticker: str
    units: str
    source: Source
    total_companies: int
    portfolio_fair_value: Amount
    companies: list[RankedCompany]


class CompanyResult(BaseModel):
    ticker: str
    units: str
    source: Source
    company_name: str | None = Field(description="The matched company; null when several match")
    total_fair_value: Amount
    total_cost: Amount
    investments: list[Holding]
    candidates: list[str] = Field(
        description="Non-empty when several companies match: call again with one of these names")


class SearchResult(BaseModel):
    ticker: str
    units: str
    source: Source
    total_matches: int = Field(description="All matching rows, including any cut off by `limit`")
    matches_fair_value: Amount = Field(description="Summed over all matching rows, not only those returned")
    holdings: list[Holding]
    hint: str | None = Field(description="Valid filter values, given when nothing matched")


# --- Query functions -------------------------------------------------------

def _resolve_ticker(ticker: str) -> str:
    """Return the matching entry of available_profiles(), never the raw input."""
    wanted = ticker.strip().upper()
    known = available_profiles()
    for candidate in known:
        if candidate == wanted:
            return candidate
    raise QueryError(f"Unknown ticker {ticker!r}. Available: {', '.join(known)}.")


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIMIT:
        raise QueryError(f"limit must be between 1 and {MAX_LIMIT}, got {limit}.")


def _units(ticker: str) -> str:
    return UNITS_BY_TICKER.get(ticker, UNKNOWN_UNITS)


def _source(ticker: str) -> Source:
    profile = load_profile(ticker)
    notes = (profile.notes or "").strip()
    accession = _ACCESSION.search(notes)
    url = None
    if accession:
        folder = accession.group().replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{int(profile.cik)}/{folder}/"
    return Source(
        bdc_name=profile.name,
        cik=profile.cik,
        filing=notes.split(". ")[0].rstrip(".") or None,
        url=url,
    )


def _load_holdings(ticker: str) -> list[Holding]:
    path = schedule_csv(ticker)
    if not path.is_file():
        raise QueryError(
            f"No parsed data for {ticker}: data/{path.name} not found. "
            f"Run `bdc-parse fetch {ticker}` and then `bdc-parse schedule {ticker}`."
        )
    with open(path, encoding="utf-8", newline="") as f:
        # Blank cells become None; Holding ignores the CSV's other columns.
        return [
            Holding.model_validate({k: v or None for k, v in row.items()})
            for row in csv.DictReader(f)
        ]


def _total(values: list[float | None]) -> float | None:
    """Sum the known values; None (not 0) when there are none."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _descending(value: float | None) -> tuple[bool, float]:
    """Sort key: largest first, None last."""
    return (value is None, -(value or 0))


def list_bdcs() -> BDCList:
    return BDCList(bdcs=[
        BDCInfo(
            ticker=t,
            has_parsed_data=schedule_csv(t).is_file(),
            units=_units(t),
            source=_source(t),
        )
        for t in available_profiles()
    ])


def top_holdings(ticker: str, limit: int = DEFAULT_LIMIT) -> TopHoldings:
    ticker = _resolve_ticker(ticker)
    _check_limit(limit)
    holdings = _load_holdings(ticker)

    by_company: dict[str, list[Holding]] = defaultdict(list)
    for h in holdings:
        by_company[h.company_name].append(h)

    portfolio = _total([h.fair_value for h in holdings])
    totals = {name: _total([h.fair_value for h in rows]) for name, rows in by_company.items()}
    ranked = sorted(by_company, key=lambda name: _descending(totals[name]))

    companies = []
    for rank, name in enumerate(ranked[:limit], 1):
        rows, total = by_company[name], totals[name]
        companies.append(RankedCompany(
            rank=rank,
            company_name=name,
            industry=rows[0].industry,
            investment_category=rows[0].investment_category,
            total_fair_value=total,
            total_cost=_total([h.cost for h in rows]),
            pct_of_portfolio=round(total / portfolio * 100, 2) if total is not None and portfolio else None,
            num_investments=len(rows),
            investment_types=sorted({h.investment_type for h in rows if h.investment_type}),
        ))
    return TopHoldings(
        ticker=ticker, units=_units(ticker), source=_source(ticker),
        total_companies=len(by_company), portfolio_fair_value=portfolio, companies=companies,
    )


def get_company(ticker: str, name: str) -> CompanyResult:
    ticker = _resolve_ticker(ticker)
    wanted = name.strip().casefold()
    if not wanted:
        raise QueryError("name must not be empty.")
    holdings = _load_holdings(ticker)

    names = sorted({h.company_name for h in holdings})
    matches = [n for n in names if wanted in n.casefold()]
    # A full name wins even when it is also part of a longer one.
    matches = [n for n in matches if n.casefold() == wanted] or matches
    if not matches:
        raise QueryError(
            f"No {ticker} portfolio company matches {name!r}. Try a shorter part of the name.")

    company = matches[0] if len(matches) == 1 else None
    rows = [h for h in holdings if h.company_name == company]
    return CompanyResult(
        ticker=ticker, units=_units(ticker), source=_source(ticker),
        company_name=company,
        total_fair_value=_total([h.fair_value for h in rows]),
        total_cost=_total([h.cost for h in rows]),
        investments=rows,
        candidates=[] if company else matches,
    )


def search_holdings(
    ticker: str,
    industry: str | None = None,
    investment_type: str | None = None,
    min_fair_value: float | None = None,
    limit: int = DEFAULT_LIMIT,
) -> SearchResult:
    ticker = _resolve_ticker(ticker)
    _check_limit(limit)
    holdings = _load_holdings(ticker)

    def contains(value: str | None, wanted: str | None) -> bool:
        wanted = (wanted or "").strip().casefold()
        return not wanted or wanted in (value or "").casefold()

    matches = [
        h for h in holdings
        if contains(h.industry, industry)
        and contains(h.investment_type, investment_type)
        and (min_fair_value is None
             or (h.fair_value is not None and h.fair_value >= min_fair_value))
    ]
    matches.sort(key=lambda h: _descending(h.fair_value))

    hint = None
    if not matches:
        industries = sorted({h.industry for h in holdings if h.industry})
        types = sorted({h.investment_type for h in holdings if h.investment_type})
        hint = (f"No rows matched. Industries: {'; '.join(industries)}. "
                f"Investment types: {'; '.join(types)}.")
    return SearchResult(
        ticker=ticker, units=_units(ticker), source=_source(ticker),
        total_matches=len(matches),
        matches_fair_value=_total([h.fair_value for h in matches]),
        holdings=matches[:limit],
        hint=hint,
    )


# --- MCP layer -------------------------------------------------------------

INSTRUCTIONS = """\
Portfolio holdings of Business Development Companies (BDCs), parsed from the \
Schedule of Investments in their SEC 10-K filings. Call list_bdcs first if you \
do not know which tickers have data. Always state the `units` and the source \
filing when you quote a number. A null amount means the filing shows a dash; do \
not report it as a parsed zero. Only one filing per BDC is available, so \
year-over-year questions cannot be answered, and non-accrual status is not in \
the data."""

Ticker = Annotated[str, Field(description="BDC ticker from list_bdcs, e.g. FDUS")]
Limit = Annotated[int, Field(ge=1, le=MAX_LIMIT, description=f"Maximum results, 1-{MAX_LIMIT}")]


def build_server():
    """Create the MCP server. Needs the `mcp` extra."""
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    server = MCPServer("bdc-portfolio", instructions=INSTRUCTIONS, log_level="WARNING")
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @contextmanager
    def tool_errors():
        """Show QueryError messages to the model; the SDK hides other exceptions."""
        try:
            yield
        except QueryError as e:
            raise ToolError(str(e)) from e

    @server.tool(name="list_bdcs", title="List BDCs", annotations=read_only)
    def list_bdcs_tool() -> BDCList:
        """List the BDCs this server knows, whether each has parsed data, its units and source filing.

        Use this first to find a valid ticker, or when asked what data is available.
        """
        with tool_errors():
            return list_bdcs()

    @server.tool(name="top_holdings", title="Top holdings", annotations=read_only)
    def top_holdings_tool(ticker: Ticker, limit: Limit = DEFAULT_LIMIT) -> TopHoldings:
        """Rank a BDC's portfolio companies by total fair value, summed over all their investments.

        Use this for largest positions, portfolio concentration, or total portfolio size.
        It ranks companies; to list or filter individual investments use search_holdings.
        """
        with tool_errors():
            return top_holdings(ticker, limit)

    @server.tool(name="get_company", title="Get company", annotations=read_only)
    def get_company_tool(
        ticker: Ticker,
        name: Annotated[str, Field(description="Full or partial company name, case-insensitive")],
    ) -> CompanyResult:
        """Get every investment a BDC holds in one portfolio company: type, rate, dates, cost, fair value.

        Use this when the question names a company. If several companies match,
        `investments` is empty and `candidates` lists their names: call again with one.
        """
        with tool_errors():
            return get_company(ticker, name)

    @server.tool(name="search_holdings", title="Search holdings", annotations=read_only)
    def search_holdings_tool(
        ticker: Ticker,
        industry: Annotated[str | None, Field(
            description="Case-insensitive partial match, e.g. healthcare")] = None,
        investment_type: Annotated[str | None, Field(
            description="Case-insensitive partial match, e.g. first lien, equity, warrant")] = None,
        min_fair_value: Annotated[float | None, Field(
            description="Minimum fair value per investment row, in the BDC's units. "
                        "FDUS is in USD thousands, so $10 million is 10000. "
                        "Excludes rows with a null fair value.")] = None,
        limit: Limit = DEFAULT_LIMIT,
    ) -> SearchResult:
        """Filter a BDC's individual investments by industry, type and size, largest fair value first.

        Use this for questions about a sector or instrument type, including counts and
        totals: `total_matches` and `matches_fair_value` cover all matches, not only the
        rows returned. Filters are optional and combine with AND. Each result is one
        investment, so a company can appear more than once.
        """
        with tool_errors():
            return search_holdings(ticker, industry, investment_type, min_fair_value, limit)

    return server


def main() -> int:
    """Run the server over stdio (the `bdc-mcp` console script)."""
    try:
        server = build_server()
    except ImportError as e:
        print(f'bdc-mcp needs Python 3.11+ and the mcp extra: pip install -e ".[mcp]" ({e})',
              file=sys.stderr)
        return 1
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
