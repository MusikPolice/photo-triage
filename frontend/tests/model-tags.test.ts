import { describe, expect, it, vi } from "vitest";

import {
  getModelTags,
  removedSummary,
  removeModelTag,
  undoneSummary,
  undoRemoval,
} from "../src/lib/model-tags";

describe("the model tags client", () => {
  it("lists, searching from the start of the tag", async () => {
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json({ tags: [] })));
    await getModelTags(" beach ", fetchFn);
    await getModelTags("", fetchFn);
    expect(fetchFn.mock.calls.map(([url]) => url)).toEqual([
      "/api/model-tags?q=beach",
      "/api/model-tags",
    ]);
  });

  it("removes and undoes", async () => {
    const removed = { removal_id: 3, removed: 2, kept: 0 };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(removed)));
    expect(await removeModelTag("beach", fetchFn)).toEqual(removed);
    await undoRemoval(3, fetchFn);
    const [first, second] = fetchFn.mock.calls;
    expect(first?.[0]).toBe("/api/model-tags/remove");
    expect(first?.[1]?.method).toBe("POST");
    expect(JSON.parse(first?.[1]?.body as string)).toEqual({ tag: "beach" });
    expect(second?.[0]).toBe("/api/model-tags/removals/3/undo");
  });
});

describe("removedSummary", () => {
  it("says how many items the tag left, and how many keep it", () => {
    expect(removedSummary("beach", { removal_id: 1, removed: 12, kept: 0 })).toBe(
      "Removed “beach” from 12 items.",
    );
    expect(removedSummary("beach", { removal_id: 1, removed: 1, kept: 2 })).toBe(
      "Removed “beach” from 1 item. 2 items keep it: the file or a person has it too.",
    );
  });
});

describe("undoneSummary", () => {
  it("says how many items have it back", () => {
    expect(undoneSummary("beach", { restored: 12 })).toBe("“beach” is back on 12 items.");
  });
});
