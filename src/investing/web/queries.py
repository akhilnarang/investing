"""Read queries over a connection, returning plain dicts with ISO date strings.

Row-returning functions cap themselves with limit/offset or a date range. Queries marked SCAN read a
small table; nothing here scans `nav`, `stock_price`, `series` or `holding`.
"""
import json
import re
import sqlite3
import threading
from bisect import bisect_left, bisect_right
from datetime import date
from functools import lru_cache

from pydantic_core import from_json

from ..analysis import nav
from ..core.enums import Plan
from ..db import day, undate

# Large enough for one entity's whole series.
MAX_LIMIT = 20_000
DEFAULT_LIMIT = 1_000
MAX_ROW_LIMIT = 500
DEFAULT_ROW_LIMIT = 100
# Grouped lists are cut after grouping, so the cap counts schemes, not plan rows.
MAX_SCHEME_ROWS = 2_000
# Plan rows a scheme search reads before grouping.
SCHEME_SCAN_ROWS = 5_000


def _clamp(limit: int | None, default: int, cap: int) -> int:
    if limit is None:
        return default
    return max(1, min(int(limit), cap))


def _as_day(d: date | str | None) -> int | None:
    if d is None:
        return None
    return day(d if isinstance(d, date) else date.fromisoformat(d))


class _IsoDays(dict):
    """ISO date strings by day number, filled on first use; bounded by the distinct days stored."""

    def __missing__(self, n: int) -> str:
        iso = self[n] = undate(n).isoformat()
        return iso


ISO = _IsoDays()


def _tuples(cur: sqlite3.Cursor) -> sqlite3.Cursor:
    """The cursor with plain tuple rows, which are cheaper to build than sqlite3.Row."""
    cur.row_factory = None
    return cur


def _window(start: date | str | None, end: date | str | None) -> tuple[str, list[int]]:
    """SQL bounds on `d` for whichever of start and end are given."""
    sql, args = "", []
    if (lo := _as_day(start)) is not None:
        sql += " AND d>=?"
        args.append(lo)
    if (hi := _as_day(end)) is not None:
        sql += " AND d<=?"
        args.append(hi)
    return sql, args


# ---------------------------------------------------------------- funds

FUND_COLS = "scheme_code, name, isin_growth, fund_house, category, plan"


def _fund(row: sqlite3.Row) -> dict:
    return dict(row)


def fund(db: sqlite3.Connection, scheme_code: int) -> dict | None:
    row = db.execute(f"SELECT {FUND_COLS}, meta FROM fund WHERE scheme_code=?", (int(scheme_code),)).fetchone()
    if row is None:
        return None
    return dict(row) | {"meta": json.loads(row["meta"])}


def funds_by_isin(db: sqlite3.Connection, isin: str) -> list[dict]:
    """Every plan sharing a growth ISIN. Seeks fund_isin_idx."""
    return [_fund(r) for r in db.execute(f"SELECT {FUND_COLS} FROM fund WHERE isin_growth=? ORDER BY scheme_code",
                                         (isin,))]


def _search_rows(db: sqlite3.Connection, q: str, plan: str | None, rows: int, offset: int) -> list[dict]:
    sql = (f"SELECT {FUND_COLS}, (name LIKE ? ESCAPE '\\') AS by_name FROM fund "
           "WHERE (name LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\')")
    like = f"%{q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
    args: list = [like, like, like]
    if plan:
        sql += " AND plan=?"
        args.append(plan)
    sql += " ORDER BY by_name DESC, name, scheme_code LIMIT ? OFFSET ?"
    args += [rows, max(0, offset)]
    return [_fund(r) for r in db.execute(sql, args)]


def search_funds(db: sqlite3.Connection, q: str, *, plan: str | None = None,
                 limit: int | None = None, offset: int = 0) -> list[dict]:
    """Substring match on the scheme name or category, name matches first.

    The category match lets "arbitrage" or "gilt" find funds whose names omit it. SCAN.
    """
    return _search_rows(db, q, plan, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT), offset)


def funds_in_category(db: sqlite3.Connection, category: str, *, plan: str | None = None,
                      limit: int | None = None, offset: int = 0) -> list[dict]:
    sql = f"SELECT {FUND_COLS} FROM fund WHERE category=?"
    args: list = [category]
    if plan:
        sql += " AND plan=?"
        args.append(plan)
    sql += " ORDER BY name, scheme_code LIMIT ? OFFSET ?"
    args += [_clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT), max(0, offset)]
    return [_fund(r) for r in db.execute(sql, args)]


