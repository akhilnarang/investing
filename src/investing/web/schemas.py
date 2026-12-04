"""Response models for the JSON API."""
from datetime import date
from typing import Any

from pydantic import BaseModel


class Health(BaseModel):
    status: str
    funds: int


# ---------------------------------------------------------------- funds

class Fund(BaseModel):
    scheme_code: int
    name: str
    isin_growth: str | None
    fund_house: str | None
    category: str | None
    plan: str | None


class FundDetail(Fund):
    meta: dict[str, Any]


class Category(BaseModel):
    category: str
    plan: str | None
    funds: int


class NavPoint(BaseModel):
    date: date
    nav: float


class NavHistory(BaseModel):
    scheme_code: int
    screened: bool
    count: int
    points: list[NavPoint]


class FundReturns(BaseModel):
    scheme_code: int
    as_of: date
    inception: date
    latest_nav: float
    latest_date: date
    points: int
    cagr: dict[str, float | None]
    since_inception_cagr: float | None
    notes: list[str]


class PortfolioHolding(BaseModel):
    security_name: str
    isin: str | None
    company: str | None
    weight: float | None
    value: float | None
    quantity: float | None
    sector: str | None
    asset_class: str | None
    side: str | None
    symbol: str | None


class Portfolio(BaseModel):
    scheme_code: int
    date: date | None
    holdings: list[PortfolioHolding]


class Position(BaseModel):
    date: date
    security_name: str
    weight: float | None
    value: float | None
    quantity: float | None
    side: str | None


class OverlapHolding(BaseModel):
    isin: str
    name: str
    weight_a: float | None
    weight_b: float | None


class Overlap(BaseModel):
    funds: list[int]
    date: date | None
    common_weight: float
    holdings: list[OverlapHolding]


# ---------------------------------------------------------------- stocks and holdings

class Stock(BaseModel):
    isin: str
    symbol: str | None
    name: str
    slug: str | None


class FundHolding(BaseModel):
    scheme_code: int
    fund_name: str | None
    fund_house: str | None
    category: str | None
    plan: str | None
    security_name: str
    weight: float | None
    value: float | None
    quantity: float | None
    sector: str | None
    side: str | None
    date: date


class IsinHoldings(BaseModel):
    isin: str
    company: Stock | None
    holdings: list[FundHolding]


class Ownership(BaseModel):
    date: date
    funds: int
    total_weight: float | None
    total_value: float | None


class PricePoint(BaseModel):
    date: date
    close: float


class StockPrices(BaseModel):
    isin: str
    count: int
    points: list[PricePoint]


class CorporateAction(BaseModel):
    date: date
    kind: str
    ratio: float | None
    amount: float | None


# ---------------------------------------------------------------- named series

class SeriesPoint(BaseModel):
    date: date
    value: float


class SeriesInfo(BaseModel):
    name: str
    kind: str
    meta: dict[str, Any]


class Series(SeriesInfo):
    count: int
    points: list[SeriesPoint]


# ---------------------------------------------------------------- live NSE

class SlbBest(BaseModel):
    series: str
    code: str | None
    group: str | None
    end_date: date
    days: int
    bid: float | None
    bid_qty: int | float
    yield_at_bid_pct: float | None
    fair_fee: float | None


class SlbSeries(BaseModel):
    series: str
    code: str | None
    group: str | None
    end_date: date
    days: int
    bid: float | None
    bid_qty: int | float
    ask: float | None
    ask_qty: int | float
    last: float | None
    open_positions: int | float
    annualised_yield_pct: float | None
    yield_at_bid_pct: float | None
    futures_at_end: float | None
    fair_fee: float | None


class FuturePrice(BaseModel):
    expiry: date
    price: float | None


class SlbQuote(BaseModel):
    symbol: str
    spot: float | None
    rate: float
    as_of: str | None
    corporate_action: str | None
    best: SlbBest | None
    futures: list[FuturePrice]
    series: list[SlbSeries]


class OptionSide(BaseModel):
    last: float | None
    change: int | float
    bid: float | None
    bid_qty: int | float
    ask: float | None
    ask_qty: int | float
    iv: float | None
    oi: int | float
    oi_change: int | float
    volume: int | float


class OptionStrike(BaseModel):
    strike: float
    call: OptionSide | None
    put: OptionSide | None


class OptionSummary(BaseModel):
    call_oi: int | float
    put_oi: int | float
    pcr: float | None
    max_pain: float | None
    atm_strike: float | None
    atm_iv: float | None
    strikes: int


class OptionChain(BaseModel):
    symbol: str
    type: str
    spot: float | None
    as_of: str | None
    expiry: date
    days: int
    expiries: list[date]
    summary: OptionSummary
    strikes: list[OptionStrike]
