"""
tv_screener.py  —  minimal in-repo replacement for `tradingview-screener`
========================================================================
WHY THIS EXISTS
---------------
`run_scans.py` depended on the PyPI package `tradingview-screener`
(shner-elmo/TradingView-Screener). On 2026-12-02 that package DISAPPEARED:

  pip: ERROR: Could not find a version that satisfies the requirement
       tradingview-screener<4,>=3.2 (from versions: none)

"from versions: none" means pip could not see a single release — the project
was deleted from PyPI, not merely yanked, and the GitHub repository 404s too
(the author's account still exists; that one repo is gone). So there is no
version to pin back to and no `git+https://…` fallback to point at.

Because `pip install -r requirements.txt` is the FOURTH step of every Python
workflow, losing it broke three pipelines at once — Refresh Dashboard Data,
Backtest Scans and Backfill Market Monitor — even though only `run_scans.py`
ever imported it.

WHAT IT REPLACES
----------------
Only the surface `run_scans.py` actually used:

    Query().set_markets(...).select(...).where(...).order_by(...).limit(n)
           .get_scanner_data()  ->  (total_count, DataFrame)
    col(field) > < >= <= == , .isin([...]) , .between(lo, hi)

The library was a thin wrapper over ONE public POST, which `breadth_monitor.py`
has been calling directly and unwrapped all along. The request shape below is
copied from that script precisely because it is already proven in production.

Keeping this in-repo removes a third-party dependency from the critical path:
the scans now break only if TradingView itself changes, not if a maintainer
deletes an account.
"""

from __future__ import annotations

import pandas as pd
import requests

SCAN_URL = "https://scanner.tradingview.com/{market}/scan?label-product=screener-stock"

# TradingView's filter operations, keyed by the Python operator they stand in
# for. `egreater`/`eless` are the inclusive forms (the "e" is "or equal").
_OPS = {
    "gt": "greater",
    "lt": "less",
    "ge": "egreater",
    "le": "eless",
    "eq": "equal",
    "ne": "nequal",
}


def _rhs(value):
    """A comparison target is either a literal or another column by name.

    `col("close") > col("SMA20")` is a real scan condition, and the API accepts
    a field name on the right-hand side, so a Column collapses to its name.
    """
    return value.name if isinstance(value, Column) else value


class Column:
    """One screener field. Comparison operators build filter dicts."""

    def __init__(self, name: str):
        self.name = name

    def _filter(self, op: str, right) -> dict:
        return {"left": self.name, "operation": _OPS[op], "right": _rhs(right)}

    def __gt__(self, other): return self._filter("gt", other)
    def __lt__(self, other): return self._filter("lt", other)
    def __ge__(self, other): return self._filter("ge", other)
    def __le__(self, other): return self._filter("le", other)
    def __eq__(self, other): return self._filter("eq", other)   # type: ignore[override]
    def __ne__(self, other): return self._filter("ne", other)   # type: ignore[override]

    __hash__ = None  # type: ignore[assignment]  # __eq__ returns a filter, not a bool

    def isin(self, values) -> dict:
        """Set membership, e.g. exchange in NASDAQ/NYSE/AMEX."""
        return {"left": self.name, "operation": "in_range", "right": list(values)}

    def between(self, low, high) -> dict:
        """Inclusive numeric band. `in_range` doubles as BETWEEN for numbers."""
        return {"left": self.name, "operation": "in_range", "right": [low, high]}

    def __repr__(self) -> str:
        return f"col({self.name!r})"


def col(name: str) -> Column:
    return Column(name)


Column_ = Column  # the 2.x export name, kept so either import style works


class Query:
    """Builds and runs one scanner request. Every setter returns self."""

    def __init__(self):
        self._market = "america"
        self._columns: list[str] = ["name"]
        self._filters: list[dict] = []
        self._sort: dict | None = None
        self._range: list[int] = [0, 50]
        self._session: requests.Session | None = None

    def set_markets(self, *markets: str) -> "Query":
        if markets:
            self._market = markets[0]
        return self

    def select(self, *columns: str) -> "Query":
        # "name" is the ticker and every caller relies on it, so keep it first
        # even when a caller's column list omits it.
        self._columns = list(dict.fromkeys(["name", *columns]))
        return self

    def where(self, *conditions: dict) -> "Query":
        self._filters = list(conditions)
        return self

    def order_by(self, field: str, ascending: bool = True) -> "Query":
        self._sort = {"sortBy": field, "sortOrder": "asc" if ascending else "desc"}
        return self

    def limit(self, n: int) -> "Query":
        self._range = [0, int(n)]
        return self

    def set_session(self, session: requests.Session) -> "Query":
        self._session = session
        return self

    def _payload(self) -> dict:
        payload = {
            "markets": [self._market],
            "filter": self._filters,
            "options": {"lang": "en"},
            # The scans state `type == stock` as an explicit filter, so the
            # symbol-set query stays open rather than narrowing it twice.
            "symbols": {"query": {"types": []}, "tickers": []},
            "columns": self._columns,
            "range": self._range,
        }
        if self._sort:
            payload["sort"] = self._sort
        return payload

    def get_scanner_data(self, timeout: int = 30) -> tuple[int, pd.DataFrame]:
        """Returns (total matches, rows) — the same pair the library returned.

        `total` is the full match count, which can exceed len(df) because
        `limit()` truncates the response.
        """
        post = (self._session or requests).post
        r = post(
            SCAN_URL.format(market=self._market),
            json=self._payload(),
            headers={"User-Agent": "Mighty7under/1.0"},
            timeout=timeout,
        )
        r.raise_for_status()
        body = r.json()

        total = int(body.get("totalCount") or 0)
        rows = []
        for item in body.get("data") or []:
            values = item.get("d") or []
            row = dict(zip(self._columns, values))
            # The library exposed the exchange-qualified symbol as `ticker`
            # alongside the plain `name`; keep both.
            row["ticker"] = item.get("s")
            rows.append(row)

        df = pd.DataFrame(rows, columns=["ticker", *self._columns]) if rows else pd.DataFrame()
        return total, df
