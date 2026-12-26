"""Credit card finder: a few questions about how someone spends, then the one card that fits them best.

How a card is picked:
  1. Hard limits first: the annual fee they're comfortable with, and UPI (only RuPay cards work on UPI).
     Invite-only cards are left out unless someone spends a lot and doesn't mind the fee.
  2. Every card that passes is valued for this person: what it gives back a year on their spend, weighted
     to what they said matters (a shopping site, a fuel brand, lounges, low forex markup...), minus the fee
     they'd actually pay (fees waived above a yearly spend are counted as waived when their spend gets there).
  3. The highest value wins; two runners-up are shown too. If nothing fits the limits, we relax the fee
     first, then UPI, and say so.

The card facts below are approximate, from the banks' public pages (mid-2026). Rates are shown as the rough
value back in rupees per ₹100 spent, assuming points are redeemed at their usual value. Banks change terms
often, so every result tells people to check the bank's page before applying. We earn nothing from any bank.
"""

from __future__ import annotations

from .fmt import rupees
from .quiz import Option, Question, Quiz, label

CARD_DATA_VERSION = "2026-12-27.1"
DISCLAIMER = "Card terms change often. Check the fee, rewards and limits on the bank's page before you apply. Kosh isn't paid by any bank."

O = Option
QUIZ = Quiz(
    "cards",
    [
        Question("need", "What do you want your card to be best at?", (
            O("travel", "Travel", "Lounges, air miles, low forex markup"),
            O("shopping", "Shopping & food", "Amazon, Flipkart, Swiggy, Zomato"),
            O("bills", "Bills, fuel & groceries", "Petrol, groceries, electricity and phone"),
            O("everyday", "A bit of everything", "Simple cashback on whatever you buy"),
        )),
        Question("fee", "How much annual fee is okay?", (
            O("free", "No fee, ever"),
            O("u500", "Up to ₹500 a year"),
            O("u2000", "Up to ₹2,000 a year"),
            O("u5000", "Up to ₹5,000 a year"),
            O("any", "Doesn't matter, show me the best"),
        ), hint="Many cards waive the fee if you spend enough in a year. We count that."),
        Question("travel_perk", "What does a good travel card mean to you?", (
            O("lounge", "Free airport lounges"),
            O("miles", "Air miles on flights"),
            O("forex", "Paying less abroad", "Low or zero forex markup"),
            O("hotel", "Hotel points and free nights"),
            O("train", "Train bookings on IRCTC"),
        ), when={"need": ("travel",)}),
        Question("airline", "Which airline do you fly most?", (
            O("indigo", "IndiGo"),
            O("air_india", "Air India"),
            O("flexible", "No favourite", "Points I can move to many airlines"),
        ), when={"travel_perk": ("miles",)}),
        Question("flights", "How often do you fly?", (
            O("frequent", "2 or more flights a month"),
            O("regular", "About 1 a month"),
            O("occasional", "A few times a year"),
        ), when={"travel_perk": ("lounge", "miles")}),
        Question("shop_where", "Where does most of your shopping go?", (
            O("amazon", "Amazon"),
            O("flipkart", "Flipkart & Myntra"),
            O("food", "Swiggy & Zomato"),
            O("online", "All over online", "No single favourite site"),
            O("tata", "Tata Neu apps", "BigBasket, Croma, Tata CLiQ"),
        ), when={"need": ("shopping",)}),
        Question("bill_type", "Which of these is your biggest bill?", (
            O("fuel", "Petrol or diesel"),
            O("groceries", "Groceries"),
            O("utility", "Electricity, phone and other bills"),
        ), when={"need": ("bills",)}),
        Question("fuel_brand", "Which pump do you use most?", (
            O("iocl", "IndianOil"),
            O("bpcl", "Bharat Petroleum (BPCL)"),
            O("hpcl", "HP (HPCL)"),
            O("any", "Whichever is closest"),
        ), when={"bill_type": ("fuel",)}),
        Question("everyday_mode", "Do you mostly pay online or in shops?", (
            O("online", "Mostly online"),
            O("offline", "Mostly in shops"),
            O("mixed", "About half and half"),
        ), when={"need": ("everyday",)}),
        Question("upi", "Do you want to pay by UPI with this card?", (
            O("yes", "Yes, I need UPI", "Only RuPay credit cards work on UPI"),
            O("no", "Doesn't matter"),
        )),
        Question("spend", "How much do you spend on cards in a month?", (
            O("low", "Under ₹15,000"),
            O("mid", "₹15,000 to ₹50,000"),
            O("high", "Over ₹50,000"),
        )),
    ],
)

