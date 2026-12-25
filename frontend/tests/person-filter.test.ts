import { describe, expect, it, vi } from "vitest";

import { dateMask, monthSpan, shown } from "../src/lib/date-filter";
import { MediaKind, type MapPoints } from "../src/lib/map-points";
import {
  both,
  choosable,
  getPersonItems,
  idMask,
  withoutPerson,
  withPerson,
} from "../src/lib/person-filter";
import { highlight } from "../src/lib/search";

const day = (iso: string) => Date.parse(`${iso}T00:00:00Z`) / 86_400_000;
const month = (year: number, january0: number) => (year - 1970) * 12 + january0;

// ids 10..14, one a year from 2020.
const DAYS = ["2020-06-01", "2021-06-01", "2022-06-01", "2023-06-01", "2024-06-01"].map(day);
const LIBRARY: MapPoints = {
  version: 1,
  count: DAYS.length,
  ids: Uint32Array.from(DAYS.map((_, i) => 10 + i)),
  positions: new Float32Array(DAYS.length * 2),
  days: Int32Array.from(DAYS),
  kinds: new Uint8Array(DAYS.length).fill(MediaKind.photo),
  quality: new Uint8Array(DAYS.length),
};
const SPAN = monthSpan(LIBRARY.days);

const ALEX = { id: 1, name: "Alex" };
const SAM = { id: 2, name: "Sam" };

describe("the person chips", () => {
  it("light the items the people are in, among those on the map", () => {
    expect([...idMask(LIBRARY, [11, 13, 99])]).toEqual([0, 1, 0, 1, 0]);
  });

  it("stack with the date range: only what passes both stays lit", () => {
    const people = idMask(LIBRARY, [10, 11, 13]);
    const dates = dateMask(LIBRARY, { from: month(2021, 0), to: month(2023, 11) }, SPAN);
    expect(shown(LIBRARY, null, both(dates, people))).toEqual({
      mask: Uint8Array.from([0, 1, 0, 1, 0]),
      ids: [11, 13],
      matches: null,
    });
  });

  it("stack with a search: its matches among the people's items, best first", () => {
    const people = idMask(LIBRARY, [11, 12, 14]);
    const search = highlight(LIBRARY, {
      query: "beach",
      floor: 0.2,
      people: [],
      text: "beach",
      matches: [
        { id: 13, score: 0.4 },
        { id: 14, score: 0.3 },
        { id: 11, score: 0.25 },
      ],
    });
    const result = shown(LIBRARY, search, both(null, people));
    expect(result?.ids).toEqual([14, 11]);
    expect(result?.matches).toEqual([4, 1]);
  });

  it("are off with no chips: the other filter alone counts", () => {
    const dates = dateMask(LIBRARY, { from: month(2022, 0), to: month(2024, 11) }, SPAN);
    expect(both(dates, null)).toBe(dates);
    expect(both(null, null)).toBeNull();
  });

  it("add a person once, and take one off", () => {
    const chosen = withPerson(withPerson([ALEX], SAM), ALEX);
    expect(chosen).toEqual([ALEX, SAM]);
    expect(withoutPerson(chosen, ALEX.id)).toEqual([SAM]);
  });

  it("offer the people not chosen yet, by name", () => {
    const named = [
      { id: 3, name: "zoe", face_count: 1 },
      SAM,
      { id: 4, name: "Bo", face_count: 2 },
    ];
    expect(choosable(named, [SAM]).map((p) => p.name)).toEqual(["Bo", "zoe"]);
  });

  it("ask for the items of every chosen person", async () => {
    const fetchFn = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ item_ids: [10, 12] })),
    );
    expect(await getPersonItems([1, 2], fetchFn)).toEqual([10, 12]);
    expect(fetchFn).toHaveBeenCalledWith("/api/people/items?ids=1&ids=2", expect.anything());
  });
});
