"""Read-only Chinese security names and industry labels for dashboard display."""

from __future__ import annotations

import csv
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Iterable, Mapping

from config.runtime import STOCKS_DATABASE_PATH

LOGGER = logging.getLogger(__name__)

# Yahoo Finance sector taxonomy used by legacy cn_info.sector and the K9 industry panel.
SECTOR_NAMES = {
    'Technology': '科技',
    'Communication Services': '通信服务',
    'Consumer Cyclical': '可选消费',
    'Consumer Defensive': '必需消费',
    'Healthcare': '医疗保健',
    'Financial Services': '金融',
    'Industrials': '工业',
    'Basic Materials': '基础材料',
    'Energy': '能源',
    'Utilities': '公用事业',
    'Real Estate': '房地产',
}

INDUSTRY_PANEL = (
    Path(__file__).resolve().parents[2]
    / 'K9_RealData_Package_20261204'
    / 'K9_RealData_Package_20261204'
    / 'panel'
    / 'industry_static.csv'
)

MYSQL_INDUSTRY_REFRESH_SECONDS = 30.0


def normalize_symbol(value: str) -> str:
    """Convert the Yahoo .SS suffix to the QMT .SH suffix used by the ledgers."""
    symbol = value.strip().upper()
    return symbol[:-3] + '.SH' if symbol.endswith('.SS') else symbol


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ''


def _mysql_setting(name: str, default: str) -> str:
    """Match the local downloader settings, including the Windows user environment."""
    value = os.environ.get(name)
    if value is None and os.name == 'nt':
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                value = winreg.QueryValueEx(key, name)[0]
        except (FileNotFoundError, OSError):
            pass
    return default if value is None else str(value)


def read_mysql_industries() -> dict[str, str]:
    """Read stock industries from the local stockdb MySQL database.

    QMT Shenwan level-one takes precedence over the Tushare broad industry.
    The caller treats this lookup as optional display data and handles failures.
    """
    import pymysql

    connection = pymysql.connect(
        host=_mysql_setting('MYSQL_HOST', '127.0.0.1'),
        port=int(_mysql_setting('MYSQL_PORT', '3306')),
        user=_mysql_setting('MYSQL_USER', 'root'),
        password=_mysql_setting('MYSQL_PASSWORD', ''),
        database=_mysql_setting('MYSQL_DATABASE', 'stockdb'),
        charset='utf8mb4', connect_timeout=3, read_timeout=10, autocommit=True,
    )
    try:
        industries: dict[str, str] = {}
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT ts_code, industry FROM ts_stock_basic '
                "WHERE industry IS NOT NULL AND industry <> '' "
            )
            for raw_code, raw_industry in cursor.fetchall():
                code = normalize_symbol(_text(raw_code))
                label = _text(raw_industry)
                if code and label:
                    industries[code] = label
            cursor.execute(
                'SELECT m.symbol, s.sector_name '
                'FROM qmt_industry_members m '
                'JOIN qmt_industry_sectors s '
                'ON s.taxonomy = m.taxonomy AND s.sector_code = m.sector_code '
                "WHERE m.taxonomy = 'SW1'"
            )
            for raw_code, raw_name in cursor.fetchall():
                code = normalize_symbol(_text(raw_code))
                label = _text(raw_name)
                if label.startswith('SW1'):
                    label = label[3:].strip()
                if code and label:
                    industries[code] = label
        return industries
    finally:
        connection.close()


