from pymongo import ASCENDING, AsyncMongoClient

from .config import settings

client: AsyncMongoClient = AsyncMongoClient(settings.mongo_uri, tz_aware=True)
db = client.get_default_database("kosh")

users = db.users
portfolios = db.portfolios  # one document per user (_id = user id)
prices = db.prices  # latest price per ISIN (mutual funds from AMFI, stocks from NSE)
meta = db.meta  # bookkeeping, e.g. when prices were last refreshed
plan_gaps = db.plan_gaps  # cached 1-year Direct vs Regular return gaps
us_prices = db.us_prices  # latest US close per ticker (free, delayed)
crypto_balances = db.crypto_balances  # last on-chain read per wallet address (public data, 10-minute cache)
ai_usage = db.ai_usage  # questions asked to the assistant, per user per IST day (no question text is stored)


async def ensure_indexes() -> None:
    await users.create_index([("email", ASCENDING)], unique=True)
    await ai_usage.create_index([("at", ASCENDING)], expireAfterSeconds=3 * 86400)
    await prices.create_index([("scheme_code", ASCENDING)])
    await prices.create_index([("kind", ASCENDING), ("base", ASCENDING), ("option", ASCENDING), ("plan", ASCENDING)])
