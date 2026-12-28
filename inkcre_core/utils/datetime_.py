import datetime
import time

timezone_delta: int = 8


def get_timezone(timezone_delta: int = timezone_delta) -> datetime.timezone:
  return datetime.timezone(datetime.timedelta(hours=timezone_delta))


def get_datetimez(
  rfc3339: str | None = None,
  timestamp: float | None = None,
  iso8601: str | None = None,
  timezone: datetime.timezone = get_timezone(),
) -> datetime.datetime:
  """时间戳按 UTC 转换，字符串保留原时区。无输入时才使用 timezone 取当前时间。"""
  if timestamp is not None:
    return datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
  if value := rfc3339 or iso8601:
    return datetime.datetime.fromisoformat(value)
  return datetime.datetime.now(tz=timezone)


def get_datetime(timestamp: float | None = None) -> datetime.datetime:
  """按本地时区转换时间戳，省略时返回本地当前时间。两种结果都不含时区。"""
  if timestamp is None:
    return datetime.datetime.now()
  return datetime.datetime.fromtimestamp(timestamp)


def get_timestamp(
  datetime_obj: datetime.datetime | None = None, rfc3339: str | None = None
) -> float:
  if datetime_obj is not None:
    return datetime_obj.timestamp()
  if rfc3339:
    return datetime.datetime.fromisoformat(rfc3339).timestamp()
  return time.time()


def get_rfc3339(
  timestamp: float | None = None, datetime_obj: datetime.datetime | None = None
) -> str:
  """沿用传入对象的时区。传入时间戳时沿用旧接口的本地时间格式。"""
  if timestamp is not None:
    datetime_obj = get_datetime(timestamp)
  if datetime_obj is None:
    raise ValueError("timestamp or datetime_obj must be provided")
  return datetime_obj.isoformat()


def format_datetime(datetime: datetime.datetime, format: str = "%Y-%m-%d %H:%M:%S") -> str:
  return datetime.strftime(format)


def format_timestamp(timestamp: float, format: str = "%Y-%m-%d %H:%M:%S") -> str:
  return datetime.datetime.fromtimestamp(timestamp).strftime(format)
