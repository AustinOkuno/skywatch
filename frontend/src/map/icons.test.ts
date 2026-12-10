import { escapeHtml, trackIcon, trackIconHtml } from "./icons";

describe("track icons", () => {
  const base = { kind: "aircraft" as const, headingDeg: 90, dimmed: false, selected: false, label: null };

  it("rotates the glyph by heading and tags kind/state classes", () => {
    const html = trackIconHtml({ ...base, dimmed: true, selected: true });
    expect(html).toContain("rotate(90deg)");
    expect(html).toContain("trk--aircraft");
    expect(html).toContain("trk--dim");
    expect(html).toContain("trk--selected");
  });

  it("escapes labels from external feeds", () => {
    expect(escapeHtml(`<img src=x onerror="a">&'`)).toBe(
      "&lt;img src=x onerror=&quot;a&quot;&gt;&amp;&#39;",
    );
    expect(trackIconHtml({ ...base, label: "<b>x</b>" })).not.toContain("<b>");
  });

  it("reuses icon objects for equivalent state", () => {
    expect(trackIcon({ ...base, headingDeg: 90.4 })).toBe(trackIcon({ ...base, headingDeg: 89.8 }));
    expect(trackIcon(base)).not.toBe(trackIcon({ ...base, kind: "vessel" }));
  });
});
