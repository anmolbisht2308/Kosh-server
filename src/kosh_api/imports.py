"""Read a broker's or fund platform's holdings statement: Excel, CSV or PDF.

Kosh no longer needs a CAS. People download the holdings statement each app already gives them
(Zerodha, Groww, Dhan, Upstox, Angel One, INDmoney, a depository participant's holding PDF, a
mutual fund holdings sheet, US stocks from INDmoney / Vested …) and upload one per account.

Everything here is pure: bytes in, holdings out. Nothing is written to disk or logged.

The readers look for meaning, not for one broker's exact layout:
  - Spreadsheets: find the header row by its column names (ISIN, quantity, units, price, value …),
    then read every row under it.
  - PDFs: every row of a depository holding statement starts with an ISIN, and somewhere after it
    has quantity, price and value where quantity × price ≈ value.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

ISIN_RE = re.compile(r"\bIN[EF0-9][A-Z0-9]{8}\d\b")
NUM_RE = re.compile(r"^\(?-?[₹$]?\s*-?[\d,]*\.?\d+\)?$")


class StatementError(ValueError):
    """A statement we can't read. The message is shown to the person as is."""


# ---------------- small helpers ----------------
def num(x: Any) -> float | None:
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).strip().replace(" ", "").replace(" ", "")
    if not s or s in {"-", "--", "NA", "N/A", "na"} or s.endswith("%"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("₹", "").replace("$", "").replace("Rs.", "").replace("INR", "").replace("USD", "").replace(",", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def mask(value: str | None, keep: int = 4) -> str | None:
    if not value:
        return None
    v = re.sub(r"\s", "", str(value))
    return "••" + v[-keep:] if len(v) > keep else v


def plan_from_name(name: str) -> str | None:
    n = name.lower()
    return "direct" if "direct" in n else "regular" if "regular" in n else None


_DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%m/%d/%Y")


def to_iso(s: Any) -> str | None:
    if isinstance(s, datetime):
        return s.date().isoformat()
    if isinstance(s, date):
        return s.isoformat()
    s = str(s or "").strip()
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(s, fmt).date()
        except ValueError:
            continue
        if 2000 <= d.year <= 2100:
            return d.isoformat()
    return None


_DATE_IN_TEXT = re.compile(r"(\d{4}-\d{2}-\d{2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{1,2}[- ][A-Za-z]{3,9}[- ]\d{4}|[A-Za-z]{3,9} \d{1,2}, \d{4})")


def as_of_from(text: str, filename: str) -> str | None:
    """'Holdings as on 14-12-2026', 'As Of Date 2026-12-14', 'HOLDINGS AS ON 2026-12-14', or a date in the file name."""
    for pat in (r"as\s*(?:on|of)(?:\s*date)?\s*[:\-]?\s*", r"(?:statement|report)\s*date\s*[:\-]?\s*", r"generated\s*on\s*[:\-]?\s*"):
        m = re.search(pat + _DATE_IN_TEXT.pattern, text, flags=re.I)
        if m and (d := to_iso(m.group(1))):
            return d
    for m in _DATE_IN_TEXT.finditer(filename or ""):
        if d := to_iso(m.group(1)):
            return d
    return None


# brokers and platforms named somewhere in the file (or its name), most specific first
BROKERS = [
    ("indmoney global", "INDmoney US"),
    ("vested", "Vested"),
    ("indstocks", "INDstocks"),
    ("indmoney", "INDmoney"),
    ("dhan", "Dhan"),
    ("raise securities", "Dhan"),
    ("zerodha broking", "Zerodha"),
    ("console.zerodha", "Zerodha"),
    ("zerodha", "Zerodha"),
    ("groww", "Groww"),
    ("nextbillion", "Groww"),
    ("upstox", "Upstox"),
    ("rksv", "Upstox"),
    ("angel one", "Angel One"),
    ("angel broking", "Angel One"),
    ("icici securities", "ICICI Direct"),
    ("icicidirect", "ICICI Direct"),
    ("hdfc securities", "HDFC Securities"),
    ("kotak securities", "Kotak Securities"),
    ("kotak neo", "Kotak Securities"),
    ("5paisa", "5paisa"),
    ("paytm money", "Paytm Money"),
    ("motilal oswal financial", "Motilal Oswal"),
    ("sharekhan", "Sharekhan"),
    ("fyers", "Fyers"),
    ("kuvera", "Kuvera"),
    ("coin by zerodha", "Zerodha Coin"),
    ("mf central", "MF Central"),
    ("sbicap", "SBI Securities"),
    ("axis securities", "Axis Direct"),
]


def broker_from(text: str, filename: str) -> str | None:
    t = f"{text}\n{filename}".lower()
    for key, label in BROKERS:
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", t):  # 'vested' must not match 'invested'
            return label
    # layouts that never print the platform's name
    if re.search(r"unique client code", t) and re.search(r"holdings statement for stocks", t):
        return "Groww"
    if re.search(r"scheme name", t) and re.search(r"\bsource\b", t) and re.search(r"folio no", t) and "xirr" in t:
        return "Groww"
    return None


ACCOUNT_PATTERNS = [
    r"(?:cdsl\s*)?bo\s*id\s*[:\-]?\s*(\d{16})",
    r"\b(1[23]\d{14})\b",  # CDSL BO id
    r"\b(IN\d{6}\s?\d{8})\b",  # NSDL DP + client id
    r"(?:unique\s*)?client\s*(?:code|id)\s*[:\-]?\s*([A-Z0-9]{5,20})",
    r"\bucc\s*[:\-]?\s*([A-Z0-9]{5,20})",
    r"account\s*(?:number|no\.?|id)\s*[:\-]?\s*([A-Z0-9]{5,20})",
    r"trading\s*id\s*[:\-]?\s*([A-Z0-9]{5,20})",
]


def account_from(text: str) -> str | None:
    for pat in ACCOUNT_PATTERNS:
        m = re.search(pat, text, flags=re.I)
        if m:
            return re.sub(r"\s", "", m.group(1))
    return None


# ---------------- what we return ----------------
@dataclass
class Parsed:
    kind: str  # "demat" | "mf" | "us" | "mixed"
    broker: str | None
    account_no: str | None
    as_of: str | None
    filename: str
    stocks: list[dict] = field(default_factory=list)
    mf: list[dict] = field(default_factory=list)
    bonds: list[dict] = field(default_factory=list)
    us: list[dict] = field(default_factory=list)
    statement_total: float | None = None
    currency: str = "INR"

    def label(self) -> str:
        who = self.broker or ("US stocks" if self.kind == "us" else "Mutual funds" if self.kind == "mf" else "Demat")
        if self.account_no:
            return f"{who} {mask(self.account_no)}"
        if self.kind == "mf" and self.broker:
            return f"{who} mutual funds"
        if self.kind == "us" and self.broker and "us" not in who.lower():
            return f"{who} US stocks"
        return who

    def key(self) -> str:
        """Same account uploaded again replaces the old copy; anything else is a new account."""
        base = f"{self.broker or '?'}|{self.account_no or '-'}|{self.kind}"
        if not self.broker and not self.account_no:  # nothing identifies it: the file name has to
            base += "|" + re.sub(r"[\d_\-\s()]+", "", (self.filename or "").lower())
        return hashlib.sha1(base.encode()).hexdigest()[:16]


# ---------------- spreadsheets ----------------
COLS: dict[str, tuple[str, ...]] = {
    # first match wins, so the more specific names come first
    "isin": ("isin code", "isin no", "isin"),
    "symbol": ("trading symbol", "tradingsymbol", "nse symbol", "symbol", "ticker", "scrip code", "scrip"),
    "name": ("scheme name", "fund name", "stock name", "security name", "company name", "instrument name", "instrument", "scrip name", "name of security", "security", "name", "scheme", "stock", "company"),
    "qty": ("total quantity", "total qty", "tot qty", "total holdings", "total holding", "net quantity", "net qty", "holding quantity", "quantity", "qty", "units", "no. of units", "balance units", "balance", "shares", "holdings"),
    "avg": ("average buy price", "avg. buy price", "avg buy price", "average price", "avg. price", "avg price", "avg cost", "avg. cost", "average cost", "buy avg", "buy average", "cost price", "purchase price", "average nav", "avg nav"),
    "invested": ("invested value", "buy value", "invested amount", "investment value", "total investment", "invested", "amount invested", "cost value", "purchase value", "total cost", "cost"),
    "price": ("closing price", "close price", "market price", "current price", "last traded price", "ltp", "last price", "current nav", "nav", "previous closing price", "prev. close", "rate", "price"),
    "value": ("closing value", "current value", "market value", "present value", "current amount", "cur. val", "cur val", "current val", "valuation", "holding value", "value"),
    "folio": ("folio no.", "folio no", "folio number", "folio"),
    "amc": ("amc", "fund house", "amc name"),
    "category": ("sub-category", "sub category", "category"),
}


def _norm_header(c: Any) -> str:
    s = str(c or "").strip().lower()
    s = re.sub(r"\(\s*(\$|usd|₹|inr|rs\.?)\s*\)", " ", s)
    s = s.replace("₹", " ").replace("$", " ")
    return re.sub(r"\s+", " ", s).strip(" :*.")


def _header_map(row: list[Any]) -> dict[str, int]:
    heads = [_norm_header(c) for c in row]
    found: dict[str, int] = {}
    if "quantity available" in heads:  # Zerodha Console: available + pledged + discrepant make the holding
        q = [i for i, h in enumerate(heads) if h.startswith("quantity") and "long term" not in h]
        found["qty"] = q[0]
        found["_qty_more"] = q[1:]  # type: ignore[assignment]
    for field_, names in COLS.items():
        if field_ in found:
            continue
        for n in names:
            idx = next((i for i, h in enumerate(heads) if h == n), None)
            if idx is None:
                idx = next((i for i, h in enumerate(heads) if h.startswith(n + " ") or h.endswith(" " + n)), None)
            if idx is not None and idx not in found.values() and idx not in (found.get("_qty_more") or []):
                found[field_] = idx
                break
    return found


def _is_header(found: dict) -> bool:
    return "qty" in found and any(k in found for k in ("isin", "name", "symbol"))


# A holdings statement is a few hundred rows and a few dozen columns. A sheet is read only this far, so a
# tiny file with one cell at XFD1048576 can't make the reader fill in billions of empty cells.
MAX_ROWS, MAX_COLS, MAX_SHEETS = 5000, 100, 20


def _trim(row: list[Any]) -> list[Any]:
    while row and row[-1] in (None, ""):
        row.pop()
    return row


def _rows_from_xlsx(data: bytes) -> list[tuple[str, list[list[Any]]]]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception:
        raise StatementError("This Excel file couldn't be opened. Download it again from your broker, or save it as CSV and upload that.")
    out = []
    try:
        for ws in wb.worksheets[:MAX_SHEETS]:
            rows = [_trim(list(r)) for r in ws.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLS, values_only=True)]
            out.append((ws.title or "", rows))
    finally:
        wb.close()
    return out


def _rows_from_xls(data: bytes) -> list[tuple[str, list[list[Any]]]]:
    """The old binary Excel format (Dhan's and several brokers' 'Download Excel' still give .xls)."""
    import xlrd

    try:
        wb = xlrd.open_workbook(file_contents=data, on_demand=True, ragged_rows=True)  # ragged: no padding to the widest row
    except Exception:
        # a password-protected .xlsx is wrapped in the same container as an old .xls
        raise StatementError("This Excel file couldn't be opened. If it has a password, open it, save a copy without one (or as CSV), and upload that.")
    out = []
    try:
        for i in range(min(wb.nsheets, MAX_SHEETS)):
            sh = wb.sheet_by_index(i)
            rows = []
            for r in range(min(sh.nrows, MAX_ROWS)):
                row = []
                for c in sh.row_slice(r, 0, min(sh.row_len(r), MAX_COLS)):
                    v = c.value
                    if c.ctype == xlrd.XL_CELL_DATE:
                        try:
                            v = xlrd.xldate.xldate_as_datetime(v, wb.datemode)
                        except Exception:
                            pass
                    elif c.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                        v = None
                    row.append(v)
                rows.append(_trim(row))
            out.append((sh.name or "", rows))
            wb.unload_sheet(i)
    finally:
        wb.release_resources()
    return out


def _rows_from_html(data: bytes) -> list[tuple[str, list[list[Any]]]]:
    """Some brokers' '.xls' downloads are really an HTML table."""
    from html.parser import HTMLParser

    class T(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.tables: list[list[list[str]]] = []
            self.row: list[str] | None = None
            self.cell: list[str] | None = None

        def handle_starttag(self, tag, attrs):
            if tag == "table":
                self.tables.append([])
            elif tag == "tr" and self.tables:
                self.row = []
            elif tag in ("td", "th") and self.row is not None:
                self.cell = []

        def handle_endtag(self, tag):
            if tag in ("td", "th") and self.cell is not None and self.row is not None:
                self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
                self.cell = None
            elif tag == "tr" and self.row is not None and self.tables:
                self.tables[-1].append(self.row)
                self.row = None

        def handle_data(self, d):
            if self.cell is not None:
                self.cell.append(d)

    t = T()
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            t.feed(data.decode(enc))
            break
        except UnicodeDecodeError:
            continue
    rows = [r for tb in t.tables for r in tb]
    return [("", rows)] if rows else []


def _rows_from_csv(data: bytes) -> list[tuple[str, list[list[Any]]]]:
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise StatementError("This file isn't a readable CSV")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [("", [list(r) for r in csv.reader(io.StringIO(text), dialect)])]


def _sheet_text(rows: list[list[Any]], upto: int | None = None) -> str:
    return "\n".join(" ".join(str(c) for c in r if c is not None and str(c).strip()) for r in rows[: upto or len(rows)])


def _kv(rows: list[list[Any]]) -> str:
    """'Unique Client Code' | '1234567890' pairs above the table, as 'Unique Client Code: 1234567890' lines."""
    lines = []
    for r in rows:
        cells = [str(c).strip() for c in r if c is not None and str(c).strip()]
        if len(cells) >= 2:
            lines.append(f"{cells[0]}: {' '.join(cells[1:])}")
        elif cells:
            lines.append(cells[0])
    return "\n".join(lines)


def _clean_name(s: Any) -> str:
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    return t[:160]


def parse_table(sheets: list[tuple[str, list[list[Any]]]], filename: str) -> Parsed:
    all_text = "\n".join(_kv(rows[:40]) for _, rows in sheets)
    usd_hint = bool(re.search(r"\(\s*\$\s*\)|\busd\b|indmoney global|\bvested\b|\bus stocks\b", all_text + filename, flags=re.I))
    p = Parsed(kind="demat", broker=broker_from(all_text, filename), account_no=account_from(all_text), as_of=as_of_from(all_text, filename), filename=filename)
    tables = 0
    for title, rows in sheets:
        h_idx, found = None, {}
        for i, r in enumerate(rows[:80]):
            f = _header_map(r)
            if _is_header(f):
                h_idx, found = i, f
                break
        if h_idx is None:
            continue
        tables += 1
        heads = " ".join(_norm_header(c) for c in rows[h_idx])
        raw_heads = " ".join(str(c or "") for c in rows[h_idx]).lower()
        usd = "$" in raw_heads or "usd" in raw_heads or (usd_hint and "isin" not in found)
        sheet_is_mf = bool(re.search(r"mutual|fund", title, re.I)) or "folio" in found or "scheme" in heads or "units" in heads or "amc" in found
        for r in rows[h_idx + 1 :]:
            def cell(k: str) -> Any:
                i = found.get(k)
                return r[i] if isinstance(i, int) and i < len(r) else None

            name = _clean_name(cell("name") or cell("symbol"))
            if not name or re.fullmatch(r"(grand\s*)?total.*|disclaimer.*|note.*|\*.*", name, flags=re.I):
                continue
            qty = num(cell("qty"))
            for i in found.get("_qty_more", []) or []:  # type: ignore[union-attr]
                qty = (qty or 0) + (num(r[i]) or 0 if i < len(r) else 0)
            if not qty or qty <= 0:
                continue
            isin_raw = str(cell("isin") or "").strip().upper()
            isin = isin_raw if ISIN_RE.fullmatch(isin_raw) else None
            symbol = str(cell("symbol") or "").strip().upper() or None
            if symbol and (symbol == name.upper() and " " in symbol):
                symbol = None
            price, value = num(cell("price")), num(cell("value"))
            avg, invested = num(cell("avg")), num(cell("invested"))
            if value is None and price is not None:
                value = qty * price
            if price is None and value is not None and qty:
                price = value / qty
            cost = invested if invested else (avg * qty if avg else None)
            item = {"name": name, "isin": isin, "symbol": symbol, "qty": qty, "price": price, "value": round(value or 0.0, 4), "cost": round(cost, 2) if cost else None}
            if usd:
                p.us.append(item)
            elif (isin and isin.startswith("INF")) or (not isin and sheet_is_mf):
                in_folio = sheet_is_mf and ("folio" in found or not isin or "units" in heads)
                p.mf.append({**item, "held_in": "folio" if in_folio else "demat", "folio": str(cell("folio") or "").strip() or None, "amc": _clean_name(cell("amc")) or None, "category": _clean_name(cell("category")) or None})
            elif isin and isin.startswith("IN0"):
                p.bonds.append(item)
            else:
                p.stocks.append(item)
    if not tables:
        raise StatementError("Kosh couldn't find a holdings table in this file. It needs columns like Name or ISIN, Quantity (or Units) and Value.")
    return _finish(p)


# ---------------- PDFs ----------------
_pdfium_lock = threading.Lock()  # PDFium isn't thread-safe, and uploads are read on a thread pool


def pdf_text(data: bytes, password: str = "") -> str:
    with _pdfium_lock:
        return _pdf_text(data, password)


def _pdf_text(data: bytes, password: str = "") -> str:
    import pypdfium2 as pdfium

    try:
        doc = pdfium.PdfDocument(data, password=password or None)
    except pdfium.PdfiumError as e:
        if "password" in str(e).lower():
            raise StatementError("This PDF is locked. Enter its password (often your PAN in capitals, or the one your broker set).")
        raise StatementError("This PDF couldn't be opened. Download it again from your broker.")
    try:
        return "\n".join(doc[i].get_textpage().get_text_range() for i in range(min(len(doc), 40)))
    finally:
        doc.close()


def _row_numbers(chunk: str) -> list[float]:
    out = []
    for tok in chunk.split():
        if tok.endswith("%"):
            continue
        if NUM_RE.match(tok):
            v = num(tok)
            if v is not None:
                out.append(v)
    return out


def _qty_price_value(nums: list[float]) -> tuple[float, float | None, float | None] | None:
    """The last run of three numbers where quantity × price ≈ value. Falls back to the first number as quantity."""
    for i in range(len(nums) - 3, -1, -1):
        q, pr, v = nums[i], nums[i + 1], nums[i + 2]
        if q > 0 and abs(q * pr - v) <= max(1.0, 0.01 * abs(v)):
            return q, pr, v
    if nums and nums[0] > 0:
        return nums[0], None, None
    return None


def parse_pdf(data: bytes, password: str, filename: str) -> Parsed:
    text = pdf_text(data, password).replace("￾", "").replace("­", "").replace("\r", "")
    text = text.replace("-\n", "-")  # 'MF-\nBANDHAN' stays 'MF-BANDHAN' (word breaks come as U+FFFE, removed above)
    hits = list(ISIN_RE.finditer(text))
    if not hits:
        raise StatementError("Kosh couldn't find any holdings in this PDF. Upload your broker's holdings statement, or its Excel/CSV version.")
    head = text[: hits[0].start()]
    p = Parsed(kind="demat", broker=broker_from(text[:4000], filename), account_no=account_from(head), as_of=as_of_from(head, filename), filename=filename)
    seen: set[str] = set()
    for n, m in enumerate(hits):
        end = hits[n + 1].start() if n + 1 < len(hits) else len(text)
        chunk = text[m.end() : end]
        stop = re.search(r"\n\s*(grand\s+)?total\b|\n\s*rights and obligations|\n\s*notes?:", chunk, flags=re.I)
        if stop:
            chunk = chunk[: stop.start()]
        isin = m.group(0)
        tokens = chunk.split()
        name_parts = []
        for tok in tokens:
            if NUM_RE.match(tok):
                break
            name_parts.append(tok)
        name = " ".join(name_parts)
        if "#" in name:  # 'NIPPON LIFE INDIA AM LTD\#NIPPON INDIA MF-NIPPON INDIA ETF GOLD BEES'
            name = name.split("#")[-1]
        name = name.replace("\\", "").strip(" -")
        qpv = _qty_price_value(_row_numbers(chunk))
        if not qpv or isin in seen:
            continue
        seen.add(isin)
        q, pr, v = qpv
        item = {"name": _clean_name(name) or isin, "isin": isin, "symbol": None, "qty": q, "price": pr or None, "value": round(v or 0.0, 4), "cost": None}
        if isin.startswith("INF"):
            p.mf.append({**item, "held_in": "demat", "folio": None, "amc": None, "category": None})
        elif isin.startswith("IN0"):
            p.bonds.append(item)
        else:
            p.stocks.append(item)
    return _finish(p)


def _finish(p: Parsed) -> Parsed:
    if not (p.stocks or p.mf or p.bonds or p.us):
        raise StatementError("This file has no holdings with a quantity above zero.")
    if p.us and not (p.stocks or p.mf or p.bonds):
        p.kind, p.currency = "us", "USD"
    elif p.mf and not (p.stocks or p.bonds or p.us) and any(m["held_in"] == "folio" for m in p.mf):
        p.kind = "mf"
    elif p.us:
        p.kind = "mixed"
    if p.statement_total is None:
        p.statement_total = round(sum(x["value"] or 0 for x in p.stocks + p.mf + p.bonds + p.us), 2)
    return p


def read_statement(data: bytes, filename: str, password: str = "") -> Parsed:
    name = (filename or "statement").strip()[:120]
    low = name.lower()
    if data.startswith(b"%PDF"):
        return parse_pdf(data, password, name)
    if data.startswith(b"PK"):
        return parse_table(_rows_from_xlsx(data), name)
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        return parse_table(_rows_from_xls(data), name)
    head = data[:4000].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith((b"<", b"\xff\xfe<", b"\xfe\xff\x00<")) and b"<table" in data[:200000].lower().replace(b"\x00", b""):
        return parse_table(_rows_from_html(data), name)
    if low.endswith((".csv", ".txt", ".tsv")) or b"," in data[:2000] or b"\t" in data[:2000]:
        return parse_table(_rows_from_csv(data), name)
    raise StatementError("Upload a holdings statement as Excel (.xlsx or .xls), CSV or PDF.")


# ---------------- turning parsed rows into stored holdings ----------------
def to_holdings(p: Parsed, label: str, account_id: str, today: str) -> dict:
    as_of = p.as_of or today
    acc = mask(p.account_no) or account_id[:6]
    out: dict[str, list] = {"mf": [], "stocks": [], "bonds": [], "us": []}
    for s in p.stocks:
        out["stocks"].append({"id": f"eq:{s['isin'] or s['symbol'] or s['name']}:{account_id}", "kind": "stock", "name": s["name"], "isin": s["isin"], "symbol": s["symbol"], "qty": s["qty"], "price": s["price"], "value": s["value"], "cost": s["cost"], "account": label, "account_id": account_id, "as_of": as_of})
    for m in p.mf:
        out["mf"].append({
            "id": f"mf:{m['isin'] or m['name']}:{m['folio'] or acc}", "kind": "mf", "held_in": m["held_in"], "name": m["name"], "isin": m["isin"], "amfi": None,
            "amc": m["amc"], "folio": m["folio"], "units": m["qty"], "nav": m["price"], "value": m["value"], "cost": m["cost"], "as_of": as_of,
            "plan": plan_from_name(m["name"]), "statement_category": m["category"], "transactions": [], "account": label, "account_id": account_id,
        })
    for b in p.bonds:
        out["bonds"].append({"id": f"bond:{b['isin']}:{account_id}", "kind": "bond", "name": b["name"], "isin": b["isin"], "qty": b["qty"], "value": b["value"], "cost": b["cost"], "account": label, "account_id": account_id, "as_of": as_of})
    for u in p.us:
        sym = (u["symbol"] or u["name"]).upper()
        out["us"].append({"id": f"us:{sym}:{account_id}", "kind": "us", "name": u["name"] if u["name"].upper() != sym else sym, "symbol": sym, "qty": u["qty"], "price_usd": u["price"], "value_usd": u["value"], "cost_usd": u["cost"], "account": label, "account_id": account_id, "as_of": as_of})
    return out
