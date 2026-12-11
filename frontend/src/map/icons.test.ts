import { escapeHtml, trackIcon, trackIconHtml } from "./icons";

describe("track icons", () => {
  const base = {
    kind: "aircraft" as const,
    headingDeg: 90,
    dimmed: false,
    selected: false,
    label: null,
  };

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

  it("never interpolates unchecked kind or heading values into the HTML", () => {
    const hostile = {
      ...base,
      kind: '"><img src=x onerror=alert(1)>' as unknown as "aircraft",
      headingDeg: "0deg);background:url(//evil)" as unknown as number,
    };
    const html = trackIconHtml(hostile);
    expect(html).not.toContain("<img");
    expect(html).not.toContain("evil");
    expect(html).toContain("trk--aircraft");
    expect(html).toContain("rotate(0deg)");
  });

  it("reuses icon objects for equivalent state", () => {
    expect(trackIcon({ ...base, headingDeg: 90.4 })).toBe(
      trackIcon({ ...base, headingDeg: 89.8 }),
    );
    expect(trackIcon(base)).not.toBe(trackIcon({ ...base, kind: "vessel" }));
  });
});
