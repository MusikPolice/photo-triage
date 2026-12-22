import { describe, expect, it, vi } from "vitest";

import {
  decideItem,
  formatSetting,
  getPreview,
  previewSummary,
  reasonLabel,
  resetQualitySettings,
  sameTuning,
  saveQualitySettings,
  tuningProblem,
  type Tuning,
  getNextItem,
  reasonLabels,
  releaseItem,
  releaseItemBeacon,
  remainingSummary,
  scoreFacts,
  shortcut,
  undoReview,
  type ItemQuality,
} from "../src/lib/quality";

function quality(overrides: Partial<ItemQuality> = {}): ItemQuality {
  return {
    signals: {
      blur: 0.12,
      exposure: 0.9,
      resolution: 0.995,
      aesthetic: 0.4,
      junk_label: "screenshot",
      junk_score: 0.87,
    },
    composite: 0.314,
    flagged: true,
    reasons: ["likely screenshot", "blurry"],
    ...overrides,
  };
}

describe("the reasons", () => {
  it("are each a label, in the order given", () => {
    expect(reasonLabels(quality())).toEqual(["Likely screenshot", "Blurry"]);
    expect(reasonLabels(quality({ reasons: ["damaged"] }))).toEqual(["Damaged"]);
    expect(reasonLabels(quality({ reasons: ["low aesthetic score"] }))).toEqual([
      "Low aesthetic score",
    ]);
  });

  it("are none for an item with none", () => {
    expect(reasonLabels(quality({ reasons: [] }))).toEqual([]);
  });
});

describe("the count", () => {
  it("says how many are left", () => {
    expect(remainingSummary(12, { locale: "en" })).toBe("12 left to review");
    expect(remainingSummary(1, { locale: "en" })).toBe("1 left to review");
    expect(remainingSummary(1234, { locale: "en" })).toBe("1,234 left to review");
  });
});

describe("the scores", () => {
  it("are percentages, the junk score as the likelihood of its kind", () => {
    expect(scoreFacts(quality(), { locale: "en" })).toEqual([
      ["Quality", "31%"],
      ["Sharpness", "12%"],
      ["Exposure", "90%"],
      ["Resolution", "100%"],
      ["Aesthetic", "40%"],
      ["Screenshot likelihood", "87%"],
    ]);
  });

  it("leave out what wasn't measured", () => {
    const signals = {
      blur: 0.5,
      exposure: 0.5,
      resolution: 0.5,
      aesthetic: null,
      junk_label: null,
      junk_score: null,
    };
    expect(scoreFacts(quality({ signals }), { locale: "en" }).map(([k]) => k)).toEqual([
      "Quality",
      "Sharpness",
      "Exposure",
      "Resolution",
    ]);
  });

  it("are none for a damaged photo not scored yet", () => {
    expect(scoreFacts(quality({ signals: null, composite: null, reasons: ["damaged"] }))).toEqual(
      [],
    );
  });
});

describe("the shortcuts", () => {
  const key = (k: string, more: Partial<Parameters<typeof shortcut>[0]> = {}) =>
    shortcut({ key: k, ctrlKey: false, metaKey: false, altKey: false, target: null, ...more });

  it("keep, delete and undo", () => {
    expect(key("k")).toBe("keep");
    expect(key("K")).toBe("keep");
    expect(key("d")).toBe("delete");
    expect(key("Delete")).toBe("delete");
    expect(key("u")).toBe("undo");
    expect(key("z", { ctrlKey: true })).toBe("undo");
    expect(key("z", { metaKey: true })).toBe("undo");
  });

  it("ignore other keys, modified keys and typing in a field", () => {
    expect(key("x")).toBeNull();
    expect(key("k", { ctrlKey: true })).toBeNull();
    expect(key("k", { altKey: true })).toBeNull();
    expect(key("z")).toBeNull();
    expect(key("k", { target: { tagName: "INPUT" } as unknown as EventTarget })).toBeNull();
    expect(key("d", { target: { isContentEditable: true } as unknown as EventTarget })).toBeNull();
  });
});