def categories(db: sqlite3.Connection) -> list[dict]:
    """SCAN of the fund table."""
    return [dict(r) for r in db.execute(
        "SELECT category, plan, COUNT(*) AS funds FROM fund WHERE category IS NOT NULL "
        "GROUP BY category, plan ORDER BY category, plan")]


def newest_nav_day(db: sqlite3.Connection) -> date | None:
    """The newest NAV date. One MAX seek per fund; a bare MAX(d) scans the whole table."""
    row = db.execute("SELECT MAX((SELECT MAX(d) FROM nav WHERE scheme_code=f.scheme_code)) FROM fund f").fetchone()
    return None if row is None or row[0] is None else undate(row[0])


def first_nav_day(db: sqlite3.Connection) -> date | None:
    """The oldest NAV date. One MIN seek per fund, as in newest_nav_day."""
    row = db.execute("SELECT MIN((SELECT MIN(d) FROM nav WHERE scheme_code=f.scheme_code)) FROM fund f").fetchone()
    return None if row is None or row[0] is None else undate(row[0])


# ---------------------------------------------------------------- NAV

def nav_series(db: sqlite3.Connection, scheme_code: int, *, start=None, end=None,
               limit: int | None = None, offset: int = 0, screen: bool = True) -> list[dict]:
    """A fund's NAVs, oldest first, as [{"date": "YYYY-MM-DD", "nav": float}].

    `screen=True` applies nav.load_db's repairs to the whole series and then windows it, since a
    repair can depend on points outside the window. `screen=False` returns NAVs as AMFI published them.
    """
    n = _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT)
    if not screen:
        where, args = _window(start, end)
        rows = _tuples(db.execute(f"SELECT d, nav FROM nav WHERE scheme_code=?{where} ORDER BY d LIMIT ? OFFSET ?",
                                  [int(scheme_code), *args, n, max(0, offset)]))
        return [{"date": ISO[d], "nav": v} for d, v in rows]

    s = screened_nav(db, scheme_code)
    if not s:
        return []
    days = list(s)   # screen_series returns the days in order
    lo, hi = _as_day(start), _as_day(end)
    i = 0 if lo is None else bisect_left(days, undate(lo))
    j = len(days) if hi is None else bisect_right(days, undate(hi))
    i += max(0, offset)
    return [{"date": d.isoformat(), "nav": s[d]} for d in days[i:min(j, i + n)]]


# The refresh writes without restarting the process, so a cached series is keyed on its newest day,
# row count and NAV total; the total catches a revised NAV. Callers must not mutate the series.
SCREENED_CACHE = 128
_SCREENED: dict[int, tuple[tuple, dict[date, float] | None, tuple[str, ...]]] = {}
_SCREENED_LOCK = threading.Lock()


def screened_nav(db: sqlite3.Connection, scheme_code: int | str,
                 notes: list[str] | None = None) -> dict[date, float] | None:
    """nav.load_db(screen=True), cached per process. `notes` receives the screening notes."""
    code = int(scheme_code)
    key = tuple(db.execute("SELECT MAX(d), COUNT(*), TOTAL(nav) FROM nav WHERE scheme_code=?", (code,)).fetchone())
    hit = _SCREENED.get(code)
    if hit is None or hit[0] != key:
        found: list[str] = []
        hit = (key, nav.load_db(code, db, notes=found), tuple(found))
        with _SCREENED_LOCK:
            if len(_SCREENED) >= SCREENED_CACHE:
                _SCREENED.pop(next(iter(_SCREENED)))
            _SCREENED[code] = hit
    if notes is not None:
        notes.extend(hit[2])
    return hit[1]


# Trailing windows in years.
WINDOWS = (0.5, 1.0, 3.0, 5.0, 7.0, 10.0, 15.0, 20.0)


def fund_returns(db: sqlite3.Connection, scheme_code: int, *, as_of: date | str | None = None) -> dict | None:
    """Trailing CAGR over WINDOWS, plus inception and the latest NAV.

    None when screening leaves no usable history.
    """
    notes: list[str] = []
    return series_returns(scheme_code, screened_nav(db, scheme_code, notes=notes), notes, as_of=as_of)


