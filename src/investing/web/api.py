"""JSON routes over queries.py.

The connection is read-only. `limit` is validated against the same caps queries.py clamps to.
"""
import csv
import io
import sqlite3
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import Response

from ..core.enums import Plan, SeriesKind
from ..db import get_db
from ..nse import options, slb
from . import errors, ratelimit
from . import queries as q
from .schemas import (
    Category,
    CorporateAction,
    Fund,
    FundDetail,
    FundReturns,
    Health,
    IsinHoldings,
    NavHistory,
    OptionChain,
    Overlap,
    Ownership,
    Portfolio,
    Position,
    Series,
    SeriesInfo,
    SlbQuote,
    Stock,
    StockPrices,
)

Limit = Annotated[int, Query(ge=1, le=q.MAX_LIMIT, description="Maximum points to return.")]
RowLimit = Annotated[int, Query(ge=1, le=q.MAX_ROW_LIMIT, description="Maximum rows to return.")]
Offset = Annotated[int, Query(ge=0, description="Rows to skip, for paging.")]
Start = Annotated[date | None, Query(description="Earliest date, inclusive (YYYY-MM-DD).")]
End = Annotated[date | None, Query(description="Latest date, inclusive (YYYY-MM-DD).")]


DB = Annotated[sqlite3.Connection, Depends(get_db)]

# ---------------------------------------------------------------- routers
# One tagged router per resource, so /docs groups the endpoints.

LIMITED = [Depends(ratelimit.limit(ratelimit.API))]
funds_api = APIRouter(tags=["funds"], dependencies=LIMITED)
stocks_api = APIRouter(tags=["stocks"], dependencies=LIMITED)
holdings_api = APIRouter(tags=["holdings"], dependencies=LIMITED)
series_api = APIRouter(tags=["series"], dependencies=LIMITED)
slb_api = APIRouter(tags=["slb"])
options_api = APIRouter(tags=["options"])
meta_api = APIRouter(tags=["meta"])


@meta_api.get("/health")
def health(db: DB) -> Health:
    """Liveness, plus the fund count to show the database answers."""
    return Health(status="ok", funds=db.execute("SELECT COUNT(*) FROM fund").fetchone()[0])


# ---------------------------------------------------------------- funds

@funds_api.get("/api/v1/funds/")
def list_funds(db: DB, q_: Annotated[str | None, Query(alias="q", min_length=2, max_length=100)] = None,
               category: str | None = None,
               plan: Annotated[Plan | None, Query(description="Only this plan.")] = None,
               limit: RowLimit = q.DEFAULT_ROW_LIMIT, offset: Offset = 0) -> list[Fund]:
    """Search funds by name (`q`) or list a category; one of the two is required."""
    if category:
        return [Fund.model_validate(r) for r in q.funds_in_category(db, category, plan=plan, limit=limit,
                                                                   offset=offset)]
    if q_:
        return [Fund.model_validate(r) for r in q.search_funds(db, q_, plan=plan, limit=limit, offset=offset)]
    raise errors.unprocessable("Pass q= to search by name or category= to list a category.")


@meta_api.get("/api/v1/categories", dependencies=LIMITED)
def list_categories(db: DB) -> list[Category]:
    """Every fund category."""
    return [Category.model_validate(r) for r in q.categories(db)]


@funds_api.get("/api/v1/funds/by-isin/{isin}")
def funds_by_isin(db: DB, isin: str) -> list[Fund]:
    """The funds that carry this ISIN."""
    return [Fund.model_validate(r) for r in q.funds_by_isin(db, isin)]


@funds_api.get("/api/v1/funds/{scheme_code}")
def get_fund(db: DB, scheme_code: int) -> FundDetail:
    """One fund."""
    fund = q.fund(db, scheme_code)
    if fund is None:
        raise errors.not_found("fund")
    return FundDetail.model_validate(fund)


@funds_api.get("/api/v1/funds/{scheme_code}/nav")
def get_nav(db: DB, scheme_code: int, start: Start = None, end: End = None,
            limit: Limit = q.DEFAULT_LIMIT, offset: Offset = 0,
            screen: Annotated[bool, Query(description="Apply nav.py's repairs. False is what AMFI "
                                                      "published, warts and all.")] = True) -> NavHistory:
    """The NAV history of one fund."""
    if q.fund(db, scheme_code) is None:
        raise errors.not_found("fund")
    points = q.nav_series(db, scheme_code, start=start, end=end, limit=limit, offset=offset, screen=screen)
    return NavHistory.model_validate({"scheme_code": scheme_code, "screened": screen, "count": len(points),
                                      "points": points})


