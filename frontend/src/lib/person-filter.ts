/** The map's person chips (plan §6.4 "Filters"): the people chosen, the items they're
 * all in, and how that stacks with the date range and a search (`date-filter`'s
 * `shown`). */

import { getJson } from "./api";
import type { components } from "./api-types";
import type { MapPoints } from "./map-points";

export type PersonRef = components["schemas"]["PersonRef"];
type PersonItems = components["schemas"]["PersonItems"];

/** The active items every one of the people is in, by id. */
export async function getPersonItems(
  personIds: readonly number[],
  fetchFn: typeof fetch = fetch,
): Promise<number[]> {
  const query = personIds.map((id) => `ids=${String(id)}`).join("&");
  return (await getJson<PersonItems>(`/people/items?${query}`, fetchFn)).item_ids;
}

/** 1 for each of `points` whose item is one of `itemIds`. */
export function idMask(points: MapPoints, itemIds: readonly number[]): Uint8Array {
  const wanted = new Set(itemIds);
  const mask = new Uint8Array(points.count);
  for (let i = 0; i < points.count; i++) if (wanted.has(points.ids[i] ?? -1)) mask[i] = 1;
  return mask;
}

/** Points that pass both filters, either of which may be off (null). */
export function both(a: Uint8Array | null, b: Uint8Array | null): Uint8Array | null {
  if (a === null) return b;
  if (b === null) return a;
  const out = new Uint8Array(a.length);
  for (let i = 0; i < a.length; i++) out[i] = a[i] === 1 && b[i] === 1 ? 1 : 0;
  return out;
}

/** The chips with `person` added at the end, once. */
export function withPerson(chosen: readonly PersonRef[], person: PersonRef): PersonRef[] {
  return chosen.some((p) => p.id === person.id) ? [...chosen] : [...chosen, person];
}

/** The chips without the person `personId`. */
export function withoutPerson(chosen: readonly PersonRef[], personId: number): PersonRef[] {
  return chosen.filter((p) => p.id !== personId);
}

/** The people the "Add a person" list offers: those not chosen yet, by name. */
export function choosable<T extends PersonRef>(
  people: readonly T[],
  chosen: readonly PersonRef[],
): T[] {
  const taken = new Set(chosen.map((p) => p.id));
  return people.filter((p) => !taken.has(p.id)).sort((a, b) => a.name.localeCompare(b.name));
}