FEE_LIMIT = {"free": 0, "u500": 500, "u2000": 2000, "u5000": 5000, "any": None}
SPEND = {"low": 10_000, "mid": 30_000, "high": 80_000}  # a typical month in each band
LOUNGE_NEED = {"frequent": 24, "regular": 12, "occasional": 4}  # visits a year that would actually get used
FLIGHT_SHARE = {"frequent": 0.35, "regular": 0.25, "occasional": 0.10}  # share of spend on flights
LOUNGE_VISIT = 1000  # roughly what one lounge visit would cost you otherwise
UNLIMITED = -1

CAT_LABEL = {
    "amazon": "Amazon", "flipkart": "Flipkart and Myntra", "food": "Swiggy and Zomato", "online": "online shopping",
    "tata": "Tata Neu, BigBasket and Croma", "grocery": "groceries", "utility": "bills and recharges",
    "fuel_iocl": "IndianOil fuel", "fuel_bpcl": "BPCL fuel", "fuel_hpcl": "HPCL fuel", "railway": "IRCTC train tickets",
    "travel": "flights and hotels", "airline": "flights", "hotel": "hotel stays", "offline": "shop spends",
}
# where a site-specific rate is missing, the card's general online rate applies
FALLBACK = {"amazon": "online", "flipkart": "online", "food": "online", "tata": "online"}

HDFC = "https://www.hdfcbank.com/personal/pay/cards/credit-cards"
AXIS = "https://www.axisbank.com/retail/cards/credit-card"
SBI = "https://www.sbicard.com/en/personal/credit-cards.page"
ICICI = "https://www.icicibank.com/personal-banking/cards/credit-card"
IDFC = "https://www.idfcfirstbank.com/credit-card"
AMEX = "https://www.americanexpress.com/in/credit-cards/"
HSBC = "https://www.hsbc.co.in/credit-cards/"


def _card(id, name, bank, url, *, networks, joining, annual, waiver=None, base, rates=None, cap=None, lounge_dom=0, lounge_intl=0,
          forex=3.5, airline=None, miles=False, hotel=None, invite=False, locked=False, lounge_min=0, milestones=(), highlights=(), caveat=None) -> dict:
    return dict(id=id, name=name, bank=bank, url=url, networks=list(networks), upi="rupay" in networks, joining=joining, annual=annual,
                waiver=waiver, base=base, rates=rates or {}, cap=cap, lounge_dom=lounge_dom, lounge_intl=lounge_intl, forex=forex,
                airline=airline, miles=miles, hotel=hotel, invite=invite, locked=locked, lounge_min=lounge_min,
                milestones=list(milestones), highlights=list(highlights), caveat=caveat)


