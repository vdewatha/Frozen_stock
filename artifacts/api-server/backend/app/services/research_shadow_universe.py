"""The research shadow book's stock list.

One hundred US stocks across all eleven sectors, from the largest companies
to small, volatile ones.  The list is fixed in code so it cannot drift with
results; size and volatility profiles are measured from the bars each
session, not labelled by hand.  It is today's list, so anything computed on
its past is survivor-biased: only sessions recorded as they happen count as
evidence.
"""
from __future__ import annotations

from app.core.config import settings

BENCHMARK = "SPY"
SECTORS: dict[str, tuple[str, ...]] = {
    "Technology": ("AAPL", "MSFT", "NVDA", "AVGO", "ORCL", "CRM", "ADBE", "AMD", "INTC", "CSCO", "QCOM", "MU",
                   "PLTR", "SNOW", "TWLO", "ENPH"),
    "Communication": ("GOOGL", "META", "NFLX", "DIS", "T", "VZ", "PINS"),
    "Consumer discretionary": ("AMZN", "TSLA", "HD", "MCD", "NKE", "SBUX", "GM", "F", "ABNB", "ETSY", "CROX"),
    "Consumer staples": ("PG", "KO", "PEP", "WMT", "COST", "MDLZ", "KR", "CELH"),
    "Health care": ("LLY", "UNH", "JNJ", "MRK", "ABBV", "PFE", "TMO", "ISRG", "GILD", "MRNA", "DXCM", "EXEL"),
    "Financials": ("JPM", "BAC", "WFC", "GS", "MS", "V", "MA", "SCHW", "C", "COIN", "SOFI"),
    "Industrials": ("CAT", "BA", "GE", "UPS", "HON", "DE", "UNP", "LMT", "DAL", "UBER", "AAL"),
    "Energy": ("XOM", "CVX", "COP", "SLB", "OXY", "EOG", "DVN", "RIG"),
    "Materials": ("LIN", "FCX", "NEM", "NUE", "DOW", "CLF"),
    "Utilities": ("NEE", "DUK", "SO", "AEP", "VST"),
    "Real estate": ("AMT", "PLD", "O", "SPG", "EQIX"),
}
SECTOR_OF = {symbol: sector for sector, symbols in SECTORS.items() for symbol in symbols}
BUILT_IN = tuple(symbol for symbols in SECTORS.values() for symbol in symbols)


def universe() -> list[str]:
    """The built-in list, then any configured extras, cut to the configured size."""
    seen, out = set(), []
    for symbol in (*BUILT_IN, *(str(s).strip().upper() for s in settings.research_shadow_extra_symbols)):
        if symbol and symbol != BENCHMARK and symbol not in seen and symbol.replace(".", "").isalnum():
            seen.add(symbol)
            out.append(symbol)
    return out[: settings.research_shadow_universe_size]


def sector(symbol: str) -> str:
    return SECTOR_OF.get(symbol, "Unclassified")
