/** The People page (plan §6.9 step 3): cluster cards to name, merge and split, the
 * people named so far, and what the page needs to work them out. */

import { getJson, postJson } from "./api";
import type { components } from "./api-types";

type Schemas = components["schemas"];
export type ClusterCard = Schemas["ClusterCard"];
export type ClusterPage = Schemas["ClusterPage"];
export type PersonSummary = Schemas["PersonSummary"];
export type Assigned = Schemas["Assigned"];

/** Cards the page loads at a time. */
export const CARD_PAGE_SIZE = 30;
/** Faces a card shows before "Show all". */
export const CARD_FACES = 12;
/** Names the autocomplete offers at most. */
export const MAX_SUGGESTIONS = 8;

export function cropUrl(faceId: number): string {
  return `/api/faces/${String(faceId)}/crop`;
}

export function getClusters(
  offset = 0,
  limit: number = CARD_PAGE_SIZE,
  fetchFn: typeof fetch = fetch,
): Promise<ClusterPage> {
  const query = `offset=${String(offset)}&limit=${String(limit)}&faces=${String(CARD_FACES)}`;
  return getJson<ClusterPage>(`/faces/clusters?${query}`, fetchFn);
}

/** Every face of a card still to label, best first (up to 500). */
export function getClusterFaces(
  clusterId: number,
  fetchFn: typeof fetch = fetch,
): Promise<number[]> {
  return getJson<number[]>(`/faces/clusters/${String(clusterId)}/faces?limit=500`, fetchFn);
}

export function getPeople(fetchFn: typeof fetch = fetch): Promise<PersonSummary[]> {
  return getJson<PersonSummary[]>("/people", fetchFn);
}

export function nameCluster(
  clusterId: number,
  name: string,
  fetchFn: typeof fetch = fetch,
): Promise<Assigned> {
  return postJson<Assigned>(`/faces/clusters/${String(clusterId)}/name`, fetchFn, { name });
}

export function ignoreCluster(clusterId: number, fetchFn: typeof fetch = fetch): Promise<Assigned> {
  return postJson<Assigned>(`/faces/clusters/${String(clusterId)}/ignore`, fetchFn);
}

export function mergeClusters(
  clusterIds: number[],
  fetchFn: typeof fetch = fetch,
): Promise<ClusterCard> {
  return postJson<ClusterCard>("/faces/clusters/merge", fetchFn, { cluster_ids: clusterIds });
}

export function splitFaces(faceIds: number[], fetchFn: typeof fetch = fetch): Promise<ClusterCard> {
  return postJson<ClusterCard>("/faces/split", fetchFn, { face_ids: faceIds });
}

export function rejectFaces(
  faceIds: number[],
  fetchFn: typeof fetch = fetch,
): Promise<{ faces: number }> {
  return postJson<{ faces: number }>("/faces/reject", fetchFn, { face_ids: faceIds });
}

/** The people whose names match what's typed, for the name field: those starting
 * with it first, then those with a word starting with it, ignoring case and
 * accents, each by name. Nothing typed offers no one. */
export function suggestions(
  people: readonly PersonSummary[],
  typed: string,
  max: number = MAX_SUGGESTIONS,
): PersonSummary[] {
  const wanted = fold(typed.trim());
  if (wanted === "") return [];
  const starts: PersonSummary[] = [];
  const words: PersonSummary[] = [];
  for (const person of people) {
    const name = fold(person.name);
    if (name.startsWith(wanted)) starts.push(person);
    else if (name.split(/[\s-]+/).some((word) => word.startsWith(wanted))) words.push(person);
  }
  const byName = (a: PersonSummary, b: PersonSummary) => a.name.localeCompare(b.name);
  return [...starts.sort(byName), ...words.sort(byName)].slice(0, max);
}

/** The person already named `typed`, ignoring case, as naming will join them. */
export function existingPerson(
  people: readonly PersonSummary[],
  typed: string,
): PersonSummary | undefined {
  const wanted = typed.trim().toLowerCase();
  return people.find((person) => person.name.toLowerCase() === wanted);
}

function fold(text: string): string {
  return text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
}

/** Which faces are selected on each card, by card id. A card with none isn't kept. */
export type FaceSelection = ReadonlyMap<number, ReadonlySet<number>>;

/** `selection` with the face toggled on its card. */
export function toggledFace(
  selection: FaceSelection,
  cardId: number,
  faceId: number,
): FaceSelection {
  const next = new Map(selection);
  const faces = new Set(selection.get(cardId) ?? []);
  if (!faces.delete(faceId)) faces.add(faceId);
  if (faces.size === 0) next.delete(cardId);
  else next.set(cardId, faces);
  return next;
}

/** The card's selected faces, in the order it shows them. */
export function selectedOn(
  selection: FaceSelection,
  card: { id: number; face_ids: readonly number[] },
): number[] {
  const faces = selection.get(card.id);
  return faces === undefined ? [] : card.face_ids.filter((id) => faces.has(id));
}

/** `selection` with the card's faces cleared. */
export function withoutCard(selection: FaceSelection, cardId: number): FaceSelection {
  if (!selection.has(cardId)) return selection;
  const next = new Map(selection);
  next.delete(cardId);
  return next;
}

/** The cards after a merge into `merged`: it takes the place of the first of them,
 * and the others are gone. */
export function afterMerge(
  cards: readonly ClusterCard[],
  mergedIds: readonly number[],
  merged: ClusterCard,
): ClusterCard[] {
  const gone = new Set(mergedIds);
  const result: ClusterCard[] = [];
  let placed = false;
  for (const card of cards) {
    if (!gone.has(card.id)) result.push(card);
    else if (!placed) {
      result.push(merged);
      placed = true;
    }
  }
  return result;
}

/** The cards after faces left `cardId` (split out or not faces): it shows fewer,
 * and is gone if none are left. `added`, the new card from a split, goes after it. */
export function afterRemoving(
  cards: readonly ClusterCard[],
  cardId: number,
  faceIds: readonly number[],
  added?: ClusterCard,
): ClusterCard[] {
  const leaving = new Set(faceIds);
  const result: ClusterCard[] = [];
  for (const card of cards) {
    if (card.id !== cardId) {
      result.push(card);
      continue;
    }
    const size = card.size - leaving.size;
    if (size > 0) {
      result.push({ ...card, size, face_ids: card.face_ids.filter((id) => !leaving.has(id)) });
    }
    if (added !== undefined) result.push(added);
  }
  return result;
}

/** "3 faces", "1 face". */
export function faceCount(count: number): string {
  return `${String(count)} ${count === 1 ? "face" : "faces"}`;
}
