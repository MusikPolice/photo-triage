import { describe, expect, it, vi } from "vitest";

import {
  afterMerge,
  assignedSummary,
  afterRemoving,
  cropUrl,
  editDistance,
  existingPerson,
  faceCount,
  getClusters,
  answerSuggestion,
  getSuggestions,
  suggestionKey,
  undoSuggestion,
  nearestName,
  changedNote,
  CountReads,
  countingRuns,
  getPeopleCounts,
  noneAlike,
  SuggestionSearches,
  suggestedFaces,
  suggestionPlace,
  personFromSearch,
  personHref,
  selectedOn,
  setRecognition,
  suggestions,
  toggledFace,
  withoutCard,
  type ClusterCard,
  type FaceSelection,
  type PersonSummary,
} from "../src/lib/people";
import { ApiError, type Activity } from "../src/lib/api";

const PEOPLE: PersonSummary[] = [
  { id: 1, name: "Sam Rivera", face_count: 40, recognised: true },
  { id: 2, name: "Alex Example", face_count: 3, recognised: true },
  { id: 3, name: "Rosa Sámano", face_count: 12, recognised: true },
  { id: 4, name: "Samira", face_count: 7, recognised: true },
  { id: 5, name: "Jean-Luc Sam", face_count: 1, recognised: true },
];

function names(found: PersonSummary[]): string[] {
  return found.map((person) => person.name);
}

describe("suggestions", () => {
  it("offers names starting with what's typed first, then names with a word that does", () => {
    expect(names(suggestions(PEOPLE, "sam"))).toEqual([
      "Sam Rivera",
      "Samira",
      "Jean-Luc Sam",
      "Rosa Sámano",
    ]);
  });

  it("ignores case, accents and spaces around what's typed", () => {
    expect(names(suggestions(PEOPLE, "  SAMA "))).toEqual(["Rosa Sámano"]);
    expect(names(suggestions(PEOPLE, "luc"))).toEqual(["Jean-Luc Sam"]);
  });

  it("offers no one until something is typed, and at most the limit", () => {
    expect(suggestions(PEOPLE, "")).toEqual([]);
    expect(suggestions(PEOPLE, "   ")).toEqual([]);
    expect(suggestions(PEOPLE, "s", 2)).toHaveLength(2);
    expect(suggestions(PEOPLE, "zz")).toEqual([]);
  });
});

describe("existingPerson", () => {
  it("finds the person a name joins, ignoring case and spaces around it", () => {
    expect(existingPerson(PEOPLE, " alex example ")?.id).toBe(2);
    expect(existingPerson(PEOPLE, "Alex")).toBeUndefined();
  });
});

const CARD: ClusterCard = { id: 7, size: 5, face_ids: [10, 11, 12, 13, 14] };

describe("the face selection", () => {
  it("toggles faces on each card on their own", () => {
    let selection: FaceSelection = new Map();
    selection = toggledFace(selection, 7, 12);
    selection = toggledFace(selection, 7, 10);
    selection = toggledFace(selection, 8, 20);
    expect(selectedOn(selection, CARD)).toEqual([10, 12]); // in the card's order
    expect(selectedOn(selection, { id: 8, face_ids: [20, 21] })).toEqual([20]);

    selection = toggledFace(selection, 7, 12);
    expect(selectedOn(selection, CARD)).toEqual([10]);
  });

  it("forgets a card once none of its faces is selected", () => {
    let selection: FaceSelection = toggledFace(new Map(), 7, 10);
    selection = toggledFace(selection, 7, 10);
    expect(selection.has(7)).toBe(false);
    expect(selectedOn(selection, CARD)).toEqual([]);
  });

  it("clears one card, leaving the others", () => {
    const selection = toggledFace(toggledFace(new Map(), 7, 10), 8, 20);
    const cleared = withoutCard(selection, 7);
    expect([...cleared.keys()]).toEqual([8]);
    expect(withoutCard(cleared, 7)).toBe(cleared);
  });

  it("doesn't change the selection it's given", () => {
    const selection: FaceSelection = new Map([[7, new Set([10])]]);
    toggledFace(selection, 7, 11);
    withoutCard(selection, 7);
    expect([...(selection.get(7) ?? [])]).toEqual([10]);
  });
});

