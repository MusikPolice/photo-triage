/** What colours the map's dots (plan §6.4 "Color-by overlays"): nothing, the year
 * an item was taken, its media type, or its composite quality score. Each colour is per theme, from the dataviz
 * reference palette, validated for both surfaces and for colour blindness:
 *
 * - **Media type** is categorical: blue for photos, orange for videos, its first two
 *   slots (worst colour-blind ΔE 24.7 light, 26.8 dark; all pairs, as a scatter needs).
 * - **Year** is sequential: one blue ramp from the oldest year to the newest, darker
 *   for newer on the light theme and lighter for newer on the dark one. Its pale end
 *   clears 2:1 against each surface, so no dot fades into the background.
 * - **Quality** is sequential on the same blue ramp, from the lowest composite score
 *   (0) to the highest (1): one overlay shows at a time, so it needs no second hue.
 * - **Person** is categorical: the three people in the most items take the palette's
 *   first three slots, blue, orange and aqua, in that order, the only three that stay
 *   apart on a scatter for every pair, colour-blind readers included (worst ΔE 9.2
 *   light, 9.4 dark; normal vision 24.0, 20.9). Everyone else, and no one, is one
 *   grey, picked per theme to stay apart from all three (normal vision ≥ 17.8 light,
 *   19.6 dark). Which slot is whose comes from the whole library, so a filter never
 *   repaints anyone: colour follows the person, not their rank on the map.
 * - **Unknown** dates, and items not scored yet, are a neutral grey, named in the
 *   legend. It's apart from both ends of the ramp: ΔE 18.3 from the light theme's pale
 *   end, 24.5 from the dark theme's dark end (dataviz validator, normal vision).
 *
 * Colour is the base layer: dimming for search and filters (later issues) applies
 * on top of it, so a dimmed dot stays dimmed whatever its colour. */

import { MediaKind, NO_DAY, NOT_SCORED, QUALITY_STEPS, type MapPoints } from "./map-points";

export type ColourBy = "none" | "year" | "media" | "quality" | "person";
export const COLOUR_BY: readonly ColourBy[] = ["none", "year", "media", "quality", "person"];
export const COLOUR_BY_LABELS: Record<ColourBy, string> = {
  none: "None",
  year: "Year",
  media: "Type",
  quality: "Quality",
  person: "Person",
};

export type Theme = "light" | "dark";
export type Rgb = readonly [number, number, number];

/** The blue ramp's steps 250 to 700 (light) and 600 to 100 (dark): oldest first. */
export const YEAR_RAMP: Record<Theme, readonly string[]> = {
  light: [
    "#86b6ef",
    "#6da7ec",
    "#5598e7",
    "#3987e5",
    "#2a78d6",
    "#256abf",
    "#1c5cab",
    "#184f95",
    "#104281",
    "#0d366b",
  ],
  dark: [
    "#184f95",
    "#1c5cab",
    "#256abf",
    "#2a78d6",
    "#3987e5",
    "#5598e7",
    "#6da7ec",
    "#86b6ef",
    "#9ec5f4",
    "#b7d3f6",
    "#cde2fb",
  ],
};

export const MEDIA_COLOURS: Record<Theme, { photo: string; video: string }> = {
  light: { photo: "#2a78d6", video: "#eb6834" },
  dark: { photo: "#3987e5", video: "#d95926" },
};

export const UNKNOWN_COLOUR: Record<Theme, string> = { light: "#7d8188", dark: "#8a8f96" };

/** The palette's first three categorical slots, for the three people colouring. */
export const PERSON_COLOURS: Record<Theme, readonly string[]> = {
  light: ["#2a78d6", "#eb6834", "#1baf7a"],
  dark: ["#3987e5", "#d95926", "#199e70"],
};
/** Everyone else, and no one: apart from all three of the people's colours. */
export const PERSON_OTHER: Record<Theme, string> = { light: "#5a5e65", dark: "#b0b4ba" };

/** Who colours the map by person: the people, in their colours' order, and each
 * item's place among them. */
export interface PersonColours {
  names: string[];
  slotOf: ReadonlyMap<number, number>;
}

/** The colouring the API gives (`GET /api/people/colouring`) as slots by item. */
export function personColours(colouring: {
  people: readonly { id: number; name: string }[];
  item_ids: readonly number[];
  person_ids: readonly number[];
}): PersonColours {
  const slot = new Map(colouring.people.map((person, n) => [person.id, n]));
  const slotOf = new Map<number, number>();
  colouring.item_ids.forEach((itemId, n) => {
    const found = slot.get(colouring.person_ids[n] ?? -1);
    if (found !== undefined) slotOf.set(itemId, found);
  });
  return { names: colouring.people.map((person) => person.name), slotOf };
}

export function hexToRgb(hex: string): Rgb {
  const value = /^#([0-9a-f]{6})$/i.exec(hex)?.[1];
  if (value === undefined) throw new Error(`Not a colour: ${hex}`);
  return [0, 2, 4].map((i) => parseInt(value.slice(i, i + 2), 16)) as unknown as Rgb;
}

/** The calendar year of a capture day (days since 1970-01-01), or null if unknown. */
export function yearOf(day: number): number | null {
  if (day === NO_DAY) return null;
  return new Date(day * 86_400_000).getUTCFullYear();
}

export interface YearRange {
  first: number;
  last: number;
}

/** The first and last years among the points, or null if none has a date. */
export function yearRange(days: Int32Array): YearRange | null {
  let first = Infinity;
  let last = -Infinity;
  for (const day of days) {
    const year = yearOf(day);
    if (year === null) continue;
    first = Math.min(first, year);
    last = Math.max(last, year);
  }
  return first <= last ? { first, last } : null;
}

