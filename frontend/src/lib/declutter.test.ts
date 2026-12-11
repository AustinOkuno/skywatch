import { describe, expect, it } from "vitest";
import { labelBox, placeLabels } from "./declutter";

describe("placeLabels", () => {
  it("keeps labels that do not overlap", () => {
    const boxes = [labelBox("a", "AAL1", 0, 0), labelBox("b", "AAL2", 0, 100)];
    expect([...placeLabels(boxes)]).toEqual(["a", "b"]);
  });

  it("drops a later label that overlaps an earlier one", () => {
    const boxes = [labelBox("first", "UAL7075", 100, 100), labelBox("second", "UAL2152", 110, 104)];
    expect([...placeLabels(boxes)]).toEqual(["first"]);
  });

  it("gives priority by order, so the selected track can go first", () => {
    const boxes = [labelBox("sel", "SEL", 110, 104), labelBox("other", "OTHER", 100, 100)];
    expect([...placeLabels(boxes)]).toEqual(["sel"]);
  });

  it("sizes boxes by text length", () => {
    expect(labelBox("k", "ABCDEFGHIJ", 0, 0).w).toBeGreaterThan(labelBox("k", "AB", 0, 0).w);
  });
});