describe("the cards after an action", () => {
  const cards: ClusterCard[] = [
    { id: 1, size: 9, face_ids: [1, 2] },
    { id: 2, size: 4, face_ids: [3, 4] },
    { id: 3, size: 2, face_ids: [5, 6] },
  ];

  it("puts a merge where the first merged card was", () => {
    const merged = { id: 2, size: 6, face_ids: [3, 4, 5] };
    expect(afterMerge(cards, [3, 2], merged).map((c) => [c.id, c.size])).toEqual([
      [1, 9],
      [2, 6],
    ]);
  });

  it("takes faces off a card, and puts a split's new card after it", () => {
    const added = { id: 9, size: 1, face_ids: [3] };
    const after = afterRemoving(cards, 2, [3], added);
    expect(after.map((c) => [c.id, c.size, c.face_ids])).toEqual([
      [1, 9, [1, 2]],
      [2, 3, [4]],
      [9, 1, [3]],
      [3, 2, [5, 6]],
    ]);
  });

  it("drops a card with no faces left", () => {
    expect(afterRemoving(cards, 3, [5, 6]).map((c) => c.id)).toEqual([1, 2]);
  });
});

describe("wording", () => {
  it("counts faces", () => {
    expect(faceCount(1)).toBe("1 face");
    expect(faceCount(3)).toBe("3 faces");
  });

  it("names a crop's URL", () => {
    expect(cropUrl(42)).toBe("/api/faces/42/crop");
  });
});

describe("the name snap", () => {
  const people: PersonSummary[] = [
    { id: 1, name: "Tony Stark", face_count: 40, recognised: true },
    { id: 2, name: "Joan", face_count: 2, recognised: true },
    { id: 3, name: "Jon", face_count: 9, recognised: true },
    { id: 4, name: "Zoë Ng", face_count: 1, recognised: true },
  ];

  it("offers the existing name within two letters", () => {
    expect(nearestName(people, "Tony Strak")?.name).toBe("Tony Stark"); // two swapped
    expect(nearestName(people, "tony stak")?.name).toBe("Tony Stark"); // one dropped
    expect(nearestName(people, "Zoe Ngg")?.name).toBe("Zoë Ng"); // accents ignored
  });

  it("offers none for a name someone has, or nothing close", () => {
    expect(nearestName(people, "tony stark")).toBeNull();
    expect(nearestName(people, "Bruce Banner")).toBeNull();
    expect(nearestName(people, "")).toBeNull();
  });

  it("prefers the nearer name, then whoever has more faces", () => {
    // "Jan" is one letter from Jon and from Joan: Jon has more faces.
    expect(nearestName(people, "Jan")?.name).toBe("Jon");
    // "Joann" is one from Joan, two from Jon.
    expect(nearestName(people, "Joann")?.name).toBe("Joan");
  });

  it("leaves out the person being renamed", () => {
    expect(nearestName(people, "Jonn", 3)?.name).toBe("Joan");
  });

  it("counts letters added, dropped, changed and swapped", () => {
    expect(editDistance("abc", "abc", 2)).toBe(0);
    expect(editDistance("abc", "acb", 2)).toBe(1);
    expect(editDistance("abc", "abxd", 2)).toBe(2);
    expect(editDistance("abc", "xyzw", 2)).toBe(3); // over the limit
  });
});

describe("the person link", () => {
  it("names the person in the query, and reads it back", () => {
    expect(personHref(7)).toBe("/people?person=7");
    expect(personFromSearch("?person=7")).toBe(7);
    expect(personFromSearch("?person=x")).toBeNull();
    expect(personFromSearch("")).toBeNull();
  });
});

