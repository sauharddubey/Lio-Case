"""Shared OpenAI client.

One client per process: it keeps the HTTP connection pool warm (no TLS
handshake per call) and sets explicit limits. The SDK defaults are a 600 s
read timeout and 2 retries, which would let a single stuck call hold a worker
thread and a request for many minutes.
"""
from functools import lru_cache

from openai import OpenAI

from app.core.config import settings

# Extraction output (structured JSON for a whole quote) can take 10-30 s;
# a minute is generous without being unbounded. A plain number keeps this
# independent of the SDK's HTTP library.
DEFAULT_TIMEOUT_SECONDS = 60.0


@lru_cache(maxsize=1)
def get_client() -> OpenAI:
    return OpenAI(
        api_key=settings.openai_api_key,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        max_retries=1,
    )
