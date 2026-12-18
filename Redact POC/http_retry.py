"""Bounded retries for explicitly rejected HTTP 429 requests."""
import logging
import math
import random
import time
import urllib.error
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


MAX_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 30


def _retry_delay(headers, attempt):
    headers = headers or {}
    milliseconds = headers.get("retry-after-ms")
    value = milliseconds if milliseconds is not None else headers.get("Retry-After")
    if value is not None:
        try:
            delay = float(value)
            if milliseconds is not None:
                delay /= 1000
        except (TypeError, ValueError):
            try:
                if milliseconds is not None:
                    raise ValueError("Invalid retry-after-ms")
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = max(0, (date - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                delay = -1
        if math.isfinite(delay) and delay >= 0:
            return delay
    return float(2 ** attempt)


def open_with_429_retry(open_request):
    for attempt in range(MAX_ATTEMPTS):
        try:
            return open_request()
        except urllib.error.HTTPError as error:
            if error.code != 429 or attempt == MAX_ATTEMPTS - 1:
                raise
            delay = _retry_delay(error.headers, attempt)
            if delay > MAX_RETRY_DELAY_SECONDS:
                logging.warning("HTTP 429 requested a delay beyond the retry limit; stopping")
                raise
            error.close()
            delay += random.uniform(0, 0.25)
            logging.warning("HTTP 429 received; retrying after %.2f seconds", delay)
            time.sleep(delay)