CARDS: list[dict] = [
    # ---- shopping ----
    _card("amazon-pay-icici", "Amazon Pay ICICI Bank", "ICICI Bank", ICICI, networks=["visa"], joining=0, annual=0, base=1,
          rates={"amazon": 5}, forex=1.99, highlights=["5% back on Amazon for Prime members (3% otherwise)", "2% at Amazon Pay partner merchants"]),
    _card("flipkart-axis", "Flipkart Axis Bank", "Axis Bank", AXIS, networks=["visa", "mastercard"], joining=500, annual=500, waiver=350_000, base=1,
          rates={"flipkart": 5, "food": 4, "travel": 5}, cap=1_333, highlights=["5% back on Flipkart and Cleartrip, 7.5% on Myntra", "4% on Swiggy, PVR, Uber and cult.fit"],
          caveat="Flipkart and Myntra cashback is capped each quarter."),
    _card("sbi-cashback", "SBI Card CASHBACK", "SBI Card", SBI, networks=["visa"], joining=999, annual=999, waiver=200_000, base=1,
          rates={"online": 5, "amazon": 5, "flipkart": 5, "food": 5, "tata": 5}, cap=5_000,
          highlights=["5% back on almost all online spends", "1% back in shops"], caveat="Online cashback is capped at ₹5,000 a month; rent, fuel, wallets and bills earn nothing."),
    _card("hdfc-millennia", "HDFC Bank Millennia", "HDFC Bank", HDFC, networks=["visa", "mastercard"], joining=1000, annual=1000, waiver=100_000, base=1,
          rates={"amazon": 5, "flipkart": 5, "food": 5, "tata": 5}, cap=1_000, lounge_dom=4,
          lounge_min=33_000, highlights=["5% back on Amazon, Flipkart, Myntra, Swiggy, Zomato, Uber and more", "1% back on everything else"],
          caveat="5% cashback is capped at ₹1,000 a month; lounge visits need a quarterly spend."),
    _card("swiggy-hdfc", "Swiggy HDFC Bank", "HDFC Bank", HDFC, networks=["mastercard"], joining=500, annual=500, waiver=200_000, base=1,
          rates={"food": 10, "grocery": 10, "online": 5, "amazon": 5, "flipkart": 5, "tata": 5}, cap=3_000,
          highlights=["10% back on Swiggy food, Instamart and Dineout", "5% back on most online shopping"], caveat="Each cashback category has a monthly cap."),
    _card("tata-neu-infinity-hdfc", "Tata Neu Infinity HDFC Bank", "HDFC Bank", HDFC, networks=["rupay", "visa"], joining=1499, annual=1499, waiver=300_000,
          base=1.5, rates={"tata": 5, "grocery": 5}, lounge_dom=8, lounge_intl=4, forex=2,
          highlights=["5% back as NeuCoins on Tata Neu, BigBasket, Croma and Tata CLiQ", "1.5% back everywhere else, UPI included on RuPay"]),
    _card("tata-neu-plus-hdfc", "Tata Neu Plus HDFC Bank", "HDFC Bank", HDFC, networks=["rupay", "visa"], joining=499, annual=499, waiver=100_000,
          base=1, rates={"tata": 2, "grocery": 2}, lounge_dom=4,
          highlights=["2% back as NeuCoins on Tata Neu and partner brands", "Works on UPI with the RuPay version"]),
    _card("hsbc-live-plus", "HSBC Live+", "HSBC", HSBC, networks=["visa"], joining=999, annual=999, waiver=200_000, base=1.5,
          rates={"food": 10, "grocery": 10}, cap=1_000, lounge_dom=4,
          highlights=["10% back on dining, food delivery and groceries", "1.5% back on most other spends"], caveat="10% cashback is capped at ₹1,000 a month."),
    _card("sc-smart", "Standard Chartered Smart", "Standard Chartered", "https://www.sc.com/in/credit-cards/", networks=["visa"], joining=499, annual=499,
          waiver=120_000, base=1, rates={"online": 2}, cap=1_000, highlights=["2% back on all online spends", "1% back in shops"]),
    # ---- bills ----
    _card("axis-airtel", "Airtel Axis Bank", "Axis Bank", AXIS, networks=["mastercard"], joining=500, annual=500, waiver=200_000, base=1,
          rates={"utility": 10, "food": 10, "grocery": 10}, cap=1_000,
          highlights=["25% back on Airtel bills, 10% on electricity, gas and water through Airtel Thanks", "10% back on Swiggy, Zomato and BigBasket"],
          caveat="Each cashback category has a monthly cap."),
    _card("axis-ace", "Axis Bank ACE", "Axis Bank", AXIS, networks=["visa"], joining=499, annual=499, waiver=200_000, base=1.5,
          rates={"utility": 5, "food": 4}, cap=500, highlights=["5% back on bills paid through Google Pay", "4% on Swiggy, Zomato and Ola, 1.5% on the rest"],
          caveat="The 5% and 4% cashback together are capped at ₹500 a month."),
    _card("sbi-simplysave", "SBI Card SimplySAVE", "SBI Card", SBI, networks=["rupay", "visa"], joining=499, annual=499, waiver=100_000, base=0.17,
          rates={"grocery": 1.67, "food": 1.67}, highlights=["10 points per ₹150 on groceries, dining and movies", "Works on UPI with the RuPay version"]),
    _card("indianoil-hdfc", "IndianOil HDFC Bank", "HDFC Bank", HDFC, networks=["visa"], joining=500, annual=500, waiver=50_000, base=0.7,
          rates={"fuel_iocl": 5, "grocery": 5, "utility": 5}, cap=400, highlights=["5% back as fuel points at IndianOil", "5% on groceries and bill payments"],
          caveat="Fuel points and grocery/bill points have monthly caps."),
    _card("indianoil-axis", "IndianOil Axis Bank", "Axis Bank", AXIS, networks=["visa"], joining=500, annual=500, waiver=350_000, base=0.2,
          rates={"fuel_iocl": 4, "online": 1}, cap=200, highlights=["4% back at IndianOil pumps", "1% fuel surcharge waived"]),
    _card("bpcl-sbi-octane", "BPCL SBI Card OCTANE", "SBI Card", SBI, networks=["visa"], joining=1499, annual=1499, waiver=200_000, base=0.25,
          rates={"fuel_bpcl": 7.25, "grocery": 2.5, "food": 2.5}, cap=1_500, lounge_dom=4,
          highlights=["7.25% back at BPCL pumps", "2.5% on dining, movies and groceries"]),
    _card("bpcl-sbi", "BPCL SBI Card", "SBI Card", SBI, networks=["visa"], joining=499, annual=499, waiver=50_000, base=0.25,
          rates={"fuel_bpcl": 4.25, "grocery": 1.25, "food": 1.25}, cap=300, highlights=["4.25% back at BPCL pumps", "1.25% on groceries, dining and movies"]),
    _card("hpcl-icici-super-saver", "HPCL Super Saver ICICI Bank", "ICICI Bank", ICICI, networks=["visa"], joining=500, annual=500, waiver=150_000,
          base=0.5, rates={"fuel_hpcl": 5, "grocery": 5, "utility": 5}, cap=400, highlights=["5% back at HPCL pumps", "5% on groceries and electricity bills"]),
    # ---- travel ----
    _card("hdfc-regalia-gold", "HDFC Bank Regalia Gold", "HDFC Bank", HDFC, networks=["visa", "mastercard"], joining=2500, annual=2500, waiver=400_000,
          base=1.33, rates={"travel": 5}, lounge_dom=12, lounge_intl=6, forex=2, miles=True,
          milestones=[(500_000, 5_000, "travel"), (750_000, 5_000, "travel")], highlights=["12 domestic and 6 international lounge visits a year", "Points move to partner airlines and hotels", "2% forex markup"]),
    _card("hdfc-infinia", "HDFC Bank Infinia Metal", "HDFC Bank", HDFC, networks=["visa", "mastercard"], joining=12500, annual=12500, waiver=1_000_000,
          base=3.3, rates={"travel": 16, "hotel": 16}, cap=5_000, lounge_dom=UNLIMITED, lounge_intl=UNLIMITED, forex=2, miles=True, hotel="SmartBuy",
          invite=True, highlights=["Unlimited lounges in India and abroad", "3.3% back on everything, up to 16% on SmartBuy travel"], caveat="By invitation or high income only."),
    _card("hdfc-diners-black", "HDFC Bank Diners Club Black Metal", "HDFC Bank", HDFC, networks=["diners"], joining=10000, annual=10000, waiver=800_000,
          base=3.3, rates={"travel": 16, "hotel": 16}, cap=5_000, lounge_dom=UNLIMITED, lounge_intl=UNLIMITED, forex=2, miles=True,
          highlights=["Unlimited lounges in India and abroad", "3.3% back on everything, up to 16% on SmartBuy travel"],
          caveat="Diners Club isn't accepted everywhere, especially abroad."),
    _card("axis-atlas", "Axis Bank Atlas", "Axis Bank", AXIS, networks=["visa"], joining=5000, annual=5000, base=2,
          rates={"travel": 5}, lounge_dom=8, lounge_intl=4, miles=True, hotel="Accor and Marriott (transfer)",
          milestones=[(300_000, 2_500, "travel"), (750_000, 5_000, "travel")], highlights=["5 EDGE Miles per ₹100 on travel, 2 on the rest", "Miles move to over 20 airlines and hotels"], caveat="Lounge visits grow with the tier you reach by spending."),
    _card("idfc-wealth", "IDFC FIRST Wealth", "IDFC FIRST Bank", IDFC, networks=["visa"], joining=0, annual=0, base=1,
          lounge_dom=8, lounge_intl=4, forex=1.5, lounge_min=20_000, highlights=["Lifetime free", "1.5% forex markup", "Lounge visits in India and abroad"],
          caveat="Lounge access needs ₹20,000 of spend in the previous month."),
    _card("idfc-select", "IDFC FIRST Select", "IDFC FIRST Bank", IDFC, networks=["visa"], joining=0, annual=0, base=1,
          lounge_dom=8, forex=1.99, lounge_min=20_000, highlights=["Lifetime free", "1.99% forex markup", "Domestic lounge visits"],
          caveat="Lounge access needs ₹20,000 of spend in the previous month."),
    _card("idfc-wow", "IDFC FIRST WOW!", "IDFC FIRST Bank", IDFC, networks=["visa"], joining=0, annual=0, base=0.5,
          forex=0, highlights=["Zero forex markup", "Lifetime free, issued against a fixed deposit: no income proof needed"]),
    _card("scapia-federal", "Scapia Federal Bank", "Federal Bank", "https://www.scapia.cards", networks=["visa", "rupay"], joining=0, annual=0, base=2,
          rates={"travel": 4}, lounge_dom=UNLIMITED, forex=0, locked=True,
          lounge_min=20_000, highlights=["Zero forex markup", "Lifetime free", "Scapia coins worth about 2% on spends, more on travel booked in the app"],
          caveat="Domestic lounge access needs a minimum spend each month."),
    _card("onecard", "OneCard", "OneCard (with partner banks)", "https://www.getonecard.app", networks=["visa"], joining=0, annual=0, base=0.5,
          rates={"online": 1}, forex=1, highlights=["Lifetime free metal card", "1% forex markup", "5x points in your top two spend categories"]),
    _card("indigo-hdfc", "IndiGo HDFC Bank (6E Rewards XL)", "HDFC Bank", HDFC, networks=["mastercard"], joining=1500, annual=1500, base=2,
          rates={"airline": 5, "food": 3, "grocery": 3}, lounge_dom=8, airline="indigo", locked=True,
          milestones=[(0, 3_000, "airline")], highlights=["5% back as IndiGo rewards on IndiGo flights", "2% back as IndiGo rewards on other spends"]),
    _card("air-india-sbi-signature", "Air India SBI Signature", "SBI Card", SBI, networks=["visa"], joining=4999, annual=4999, waiver=500_000, base=1,
          rates={"airline": 7.5}, lounge_dom=8, lounge_intl=4, airline="air_india", locked=True,
          milestones=[(0, 5_000, "airline")], highlights=["About 7.5% back as Maharaja points on Air India tickets", "Lounges in India and abroad"]),
    _card("air-india-sbi-platinum", "Air India SBI Platinum", "SBI Card", SBI, networks=["visa"], joining=1499, annual=1499, waiver=200_000, base=0.5,
          rates={"airline": 3.75}, lounge_dom=8, airline="air_india", locked=True, highlights=["About 3.75% back as Maharaja points on Air India tickets"]),
    _card("marriott-hdfc", "Marriott Bonvoy HDFC Bank", "HDFC Bank", HDFC, networks=["diners"], joining=3000, annual=3000, base=1,
          rates={"hotel": 4.5}, lounge_dom=12, lounge_intl=12, hotel="Marriott", locked=True,
          milestones=[(0, 10_000, "hotel")], highlights=["A free night at a Marriott hotel each year, more at spend milestones", "Marriott Bonvoy Silver Elite status"],
          caveat="Diners Club isn't accepted everywhere."),
    _card("amex-platinum-travel", "American Express Platinum Travel", "American Express", AMEX, networks=["amex"], joining=5000, annual=5000, base=1,
          rates={"travel": 3, "hotel": 3}, lounge_dom=8, miles=True, hotel="Taj (voucher at milestone)",
          milestones=[(190_000, 5_000, "travel"), (400_000, 12_000, "travel")], highlights=["Travel vouchers worth about ₹10,000 at ₹4 lakh a year", "8 domestic lounge visits a year"],
          caveat="Amex isn't accepted at every shop."),
    _card("amex-platinum-charge", "American Express Platinum Charge", "American Express", AMEX, networks=["amex"], joining=66000, annual=66000, base=1.5,
          rates={"hotel": 5, "travel": 3}, lounge_dom=UNLIMITED, lounge_intl=UNLIMITED, miles=True, hotel="Marriott, Hilton and Taj status",
          highlights=["Unlimited lounges worldwide", "Top-tier hotel status and travel credits"], caveat="Very high fee; worth it only for frequent luxury travel."),
    _card("hsbc-travelone", "HSBC TravelOne", "HSBC", HSBC, networks=["mastercard"], joining=4999, annual=4999, waiver=800_000, base=1,
          rates={"travel": 4}, lounge_dom=6, lounge_intl=4, miles=True, highlights=["Points move 1:1 to partner airlines and hotels", "Lounges in India and abroad"]),
    _card("icici-coral", "ICICI Bank Coral", "ICICI Bank", ICICI, networks=["rupay", "visa"], joining=500, annual=500, waiver=150_000, base=0.5,
          lounge_dom=4, lounge_min=25_000, highlights=["Domestic airport and railway lounge visits", "Works on UPI with the RuPay version"],
          caveat="Lounge visits need a minimum spend in the previous quarter."),
    _card("icici-emeralde", "ICICI Bank Emeralde Private Metal", "ICICI Bank", ICICI, networks=["visa"], joining=12499, annual=12499, waiver=1_000_000,
          base=3, lounge_dom=UNLIMITED, lounge_intl=UNLIMITED, forex=2, invite=True,
          highlights=["Unlimited lounges in India and abroad", "About 3% back on spends"], caveat="For high incomes."),
    _card("irctc-sbi", "IRCTC SBI Card (RuPay)", "SBI Card", SBI, networks=["rupay"], joining=500, annual=300, base=0.8,
          rates={"railway": 10}, highlights=["10% back on AC train tickets booked on IRCTC", "Railway lounge visits", "Works on UPI"]),
    _card("irctc-sbi-premier", "IRCTC SBI Card Premier", "SBI Card", SBI, networks=["visa"], joining=1499, annual=1499, base=1,
          rates={"railway": 10, "utility": 2.5}, highlights=["10% back on AC train tickets on IRCTC", "Railway and airport lounge visits"], lounge_dom=4),
]
BY_ID = {c["id"]: c for c in CARDS}


