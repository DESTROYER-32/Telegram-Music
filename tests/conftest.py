"""Isolate the test suite from a developer's local deployment configuration.

``Backend.config`` loads ``config.env`` with ``override=False`` and
``Backend.__main__`` configures ``SessionMiddleware`` from ``Config.BASE_URL``
at import time. With a production HTTPS base URL, cookies become ``Secure``
while the default ``TestClient`` speaks plain HTTP, so unrelated CSRF/login
tests fail. The suite uses the default HTTP base URL; tests that exercise
HTTPS behaviour patch ``Config`` explicitly.
"""

import os

os.environ["BASE_URL"] = ""
os.environ["ALLOWED_ORIGINS"] = ""

from Backend.config import Config  # noqa: E402

Config.BASE_URL = ""
Config.ALLOWED_ORIGINS = []
