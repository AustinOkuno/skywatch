import { makeTrack, NOW } from "../test/fixtures";
import { formatAgo, formatAltitude, formatCoord, formatHeading, formatSpeedKt } from "./format";
import { isDimmed, matchesFilter, usesOpenWaters } from "./tracks";
import { pointInPolygon } from "./geo";

describe("formatting", () => {
  it("converts metres to feet and metres", () => {
    expect(formatAltitude(3048)).toEqual({ ft: "10,000 ft", m: "3,048 m" });
    expect(formatAltitude(null)).toEqual({ ft: "—", m: "—" });
  });
  it("converts m/s to knots", () => {
    expect(formatSpeedKt(128.6)).toBe("250 kt");
    expect(formatSpeedKt(0)).toBe("0 kt");
    expect(formatSpeedKt(null)).toBe("—");
  });
  it("formats heading with padding and cardinal", () => {
    expect(formatHeading(271)).toBe("271° W");
    expect(formatHeading(5)).toBe("005° N");
    expect(formatHeading(359.7)).toBe("000° N");
    expect(formatHeading(-90)).toBe("270° W");
    expect(formatHeading(null)).toBe("—");
  });
  it("formats relative age", () => {
    expect(formatAgo("2026-12-01T12:00:00Z", NOW)).toBe("10s ago");
    expect(formatAgo("2026-12-01T11:55:10Z", NOW)).toBe("5m ago");
    expect(formatAgo("2026-12-01T09:00:00Z", NOW)).toBe("3h ago");
    expect(formatAgo("2026-12-01T12:00:30Z", NOW)).toBe("0s ago"); // clock skew
    expect(formatAgo(null, NOW)).toBe("never");
  });
  it("formats coordinates with hemispheres", () => {
    expect(formatCoord(29.53, -98.47)).toBe("29.5300° N, 98.4700° W");
  });
});

describe("track helpers", () => {
  it("filters by kind and callsign/id search", () => {
    const t = makeTrack();
    const f = { aircraft: true, vessel: true, query: "" };
    expect(matchesFilter(t, f)).toBe(true);
    expect(matchesFilter(t, { ...f, aircraft: false })).toBe(false);
    expect(matchesFilter(t, { ...f, query: "swa" })).toBe(true);
    expect(matchesFilter(t, { ...f, query: "A1B2" })).toBe(true);
    expect(matchesFilter(t, { ...f, query: "UAL" })).toBe(false);
    expect(matchesFilter(makeTrack({ callsign: null }), { ...f, query: "a1b" })).toBe(true);
  });
  it("dims stale or old tracks, with a longer window for vessels", () => {
    const at = (s: number) => new Date(NOW - s * 1000).toISOString();
    expect(isDimmed(makeTrack({ observed_at: at(10) }), NOW)).toBe(false);
    expect(isDimmed(makeTrack({ observed_at: at(45), source: "sbs" }), NOW)).toBe(true);
    expect(isDimmed(makeTrack({ observed_at: at(80) }), NOW)).toBe(true); // opensky
    expect(isDimmed(makeTrack({ kind: "vessel", observed_at: at(45) }), NOW)).toBe(false);
    expect(isDimmed(makeTrack({ observed_at: at(1), stale: true }), NOW)).toBe(true);
  });
  it("gives polled and relayed sources extra time before dimming", () => {
    const at = (s: number) => new Date(NOW - s * 1000).toISOString();
    const plane = { source: "opensky", observed_at: at(60) };
    expect(isDimmed(makeTrack(plane), NOW)).toBe(false); // 30 + 45 s
    expect(isDimmed(makeTrack({ ...plane, observed_at: at(76) }), NOW)).toBe(true);
    const ship = { kind: "vessel" as const, source: "openwaters", observed_at: at(250) };
    expect(isDimmed(makeTrack(ship), NOW)).toBe(false); // 180 + 120 s
    expect(isDimmed(makeTrack({ ...ship, source: "aisstream" }), NOW)).toBe(true);
  });
  it("credits Open Waters only when its data is on the map", () => {
    expect(usesOpenWaters([makeTrack()])).toBe(false);
    expect(usesOpenWaters([makeTrack(), makeTrack({ source: "openwaters" })])).toBe(true);
  });
  it("point in polygon", () => {
    const sq: [number, number][] = [[0, 0], [1, 0], [1, 1], [0, 1]];
    expect(pointInPolygon(0.5, 0.5, sq)).toBe(true);
    expect(pointInPolygon(1.5, 0.5, sq)).toBe(false);
  });
});
