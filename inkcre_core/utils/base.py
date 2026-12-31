import enum
from functools import cache
import ssl

import aiohttp
import certifi
import pydantic


enum_serializer = pydantic.PlainSerializer(
  lambda value: value.value if isinstance(value, enum.Enum) else value,
  return_type=str,
)


@cache
def http_ssl_context() -> ssl.SSLContext:
  """Share the certifi trust store for the process. Never mutate this context."""
  return ssl.create_default_context(cafile=certifi.where())


def AIOHTTP_CONNECTOR_GETTER() -> aiohttp.TCPConnector:
  return aiohttp.TCPConnector(ssl=http_ssl_context())
