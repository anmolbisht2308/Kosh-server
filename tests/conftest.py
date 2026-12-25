"""Shared test setup. Route tests talk to a real MongoDB, always a throwaway local database.

The URI is forced here, before any kosh_api module is imported (settings are read at import), so a test
run can never touch the dev or production database, whatever the shell environment says."""

import os
from urllib.parse import urlparse

TEST_URI = os.environ.get("KOSH_TEST_MONGO", "mongodb://127.0.0.1:27017/kosh_test")
if urlparse(TEST_URI).hostname not in ("127.0.0.1", "localhost") or not urlparse(TEST_URI).path.strip("/").endswith("_test"):
    raise RuntimeError("KOSH_TEST_MONGO must be a local database whose name ends in _test")
os.environ["MONGO_URI"] = TEST_URI
os.environ["FETCH_PRICES"] = "false"
os.environ.setdefault("JWT_SECRET", "kosh-test-secret-not-for-production-use")
os.environ["ENV"] = "test"