@funds_api.get("/api/v1/funds/{scheme_code}/returns")
def get_returns(db: DB, scheme_code: int, as_of: Annotated[date | None, Query()] = None) -> FundReturns:
    """Trailing returns of one fund."""
    if q.fund(db, scheme_code) is None:
        raise errors.not_found("fund")
    # None means unusable history, not a missing fund, so 409 rather than 404.
    r = q.fund_returns(db, scheme_code, as_of=as_of)
    if r is None:
        raise errors.conflict("The fund has no usable NAV history (too short, or rejected "
                              "by screening). GET ?screen=false on /nav to see the raw rows.")
    return FundReturns.model_validate(r)


@funds_api.get("/api/v1/funds/{scheme_code}/portfolio")
def get_portfolio(db: DB, scheme_code: int, on: Annotated[date | None, Query(description="Disclosure date; "
                  "the newest one when omitted.")] = None,
                  limit: RowLimit = q.DEFAULT_ROW_LIMIT, offset: Offset = 0) -> Portfolio:
    """The disclosed holdings of one fund."""
    if q.fund(db, scheme_code) is None:
        raise errors.not_found("fund")
    return Portfolio.model_validate(q.portfolio(db, scheme_code, on=on, limit=limit, offset=offset))


@funds_api.get("/api/v1/funds/{scheme_code}/portfolio/dates")
def get_portfolio_dates(db: DB, scheme_code: int, limit: RowLimit = q.DEFAULT_ROW_LIMIT) -> list[str]:
    """The disclosure dates of one fund."""
    return q.portfolio_dates(db, scheme_code, limit=limit)


@funds_api.get("/api/v1/funds/{scheme_code}/holdings/{isin}")
def get_position_history(db: DB, scheme_code: int, isin: str,
                         limit: RowLimit = q.DEFAULT_ROW_LIMIT) -> list[Position]:
    """One fund's weight in one security over time."""
    return [Position.model_validate(r) for r in q.position_history(db, scheme_code, isin, limit=limit)]


@funds_api.get("/api/v1/funds/{scheme_code}/overlap/{other}")
def get_overlap(db: DB, scheme_code: int, other: int, on: Annotated[date | None, Query()] = None,
                limit: RowLimit = q.DEFAULT_ROW_LIMIT) -> Overlap:
    """The holdings two funds share."""
    return Overlap.model_validate(q.overlap(db, scheme_code, other, on=on, limit=limit))


# ---------------------------------------------------------------- holdings

# `on` pins one disclosure date; otherwise `start` and `end` bound the range and the result is paged
# newest first.
@holdings_api.get("/api/v1/holdings/by-isin/{isin}")
def holdings_by_isin(db: DB, isin: str, on: Annotated[date | None, Query(description="One disclosure date.")] = None,
                     start: Start = None, end: End = None,
                     limit: RowLimit = q.DEFAULT_ROW_LIMIT, offset: Offset = 0) -> IsinHoldings:
    """Which funds held this ISIN, and when, with weights, newest first."""
    return IsinHoldings.model_validate({
        "isin": isin, "company": q.stock(db, isin),
        "holdings": q.holders_of(db, isin, on=on, start=start, end=end, limit=limit, offset=offset)})


@holdings_api.get("/api/v1/holdings/by-isin/{isin}/dates")
def holding_dates(db: DB, isin: str, limit: RowLimit = q.DEFAULT_ROW_LIMIT) -> list[str]:
    """The disclosure dates on which this ISIN was held."""
    return q.holding_dates_for_isin(db, isin, limit=limit)


@holdings_api.get("/api/v1/holdings/by-isin/{isin}/ownership")
def isin_ownership(db: DB, isin: str, limit: RowLimit = q.DEFAULT_ROW_LIMIT) -> list[Ownership]:
    """Holder count and total disclosed weight per date."""
    return [Ownership.model_validate(r) for r in q.isin_ownership(db, isin, limit=limit)]


# ---------------------------------------------------------------- stocks

@stocks_api.get("/api/v1/stocks/")
def list_stocks(db: DB, q_: Annotated[str, Query(alias="q", min_length=1, max_length=100)],
                limit: RowLimit = q.DEFAULT_ROW_LIMIT, offset: Offset = 0) -> list[Stock]:
    """Search stocks by name or symbol."""
    return [Stock.model_validate(r) for r in q.search_stocks(db, q_, limit=limit, offset=offset)]


