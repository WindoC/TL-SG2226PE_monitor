"""Read-only HTTP session for the switch management interface."""

import re

import requests

from .config import Config


class SwitchError(RuntimeError):
    """A switch communication or authentication failure (safe to log)."""


class AuthenticationError(SwitchError):
    pass


_SALT = "RDpbLfCPsJZ7fiv"
_ALPHABET = (
    "yLwVl0zKqws7LgKPRQ84Mdt708T1qQ3Ha7xv3H7NyU84p21BriUWBU43odz3iP4rBL3cD02KZciXTysVXiV8ngg6vL48rPJyAUw0HurW20xqxv9aYb4M9wK1Ae0wlro510qXeU07kV57fQMc8L6aLgMLwygtc0F10a0Dg70TOoouyFhdysuRMO51yY5ZlOZZLEal1h0t9YQW0Ko7oBwmCAHoic4HYbUyVeU3sfQ1xtXcPcf1aT303wAQhv66qzW"
)
_TOKEN = re.compile(r"\bg_tid\s*=\s*['\"]?(\d+)")
_LOGIN_PAGE = re.compile(r"\b(?:logonInfo\s*=|action\s*=\s*['\"]/?logon\.cgi)", re.I)


def encode_password(password: str) -> str:
    """Mirrors securityEncode in the device's cryp.js (UTF-16 JS code units)."""
    data = password.encode("utf-16-le", errors="surrogatepass")
    units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
    result = []
    for i in range(max(len(units), len(_SALT))):
        left = units[i] if i < len(units) else 187
        right = ord(_SALT[i]) if i < len(_SALT) else 187
        result.append(_ALPHABET[(left ^ right) % len(_ALPHABET)])
    return "".join(result)


class SwitchClient:
    def __init__(self, config: Config):
        self.config = config
        self.session = requests.Session()
        self.session.trust_env = False
        self.token: str | None = None

    def close(self) -> None:
        self.session.close()

    def _request(self, method: str, path: str, **kwargs) -> str:
        try:
            response = self.session.request(
                method, self.config.switch_url + path, timeout=self.config.http_timeout,
                allow_redirects=False, **kwargs,
            )
            if response.status_code in (301, 302, 303, 307, 308, 401, 403):
                raise AuthenticationError("Session expired or access denied")
            response.raise_for_status()
            return response.content.decode("utf-8", errors="replace")
        except requests.RequestException as exc:
            # URLs can contain the session token. Log only a safe error category.
            raise SwitchError(f"HTTP request failed ({type(exc).__name__})") from None

    def login(self) -> None:
        self.session.cookies.clear()
        self.token = None
        self._request("POST", "/logon.cgi", data={
            "username": self.config.username,
            "password": encode_password(self.config.password),
            "logon": "登录",
        })
        if not any(cookie.name == "SessionID" and cookie.value for cookie in self.session.cookies):
            raise AuthenticationError("Login rejected (SessionID missing)")

    def _read(self, path: str, params: dict | None = None) -> str:
        body = self._request("GET", path, params=params)
        if _LOGIN_PAGE.search(body):
            raise AuthenticationError("Switch returned the login page")
        return body

    def _get_token(self) -> str:
        if self.token is None:
            body = self._read("/")
            match = _TOKEN.search(body)
            if not match:
                raise AuthenticationError("Session token missing")
            self.token = match.group(1)
        return self.token

    def get(self, path: str, *, detail_port: int | None = None) -> str:
        """Retry one read after a session failure, rebuilding its token if needed."""
        if not any(cookie.name == "SessionID" for cookie in self.session.cookies):
            self.login()
        if detail_port == 0:
            # Refresh the detail token at the beginning of each collection cycle.
            self.token = None
        for attempt in range(2):
            try:
                params = None if detail_port is None else {"port": detail_port, "token": self._get_token()}
                return self._read(path, params=params)
            except AuthenticationError:
                if attempt:
                    raise
                self.login()
        raise AssertionError("Unreachable")
