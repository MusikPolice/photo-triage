import { describe, expect, it, vi } from "vitest";

import {
  answerFace,
  answerSomeoneElse,
  getNextFace,
  releaseFace,
  releaseFaceBeacon,
  shortcut,
  toConfirm,
  undoAnswer,
} from "../src/lib/confirm";

const key = (k: string, extra: Partial<Parameters<typeof shortcut>[0]> = {}) =>
  shortcut({ key: k, metaKey: false, ctrlKey: false, altKey: false, target: null, ...extra });

describe("the confirmation queue's keys", () => {
  it("answer with y and n, and undo with u, either case", () => {
    expect(key("y")).toBe("yes");
    expect(key("N")).toBe("no");
    expect(key("u")).toBe("undo");
    expect(key("O")).toBe("other");
    expect(key("x")).toBeNull();
  });

  it("aren't taken while typing or with a modifier", () => {
    expect(key("y", { target: { tagName: "INPUT" } })).toBeNull();
    expect(key("y", { ctrlKey: true })).toBeNull();
    expect(key("n", { metaKey: true })).toBeNull();
    expect(key("o", { target: { tagName: "INPUT" } })).toBeNull();
  });
});

describe("the queue's requests", () => {
  const ok = (body: unknown) => vi.fn<typeof fetch>(() => Promise.resolve(Response.json(body)));

  it("asks for the next face for this reviewer", async () => {
    const fetchFn = ok({ item: null, lease_expires_at: null, remaining: 0 });
    await getNextFace("tab-1234", fetchFn);
    expect(fetchFn).toHaveBeenCalledWith(
      "/api/faces/confirm/next?reviewer=tab-1234",
      expect.anything(),
    );
  });

  it("answers, and undoes by the answer's id", async () => {
    const fetchFn = ok({ confirmation_id: 9 });
    expect(await answerFace(3, "tab-1234", "no", fetchFn)).toBe(9);
    const [url, init] = fetchFn.mock.calls[0] ?? [];
    expect(url).toBe("/api/faces/confirm/3/answer");
    expect(JSON.parse(init?.body as string)).toEqual({ reviewer: "tab-1234", answer: "no" });

    const undoFetch = ok({ face_id: 3 });
    expect(await undoAnswer(9, undoFetch)).toEqual({ face_id: 3 });
    expect(undoFetch).toHaveBeenCalledWith("/api/faces/confirm/answers/9/undo", expect.anything());
  });

  it("answers No, it's someone else, with their name", async () => {
    const answered = { confirmation_id: 9, named: { id: 4, name: "Bea" } };
    const fetchFn = ok(answered);
    expect(await answerSomeoneElse(3, "tab-1234", "Bea", fetchFn)).toEqual(answered);
    const [url, init] = fetchFn.mock.calls[0] ?? [];
    expect(url).toBe("/api/faces/confirm/3/answer");
    expect(JSON.parse(init?.body as string)).toEqual({
      reviewer: "tab-1234",
      answer: "no",
      name: "Bea",
    });
  });

  it("lets a face go, and says so if it can't", async () => {
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(new Response(null, { status: 204 })));
    await releaseFace(3, "tab-1234", fetchFn);
    expect(fetchFn).toHaveBeenCalledWith("/api/faces/confirm/3/release", expect.anything());
    const failing = vi.fn<typeof fetch>(() => Promise.resolve(new Response(null, { status: 500 })));
    await expect(releaseFace(3, "tab-1234", failing)).rejects.toThrow("Releasing face 3 failed");

    const beacon = vi.fn(() => true);
    releaseFaceBeacon(3, "tab-1234", beacon);
    expect(beacon).toHaveBeenCalledWith("/api/faces/confirm/3/release", expect.any(Blob));
  });

  it("counts what's waiting", () => {
    expect(toConfirm(1)).toBe("1 face to confirm");
    expect(toConfirm(4)).toBe("4 faces to confirm");
  });
});