describe("the API", () => {
  it("asks for the next item as this reviewer", async () => {
    const answer = { item: null, lease_expires_at: null, remaining: 0 };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(answer)));
    expect(await getNextItem("token-0001", fetchFn)).toEqual(answer);
    const [url, init] = fetchFn.mock.calls[0] ?? [];
    expect(url).toBe("/api/quality/next");
    expect(JSON.parse(init?.body as string)).toEqual({ reviewer: "token-0001" });
  });

  it("sends the decision", async () => {
    const answer = { review_id: 4, skipped: [] };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(answer)));
    expect(await decideItem(7, "token-0001", "keep", fetchFn)).toEqual(answer);
    const [url, init] = fetchFn.mock.calls[0] ?? [];
    expect(url).toBe("/api/quality/7/decide");
    expect(JSON.parse(init?.body as string)).toEqual({ reviewer: "token-0001", action: "keep" });
  });

  it("undoes a decision", async () => {
    const answer = { item_id: 7, skipped: [] };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(answer)));
    expect(await undoReview(4, fetchFn)).toEqual(answer);
    expect(fetchFn.mock.calls[0]?.[0]).toBe("/api/quality/reviews/4/undo");
  });

  it("releases an item and waits for it", async () => {
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(new Response(null, { status: 204 })));
    await releaseItem(7, "token-0001", fetchFn);
    const [url, init] = fetchFn.mock.calls[0] ?? [];
    expect(url).toBe("/api/quality/7/release");
    expect(JSON.parse(init?.body as string)).toEqual({ reviewer: "token-0001" });
    const failing = vi.fn<typeof fetch>(() => Promise.resolve(new Response(null, { status: 500 })));
    await expect(releaseItem(7, "token-0001", failing)).rejects.toThrow();
  });
});

it("releases an item with a beacon", async () => {
  const beacon = vi.fn<(url: string, data: Blob) => boolean>(() => true);
  releaseItemBeacon(7, "token-0001", beacon);
  const [url, data] = beacon.mock.calls[0] ?? [];
  expect(url).toBe("/api/quality/7/release");
  expect(JSON.parse((await data?.text()) ?? "")).toEqual({ reviewer: "token-0001" });
});

const DEFAULTS: Tuning = {
  weights: { blur: 0.35, exposure: 0.2, resolution: 0.15, aesthetic: 0.3 },
  quality_threshold: 0.35,
  junk_threshold: 0.7,
};

describe("tuning", () => {
  it("previews candidate values as query parameters", async () => {
    const answer = { flagged: 3, reasons: [{ reason: "blurry", count: 3 }] };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(answer)));
    expect(await getPreview({ ...DEFAULTS, quality_threshold: 0.5 }, fetchFn)).toEqual(answer);
    const url = new URL(fetchFn.mock.calls[0]?.[0] as string, "http://x");
    expect(url.pathname).toBe("/api/quality/preview");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      blur: "0.35",
      exposure: "0.2",
      resolution: "0.15",
      aesthetic: "0.3",
      quality_threshold: "0.5",
      junk_threshold: "0.7",
    });
  });

  it("saves with PUT and resets with DELETE", async () => {
    const view = { in_force: DEFAULTS, defaults: DEFAULTS, saved_by: null, saved_at: null };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(view)));
    await saveQualitySettings(DEFAULTS, fetchFn);
    await resetQualitySettings(fetchFn);
    const [saveUrl, save] = fetchFn.mock.calls[0] ?? [];
    const [resetUrl, reset] = fetchFn.mock.calls[1] ?? [];
    expect([saveUrl, save?.method, JSON.parse(save?.body as string)]).toEqual([
      "/api/quality/settings",
      "PUT",
      DEFAULTS,
    ]);
    expect([resetUrl, reset?.method]).toEqual(["/api/quality/settings", "DELETE"]);
  });

  it("needs a weight above 0 on a signal other than aesthetic", () => {
    expect(tuningProblem(DEFAULTS)).toBeNull();
    const weights = { blur: 0, exposure: 0, resolution: 0, aesthetic: 1 };
    expect(tuningProblem({ ...DEFAULTS, weights })).toMatch(/needs a weight above 0/);
    expect(tuningProblem({ ...DEFAULTS, weights: { ...weights, resolution: 0.05 } })).toBeNull();
  });

  it("tells changed values from saved ones", () => {
    expect(sameTuning(DEFAULTS, structuredClone(DEFAULTS))).toBe(true);
    expect(sameTuning(DEFAULTS, { ...DEFAULTS, junk_threshold: 0.71 })).toBe(false);
    const weights = { ...DEFAULTS.weights, aesthetic: 0 };
    expect(sameTuning(DEFAULTS, { ...DEFAULTS, weights })).toBe(false);
  });

  it("words the preview and the values", () => {
    expect(previewSummary(142, { locale: "en" })).toBe("142 would be flagged");
    expect(previewSummary(1, { locale: "en" })).toBe("1 would be flagged");
    expect(reasonLabel("likely receipt")).toBe("Likely receipt");
    expect(formatSetting(0.35)).toBe("0.35");
    expect(formatSetting(1)).toBe("1.00");
  });
});