# ---------------- valuing a card for one person ----------------
def _rate(card: dict, cat: str) -> float:
    r = card["rates"]
    if cat in r:
        return r[cat]
    if cat in FALLBACK and FALLBACK[cat] in r:
        return r[FALLBACK[cat]]
    return card["base"]


def _lounges(card: dict, monthly: int | None = None) -> int:
    if monthly is not None and monthly < card["lounge_min"]:
        return 0  # lounges unlock only above a monthly spend
    d, i = card["lounge_dom"], card["lounge_intl"]
    return 99 if UNLIMITED in (d, i) else d + i


def milestones(card: dict, a: dict[str, str], weighted: bool = True) -> float:
    """Vouchers, free nights and bonus points reached at this person's yearly spend, weighted by whether
    they'd use them: a free hotel night counts fully only for someone who wants hotel benefits."""
    yearly, perk = SPEND[a["spend"]] * 12, a.get("travel_perk")
    total = 0.0
    for need_spend, val, kind in card["milestones"]:
        if yearly < need_spend:
            continue
        if not weighted:
            w = 1.0
        elif kind == "hotel":
            w = 1.0 if perk == "hotel" else 0.25
        elif kind == "airline":
            w = 1.0 if perk == "miles" and a.get("airline") == card["airline"] else 0.25
        else:
            w = 1.0 if perk in ("miles", "hotel") else 0.5
        total += val * w
    return total