class SymbolDirectory:
    """Map QMT-style codes (000001.SZ / 600519.SH) to a name and industry.

    Names prefer the Chinese Tushare tables in the legacy SQLite database.
    Industries prefer the live MySQL stockdb tables: QMT Shenwan level-one,
    then Tushare industry; legacy Yahoo sectors and the K9 panel are fallbacks.
    ETFs always show their tracked index. Reference data is optional: lookup
    failures log a warning and leave labels empty rather than breaking the
    dashboard. Each experiment keeps its own SQLite ledger; only labels are read.
    """

    def __init__(self, stocks_database: Path | str | None = None,
                 industry_panel: Path | str | None = None,
                 industry_reader: Callable[[], Mapping[str, str]] | None = None,
                 mysql_refresh_seconds: float = MYSQL_INDUSTRY_REFRESH_SECONDS):
        self.stocks_database = (Path(stocks_database) if stocks_database is not None
                                else Path(STOCKS_DATABASE_PATH))
        self.industry_panel = Path(industry_panel) if industry_panel is not None else INDUSTRY_PANEL
        self._industry_reader = industry_reader if industry_reader is not None else read_mysql_industries
        self._mysql_refresh_seconds = max(0.0, float(mysql_refresh_seconds))
        self._next_mysql_refresh = 0.0
        self._lock = threading.Lock()
        self._signature: object = object()
        self._names: dict[str, str] = {}
        self._database_industries: dict[str, str] = {}
        self._panel_industries: dict[str, str] = {}
        self._mysql_industries: dict[str, str] = {}
        self._legacy_industries: dict[str, str] = {}
        self._industries: dict[str, str] = {}
        self._etf_industries: dict[str, str] = {}

    @staticmethod
    def _stat(path: Path) -> tuple[int, int] | None:
        try:
            info = path.stat()
        except OSError:
            return None
        return info.st_mtime_ns, info.st_size

    def _rebuild_legacy_industries(self):
        legacy = dict(self._database_industries)
        for symbol, industry in self._panel_industries.items():
            legacy.setdefault(symbol, industry)
        self._legacy_industries = legacy
        self._rebuild_industries()

    def _rebuild_industries(self):
        # MySQL industries override the old Yahoo/static labels, while ETFs keep
        # showing their tracked index.
        self._industries = {**self._legacy_industries, **self._mysql_industries,
                            **self._etf_industries}

    def _refresh_mysql_industries(self):
        now = time.monotonic()
        if now < self._next_mysql_refresh:
            return
        self._next_mysql_refresh = now + self._mysql_refresh_seconds
        try:
            rows = self._industry_reader()
            industries: dict[str, str] = {}
            for raw_code, raw_industry in rows.items():
                code = normalize_symbol(raw_code) if isinstance(raw_code, str) else ''
                label = _text(raw_industry)
                if code and label:
                    industries[code] = label
        except Exception as error:
            LOGGER.warning('Industry classifications unavailable from MySQL stockdb: %s', error)
            return
        self._mysql_industries = industries
        self._rebuild_industries()

    def _refresh(self):
        self._refresh_mysql_industries()
        signature = (self._stat(self.stocks_database), self._stat(self.industry_panel))
        if signature == self._signature:
            return
        self._signature = signature

        try:
            names, industries, etf_industries = self._read_database()
        except (sqlite3.Error, OSError, ValueError) as error:
            LOGGER.warning('Security labels unavailable from %s: %s', self.stocks_database, error)
        else:
            self._names = names
            self._database_industries = industries
            self._etf_industries = etf_industries
            self._rebuild_legacy_industries()

        try:
            panel = self._read_industry_panel()
        except (OSError, csv.Error, UnicodeError, ValueError) as error:
            LOGGER.warning('Industry panel unavailable from %s: %s', self.industry_panel, error)
        else:
            self._panel_industries = panel
            self._rebuild_legacy_industries()
        self._rebuild_industries()

    def _read_database(self):
        names: dict[str, str] = {}
        industries: dict[str, str] = {}
        etf_industries: dict[str, str] = {}
        uri = self.stocks_database.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            for symbol, name, sector in db.execute('SELECT symbol, name, sector FROM cn_info'):
                code = normalize_symbol(symbol or '')
                if not code:
                    continue
                label = _text(name)
                if label:
                    names[code] = label
                sector = _text(sector)
                if sector:
                    industries[code] = SECTOR_NAMES.get(sector, sector)
            for ts_code, name in db.execute('SELECT ts_code, name FROM ts_stock_basic'):
                code = normalize_symbol(ts_code or '')
                label = _text(name)
                if code and label:
                    names[code] = label
            for ts_code, csname, cname, extname, index_name in db.execute(
                    'SELECT ts_code, csname, cname, extname, index_name FROM ts_etf_basic'):
                code = normalize_symbol(ts_code or '')
                if not code:
                    continue
                label = next((value for value in (_text(csname), _text(cname), _text(extname)) if value), '')
                if label:
                    names[code] = label
                index = _text(index_name)
                etf_industries[code] = f'指数基金 · {index}' if index else '指数基金'
        return names, industries, etf_industries

    def _read_industry_panel(self):
        panel: dict[str, str] = {}
        with self.industry_panel.open('r', encoding='utf-8-sig', newline='') as source:
            reader = csv.reader(source)
            header = next(reader, None)
            if not header or 'ts_code' not in header or 'industry' not in header:
                raise ValueError(f'Unexpected industry panel header: {header!r}')
            code_at = header.index('ts_code')
            industry_at = header.index('industry')
            for row in reader:
                if len(row) <= max(code_at, industry_at):
                    continue
                code = normalize_symbol(row[code_at])
                raw = _text(row[industry_at])
                if code and raw:
                    panel[code] = SECTOR_NAMES.get(raw, raw)
        return panel

    def labels(self, symbols: Iterable[str]) -> dict[str, dict[str, str | None]]:
        with self._lock:
            self._refresh()
            result = {}
            for symbol in set(symbols):
                code = normalize_symbol(symbol) if isinstance(symbol, str) else ''
                result[symbol] = {'name': self._names.get(code), 'industry': self._industries.get(code)}
        return result
