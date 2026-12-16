"""Build configured sources from :class:`~skywatch.config.Settings`.

A source whose required settings are missing (or invalid) is returned as
*disabled* with a reason instead of crashing startup, so ``GET /api/sources``
can show why it is not running.

Replay hook: the ``replay`` source lives in :mod:`skywatch.replay`. If that
module exists and exposes ``build_replay_source(settings) -> Source`` it is used;
otherwise ``replay`` is reported as disabled. Callers can also pass
``factories={"replay": my_factory}`` to override or add any source.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from skywatch.config import Settings
from skywatch.ingest.aisstream import AisStreamSource
from skywatch.ingest.avr import AvrSource
from skywatch.ingest.base import RawMessage, Source
from skywatch.ingest.beast import BeastSource
from skywatch.ingest.marinecadastre import MarineCadastreParser
from skywatch.ingest.opensky import OpenSkySource
from skywatch.ingest.sbs import SbsSource
from skywatch.ingest.supervisor import SourceHealth
from skywatch.models import Observation

SourceFactory = Callable[[Settings], Source]
Parser = Callable[[RawMessage], Iterable[Observation]]

REPLAY_MODULE = "skywatch.replay"
REPLAY_FACTORY_ATTR = "build_replay_source"


class SourceDisabled(Exception):
    """Raised by a factory when the source cannot run with the current settings."""


@dataclass(frozen=True, slots=True)
class SourceEntry:
    name: str
    source: Source | None
    disabled_reason: str | None = None

    @property
    def enabled(self) -> bool:
        return self.source is not None

    def disabled_health(self) -> SourceHealth:
        return SourceHealth.disabled(self.name, self.disabled_reason or "disabled")


def _opensky(settings: Settings) -> Source:
    if bool(settings.opensky_client_id) != bool(settings.opensky_client_secret):
        raise SourceDisabled("set both OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET (or neither)")
    return OpenSkySource(
        settings.opensky_bbox_tuple,
        poll_seconds=settings.opensky_poll_seconds,
        client_id=settings.opensky_client_id,
        client_secret=settings.opensky_client_secret,
        daily_credits=settings.opensky_daily_credits or None,
        credit_reserve=settings.opensky_credit_reserve,
    )


def _aisstream(settings: Settings) -> Source:
    if not settings.aisstream_api_key:
        raise SourceDisabled("AISSTREAM_API_KEY is not set")
    return AisStreamSource(settings.aisstream_api_key, settings.ais_bbox_tuple)


def _openwaters(settings: Settings) -> Source:
    if not settings.openwaters_api_key:
        raise SourceDisabled("OPENWATERS_API_KEY is not set (free at openwaters.io/ais/token)")
    return AisStreamSource(
        settings.openwaters_api_key,
        settings.ais_bbox_tuple,
        url=settings.openwaters_url,
        name="openwaters",
    )


def _sbs(settings: Settings) -> Source:
    if not settings.sbs_host:
        raise SourceDisabled("SBS_HOST is not set")
    return SbsSource(settings.sbs_host, settings.sbs_port)


def _beast(settings: Settings) -> Source:
    if not settings.beast_host:
        raise SourceDisabled("BEAST_HOST is not set")
    return BeastSource(
        settings.beast_host, settings.beast_port, receiver=settings.receiver_location
    )


def _avr(settings: Settings) -> Source:
    if not settings.avr_host:
        raise SourceDisabled("AVR_HOST is not set")
    return AvrSource(settings.avr_host, settings.avr_port, receiver=settings.receiver_location)


def _replay(settings: Settings) -> Source:
    try:
        module = importlib.import_module(REPLAY_MODULE)
    except ImportError as exc:
        raise SourceDisabled(f"{REPLAY_MODULE} is not available") from exc
    factory = getattr(module, REPLAY_FACTORY_ATTR, None)
    if not callable(factory):
        raise SourceDisabled(f"{REPLAY_MODULE}.{REPLAY_FACTORY_ATTR} not found")
    source: Source = factory(settings)
    return source


# Parsers never use the bbox or credentials; only stream() does.
_PARSE_ONLY_BBOX = (0.0, 0.0, 0.0, 0.0)


def default_parsers() -> dict[str, Parser]:
    """Fresh, network-free parser per upstream format, keyed by ``RawMessage.source``.

    Used to replay recordings through the same parsing code as live ingestion.
    Each call returns new adapter instances because some parsers are stateful
    (AIS ship names, SBS partial messages, Beast/AVR CPR pairs).
    """
    return {
        "opensky": OpenSkySource(_PARSE_ONLY_BBOX).parse,
        "aisstream": AisStreamSource("", _PARSE_ONLY_BBOX).parse,
        "openwaters": AisStreamSource("", _PARSE_ONLY_BBOX, name="openwaters").parse,
        # Historical USCG NAIS CSV rows (replay only; see ingest/marinecadastre.py).
        "marinecadastre": MarineCadastreParser().parse,
        "sbs": SbsSource("replay").parse,
        # No receiver location: replays rely on global (even/odd pair) CPR decoding.
        "beast": BeastSource("replay").parse,
        "avr": AvrSource("replay").parse,
    }


BUILTIN_FACTORIES: Mapping[str, SourceFactory] = {
    "opensky": _opensky,
    "aisstream": _aisstream,
    "openwaters": _openwaters,
    "sbs": _sbs,
    "beast": _beast,
    "avr": _avr,
    "replay": _replay,
}


def build_sources(
    settings: Settings, *, factories: Mapping[str, SourceFactory] | None = None
) -> list[SourceEntry]:
    """Create every source named in ``settings.sources`` (``SKYWATCH_SOURCES``).

    ``factories`` entries override/extend :data:`BUILTIN_FACTORIES`. Never raises
    for a single bad source: it is returned disabled with the reason.
    """
    table = {**BUILTIN_FACTORIES, **(factories or {})}
    entries: list[SourceEntry] = []
    seen: set[str] = set()
    for name in settings.sources:
        if name in seen:
            continue
        seen.add(name)
        factory = table.get(name)
        if factory is None:
            entries.append(SourceEntry(name, None, f"unknown source {name!r}"))
            continue
        try:
            entries.append(SourceEntry(name, factory(settings)))
        except SourceDisabled as exc:
            entries.append(SourceEntry(name, None, str(exc)))
        except ValueError as exc:  # e.g. malformed bbox
            entries.append(SourceEntry(name, None, f"invalid configuration: {exc}"))
    return entries