def fee_due(card: dict, monthly: int) -> int:
    """The annual fee this person would really pay: nothing once their yearly spend reaches the waiver."""
    if card["waiver"] is not None and monthly * 12 >= card["waiver"]:
        return 0
    return card["annual"]


def _rewards(card: dict, monthly: int, focus: dict[str, float]) -> tuple[float, str | None]:
    """Yearly value back: the base rate on everything, plus the extra on focus categories (capped monthly)."""
    base = monthly * card["base"] / 100
    extra, best = 0.0, None
    for cat, share in focus.items():
        r = _rate(card, cat)
        if r > card["base"]:
            extra += monthly * share * (r - card["base"]) / 100
            best = cat if best is None or r > _rate(card, best) else best
    if card["cap"] is not None:
        extra = min(extra, card["cap"])
    return 12 * (base + extra), best


def value(card: dict, a: dict[str, str]) -> dict:
    """What this card is worth to this person in a year, and the facts that make it so."""
    m = SPEND[a["spend"]]
    need = a["need"]
    perks, scale = 0.0, 1.0
    focus: dict[str, float] = {}
    if need == "shopping":
        focus = {a["shop_where"]: 0.45}
    elif need == "bills":
        if a["bill_type"] == "fuel":
            brands = ["iocl", "bpcl", "hpcl"] if a["fuel_brand"] == "any" else [a["fuel_brand"]]
            best = max(brands, key=lambda b: _rate(card, f"fuel_{b}"))
            focus = {f"fuel_{best}": 0.3 if a["fuel_brand"] != "any" else 0.2}
        else:
            focus = {"grocery": 0.35} if a["bill_type"] == "groceries" else {"utility": 0.25}
    elif need == "everyday":
        focus = {"online": 0.7} if a["everyday_mode"] == "online" else {"offline": 0.7} if a["everyday_mode"] == "offline" else {"online": 0.4}
    else:
        perk = a["travel_perk"]
        lounge_need = LOUNGE_NEED.get(a.get("flights", ""), 4)
        if perk == "lounge":
            perks = min(_lounges(card, m), lounge_need) * LOUNGE_VISIT
            focus = {"travel": 0.1}
        elif perk == "miles":
            share = FLIGHT_SHARE[a["flights"]]
            if a["airline"] == "flexible":
                focus = {"travel": share} if card["miles"] else {}
                scale = 1.0 if card["miles"] else 0.6  # no airline miles at all
            elif card["airline"] == a["airline"]:
                focus = {"airline": share}
            else:
                focus = {"travel": share * 0.5} if card["miles"] else {}
                scale = 0.8 if card["miles"] else 0.5
            perks = min(_lounges(card, m), lounge_need) * LOUNGE_VISIT * 0.5
        elif perk == "forex":
            # what matters most is the markup saved (vs the usual 3.5%) on the third of spend that's abroad;
            # rewards only break ties, and Diners/Amex are hard to use abroad
            perks = 12 * m * 0.3 * max(3.5 - card["forex"], 0) / 100 * 3
            scale = 0.3 * (0.5 if set(card["networks"]) <= {"diners", "amex"} else 1)
        elif perk == "hotel":
            focus = {"hotel": 0.2} if card["hotel"] else {"travel": 0.1} if card["miles"] else {}
            perks = min(_lounges(card, m), 4) * LOUNGE_VISIT * 0.5
        elif perk == "train":
            focus = {"railway": 0.25}
    rewards, best_cat = _rewards(card, m, focus)
    if need == "travel":
        perks += milestones(card, a)
    if card["locked"] and need != "travel":
        rewards *= 0.5  # points you can only spend on one airline, hotel or travel app are worth less if you don't travel much
    rewards *= scale
    fee = fee_due(card, m)
    return {"rewards": round(rewards), "perks": round(perks), "fee": fee, "net": round(rewards + perks - fee), "best_cat": best_cat}


