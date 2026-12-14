from __future__ import annotations

import math
import os
import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .connectors import ConnectorConfigError, ConnectorSpec, duration, parse_specs
from .gate import Rules, RulesError, SourcePolicy, parse_rules
from .triage import TriageError, TriageRule, parse_triage
from .watchdog import WatchdogPolicy
from .worker import ARGV_PLACEHOLDERS

CONFIG_FILENAME = "superagent.toml"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DB_FILENAME = "superagent.db"
WORKDIRS_DIRNAME = "workers"
LAST_GOOD_FILENAME = ".superagent.last-good.toml"
_KNOWN_KEYS = {
    "": {
        "sources",
        "semantic",
        "worker",
        "outbound",
        "watchdog",
        "digest",
        "channels",
        "heartbeat",
        "tick",
        "connectors",
        "brief",
        "triage",
        "areas",
        "briefs",
    },
    "sources": {"policy", "allow", "bots", "pass_strangers", "notify", "via_router"},
    "semantic": {"name", "text", "mode"},
    "worker": {"argv", "allow_same_user", "env", "max_running", "on_behalf_of", "quota_floor", "quota_source"},
    "outbound": {"argv"},
    "digest": {"channel"},
    "channels": {"alerts", "brief", "briefs"},
    "briefs": {"notes", "repos", "daily_limit"},
    "brief": {"hour", "timezone", "stale_after"},
    "heartbeat": {"argv"},
    "tick": {"deadline_seconds", "alert_after_seconds"},
}


@dataclass(frozen=True)
class Config:
    rules: Rules
    worker_argv: tuple[str, ...]
    send_argv: tuple[str, ...]
    watchdog: WatchdogPolicy
    allow_same_user: bool = False
    max_running: int = 0
    on_behalf_of: str = ""
    worker_env: tuple[str, ...] = ()
    quota_floor: float = 0.0
    quota_source: str = ""
    problem: str = ""
    digest_channel: str = ""
    alerts_channel: str = ""
    heartbeat_argv: tuple[str, ...] = ()
    tick_deadline_seconds: float = 600.0
    alert_after_seconds: float = 300.0
    connectors: tuple[ConnectorSpec, ...] = ()
    brief_channel: str = ""
    brief_hour: int = 8
    brief_timezone: str = "UTC"
    stale_after_seconds: float = 3 * 86400.0
    triage: tuple[TriageRule, ...] = ()
    area_channels: Mapping[str, str] = field(default_factory=dict)
    briefs_channel: str = ""
    brief_notes: str = ""
    brief_repos: Mapping[str, str] = field(default_factory=dict)
    briefs_daily_limit: int = 20


class ConfigError(ValueError):
    pass


class NotSetUpError(ConfigError):
    def __init__(self, home: Path) -> None:
        super().__init__(f"no {CONFIG_FILENAME} in {home} yet")
        self.home = home

    def hint(self, cli: str) -> str:
        return f'{self}: run "{command_for(cli, self.home)} setup" first'


def command_for(cli: str, home: Path) -> str:
    return f"{cli} --home {shlex.quote(str(home.absolute()))}"