def series_returns(scheme_code: int, s: dict[date, float] | None, notes: list[str], *,
                   as_of: date | str | None = None) -> dict | None:
    """fund_returns over a series screened_nav already returned, with its notes."""
    if not s:
        return None
    latest = next(reversed(s))   # the days are in order
    ref = latest if as_of is None else (as_of if isinstance(as_of, date) else date.fromisoformat(as_of))
    start = nav.inception(s)
    years = (ref - start).days / 365.25
    return {
        "scheme_code": int(scheme_code),
        "as_of": ref.isoformat(),
        "inception": start.isoformat(),
        "latest_nav": s[latest],
        "latest_date": latest.isoformat(),
        "points": len(s),
        # None for windows longer than the fund's history.
        "cagr": {_window_key(y): nav.cagr(s, y, ref) for y in WINDOWS},
        "since_inception_cagr": nav.cagr(s, years, ref) if years >= 1 else None,
        "notes": notes,
    }


def _window_key(y: float) -> str:
    return f"{int(y * 12)}m" if y < 1 else f"{int(y)}y"


# Absolute returns, not annualised.
SHORT = {"1w": 7, "1m": 30, "3m": 91}


def _short_series(db: sqlite3.Connection, code: int | str) -> dict[int, float] | None:
    """nav.load_db keyed by day number. A clean series is used as read, without date objects."""
    rows = nav.load_rows(code, db)
    if len(rows) < nav.MIN_POINTS:
        return None
    if nav.is_clean([v for _, v in rows]):
        return dict(rows)
    s = nav.load_db(code, db)
    return {day(d): v for d, v in s.items()} if s else None


def _nav_near(s: dict[int, float], d: int, back: int) -> float | None:
    """nav.nav_on over day numbers."""
    for k in range(back):
        if (v := s.get(d - k)) is not None:
            return v
    return None


# Results by fund list. A refresh changes some fund's last row, so the key carries every last row.
_SHORT_CACHE: dict[tuple, dict] = {}
_SHORT_CACHE_SIZE = 256


def short_returns(db: sqlite3.Connection, codes: list[int | str]) -> dict:
    """1W, 1M and 3M absolute return per fund, and each fund's rank among `codes`.

    All funds end on the same day, so a fund that has not published that day's NAV is blank rather
    than ranked over a different window. The start may fall up to four days early for holidays.
    Cached on each fund's newest NAV row, one seek per fund.
    """
    cur = db.cursor()
    cur.row_factory = None
    key = (tuple(str(c) for c in codes),
           tuple(cur.execute("SELECT d, nav FROM nav WHERE scheme_code=? ORDER BY d DESC LIMIT 1",
                             (int(c),)).fetchone() for c in codes))
    if (hit := _SHORT_CACHE.get(key)) is not None:
        return hit
    series = {str(c): _short_series(db, c) for c in codes}
    loaded = [s for s in series.values() if s]
    if not loaded:
        return {"as_of": None, "funds": {}, "counts": {}}
    # The newest day at least half the funds have a NAV for.
    as_of = next(d for d in sorted({max(s) for s in loaded}, reverse=True)
                 if 2 * sum(d in s for s in loaded) >= len(loaded))
    funds: dict[str, dict] = {}
    for code, s in series.items():
        now = s.get(as_of) if s else None
        row = {}
        for k, days in SHORT.items():
            then = _nav_near(s, as_of - days, 4) if s and now else None
            row[k] = (now / then - 1) * 100 if now and then else None
        funds[code] = row
    counts = {}
    for k in SHORT:
        ranked = sorted((r[k], c) for c, r in funds.items() if r[k] is not None)[::-1]
        counts[k] = len(ranked)
        for i, (_, c) in enumerate(ranked, 1):
            funds[c][f"{k}_rank"] = i
    out = {"as_of": undate(as_of).isoformat(), "funds": funds, "counts": counts}
    if len(_SHORT_CACHE) >= _SHORT_CACHE_SIZE:
        _SHORT_CACHE.pop(next(iter(_SHORT_CACHE)))
    _SHORT_CACHE[key] = out
    return out


# ---------------------------------------------------------------- stocks

def stock(db: sqlite3.Connection, isin: str) -> dict | None:
    row = db.execute("SELECT isin, symbol, name, slug FROM company WHERE isin=?", (isin,)).fetchone()
    return dict(row) if row else None


