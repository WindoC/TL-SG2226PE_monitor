import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


@dataclass(frozen=True)
class Config:
    switch_url: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    snmp_community: str = field(repr=False)
    poll_interval: float = 300
    snapshot_max_age: float = 360
    http_timeout: float = 10
    http_host: str = "0.0.0.0"
    http_port: int = 9100
    snmp_host: str = "0.0.0.0"
    snmp_port: int = 161
    switch_name: str = ""
    # PySNMP's documented enterprise identifies the converter's agent.
    sys_object_id: str = "1.3.6.1.4.1.20408"

    @classmethod
    def from_env(cls, env_file: str | None = ".env") -> "Config":
        values = dict(os.environ)
        # Local .env explicitly takes precedence, including Windows USERNAME.
        if env_file and Path(env_file).is_file():
            values.update({k: v for k, v in dotenv_values(env_file, interpolate=False).items() if v is not None})

        def required(name: str) -> str:
            value = values.get(name)
            if not value:
                raise ValueError(f"Missing required configuration: {name}")
            return value

        def positive(name: str, default: float) -> float:
            try:
                value = float(values.get(name, default))
            except ValueError:
                raise ValueError(f"{name} must be a positive finite number") from None
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
            return value

        def port(name: str, default: int) -> int:
            try:
                value = int(values.get(name, default))
            except ValueError:
                raise ValueError(f"{name} must be between 1 and 65535") from None
            if not 1 <= value <= 65535:
                raise ValueError(f"{name} must be between 1 and 65535")
            return value

        url = required("SWITCH_URL").rstrip("/")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("SWITCH_URL must be an HTTP(S) origin without credentials or a path")
        interval = positive("POLL_INTERVAL_SECONDS", 300)
        max_age = positive("SNAPSHOT_MAX_AGE_SECONDS", interval * 1.2)
        if max_age < interval:
            raise ValueError("SNAPSHOT_MAX_AGE_SECONDS must be at least POLL_INTERVAL_SECONDS")
        oid = values.get("SNMP_SYS_OBJECT_ID", "1.3.6.1.4.1.20408").lstrip(".")
        try:
            arcs = tuple(int(part) for part in oid.split("."))
            if len(arcs) < 2 or arcs[0] not in (0, 1, 2) or (arcs[0] < 2 and arcs[1] > 39) or any(not 0 <= part <= 4294967295 for part in arcs):
                raise ValueError
        except ValueError:
            raise ValueError("SNMP_SYS_OBJECT_ID must be a valid numeric OID") from None
        return cls(
            switch_url=url, username=required("USERNAME"), password=required("PASSWORD"),
            snmp_community=required("SNMP_COMMUNITY"), poll_interval=interval,
            snapshot_max_age=max_age, http_timeout=positive("HTTP_TIMEOUT_SECONDS", 10),
            http_host=values.get("HTTP_LISTEN_HOST", "0.0.0.0"),
            http_port=port("HTTP_PORT", 9100),
            snmp_host=values.get("SNMP_LISTEN_HOST", "0.0.0.0"),
            snmp_port=port("SNMP_PORT", 161),
            switch_name=values.get("SWITCH_NAME", ""), sys_object_id=oid,
        )