def parse_config(raw: str) -> Config:
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"invalid TOML: {error}") from error
    _reject_unknown_keys(data)
    try:
        rules = parse_rules(raw)
    except RulesError as error:
        raise ConfigError(str(error)) from error
    worker_argv = _argv(data, "worker")
    if "worker" in data and not worker_argv:
        raise ConfigError("[worker] argv is required: the command that runs one worker")
    if worker_argv and "{brief}" not in " ".join(worker_argv):
        raise ConfigError("[worker] argv must reference {brief}: the file holding the task")
    if unknown := sorted(set(re.findall(r"(?<!\$)\{(\w+)\}", " ".join(worker_argv))) - set(ARGV_PLACEHOLDERS)):
        raise ConfigError(f"[worker] argv has unknown placeholders {unknown}: use {{brief}}, {{ticket}} or {{workdir}}")
    send_argv = _argv(data, "outbound")
    policy = _watchdog(_table(data, "watchdog"))
    allow_same_user = _table(data, "worker").get("allow_same_user", False)
    if not isinstance(allow_same_user, bool):
        raise ConfigError("[worker] allow_same_user must be true or false")
    max_running = _table(data, "worker").get("max_running", 0)
    if isinstance(max_running, bool) or not isinstance(max_running, int) or max_running < 0:
        raise ConfigError("[worker] max_running must be a whole number, 0 for no cap")
    on_behalf_of = _table(data, "worker").get("on_behalf_of", "")
    if not isinstance(on_behalf_of, str) or len(on_behalf_of) > 80 or not on_behalf_of.isprintable():
        raise ConfigError('[worker] on_behalf_of must be a short name on one line, such as "Sam"')
    worker_env = _table(data, "worker").get("env", [])
    if not isinstance(worker_env, list) or not all(
        isinstance(name, str) and _ENV_NAME.fullmatch(name) for name in worker_env
    ):
        raise ConfigError('[worker] env must be a list of variable names, such as ["ANTHROPIC_API_KEY"]')
    quota_floor = _table(data, "worker").get("quota_floor", 0)
    if isinstance(quota_floor, bool) or not isinstance(quota_floor, (int, float)) or not 0 <= quota_floor <= 100:
        raise ConfigError("[worker] quota_floor must be a percent from 0 to 100, 0 for no floor")
    digest_channel = _table(data, "digest").get("channel", "")
    if not isinstance(digest_channel, str):
        raise ConfigError("[digest] channel must be a string such as discord:123")
    tick_section = _table(data, "tick")
    deadline = _number(tick_section, "tick", "deadline_seconds", 600.0, minimum=1.0)
    alert_after = _number(tick_section, "tick", "alert_after_seconds", 300.0, minimum=0.0)
    channels = _table(data, "channels")
    alerts_channel, brief_channel = channels.get("alerts", ""), channels.get("brief", "")
    if not isinstance(alerts_channel, str) or not isinstance(brief_channel, str):
        raise ConfigError("[channels] values must be strings such as discord:123")
    brief = _table(data, "brief")
    if "hour" in brief and not brief_channel:
        raise ConfigError("[brief] hour is set but [channels] brief isn't, so no brief would ever be sent")
    hour = brief.get("hour", 8)
    if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ConfigError("[brief] hour must be a whole hour from 0 to 23")
    timezone = brief.get("timezone", "UTC")
    try:
        ZoneInfo(str(timezone))
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ConfigError(f"[brief] timezone must be a zone such as Europe/Berlin, got {timezone!r}") from error
    try:
        stale_after = duration(brief.get("stale_after", "3d"), "[brief] stale_after")
    except ConnectorConfigError as error:
        raise ConfigError(str(error)) from error
    try:
        connectors = parse_specs(data.get("connectors", {}))
    except ConnectorConfigError as error:
        raise ConfigError(str(error)) from error
    for spec in connectors:
        if spec.type == "todoist" and spec.settings.get("dispatch_project_id"):
            source = rules.sources.get(spec.name)
            if not worker_argv:
                raise ConfigError(f"[connectors.{spec.name}] dispatch_project_id needs [worker] argv")
            if (
                not source
                or source.policy is not SourcePolicy.EXPLICIT_ONLY
                or source.via_router
                or not source.allow
                or not all(uid.isdecimal() for uid in source.allow)
            ):
                raise ConfigError(
                    f"[sources.{spec.name}] use explicit_only, allow with numeric creator IDs and via_router=false"
                )
    quota_source = _quota_source(_table(data, "worker").get("quota_source", ""), connectors, quota_floor)
    try:
        triage, area_channels = parse_triage(data.get("triage", []), data.get("areas", {}))
    except TriageError as error:
        raise ConfigError(str(error)) from error
    briefs_channel = channels.get("briefs", "")
    if not isinstance(briefs_channel, str):
        raise ConfigError("[channels] values must be strings such as discord:123")
    briefs = _table(data, "briefs")
    notes, repos, limit = briefs.get("notes", ""), briefs.get("repos", {}), briefs.get("daily_limit", 20)
    if not isinstance(notes, str):
        raise ConfigError("[briefs] notes must be a string")
    if not isinstance(repos, dict) or not all(isinstance(path, str) for path in repos.values()):
        raise ConfigError('[briefs] repos maps owner/repo to a path, such as { "your-org/app" = "~/code/app" }')
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ConfigError("[briefs] daily_limit must be a whole number, 0 or more")
    return Config(
        rules,
        worker_argv,
        send_argv,
        policy,
        allow_same_user,
        max_running=max_running,
        on_behalf_of=on_behalf_of,
        worker_env=tuple(worker_env),
        quota_floor=quota_floor,
        quota_source=quota_source,
        digest_channel=digest_channel,
        alerts_channel=alerts_channel,
        heartbeat_argv=_argv(data, "heartbeat"),
        tick_deadline_seconds=deadline,
        alert_after_seconds=alert_after,
        connectors=connectors,
        brief_channel=brief_channel,
        brief_hour=hour,
        brief_timezone=str(timezone),
        stale_after_seconds=stale_after,
        triage=triage,
        area_channels=area_channels,
        briefs_channel=briefs_channel,
        brief_notes=notes,
        brief_repos=dict(repos),
        briefs_daily_limit=limit,
    )


