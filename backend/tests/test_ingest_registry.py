import pytest

from skywatch.config import Settings
from skywatch.ingest import registry
from skywatch.ingest.aisstream import AisStreamSource
from skywatch.ingest.base import Source
from skywatch.ingest.opensky import OpenSkySource
from skywatch.ingest.registry import build_sources
from skywatch.ingest.sbs import SbsSource
from skywatch.ingest.supervisor import SourceStatus


def settings(**kw: object) -> Settings:
    base: dict[str, object] = dict(
        _env_file=None,
        opensky_client_id="",
        opensky_client_secret="",
        aisstream_api_key="",
        sbs_host="",
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def test_missing_keys_disable_instead_of_crash() -> None:
    entries = build_sources(settings(skywatch_sources="opensky,aisstream,sbs,bogus,opensky"))
    by_name = {e.name: e for e in entries}
    assert list(by_name) == ["opensky", "aisstream", "sbs", "bogus"]
    assert isinstance(by_name["opensky"].source, OpenSkySource)  # anonymous is allowed
    assert not by_name["aisstream"].enabled
    assert "AISSTREAM_API_KEY" in (by_name["aisstream"].disabled_reason or "")
    assert not by_name["sbs"].enabled
    assert "unknown" in (by_name["bogus"].disabled_reason or "")
    h = by_name["sbs"].disabled_health()
    assert h.status is SourceStatus.DISABLED and h.name == "sbs"


def test_configured_sources_are_built() -> None:
    entries = build_sources(
        settings(
            skywatch_sources="opensky,aisstream,sbs",
            opensky_client_id="id",
            opensky_client_secret="secret",
            aisstream_api_key="key",
            sbs_host="192.168.1.50",
            sbs_port=30003,
        )
    )
    srcs = [e.source for e in entries]
    assert isinstance(srcs[0], OpenSkySource) and srcs[0].authenticated
    assert isinstance(srcs[1], AisStreamSource)
    assert isinstance(srcs[2], SbsSource) and srcs[2].host == "192.168.1.50"


def test_bad_config_disables() -> None:
    (e,) = build_sources(settings(skywatch_sources="opensky", opensky_bbox="1,2,3"))
    assert not e.enabled and "invalid configuration" in (e.disabled_reason or "")
    (e,) = build_sources(settings(skywatch_sources="opensky", opensky_client_id="only-id"))
    assert not e.enabled


def test_replay_missing_module_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "REPLAY_MODULE", "skywatch._no_such_replay_module")
    (e,) = build_sources(settings(skywatch_sources="replay"))
    assert e.name == "replay" and not e.enabled


def test_extra_factories_override_replay() -> None:
    sentinel = SbsSource("replay-host", name="replay")

    def factory(s: Settings) -> Source:
        return sentinel

    (e,) = build_sources(settings(skywatch_sources="replay"), factories={"replay": factory})
    assert e.source is sentinel