def stock_by_symbol(db: sqlite3.Connection, symbol: str) -> list[dict]:
    """A list because a symbol can map to more than one ISIN over time."""
    return [dict(r) for r in db.execute(
        "SELECT isin, symbol, name, slug FROM company WHERE symbol=? ORDER BY isin", (symbol.upper(),))]


def search_stocks(db: sqlite3.Connection, q: str, *, limit: int | None = None, offset: int = 0) -> list[dict]:
    """SCAN of the company table. Symbol matches sort first."""
    pat = f"%{q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
    return [dict(r) for r in db.execute(
        "SELECT isin, symbol, name, slug FROM company WHERE symbol LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' "
        "ORDER BY (symbol LIKE ? ESCAPE '\\') DESC, name, isin LIMIT ? OFFSET ?",
        (pat, pat, pat, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT), max(0, offset)))]


def stock_prices(db: sqlite3.Connection, isin: str, *, start=None, end=None,
                 limit: int | None = None, offset: int = 0) -> list[dict]:
    where, args = _window(start, end)
    rows = _tuples(db.execute(f"SELECT d, close FROM stock_price WHERE isin=?{where} ORDER BY d LIMIT ? OFFSET ?",
                              [isin, *args, _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT), max(0, offset)]))
    return [{"date": ISO[d], "close": v} for d, v in rows]


def corporate_actions(db: sqlite3.Connection, isin: str, *, start=None, end=None,
                      limit: int | None = None, offset: int = 0) -> list[dict]:
    where, args = _window(start, end)
    rows = db.execute(f"SELECT d, kind, ratio, amount FROM corporate_action WHERE isin=?{where} "
                      "ORDER BY d DESC, kind LIMIT ? OFFSET ?",
                      [isin, *args, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT), max(0, offset)])
    return [{"date": undate(r["d"]).isoformat(), "kind": r["kind"], "ratio": r["ratio"], "amount": r["amount"]}
            for r in rows]


# ---------------------------------------------------------------- named series

def series_list(db: sqlite3.Connection, kind: str | None = None) -> list[dict]:
    sql = "SELECT name, kind, meta FROM series_meta"
    args: list = []
    if kind:
        sql += " WHERE kind=?"
        args.append(kind)
    return [{"name": r["name"], "kind": r["kind"], "meta": json.loads(r["meta"])}
            for r in db.execute(sql + " ORDER BY name", args)]


def series_meta(db: sqlite3.Connection, name: str) -> dict | None:
    row = db.execute("SELECT name, kind, meta FROM series_meta WHERE name=?", (name,)).fetchone()
    if row is None:
        return None
    return {"name": row["name"], "kind": row["kind"], "meta": json.loads(row["meta"])}


def series_points(db: sqlite3.Connection, name: str, *, start=None, end=None,
                  limit: int | None = None, offset: int = 0) -> list[dict]:
    where, args = _window(start, end)
    rows = _tuples(db.execute(f"SELECT d, v FROM series WHERE name=?{where} ORDER BY d LIMIT ? OFFSET ?",
                              [name, *args, _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT), max(0, offset)]))
    return [{"date": ISO[d], "value": v} for d, v in rows]


def series_values(db: sqlite3.Connection, name: str, *, limit: int | None = None) -> tuple[list[int], list[float]]:
    """series_points as day numbers and values, oldest first, for callers that date only a few points."""
    rows = _tuples(db.execute("SELECT d, v FROM series WHERE name=? ORDER BY d LIMIT ?",
                              (name, _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT)))).fetchall()
    return [d for d, _ in rows], [v for _, v in rows]


# ---------------------------------------------------------------- holdings

HOLDING_COLS = ("h.name AS security_name, h.isin, h.company, h.weight, h.value, h.quantity, "
                "h.sector, h.asset_class, h.side")


def _holding(r: sqlite3.Row) -> dict:
    d = dict(r)
    if "d" in d:
        d["date"] = undate(d.pop("d")).isoformat()
    return d