# ---------------- picking ----------------
def _fits_fee(card: dict, fee: str) -> bool:
    limit = FEE_LIMIT[fee]
    if limit is None:
        return True
    return max(card["joining"], card["annual"]) <= limit


def _eligible(a: dict[str, str], fee: bool = True, upi: bool = True) -> list[dict]:
    out = []
    for c in CARDS:
        if c["invite"] and not (a["fee"] == "any" and a["spend"] == "high"):
            continue
        if fee and not _fits_fee(c, a["fee"]):
            continue
        if upi and a["upi"] == "yes" and not c["upi"]:
            continue
        out.append(c)
    return out


def _why(card: dict, v: dict, a: dict[str, str]) -> list[str]:
    m = SPEND[a["spend"]]
    out: list[str] = []
    if v["best_cat"]:
        out.append(f"About {_rate(card, v['best_cat']):g}% back on {CAT_LABEL[v['best_cat']]}")
    perk = a.get("travel_perk")
    if perk in ("lounge", "miles", "hotel") and _lounges(card) and not _lounges(card, m):
        out.append(f"Lounge visits unlock once you spend {rupees(card['lounge_min'])} a month")
    elif perk in ("lounge", "miles", "hotel") and _lounges(card):
        if UNLIMITED in (card["lounge_dom"], card["lounge_intl"]):
            out.append("Unlimited airport lounge visits")
        else:
            intl = f" and {card['lounge_intl']} international" if card["lounge_intl"] else ""
            out.append(f"{card['lounge_dom']} domestic{intl} lounge visits a year")
    if perk == "forex":
        out.append("No forex markup on foreign spends" if card["forex"] == 0 else f"Only {card['forex']:g}% forex markup (most cards charge 3.5%)")
    if perk == "hotel" and card["hotel"]:
        out.append(f"Hotel benefits: {card['hotel']}")
    milestone = milestones(card, a, weighted=False)
    if perk and milestones(card, a) >= milestone * 0.5 > 0:
        out.append(f"Yearly vouchers or free nights worth about {rupees(milestone)} at your spend")
    if card["joining"] == 0 and card["annual"] == 0:
        out.append("No joining or annual fee")
    elif card["waiver"] is not None and v["fee"] == 0:
        out.append(f"{rupees(card['annual'])} annual fee, waived at your spend (you'd spend about {rupees(m * 12)} a year; waiver needs {rupees(card['waiver'])})")
    else:
        out.append(f"{rupees(card['annual'])} annual fee, plus GST")
    if a["upi"] == "yes" and card["upi"]:
        out.append("Works on UPI (RuPay)")
    return out


