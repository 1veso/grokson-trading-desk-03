# util.py: redaction, time zones, small http helpers shared by every file.
import datetime, json, math, os, re, time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import requests
import config, settings

BASE58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def _secrets():
    out = []
    k = os.environ.get("XAI_API_KEY") or config.env("XAI_API_KEY")
    if k and len(k) > 6:
        out.append(k)
    u = str(config.RPC_URL or "")
    parts = urlsplit(u)
    if parts.query or (parts.path not in ("", "/")) or parts.username or parts.password:
        out.append(u)
        if parts.query:
            out.append(parts.query)
    return out


def redact(s) -> str:
    s = str(s)
    for sec in _secrets():
        s = s.replace(sec, "<redacted>")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+", r"\1<redacted>", s)
    s = re.sub(r"(?i)((?:api[-_]?key|token|access[-_]?token|key)=)[^&\s'\"]+", r"\1<redacted>", s)
    s = re.sub(r"xai-[A-Za-z0-9]{10,}", "xai-<redacted>", s)
    return s


def rpc_label() -> str:
    p = urlsplit(str(config.RPC_URL))
    return f"{p.scheme}://{p.hostname}" + ("/<redacted>" if (p.path not in ("", "/") or p.query) else "")


def now() -> float:
    return time.time()


def risk_tz():
    return ZoneInfo(settings.get("RISK_DAY_TZ"))


def risk_day(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(ts if ts is not None else time.time(), risk_tz()).strftime("%Y-%m-%d")


def day_bounds(day: str, tz=None):
    tz = tz or risk_tz()
    d = datetime.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
    return d.timestamp(), (d + datetime.timedelta(days=1)).timestamp()


def fmt(ts, tz=None) -> str:
    if not ts:
        return "-"
    tz = tz or ZoneInfo(settings.get("REPORT_TZ"))
    return datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M:%S %Z")


def finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def num(x):
    """strict number parse: returns float or None. bools and junk are None."""
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def raw_int(x):
    """token amounts as integers. accepts int or digit string only."""
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x if x >= 0 else None
    if isinstance(x, str) and x.isdigit():
        return int(x)
    return None


def timeout(name):
    return (settings.get("HTTP_CONNECT_TIMEOUT_SEC"), settings.get(name))


class SourceError(Exception):
    """a source did not give usable data. never a sale, never a pass."""
    http_status = None
    retry_until = None


class HTTPStatusError(SourceError):
    def __init__(self, msg, http_status=None, body=""):
        super().__init__(msg)
        self.http_status, self.body = http_status, body


class RateLimited(SourceError):
    def __init__(self, msg, retry_until):
        super().__init__(msg)
        self.http_status, self.retry_until = 429, retry_until


_backoff = {}     # host -> unix time before which we do not call it again (this process)


def retry_after_sec(headers, default=None) -> float:
    """Retry-After seconds or HTTP-date; falls back to RATE_LIMIT_DEFAULT_SEC."""
    v = (headers or {}).get("Retry-After")
    if v:
        try:
            return max(0.0, float(v))
        except ValueError:
            try:
                import email.utils
                return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - time.time())
            except Exception:
                pass
    return float(default if default is not None else settings.get("RATE_LIMIT_DEFAULT_SEC"))


def host_backoff(url):
    until = _backoff.get(urlsplit(url).hostname)
    return until if until and until > time.time() else None


def get_json(url, tname, params=None):
    host = urlsplit(url).hostname
    if (until := host_backoff(url)):
        raise RateLimited(f"{host}: rate limited, not calling again before {fmt(until)}", until)
    try:
        r = requests.get(url, params=params, timeout=timeout(tname))
    except requests.RequestException as e:
        raise SourceError(redact(f"{type(e).__name__}: {e}")) from None
    if r.status_code == 429:
        until = time.time() + retry_after_sec(r.headers)
        _backoff[host] = until
        raise RateLimited(redact(f"HTTP 429 from {host}; retry after {fmt(until)}"), until)
    if r.status_code != 200:
        raise HTTPStatusError(redact(f"HTTP {r.status_code}: {r.text[:160]}"), r.status_code, redact(r.text[:300]))
    try:
        return r.json()
    except ValueError:
        raise SourceError("non-JSON response") from None


def dumps(x) -> str:
    return json.dumps(x, separators=(",", ":"), default=str)