def holders_of(db: sqlite3.Connection, isin: str, *, on: date | str | None = None,
               start=None, end=None, limit: int | None = None, offset: int = 0) -> list[dict]:
    """Which funds held this ISIN, and when, with weights, newest first. Seeks holding_isin_weight_idx."""
    where, args = ("", [])
    if on is not None:
        where, args = " AND h.d=?", [_as_day(on)]
    else:
        if (lo := _as_day(start)) is not None:
            where += " AND h.d>=?"
            args.append(lo)
        if (hi := _as_day(end)) is not None:
            where += " AND h.d<=?"
            args.append(hi)
    # The page is picked from holding_isin_weight_idx alone; only its rows are read from the table.
    rows = db.execute(
        "WITH page AS (SELECT scheme_code, d, isin_key, side_key, name FROM holding h "
        f"WHERE h.isin=?{where} ORDER BY d DESC, weight DESC, scheme_code, name, side_key LIMIT ? OFFSET ?) "
        "SELECT h.d, h.scheme_code, f.name AS fund_name, f.fund_house, f.category, f.plan, "
        "h.name AS security_name, h.weight, h.value, h.quantity, h.sector, h.side "
        "FROM page p JOIN holding h ON h.scheme_code=p.scheme_code AND h.d=p.d AND h.isin_key=p.isin_key "
        "AND h.side_key=p.side_key AND h.name=p.name LEFT JOIN fund f ON f.scheme_code=h.scheme_code "
        "ORDER BY h.d DESC, h.weight DESC, h.scheme_code, h.name, h.side_key",
        [isin, *args, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT), max(0, offset)])
    return [_holding(r) for r in rows]


def holding_dates_for_isin(db: sqlite3.Connection, isin: str, *, limit: int | None = None) -> list[str]:
    """The disclosure dates this ISIN appears on."""
    return [ISO[r[0]] for r in db.execute(
        "SELECT DISTINCT d FROM holding WHERE isin=? ORDER BY d DESC LIMIT ?",
        (isin, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT)))]


def isin_ownership(db: sqlite3.Connection, isin: str, *, limit: int | None = None) -> list[dict]:
    """Total disclosed weight and holder count per date. Reads only holding_isin_weight_idx."""
    return [{"date": ISO[r["d"]], "funds": r["funds"],
             "total_weight": r["total_weight"], "total_value": r["total_value"]}
            for r in db.execute(
                "SELECT d, COUNT(*) AS funds, SUM(weight) AS total_weight, SUM(value) AS total_value "
                "FROM holding WHERE isin=? GROUP BY d ORDER BY d DESC LIMIT ?",
                (isin, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT)))]


def portfolio(db: sqlite3.Connection, scheme_code: int, *, on: date | str | None = None,
              limit: int | None = None, offset: int = 0) -> dict:
    """A fund's disclosed portfolio on a date, heaviest first.

    With no date, uses the newest disclosure. The date used is returned.
    """
    d = _as_day(on)
    if d is None:
        row = db.execute("SELECT MAX(d) FROM holding WHERE scheme_code=?", (int(scheme_code),)).fetchone()
        d = row[0] if row else None
    if d is None:
        return {"scheme_code": int(scheme_code), "date": None, "holdings": []}
    rows = db.execute(
        f"SELECT {HOLDING_COLS}, c.symbol FROM holding h LEFT JOIN company c ON c.isin=h.isin "
        "WHERE h.scheme_code=? AND h.d=? "
        "ORDER BY h.weight DESC NULLS LAST, h.name, h.isin_key, h.side_key LIMIT ? OFFSET ?",
        (int(scheme_code), d, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT), max(0, offset)))
    return {"scheme_code": int(scheme_code), "date": undate(d).isoformat(), "holdings": [dict(r) for r in rows]}


def portfolio_dates(db: sqlite3.Connection, scheme_code: int, *, limit: int | None = None) -> list[str]:
    """The dates this fund has disclosed a portfolio on."""
    return [ISO[r[0]] for r in db.execute(
        "SELECT DISTINCT d FROM holding WHERE scheme_code=? ORDER BY d DESC LIMIT ?",
        (int(scheme_code), _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT)))]


def position_history(db: sqlite3.Connection, scheme_code: int, isin: str,
                     *, limit: int | None = None) -> list[dict]:
    """One fund's weight in one security over time.

    isin_key, not isin, so the fund's primary-key range is read rather than every holder of the ISIN.
    """
    return [{"date": ISO[r["d"]], "security_name": r["name"], "weight": r["weight"],
             "value": r["value"], "quantity": r["quantity"], "side": r["side"]}
            for r in db.execute(
                "SELECT d, name, weight, value, quantity, side FROM holding WHERE isin_key=? AND scheme_code=? "
                "ORDER BY d DESC, name, side_key LIMIT ?",
                (isin, int(scheme_code), _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT)))]


