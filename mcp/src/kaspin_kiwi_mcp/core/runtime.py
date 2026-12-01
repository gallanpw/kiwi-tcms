import html
import json
import re
from urllib.parse import quote, quote_plus

import anyio

from . import config
from .kiwi import KiwiClient


async def _thread(fn, *args):
    return await anyio.to_thread.run_sync(lambda: fn(*args))


async def _login(creds):
    user, password = creds.kiwi
    return await _thread(lambda: KiwiClient(config.kiwi_url(), user, password).login())


def _redact_secrets(text, *secrets):
    """Mask credential values in upstream diagnostics and rendered reports."""
    forms = {
        form for secret in secrets if secret
        for form in (secret, html.escape(secret), repr(secret)[1:-1], json.dumps(secret)[1:-1],
                     quote(secret, safe=""), quote_plus(secret))
    }
    if not forms:
        return text
    pattern = "|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True))
    return re.sub(pattern, "[redacted]", text)
