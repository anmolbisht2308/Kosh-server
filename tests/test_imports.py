"""Holdings statements from brokers and fund apps, read without a CAS.

Every fixture is built here from made-up numbers in the layouts real apps use, so no real
statement ever lives in the repo.
"""

import io

import pytest

from kosh_api.imports import StatementError, read_statement, to_holdings
from kosh_api.normalize import merged, uploads
from kosh_api.prices import _closest_nav, fund_key


def xlsx(rows: list[list], title: str = "Sheet1") -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = title
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pdf(lines: list[str]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for line in lines:
        c.drawString(30, y, line)
        y -= 14
    c.save()
    return buf.getvalue()


# ---------------- spreadsheets ----------------
def test_stock_holdings_sheet_with_client_code():
    data = xlsx([
        ["Name", "Test Investor"],
        ["Unique Client Code", "1234567890"],
        [],
        ["Holdings statement for stocks as on 13-12-2026"],
        ["Stock Name", "ISIN", "Quantity", "Average buy price", "Buy value", "Closing price", "Closing value", "Unrealised P&L"],
        ["HDFC BANK LTD", "INE040A01034", 30, 785.71, 23571.3, 867.65, 26029.5, 2458.2],
        ["NIP IND ETF IT", "INF204KB15V2", 351, 32.57, 11432.07, 38.15, 13390.65, 1958.58],
        ["SOLD OUT LTD", "INE000X01010", 0, 10, 0, 10, 0, 0],
    ])
    p = read_statement(data, "Stocks_Holdings_Statement_1234567890_2026-12-13.xlsx")
    assert p.broker == "Groww" and p.kind == "demat" and p.as_of == "2026-12-13"
    assert p.label() == "Groww ••7890"
    assert [s["isin"] for s in p.stocks] == ["INE040A01034"] and p.stocks[0]["cost"] == 23571.3
    assert p.mf[0]["isin"] == "INF204KB15V2" and p.mf[0]["held_in"] == "demat"  # an ETF in demat


def test_mutual_fund_sheet_without_isins():
    data = xlsx([
        ["Personal Details"],
        ["Name", "Test Investor"],
        ["HOLDINGS AS ON 2026-12-14"],
        ["Scheme Name", "AMC", "Category", "Sub-category", "Folio No.", "Source", "Units", "Invested Value", "Current Value", "Returns", "XIRR"],
        ["Kotak Mid Cap Fund Direct Growth", "Kotak Mahindra Mutual Fund", "Equity", "Mid Cap", "11668066", "External", 508.376, "81696.53", "84463.11", 2766.5, "4.47%"],
        ["JM Flexi Cap Fund Growth", "JM Financial Mutual Fund", "Equity", "Flexi Cap", "77718681264", "Groww", 309.076, "29998.65", "32209.09", 2210.4, "4.49%"],
    ], "Holdings")
    p = read_statement(data, "Holdings_Statement_2026-12-14.xlsx")
    assert p.kind == "mf" and p.broker == "Groww" and p.as_of == "2026-12-14" and p.currency == "INR"
    assert len(p.mf) == 2 and all(m["held_in"] == "folio" and m["isin"] is None for m in p.mf)
    kotak = p.mf[0]
    assert kotak["folio"] == "11668066" and kotak["cost"] == 81696.53 and abs(kotak["price"] - 84463.11 / 508.376) < 1e-6


def test_us_stocks_sheet_in_dollars():
    data = xlsx([
        ["Holdings Details"],
        ["As Of Date", "2026-12-14"],
        ["Account Number", "ABCD000123"],
        [],
        ["Symbol", "Name", "Quantity", "($) Cost Price", "($) Invested Value", "($) Market Price", "($) Market Value", "($) Unrealized Returns", "Broker"],
        ["NVDA", "Nvidia", 4.188929296, 191.49, 802.14, 127.53, 534.2142, -267.93, "INDMONEY GLOBAL"],
        ["VOO", "Vanguard S&P 500 ETF", 0.28823732, 680.97, 196.28, 648.43, 186.9017, -9.38, "INDMONEY GLOBAL"],
    ], "Holdings Report")
    p = read_statement(data, "123_ALL_20261214.xlsx")
    assert p.kind == "us" and p.currency == "USD" and p.broker == "INDmoney US" and p.label() == "INDmoney US ••0123"
    assert [u["symbol"] for u in p.us] == ["NVDA", "VOO"] and p.us[0]["cost"] == 802.14
    h = to_holdings(p, p.label(), "acc1", "2026-12-14")
    assert h["us"][0]["value_usd"] == 534.2142 and h["us"][0]["id"] == "us:NVDA:acc1"


def test_console_style_quantity_columns_are_added_up():
    data = xlsx([
        ["Symbol", "ISIN", "Sector", "Quantity Available", "Quantity Discrepant", "Quantity Long Term", "Quantity Pledged (Margin)", "Quantity Pledged (Loan)", "Average Price", "Previous Closing Price"],
        ["INFY", "INE009A01021", "IT", 10, 0, 10, 5, 0, 1400, 1500],
    ], "Equity")
    p = read_statement(data, "holdings.xlsx")
    assert p.stocks[0]["qty"] == 15 and p.stocks[0]["value"] == 15 * 1500  # long-term is part of available, not extra


def test_csv_works_too():
    data = b"Instrument,ISIN,Qty.,Avg. cost,LTP,Cur. val\nTCS,INE467B01029,4,3000,2856.55,11426.2\n"
    p = read_statement(data, "holdings.csv")
    assert p.stocks[0]["qty"] == 4 and p.stocks[0]["value"] == 11426.2 and p.stocks[0]["cost"] == 12000


def test_old_xls_from_dhan_is_read():
    """Dhan's 'Download Excel' gives the old binary .xls; pledged shares count via Total Holdings."""
    from pathlib import Path

    data = (Path(__file__).parent / "fixtures" / "dhan_holding_summary.xls").read_bytes()
    p = read_statement(data, "KLLK_Demat_Holding_Summary.xls")
    assert p.broker == "Dhan" and p.label() == "Dhan ••1111" and p.as_of == "2026-12-25"
    assert {s["name"]: s["qty"] for s in p.stocks} == {"State Bank of India": 10, "Biocon": 19}
    assert [m["name"] for m in p.mf] == ["Zerodha Gold ETF (GOLDCASE)"] and p.mf[0]["held_in"] == "demat"
    assert p.statement_total == 20505.07


def test_html_table_saved_as_xls_is_read():
    html = (
        "<html><body><table><tr><th>Stock Name</th><th>ISIN</th><th>Quantity</th><th>Closing price</th><th>Closing value</th></tr>"
        "<tr><td>Biocon</td><td>INE376G01013</td><td>5</td><td>418.90</td><td>2,094.50</td></tr></table></body></html>"
    ).encode()
    p = read_statement(html, "holdings.xls")
    assert p.stocks[0]["qty"] == 5 and p.stocks[0]["value"] == 2094.5


def test_files_we_cannot_read_say_why():
    with pytest.raises(StatementError, match="holdings table"):
        read_statement(xlsx([["Hello", "World"], [1, 2]]), "x.xlsx")
    with pytest.raises(StatementError, match="password"):
        read_statement(b"\xd0\xcf\x11\xe0" + b"\0" * 100, "broken.xls")
    with pytest.raises(StatementError):
        read_statement(b"\x00\x01\x02", "x.bin")


# ---------------- PDFs ----------------
def test_depository_holding_pdf_one_row_per_line():
    data = pdf([
        "Test Securities Private Limited  Depository Participant of CDSL",
        "CDSL BOID: 1208340012345678 | Nomination Status: N",
        "Holding Summary as on 14-12-2026",
        "Sr. Security Type ISIN Security Name Free Holding Locked In Total Holdings Closing Price Valuation Portfolio %",
        "1 listed INE068V01023 Gland Pharma 3.00 0.00 3.00 3,320.50 9,961.50 6.06%",
        "2 listed INF0R8F01091 Zerodha Silver ETF 51.00 0.00 51.00 15.23 776.73 0.47%",
        "Total 10,738.23",
    ])
    p = read_statement(data, "Demat_Holding_Summary.pdf")
    assert p.account_no == "1208340012345678" and p.label().endswith("••5678") and p.as_of == "2026-12-14"
    assert p.stocks[0] == {"name": "Gland Pharma", "isin": "INE068V01023", "symbol": None, "qty": 3.0, "price": 3320.5, "value": 9961.5, "cost": None}
    assert p.mf[0]["isin"] == "INF0R8F01091" and p.mf[0]["qty"] == 51.0


def test_depository_pdf_with_names_over_several_lines():
    data = pdf([
        "DEPOSITORY HOLDING STATEMENT AS ON 10/12/2026",
        "BO ID 1209550012345678",
        "Sr. ISIN Code Company Name Free Bal Tot Qty Rate Value",
        "1 INE752E01010 POWER GRID CORPORATION OF IN-",
        "DIA LIMITED",
        "38.000 38.000 264.53 10052.14",
        "2 INF22M001093 JIO BLACKROCK AM (P) LTD\\#JIO",
        "BLACKROCK MF-JIOBLACKROCK FLEXI CAP FUND",
        "924.000 924.000 0.00 0.00",
        "Total 10052.14",
    ])
    p = read_statement(data, "HoldingsReport.pdf")
    assert p.as_of == "2026-12-10"
    assert p.stocks[0]["qty"] == 38 and p.stocks[0]["value"] == 10052.14
    assert p.mf[0]["qty"] == 924 and p.mf[0]["value"] == 0  # unpriced on the statement: live NAV fills it in
    assert "FLEXI CAP FUND" in p.mf[0]["name"]


# ---------------- fund names -> ISIN ----------------
def test_fund_keys_ignore_spacing_and_filler_words():
    assert fund_key("HDFC Flexi Cap Direct Plan Growth") == fund_key("HDFC Flexi Cap Fund") == "hdfcflexicap"
    assert fund_key("JM Flexi Cap Fund Growth") == fund_key("JM Flexicap Fund")
    assert fund_key("Kotak Mid Cap Fund Direct Growth") == fund_key("Kotak Midcap Fund")
    assert fund_key("Invesco India Large & Mid Cap Fund") == fund_key("Invesco India Large and Mid Cap Fund")


def test_blank_amfi_plan_is_settled_by_nav():
    rows = [{"isin": "R", "price": 105.77}, {"isin": "D", "price": 122.49}, {"isin": "X", "price": 47.8}]
    assert _closest_nav(rows, 123.01)["isin"] == "D"
    assert _closest_nav(rows, 80.0) is None  # nothing close enough: better unmatched than wrong


# ---------------- many accounts, counted once ----------------
def _acc(acc_id, label, kind, holdings, at):
    return {"id": acc_id, "key": acc_id, "label": label, "kind": kind, "as_of": "2026-12-14", "uploaded_at": at, "holdings": {"mf": [], "stocks": [], "bonds": [], "us": [], **holdings}}


def test_demat_fund_units_also_in_a_folio_are_counted_once():
    folio = {"id": "f1", "kind": "mf", "held_in": "folio", "isin": "INF879O01027", "folio": "20189835", "units": 428.589, "value": 41687.0, "cost": 39000.0}
    other_folio = {"id": "f2", "kind": "mf", "held_in": "folio", "isin": "INF879O01027", "folio": "9", "units": 102.8, "value": 9999.0}
    in_demat = {"id": "d1", "kind": "mf", "held_in": "demat", "isin": "INF879O01027", "units": 428.0, "value": 0.0, "account_id": "b"}
    etf = {"id": "d2", "kind": "mf", "held_in": "demat", "isin": "INF204KB17I5", "units": 51.0, "value": 6649.38, "account_id": "b"}
    stock_a = {"id": "s1", "kind": "stock", "isin": "INE040A01034", "qty": 30.0, "value": 26000.0, "account_id": "b"}
    stock_b = {"id": "s2", "kind": "stock", "isin": "INE040A01034", "qty": 10.0, "value": 8700.0, "account_id": "c"}
    p = {
        "accounts": [
            _acc("a", "Fund app", "mf", {"mf": [folio, other_folio]}, 1),
            _acc("b", "Broker ••4321", "demat", {"mf": [in_demat, etf], "stocks": [stock_a]}, 2),
            _acc("c", "Broker ••5678", "demat", {"stocks": [stock_b]}, 3),
        ]
    }
    view = merged(p)
    assert sorted(m["id"] for m in view["mf"]) == ["d2", "f1", "f2"]  # the 428 demat units are the folio's 428.589
    assert len(view["stocks"]) == 2  # the same share in two demats is two real holdings (one position, two lots)
    assert [a["id"] for a in uploads(p)] == ["c", "b", "a"]  # newest first


def test_older_cas_uploads_still_show_until_removed():
    p = {"rta": {"meta": {"source": "CAMS", "period_to": "2026-10-31"}, "holdings": {"mf": [{"id": "x", "held_in": "folio", "isin": "INF1", "folio": "1", "units": 1.0, "value": 10.0, "transactions": [{"date": "2026-01-01"}]}]}, "uploaded_at": 0}}
    accs = uploads(p)
    assert accs[0]["id"] == "rta" and accs[0]["legacy"] and accs[0]["as_of"] == "2026-10-31"
    assert len(merged(p)["mf"]) == 1


def test_accounts_also_read_as_old_statements():
    from kosh_api.normalize import as_statement

    a = {"id": "abc", "label": "Zerodha ••1234", "broker": "Zerodha", "as_of": "2026-12-01", "counts": {"stocks": 2}, "total": 100.0}
    s = as_statement(a)
    assert s["family"] == "abc" and s["source_label"] == "Zerodha ••1234" and s["period_to"] == "2026-12-01"
    assert s["counts"] == {"stocks": 2}


# ---------------- crypto wallets ----------------
def test_wallet_addresses_are_classified_and_secrets_refused():
    import pytest
    from kosh_api.crypto import WalletError, classify, short

    assert classify("0xAbCdEf0123456789abcdef0123456789ABCDEF01") == ("evm", "0xabcdef0123456789abcdef0123456789abcdef01")
    assert classify("bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq")[0] == "btc"
    assert classify("1BoatSLRHtKNngkdXEeobR76b53LETtpyT")[0] == "btc"
    assert classify("So11111111111111111111111111111111111111112")[0] == "sol"
    assert short("0xabcdef0123456789abcdef0123456789abcdef01") == "0xabcd…ef01"
    for bad, says in [("vitalik.eth", ".eth"), (" ".join(["word"] * 12), "recovery phrase"), ("0x1234", "isn't a wallet"), ("1BoatSLRHtKNngkdXEeobR76b53LETtpyX", "isn't a wallet")]:
        with pytest.raises(WalletError, match=says):
            classify(bad)


def test_coins_merge_across_wallets_and_networks():
    from kosh_api.enrich import consolidate

    lots = [
        {"id": "cr:ethereum:ethereum:w1", "kind": "crypto", "coin": "ethereum", "symbol": "ETH", "name": "Ether", "network_name": "Ethereum", "qty": 1.0, "value": 300000.0, "account": "MetaMask 0xabcd…ef01", "account_id": "w1"},
        {"id": "cr:ethereum:base:w1", "kind": "crypto", "coin": "ethereum", "symbol": "ETH", "name": "Ether", "network_name": "Base", "qty": 0.5, "value": 150000.0, "account": "MetaMask 0xabcd…ef01", "account_id": "w1"},
        {"id": "cr:bitcoin:bitcoin:w2", "kind": "crypto", "coin": "bitcoin", "symbol": "BTC", "name": "Bitcoin", "network_name": "Bitcoin", "qty": 0.01, "value": 43000.0, "account": "Bitcoin wallet", "account_id": "w2"},
    ]
    out = consolidate(lots, "crypto")
    eth = next(x for x in out if x["id"] == "cr:ethereum")
    assert eth["qty"] == 1.5 and eth["value"] == 450000.0
    assert eth["networks"] == ["Base", "Ethereum"]
    assert [l["network"] for l in eth["lots"]] == ["Ethereum", "Base"]
    assert "network_name" not in eth and "account_id" not in eth


# ---------------- overview chart ----------------
def test_breakdown_groups_classes_and_keeps_invested_honest():
    from kosh_api.analytics import breakdown

    funds = [
        {"asset": "equity", "plan": "direct", "category": "Equity Scheme - Mid Cap Fund", "value": 60000, "day_change": 300, "lots": [{"value": 60000, "cost": 50000}]},
        {"asset": "equity", "plan": "etf", "value": 10000, "lots": [{"value": 10000, "cost": None}]},
        {"asset": "gold", "plan": "etf", "value": 8000, "lots": [{"value": 8000, "cost": 6000}]},
        {"asset": "silver", "plan": "etf", "value": 2000, "lots": [{"value": 2000, "cost": 2500}]},
    ]
    stocks = [{"value": 15000, "day_change": -100, "lots": [{"value": 15000, "cost": 12000}]}]
    us = [{"value": 3000, "lots": [{"value": 3000, "cost": 2000}]}]
    coins = [{"name": "Bitcoin", "value": 2000, "lots": [{"value": 2000}]}]
    out = breakdown(funds, stocks, us, coins, [], None, 100000)

    assert [c["key"] for c in out] == ["equity_in", "global", "silver", "gold", "crypto"]
    eq = out[0]
    assert eq["value"] == 85000 and abs(eq["share"] - 0.85) < 1e-9
    assert eq["invested"] == 62000 and eq["invested_value"] == 75000 and eq["gain"] == 13000
    assert eq["cost_known"] == 2 and eq["count"] == 3 and eq["day_change"] == 200
    assert [s["label"] for s in eq["subs"]] == ["Mid Cap Fund", "Stocks", "ETFs"]
    assert eq["subs"][2]["invested"] is None and eq["subs"][2]["gain"] is None
    assert out[2]["gain"] == -500  # silver below cost
    crypto = out[4]
    assert crypto["subs"][0]["label"] == "Bitcoin" and crypto["invested"] is None


def test_wbtc_on_bnb_chain_is_read():
    """MetaMask's 'Wrapped Bitcoin' on BNB Chain is WBTC's LayerZero token, not BTCB."""
    import asyncio

    from kosh_api import crypto

    bsc = next(n for n in crypto.EVM if n.key == "bsc")
    wbtc = next(t for t in bsc.tokens if t.symbol == "WBTC")
    assert wbtc.contract.lower() == "0x0555e30da8f98308edb960aa94c0db47230d2b9c" and wbtc.decimals == 8

    class Reply:
        def __init__(self, calls):
            self.calls = calls

        def raise_for_status(self):
            pass

        def json(self):
            out = [{"id": 0, "result": "0x0"}]
            for c in self.calls[1:]:
                hit = c["params"][0]["to"] == wbtc.contract
                out.append({"id": c["id"], "result": hex(571000) if hit else "0x0"})
            return out

    class Client:
        async def post(self, url, json):
            return Reply(json)

    got = asyncio.run(crypto._evm_network(Client(), bsc, "0x" + "ab" * 20))
    assert [(t.symbol, q) for t, q in got] == [("WBTC", 0.00571)]


def test_a_tiny_spreadsheet_with_one_far_away_cell_is_read_quickly():
    """A 5 KB xlsx with a cell at column XFD used to make the reader fill in millions of empty cells
    (19 s and 1.4 GB measured): enough for any account to knock the server over."""
    import time

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws["A1"] = "hello"
    ws.cell(row=300, column=16384, value="far away")
    ws.cell(row=200_000, column=1, value="far down")
    buf = io.BytesIO()
    wb.save(buf)
    t = time.monotonic()
    with pytest.raises(StatementError):
        read_statement(buf.getvalue(), "bomb.xlsx")
    assert time.monotonic() - t < 3