describe("the suggestions after naming", () => {
  const card = (id: number) => ({ card: { id, size: 1, face_ids: [id * 10] }, similarity: 0.5 });
  const suggestions = [card(1), card(2), card(3)];

  it("ask for the person's suggestions", async () => {
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(suggestions)));
    expect(await getSuggestions(4, fetchFn)).toEqual(suggestions);
    expect(fetchFn).toHaveBeenCalledWith("/api/people/4/suggestions", expect.anything());
  });

  it("answer about a card, and undo with what the answer did", async () => {
    const done = { named: [10, 11], declined: [12] };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(done)));
    expect(await answerSuggestion(4, 7, "some", [10, 11], fetchFn)).toEqual(done);
    expect(await undoSuggestion(4, 7, done, fetchFn)).toEqual(done);
    const [answered, undone] = fetchFn.mock.calls;
    expect(answered?.[0]).toBe("/api/people/4/suggestions/7/answer");
    expect(JSON.parse(answered?.[1]?.body as string)).toEqual({
      answer: "some",
      face_ids: [10, 11],
    });
    expect(undone?.[0]).toBe("/api/people/4/suggestions/7/undo");
    expect(JSON.parse(undone?.[1]?.body as string)).toEqual(done);
  });

  it("asks for the cards, and for background faces too when asked", async () => {
    const page = { clusters: [], total: 0, hidden: 3 };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(page)));
    expect(await getClusters(0, 30, fetchFn)).toEqual(page);
    await getClusters(30, 30, fetchFn, true);
    const [plain, all] = fetchFn.mock.calls;
    expect(plain?.[0]).toBe("/api/faces/clusters?offset=0&limit=30&faces=12");
    expect(all?.[0]).toBe("/api/faces/clusters?offset=30&limit=30&faces=12&background=true");
  });

  it("turns Don't recognise on and off for a person", async () => {
    const person = { id: 4, name: "Basil", face_count: 3, recognised: false };
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(person)));
    expect(await setRecognition(4, false, fetchFn)).toEqual(person);
    const [call] = fetchFn.mock.calls;
    expect(call?.[0]).toBe("/api/people/4/recognition");
    expect(JSON.parse(call?.[1]?.body as string)).toEqual({ recognise: false });
  });

  it("answer with y, n, s and u, but not while typing or with a modifier", () => {
    const key = (k: string, more: Partial<Parameters<typeof suggestionKey>[0]> = {}) =>
      suggestionKey({
        key: k,
        metaKey: false,
        ctrlKey: false,
        altKey: false,
        target: null,
        ...more,
      });
    expect(["y", "N", "s", "u", "x"].map((k) => key(k))).toEqual([
      "yes",
      "no",
      "skip",
      "undo",
      null,
    ]);
    expect(key("y", { target: { tagName: "INPUT" } })).toBeNull();
    expect(key("y", { ctrlKey: true })).toBeNull();
  });
});

describe("a lasso assignment's summary", () => {
  it("says how many were assigned, and why the rest were skipped", () => {
    expect(assignedSummary("Ada", { assigned: [1], skipped: [] })).toBe("Assigned Ada to 1 item.");
    expect(
      assignedSummary("Ada", {
        assigned: [1, 2, 3],
        skipped: [
          { id: 4, reason: "no face to name" },
          { id: 5, reason: "no face to name" },
          { id: 6, reason: "2 faces to name, not one" },
        ],
      }),
    ).toBe(
      "Assigned Ada to 3 items. 3 skipped: no face to name (2), 2 faces to name, not one (1).",
    );
  });
});

describe("waiting for suggestions (#249)", () => {
  it("answers only the latest search", () => {
    const searches = new SuggestionSearches();
    const first = searches.start();
    expect(searches.isCurrent(first)).toBe(true);
    const second = searches.start();
    expect(searches.isCurrent(first)).toBe(false);
    expect(searches.isCurrent(second)).toBe(true);
  });

  it("leaves a search answered after Skip unused", () => {
    const searches = new SuggestionSearches();
    const search = searches.start();
    searches.stop();
    expect(searches.isCurrent(search)).toBe(false);
  });

  it("says when no other card looks like them", () => {
    expect(noneAlike("Ada")).toBe("No other cards look like Ada.");
  });
});