@stocks_api.get("/api/v1/stocks/by-symbol/{symbol}")
def stocks_by_symbol(db: DB, symbol: str) -> list[Stock]:
    """The stocks that trade under this symbol."""
    return [Stock.model_validate(r) for r in q.stock_by_symbol(db, symbol)]


@stocks_api.get("/api/v1/stocks/{isin}")
def get_stock(db: DB, isin: str) -> Stock:
    """One stock."""
    stock = q.stock(db, isin)
    if stock is None:
        raise errors.not_found("stock")
    return Stock.model_validate(stock)


@stocks_api.get("/api/v1/stocks/{isin}/prices")
def get_prices(db: DB, isin: str, start: Start = None, end: End = None,
               limit: Limit = q.DEFAULT_LIMIT, offset: Offset = 0) -> StockPrices:
    """The closing prices of one stock."""
    if q.stock(db, isin) is None:
        raise errors.not_found("stock")
    points = q.stock_prices(db, isin, start=start, end=end, limit=limit, offset=offset)
    return StockPrices.model_validate({"isin": isin, "count": len(points), "points": points})


@stocks_api.get("/api/v1/stocks/{isin}/actions")
def get_actions(db: DB, isin: str, start: Start = None, end: End = None,
                limit: RowLimit = q.DEFAULT_ROW_LIMIT, offset: Offset = 0) -> list[CorporateAction]:
    """The splits, bonuses and dividends of one stock."""
    return [CorporateAction.model_validate(r)
            for r in q.corporate_actions(db, isin, start=start, end=end, limit=limit, offset=offset)]


# ---------------------------------------------------------------- named series

@series_api.get("/api/v1/series/")
def list_series(db: DB, kind: Annotated[SeriesKind | None, Query(description="Only this kind.")] = None,
                ) -> list[SeriesInfo]:
    """The named series, optionally of one kind."""
    return [SeriesInfo.model_validate(r) for r in q.series_list(db, kind)]


@series_api.get("/api/v1/series/{name}", response_model=Series)
def get_series(db: DB, name: str, start: Start = None, end: End = None,
               limit: Limit = q.DEFAULT_LIMIT, offset: Offset = 0,
               format: Annotated[Literal["json", "csv"], Query(description="csv: date,value rows.")] = "json",
               ) -> Series | Response:
    """One named series."""
    meta = q.series_meta(db, name)
    if meta is None:
        raise errors.not_found("series")
    points = q.series_points(db, name, start=start, end=end, limit=limit, offset=offset)
    if format == "csv":
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["date", "value"])
        writer.writerows((p["date"], p["value"]) for p in points)
        return Response(out.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
    return Series(**meta, count=len(points), points=points)


# ---------------------------------------------------------------- live NSE

# Both live routes call NSE on request (cached 30 s). The rate limit protects NSE from one client.

@slb_api.get("/api/v1/slb/{symbol}", dependencies=[Depends(ratelimit.limit(ratelimit.NSE))])
def get_slb(symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9&-]{1,20}$")],
            rate: Annotated[float, Query(ge=0, le=0.5)] = 0.07) -> SlbQuote:
    """Live SLB bids and asks per series, with the fair fee where a future matches."""
    try:
        return SlbQuote.model_validate(slb.quote(symbol.upper(), rate))
    except (OSError, ValueError, KeyError) as e:
        raise errors.bad_gateway(f"NSE did not answer usefully: {type(e).__name__}") from e


# `expiry` defaults to the nearest and `expiries` in the reply lists the rest. `strikes` is how many
# strikes either side of the at-the-money strike to return (0 for all). The summary (PCR, max pain,
# ATM IV) covers the whole expiry either way.
@options_api.get("/api/v1/options/{symbol}", dependencies=[Depends(ratelimit.limit(ratelimit.NSE))])
def get_option_chain(symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9&-]{1,20}$")],
                     expiry: date | None = None,
                     strikes: Annotated[int, Query(ge=0, le=200)] = 10) -> OptionChain:
    """Live NSE option chain for an index or a stock, one expiry."""
    try:
        return OptionChain.model_validate(options.chain(symbol.upper(), expiry, strikes))
    except LookupError as e:
        raise errors.not_found("option chain") from e
    except (OSError, ValueError, KeyError) as e:
        raise errors.bad_gateway(f"NSE did not answer usefully: {type(e).__name__}") from e