def overlap(db: sqlite3.Connection, a: int, b: int, *, on: date | str | None = None,
            limit: int | None = None) -> dict:
    """Common holdings of two funds on their latest shared date, with both weights."""
    d = _as_day(on)
    if d is None:
        row = db.execute(
            "SELECT MAX(d) FROM (SELECT d FROM holding WHERE scheme_code=? "
            "INTERSECT SELECT d FROM holding WHERE scheme_code=?)", (int(a), int(b))).fetchone()
        d = row[0] if row else None
    if d is None:
        return {"funds": [int(a), int(b)], "date": None, "common_weight": 0.0, "holdings": []}
    # isin_key equals isin when it is not empty, and puts the hb lookup on the primary key.
    join = ("FROM holding ha JOIN holding hb ON hb.scheme_code=? AND hb.d=ha.d AND hb.isin_key=ha.isin_key "
            "WHERE ha.scheme_code=? AND ha.d=? AND ha.isin_key!=''")
    args = (int(b), int(a), d)
    # Summed over all common holdings, not just the returned page.
    common = db.execute(
        f"SELECT COALESCE(SUM(MIN(COALESCE(ha.weight, 0), COALESCE(hb.weight, 0))), 0) {join}", args).fetchone()[0]
    rows = db.execute(
        f"SELECT ha.isin, ha.name, ha.weight AS weight_a, hb.weight AS weight_b {join} "
        "ORDER BY MIN(ha.weight, hb.weight) DESC, ha.isin, ha.name LIMIT ?",
        (*args, _clamp(limit, DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT)))
    return {"funds": [int(a), int(b)], "date": undate(d).isoformat(),
            "common_weight": common, "holdings": [dict(r) for r in rows]}


# ---------------------------------------------------------------- derived analysis

def analysis(db: sqlite3.Connection, kind: str, slug: str = "") -> dict | None:
    """One analysis document, parsed."""
    row = db.execute("SELECT as_of, body FROM analysis WHERE kind=? AND slug=?", (kind, slug)).fetchone()
    return None if row is None else {"as_of": row["as_of"], **from_json(row["body"])}


def analysis_version(db: sqlite3.Connection) -> tuple:
    """A fingerprint of the analysis table that changes when a document is rewritten.

    octet_length reads no overflow pages, so this costs ~0.05 ms where parsing the documents costs
    ~100 ms. A rewrite with the same as_of and the same byte length goes unnoticed."""
    return tuple(tuple(r) for r in db.execute(
        "SELECT kind, slug, as_of, octet_length(body) FROM analysis ORDER BY kind, slug"))


def analysis_slugs(db: sqlite3.Connection, kind: str) -> list[dict]:
    return [dict(r) for r in db.execute(
        "SELECT slug, as_of FROM analysis WHERE kind=? ORDER BY slug", (kind,))]


# ---------------------------------------------------------------- plans

# Direct and Regular plans of a scheme share a portfolio but have separate codes and ISINs. Lists
# group them into one row per scheme.
_PLAN_WORD = re.compile(r"\b(direct|regular)\b", re.I)
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")
_PLAN = re.compile(r"\bplan\b", re.I)
_DASH_RUN = re.compile(r"\s*[-\u2013]\s*(?=[-\u2013])")
_DASH = re.compile(r"\s*[-\u2013]\s*")
_SPACES = re.compile(r"\s{2,}")
# Both name functions are pure and see the same ~12k fund names, so they are memoised.
_NAME_CACHE = 32_768


@lru_cache(maxsize=_NAME_CACHE)
def scheme_key(name: str, fund_house: str | None = None) -> str:
    """The key a Direct and a Regular plan of one scheme share: the name minus the plan word.

    Bracketed text and option words (Growth, IDCW) stay in the key. Some LIC ULIS plans differ only
    inside brackets.
    """
    v = (name or "").lower().replace("&", "and")
    return f"{fund_house or ''}|{_NOT_ALNUM.sub('', _PLAN_WORD.sub(' ', v))}"