def _table(data: dict[str, object], name: str) -> dict[str, object]:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ConfigError(f"[{name}] must be a table")
    return section


def _argv(data: dict[str, object], name: str) -> tuple[str, ...]:
    argv = _table(data, name).get("argv", [])
    if not isinstance(argv, list) or not all(isinstance(part, str) for part in argv):
        raise ConfigError(f'[{name}] argv must be a list of strings, such as ["hermes", "send"]')
    return tuple(argv)


def _quota_source(named: object, connectors: tuple[ConnectorSpec, ...], floor: float) -> str:
    codexbars = [spec.name for spec in connectors if spec.type == "codexbar"]
    if not isinstance(named, str) or (named and named not in codexbars):
        raise ConfigError('[worker] quota_source must name a codexbar connector, such as "codexbar"')
    if named or not floor:
        return named
    if not codexbars:
        raise ConfigError("[worker] quota_floor reads the claude quota from a codexbar connector, add one")
    if len(codexbars) > 1:
        raise ConfigError("[worker] quota_source must say which codexbar connector holds the claude quota")
    return codexbars[0]


def _watchdog(section: dict[str, object]) -> WatchdogPolicy:
    defaults = WatchdogPolicy()
    if unknown := set(section) - {entry.name for entry in fields(WatchdogPolicy)}:
        raise ConfigError(f"unknown [watchdog] keys: {sorted(unknown)}")
    for key, value in section.items():
        whole = isinstance(getattr(defaults, key), int)
        if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):
            raise ConfigError(f"[watchdog] {key} must be a {'whole number' if whole else 'number'}")
    return WatchdogPolicy(**{key: type(getattr(defaults, key))(value) for key, value in section.items()})


def _number(section: dict[str, object], name: str, key: str, default: float, *, minimum: float) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < minimum:
        raise ConfigError(f"[{name}] {key} must be a finite number of at least {minimum:g}")
    return float(value)


def _reject_unknown_keys(data: dict[str, object]) -> None:
    problems = [f"unknown top-level keys: {sorted(unknown)}" for unknown in [set(data) - _KNOWN_KEYS[""]] if unknown]
    sources, semantic = data.get("sources", {}), data.get("semantic", [])
    if not isinstance(sources, dict) or not all(isinstance(body, dict) for body in sources.values()):
        raise ConfigError("sources must be one table per source, such as [sources.github]")
    if not isinstance(semantic, list) or not all(isinstance(rule, dict) for rule in semantic):
        raise ConfigError("semantic must be [[semantic]] tables")
    for name, body in sources.items():
        if unknown := set(body) - _KNOWN_KEYS["sources"]:
            problems.append(f"unknown keys in [sources.{name}]: {sorted(unknown)}")
    for rule in semantic:
        if unknown := set(rule) - _KNOWN_KEYS["semantic"]:
            problems.append(f"unknown keys in [[semantic]]: {sorted(unknown)}")
    for section in ("worker", "outbound", "digest", "channels", "heartbeat", "tick", "brief", "briefs"):
        body = data.get(section) or {}
        if not isinstance(body, dict):
            problems.append(f"[{section}] must be a table")
        elif unknown := set(body) - _KNOWN_KEYS[section]:
            problems.append(f"unknown keys in [{section}]: {sorted(unknown)}")
    if problems:
        raise ConfigError("; ".join(problems))


def ensure_set_up(home: Path) -> None:
    if not (home / CONFIG_FILENAME).exists() and not (home / LAST_GOOD_FILENAME).is_file():
        raise NotSetUpError(home)


def load_config(home: Path) -> Config:
    ensure_set_up(home)
    path = home / CONFIG_FILENAME
    last_good = home / LAST_GOOD_FILENAME
    try:
        raw = path.read_text(encoding="utf-8")
        config = parse_config(raw)
    except (OSError, ConfigError) as error:
        if not last_good.is_file():
            raise ConfigError(f"{path}: {error}") from error
        fallback = parse_config(last_good.read_text(encoding="utf-8"))
        return replace(fallback, problem=f"{path}: {error}. Running on the last good config until it's fixed")
    if not last_good.is_file() or last_good.read_text(encoding="utf-8") != raw:
        descriptor = os.open(last_good, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(raw)
    return config