describe("a suggested card the worker changed (#256)", () => {
  const card: ClusterCard = { id: 7, size: 2, face_ids: [3, 4] };

  it("gives the card's faces to judge as they are now", async () => {
    expect(await suggestedFaces(card, () => Promise.resolve([4, 9]))).toEqual([4, 9]);
  });

  it("finds no faces left when the card is empty", async () => {
    expect(await suggestedFaces(card, () => Promise.resolve([]))).toBeNull();
  });

  it("finds no faces left when the card is gone", async () => {
    const gone = () => Promise.reject(new ApiError("GET", "/faces/clusters/7/faces", 404));
    expect(await suggestedFaces(card, gone)).toBeNull();
  });

  it("falls back to the faces it had on any other failure", async () => {
    const down = () => Promise.reject(new ApiError("GET", "/faces/clusters/7/faces", 500));
    expect(await suggestedFaces(card, down)).toEqual([3, 4]);
    expect(await suggestedFaces(card, () => Promise.reject(new TypeError("offline")))).toEqual([
      3, 4,
    ]);
  });

  it("leaves changed cards out of the count, as if they weren't asked", () => {
    expect(suggestionPlace(2, 5, new Set())).toEqual({ at: 3, of: 5 });
    expect(suggestionPlace(3, 5, new Set([2]))).toEqual({ at: 3, of: 4 });
    expect(suggestionPlace(1, 5, new Set([3]))).toEqual({ at: 2, of: 4 });
  });

  it("says how many groups changed", () => {
    expect(changedNote(0)).toBe("");
    expect(changedNote(1)).toBe("1 group changed while you were answering.");
    expect(changedNote(2)).toBe("2 groups changed while you were answering.");
  });
});

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  return input instanceof URL ? input.href : input.url;
}

describe("the People page's counts, read from the server (#258)", () => {
  it("reads the groups to name and the faces to confirm", async () => {
    const fetchFn = vi.fn<typeof fetch>((input) =>
      Promise.resolve(
        Response.json(
          urlOf(input).startsWith("/api/faces/confirm/count")
            ? { count: 9 }
            : { clusters: [], total: 2201, hidden: 40 },
        ),
      ),
    );
    expect(await getPeopleCounts(false, fetchFn)).toEqual({
      total: 2201,
      hidden: 40,
      confirming: 9,
    });
    const urls = fetchFn.mock.calls.map(([input]) => urlOf(input));
    expect(urls).toContain("/api/faces/clusters?offset=0&limit=1&faces=0");
    expect(urls).toContain("/api/faces/confirm/count");
  });

  it("asks for the background faces' groups when they're shown", async () => {
    const fetchFn = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ clusters: [], total: 1, hidden: 0, count: 0 })),
    );
    await getPeopleCounts(true, fetchFn);
    expect(fetchFn.mock.calls.map(([input]) => urlOf(input))).toContain(
      "/api/faces/clusters?offset=0&limit=1&faces=0&background=true",
    );
  });

  it("changes its key when recognition or clustering finishes, and not for others", () => {
    const at = (recognize: string | null, clusters: string | null, thumbs: string | null) =>
      countingRuns({
        stages: [
          { stage: "recognize", last_finished_at: recognize },
          { stage: "face_clusters", last_finished_at: clusters },
          { stage: "thumbnail", last_finished_at: thumbs },
        ],
      } as unknown as Activity);
    expect(countingRuns(null)).toBe("");
    const before = at("2026-12-30T13:22:23Z", "2026-12-30T13:20:00Z", "a");
    expect(at("2026-12-30T13:22:23Z", "2026-12-30T13:20:00Z", "b")).toBe(before);
    expect(at("2026-12-30T13:25:00Z", "2026-12-30T13:20:00Z", "a")).not.toBe(before);
    expect(at("2026-12-30T13:22:23Z", "2026-12-30T13:22:27Z", "a")).not.toBe(before);
    expect(at(null, null, null)).not.toBe("");
  });

  it("shows only the latest read, so an earlier one answering late is dropped", () => {
    const reads = new CountReads();
    const first = reads.start();
    const second = reads.start();
    expect(reads.isLatest(first)).toBe(false);
    expect(reads.isLatest(second)).toBe(true);
  });
});