def _group_plans(funds: list[dict]) -> list[dict]:
    """Collapse fund rows to one row per scheme, showing the direct plan when there is one."""
    groups: dict[str, dict] = {}
    for f in funds:
        g = groups.setdefault(scheme_key(f["name"], f.get("fund_house")),
                              {"plans": {}, "name": None, "fund_house": f.get("fund_house"),
                               "category": f.get("category")})
        g["plans"].setdefault(f.get("plan") or Plan.REGULAR, f)
    out = []
    for g in groups.values():
        shown = g["plans"].get(Plan.DIRECT) or next(iter(g["plans"].values()))
        out.append(g | {"scheme_code": shown["scheme_code"], "name": plan_free_name(shown["name"]),
                        "isin_growth": shown.get("isin_growth"), "shown_plan": shown.get("plan"),
                        "plans": {p: f["scheme_code"] for p, f in sorted(g["plans"].items())}})
    return sorted(out, key=lambda r: r["name"])


@lru_cache(maxsize=_NAME_CACHE)
def plan_free_name(name: str) -> str:
    """'HDFC Flexi Cap Fund - Direct Plan - Growth' -> 'HDFC Flexi Cap Fund - Growth'."""
    v = _PLAN_WORD.sub(" ", name or "")
    v = _PLAN.sub(" ", v)
    # Collapse the separator runs left behind, e.g. "Fund -  - Growth".
    v = _DASH_RUN.sub("", v)
    v = _DASH.sub(" - ", v)
    return _SPACES.sub(" ", v).strip(" -\u2013")


def schemes_in_category(db: sqlite3.Connection, category: str, *, limit: int | None = None) -> list[dict]:
    """funds_in_category, one row per scheme."""
    rows = [_fund(r) for r in db.execute(
        f"SELECT {FUND_COLS} FROM fund WHERE category=? ORDER BY name, scheme_code", (category,))]
    return _group_plans(rows)[:_clamp(limit, MAX_SCHEME_ROWS, MAX_SCHEME_ROWS)]


def search_schemes(db: sqlite3.Connection, q: str, *, limit: int | None = None) -> list[dict]:
    """search_funds, one row per scheme."""
    return _group_plans(_search_rows(db, q, None, SCHEME_SCAN_ROWS, 0))[:_clamp(limit, MAX_ROW_LIMIT, MAX_ROW_LIMIT)]


def fund_version(db: sqlite3.Connection) -> tuple:
    """Changes when the fund table gains or loses a row (~0.3 ms). A rename alone goes unnoticed."""
    return tuple(db.execute("SELECT COUNT(*), MAX(scheme_code) FROM fund").fetchone())


_CATEGORIES_CACHE: dict[tuple, list[dict]] = {}


def scheme_categories(db: sqlite3.Connection) -> list[dict]:
    """One row per category with a count of schemes, not plans. Cached on fund_version."""
    key = fund_version(db)
    if (hit := _CATEGORIES_CACHE.get(key)) is not None:
        return hit
    by_cat: dict[str, dict] = {}
    for r in db.execute("SELECT category, name, fund_house, plan FROM fund WHERE category IS NOT NULL"):
        c = by_cat.setdefault(r["category"], {"category": r["category"], "keys": set(), "plans": set()})
        c["keys"].add(scheme_key(r["name"], r["fund_house"]))
        c["plans"].add(r["plan"])
    out = sorted(({"category": c["category"], "schemes": len(c["keys"]),
                   "plans": sorted(p for p in c["plans"] if p)} for c in by_cat.values()),
                 key=lambda c: c["category"])
    _CATEGORIES_CACHE.clear()
    _CATEGORIES_CACHE[key] = out
    return out


def sibling_plan(db: sqlite3.Connection, scheme_code: int) -> dict | None:
    """The other plan of this scheme, or None. Matched by scheme_key, since ISINs differ per plan."""
    f = db.execute("SELECT scheme_code, name, fund_house, category, plan FROM fund WHERE scheme_code=?",
                   (int(scheme_code),)).fetchone()
    if f is None:
        return None
    key = scheme_key(f["name"], f["fund_house"])
    for r in db.execute("SELECT scheme_code, name, isin_growth, fund_house, category, plan FROM fund "
                        "WHERE fund_house IS ? AND plan IS NOT ? AND scheme_code != ?",
                        (f["fund_house"], f["plan"], f["scheme_code"])):
        if scheme_key(r["name"], r["fund_house"]) == key:
            return _fund(r)
    return None