def public_card(card: dict, v: dict | None = None) -> dict:
    keep = ("id", "name", "bank", "url", "networks", "upi", "joining", "annual", "waiver", "forex", "lounge_dom", "lounge_intl", "highlights", "caveat")
    out = {k: card[k] for k in keep}
    if v:
        out["value"] = v
    return out


def recommend(a: dict[str, str]) -> dict:
    notes: list[str] = []
    pool = _eligible(a)
    if not pool:
        pool = _eligible(a, fee=False)
        notes.append("No card in your fee range fits everything else you asked for, so this one costs a little more.")
    if not pool:
        pool = _eligible(a, fee=False, upi=False)
        notes.append("No RuPay card fits what you asked for, so this one won't work on UPI.")
    scored = [(value(c, a), c) for c in pool]
    scored.sort(key=lambda t: (-t[0]["net"], max(t[1]["joining"], t[1]["annual"]), t[1]["name"]))
    (v, pick), rest = scored[0], scored[1:3]
    if v["net"] < 0:
        notes.append("At your spend this card costs more than it gives back. A lifetime-free card may suit you better.")
    m = SPEND[a["spend"]]
    if a.get("travel_perk") == "lounge" and _lounges(pick, m) < LOUNGE_NEED.get(a.get("flights", ""), 4):
        notes.append("Lounge visits on this card may not cover every flight you take.")
    return {
        "pick": {**public_card(pick, v), "why": _why(pick, v, a)},
        "others": [{**public_card(c, vv), "why": _why(c, vv, a)[:2]} for vv, c in rest],
        "summary": summary(a),
        "notes": notes,
        "disclaimer": DISCLAIMER,
    }


def summary(a: dict[str, str]) -> str:
    parts = [label(QUIZ, "need", a["need"])]
    for q in ("travel_perk", "airline", "shop_where", "bill_type", "fuel_brand", "everyday_mode"):
        if q in a:
            parts.append(label(QUIZ, q, a[q]))
    parts.append(label(QUIZ, "fee", a["fee"]).lower())
    parts.append("spends " + label(QUIZ, "spend", a["spend"]).lower() + " a month")
    return " · ".join(parts)