/** The colour `t` of the way along a ramp (0 the first step, 1 the last). */
export function rampColour(ramp: readonly string[], t: number): Rgb {
  const at = Math.min(Math.max(t, 0), 1) * (ramp.length - 1);
  const low = Math.floor(at);
  const high = Math.min(low + 1, ramp.length - 1);
  const [a, b] = [hexToRgb(ramp[low] ?? "#000000"), hexToRgb(ramp[high] ?? "#000000")];
  const f = at - low;
  return [0, 1, 2].map((i) =>
    Math.round((a[i] ?? 0) + ((b[i] ?? 0) - (a[i] ?? 0)) * f),
  ) as unknown as Rgb;
}

/** A year's colour: the ramp from `range.first` to `range.last`. */
export function yearColour(year: number, range: YearRange, theme: Theme): Rgb {
  const span = range.last - range.first;
  return rampColour(YEAR_RAMP[theme], span === 0 ? 1 : (year - range.first) / span);
}

/** A quality byte's colour: the ramp from 0 to 1, or the unknown grey when it isn't
 * scored. */
export function qualityColour(score: number, theme: Theme): Rgb {
  if (score === NOT_SCORED) return hexToRgb(UNKNOWN_COLOUR[theme]);
  return rampColour(YEAR_RAMP[theme], score / QUALITY_STEPS);
}

/** Every point's colour, as RGB triples for deck.gl's `getFillColor`. `people` is
 * who colours by person: until it's known, everyone is the grey. */
export function pointColours(
  points: MapPoints,
  by: ColourBy,
  theme: Theme,
  plain: Rgb,
  people: PersonColours | null = null,
): Uint8Array {
  const out = new Uint8Array(points.count * 3);
  const range = by === "year" ? yearRange(points.days) : null;
  const unknown = hexToRgb(UNKNOWN_COLOUR[theme]);
  const photo = hexToRgb(MEDIA_COLOURS[theme].photo);
  const video = hexToRgb(MEDIA_COLOURS[theme].video);
  const personHues = PERSON_COLOURS[theme].map(hexToRgb);
  const other = hexToRgb(PERSON_OTHER[theme]);
  for (let i = 0; i < points.count; i++) {
    let colour = plain;
    if (by === "media") {
      colour = points.kinds[i] === MediaKind.video ? video : photo;
    } else if (by === "year") {
      const year = yearOf(points.days[i] ?? NO_DAY);
      colour = year === null || range === null ? unknown : yearColour(year, range, theme);
    } else if (by === "quality") {
      colour = qualityColour(points.quality[i] ?? NOT_SCORED, theme);
    } else if (by === "person") {
      const slot = people?.slotOf.get(points.ids[i] ?? -1);
      colour = slot === undefined ? other : (personHues[slot] ?? other);
    }
    out.set(colour, 3 * i);
  }
  return out;
}

export type Legend =
  | { kind: "none" }
  | { kind: "swatches"; entries: { label: string; colour: string }[] }
  | {
      kind: "ramp";
      first: string;
      last: string;
      /** A CSS gradient, oldest (or lowest) on the left. */
      gradient: string;
      /** The grey of items with no date, or not scored, if any are on the map. */
      unknown: string | null;
      /** What the grey means: "Unknown date", "Not scored". */
      unknownLabel: string;
    };

/** What the legend shows for `by`, given the points on the map. */
export function legend(
  points: MapPoints | null,
  by: ColourBy,
  theme: Theme,
  people: PersonColours | null = null,
): Legend {
  if (by === "person") {
    const names = people?.names ?? [];
    return {
      kind: "swatches",
      entries: [
        ...names.map((name, n) => ({ label: name, colour: PERSON_COLOURS[theme][n] ?? "" })),
        {
          label: names.length === 0 ? "No one named yet" : "Anyone else",
          colour: PERSON_OTHER[theme],
        },
      ],
    };
  }
  if (by === "media") {
    const colours = MEDIA_COLOURS[theme];
    return {
      kind: "swatches",
      entries: [
        { label: "Photo", colour: colours.photo },
        { label: "Video", colour: colours.video },
      ],
    };
  }
  if (by === "year" && points !== null) {
    const range = yearRange(points.days);
    const undated = points.days.includes(NO_DAY);
    if (range === null) {
      return {
        kind: "swatches",
        entries: [{ label: "Unknown date", colour: UNKNOWN_COLOUR[theme] }],
      };
    }
    const unknown = undated ? [{ label: "Unknown date", colour: UNKNOWN_COLOUR[theme] }] : [];
    if (range.first === range.last) {
      const only = YEAR_RAMP[theme].at(-1) ?? "#000000";
      return {
        kind: "swatches",
        entries: [{ label: String(range.first), colour: only }, ...unknown],
      };
    }
    return {
      kind: "ramp",
      first: String(range.first),
      last: String(range.last),
      gradient: `linear-gradient(to right, ${YEAR_RAMP[theme].join(", ")})`,
      unknown: undated ? UNKNOWN_COLOUR[theme] : null,
      unknownLabel: "Unknown date",
    };
  }
  if (by === "quality") {
    const unscored = points !== null && points.quality.includes(NOT_SCORED);
    return {
      kind: "ramp",
      first: "Low",
      last: "High",
      gradient: `linear-gradient(to right, ${YEAR_RAMP[theme].join(", ")})`,
      unknown: unscored ? UNKNOWN_COLOUR[theme] : null,
      unknownLabel: "Not scored",
    };
  }
  return { kind: "none" };
}
