/** The People page (plan §6.9 step 3): cluster cards to name, merge and split, the
 * people named so far, and what the page needs to work them out. */

import { ApiError, getJson, postJson, type Activity } from "./api";
import { getConfirmCount, isShortcut, type KeyEvent } from "./confirm";
import type { components } from "./api-types";

type Schemas = components["schemas"];
export type ClusterCard = Schemas["ClusterCard"];
export type ClusterPage = Schemas["ClusterPage"];
export type PersonSummary = Schemas["PersonSummary"];
export type Assigned = Schemas["Assigned"];
export type Renamed = Schemas["Renamed"];
export type Unnamed = Schemas["Unnamed"];
export type Suggestion = Schemas["Suggestion"];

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
  background = false,
  faces: number = CARD_FACES,
): Promise<ClusterPage> {
  let query = `offset=${String(offset)}&limit=${String(limit)}&faces=${String(faces)}`;
  if (background) query += "&background=true";
  return getJson<ClusterPage>(`/faces/clusters?${query}`, fetchFn);
}

/** Every face of a card still to label, best first (up to 500). */
export function getClusterFaces(
  clusterId: number,
  fetchFn: typeof fetch = fetch,
): Promise<number[]> {
  return getJson<number[]>(`/faces/clusters/${String(clusterId)}/faces?limit=500`, fetchFn);
}

export type SuggestionAnswer = Schemas["SuggestionAnswer"];
export type SuggestionAnswered = Schemas["SuggestionAnswered"];

/** Answer "Is this also NAME?" about a card: yes, no, or `some` with the faces
 * that are them. Resolves to what it did, to send back to undo it. */
export function answerSuggestion(
  personId: number,
  cardId: number,
  answer: SuggestionAnswer,
  faceIds: readonly number[] = [],
  fetchFn: typeof fetch = fetch,
): Promise<SuggestionAnswered> {
  return postJson<SuggestionAnswered>(
    `/people/${String(personId)}/suggestions/${String(cardId)}/answer`,
    fetchFn,
    { answer, face_ids: faceIds },
  );
}

/** Take an answer back: the faces it named lose the person, its noes stop counting. */
export function undoSuggestion(
  personId: number,
  cardId: number,
  done: SuggestionAnswered,
  fetchFn: typeof fetch = fetch,
): Promise<SuggestionAnswered> {
  return postJson<SuggestionAnswered>(
    `/people/${String(personId)}/suggestions/${String(cardId)}/undo`,
    fetchFn,
    done,
  );
}

/** The key that answers a suggestion on a desktop, or null: y, n, s to skip and u
 * to undo. Ignored while typing or with a modifier. */
export function suggestionKey(event: KeyEvent): "yes" | "no" | "skip" | "undo" | null {
  if (!isShortcut(event)) return null;
  const keys = { y: "yes", n: "no", s: "skip", u: "undo" } as const;
  const key = event.key.toLowerCase();
  return key in keys ? keys[key as keyof typeof keys] : null;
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

export function getPerson(personId: number, fetchFn: typeof fetch = fetch): Promise<PersonSummary> {
  return getJson<PersonSummary>(`/people/${String(personId)}`, fetchFn);
}

/** Every face of the person, best first (up to 500). */
export function getPersonFaces(personId: number, fetchFn: typeof fetch = fetch): Promise<number[]> {
  return getJson<number[]>(`/people/${String(personId)}/faces?limit=500`, fetchFn);
}

/** The cards likeliest to be the person too, nearest first ("Is this also NAME?"). */
export function getSuggestions(
  personId: number,
  fetchFn: typeof fetch = fetch,
): Promise<Suggestion[]> {
  return getJson<Suggestion[]>(`/people/${String(personId)}/suggestions`, fetchFn);
}

/** Which search for "Is this also NAME?" is the one being waited for: a search is
 * answered only if nothing started another or stopped waiting since (#249). Skip
 * while the modal is looking, or naming someone else, leaves a late answer unused. */
export class SuggestionSearches {
  #latest = 0;

  /** A new search; earlier ones are no longer waited for. */
  start(): number {
    this.#latest += 1;
    return this.#latest;
  }

  /** Stop waiting for any search. */
  stop(): void {
    this.#latest += 1;
  }

  isCurrent(search: number): boolean {
    return search === this.#latest;
  }
}

/** The People page's counts, as the server has them. */
export interface PeopleCounts {
  /** Groups of faces to name. */
  total: number;
  /** Groups of background faces left out (#238). */
  hidden: number;
  /** Faces waiting in the confirmation queue. */
  confirming: number;
}

/** Read the counts again: after any change on the page, and when the worker has
 * changed them (#258). The page doesn't work them out itself, since a change can
 * reach groups it hasn't loaded, and the worker regroups the faces after a naming. */
export async function getPeopleCounts(
  background: boolean,
  fetchFn: typeof fetch = fetch,
): Promise<PeopleCounts> {
  const [page, confirming] = await Promise.all([
    getClusters(0, 1, fetchFn, background, 0),
    getConfirmCount(fetchFn),
  ]);
  return { total: page.total, hidden: page.hidden, confirming };
}

/** The worker stages whose runs change the People page's counts: recognition
 * names faces and marks them to confirm; clustering regroups the rest. */
const COUNTING_STAGES: readonly string[] = ["recognize", "face_clusters"];

/** When those stages last finished, as one key: it changes when either finishes
 * again. Empty before the activity has loaded. */
export function countingRuns(activity: Activity | null): string {
  if (activity === null) return "";
  return activity.stages
    .filter((stage) => COUNTING_STAGES.includes(stage.stage))
    .map((stage) => `${stage.stage}@${stage.last_finished_at ?? ""}`)
    .join(" ");
}

/** Reads of the counts, of which only the latest is shown: an earlier one may
 * answer after it, with numbers from before the last change. */
export class CountReads {
  #latest = 0;

  start(): number {
    this.#latest += 1;
    return this.#latest;
  }

  isLatest(read: number): boolean {
    return read === this.#latest;
  }
}

/** The page's message when the search finds no other card. */
export function noneAlike(name: string): string {
  return `No other cards look like ${name}.`;
}

/** A suggested card's faces to judge, or null if it has none left: the worker
 * re-clustered while the user answered, and moved them to another card or a person
 * (#256). Other failures fall back to the faces the card had when it was found. */
export async function suggestedFaces(
  card: ClusterCard,
  load: (cardId: number) => Promise<number[]> = getClusterFaces,
): Promise<number[] | null> {
  try {
    const ids = await load(card.id);
    return ids.length > 0 ? ids : null;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    return [...card.face_ids];
  }
}

/** Where the dialog is among the suggestions, leaving out those found to have
 * changed: `at` counting from 1, of how many. */
export function suggestionPlace(
  at: number,
  count: number,
  changed: ReadonlySet<number>,
): { at: number; of: number } {
  let before = 0;
  for (const index of changed) if (index < at) before += 1;
  return { at: at - before + 1, of: count - changed.size };
}

/** The page's note for the suggested cards skipped because they had changed. */
export function changedNote(count: number): string {
  if (count === 0) return "";
  const groups = count === 1 ? "1 group" : `${String(count)} groups`;
  return `${groups} changed while you were answering.`;
}

/** Rename the person; a name someone else has merges them into that person. */
export function renamePerson(
  personId: number,
  name: string,
  fetchFn: typeof fetch = fetch,
): Promise<Renamed> {
  return postJson<Renamed>(`/people/${String(personId)}/rename`, fetchFn, { name });
}

/** Turn "Don't recognise" off (`recognise`) or on for the person (#234). Turning it
 * on takes them off the faces recognition gave them. */
export function setRecognition(
  personId: number,
  recognise: boolean,
  fetchFn: typeof fetch = fetch,
): Promise<PersonSummary> {
  return postJson<PersonSummary>(`/people/${String(personId)}/recognition`, fetchFn, {
    recognise,
  });
}

/** Un-name all of the person's faces, back to one card to name. */
export function unnamePerson(personId: number, fetchFn: typeof fetch = fetch): Promise<Unnamed> {
  return postJson<Unnamed>(`/people/${String(personId)}/unname`, fetchFn);
}

/** Un-name these faces ("Not NAME"), back to one card to name. */
export function unnameFaces(faceIds: number[], fetchFn: typeof fetch = fetch): Promise<Unnamed> {
  return postJson<Unnamed>("/faces/unname", fetchFn, { face_ids: faceIds });
}

/** The People page's link to a person's faces. */
export function personHref(personId: number): string {
  return `/people?person=${String(personId)}`;
}

/** The person `?person=` names, or null. */
export function personFromSearch(search: string): number | null {
  const value = new URLSearchParams(search).get("person");
  const id = value === null ? NaN : Number(value);
  return Number.isInteger(id) && id > 0 ? id : null;
}

/** Letters a typed name may be off by for "Did you mean" to offer a name. */
export const SNAP_DISTANCE = 2;

/** The existing name what's typed is probably a misspelling of: the nearest within
 * `SNAP_DISTANCE` letters (added, dropped, changed or two swapped), ignoring case
 * and accents, but not one it already is. Ties go to whoever has more faces, then
 * by name. `exceptId` leaves out the person being renamed. */
export function nearestName(
  people: readonly PersonSummary[],
  typed: string,
  exceptId: number | null = null,
): PersonSummary | null {
  const wanted = fold(typed.trim());
  if (wanted === "") return null;
  let best: { person: PersonSummary; distance: number } | null = null;
  for (const person of people) {
    if (person.id === exceptId) continue;
    const name = fold(person.name);
    if (name === wanted) return null; // it's already someone's name
    const distance = editDistance(wanted, name, SNAP_DISTANCE);
    if (distance > SNAP_DISTANCE) continue;
    if (
      best === null ||
      distance < best.distance ||
      (distance === best.distance &&
        (person.face_count > best.person.face_count ||
          (person.face_count === best.person.face_count &&
            person.name.localeCompare(best.person.name) < 0)))
    ) {
      best = { person, distance };
    }
  }
  return best?.person ?? null;
}

/** Optimal string alignment distance (Levenshtein with swaps of neighbours),
 * capped at `limit + 1`. Names are short, so the whole table is filled. */
export function editDistance(a: string, b: string, limit: number): number {
  if (Math.abs(a.length - b.length) > limit) return limit + 1;
  const rows: number[][] = [];
  for (let i = 0; i <= a.length; i++) {
    const row: number[] = [i];
    for (let j = 1; j <= b.length; j++) {
      if (i === 0) {
        row.push(j);
        continue;
      }
      const above = rows[i - 1] ?? [];
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      let d = Math.min((above[j] ?? 0) + 1, (row[j - 1] ?? 0) + 1, (above[j - 1] ?? 0) + cost);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        d = Math.min(d, (rows[i - 2]?.[j - 2] ?? 0) + 1);
      }
      row.push(d);
    }
    rows.push(row);
  }
  return Math.min(rows[a.length]?.[b.length] ?? limit + 1, limit + 1);
}

export type PersonColouring = Schemas["PersonColouring"];
export type AssignedFaces = Schemas["AssignedFaces"];

/** Who colours the map by person (`map-colours`). */
export function getColouring(fetchFn: typeof fetch = fetch): Promise<PersonColouring> {
  return getJson<PersonColouring>("/people/colouring", fetchFn);
}

/** Assign the person to the items' faces, from the lasso: each item's one face to
 * name, if it has exactly one. */
export function assignFaces(
  itemIds: number[],
  personId: number,
  fetchFn: typeof fetch = fetch,
): Promise<AssignedFaces> {
  return postJson<AssignedFaces>("/faces/assign", fetchFn, {
    item_ids: itemIds,
    person_id: personId,
  });
}

/** What a lasso assignment did, for people: "Assigned Ada to 3 items. 2 skipped:
 * no face to name (1), 2 faces to name, not one (1)." */
export function assignedSummary(name: string, result: AssignedFaces): string {
  const items = (n: number) => `${String(n)} ${n === 1 ? "item" : "items"}`;
  const parts = [`Assigned ${name} to ${items(result.assigned.length)}.`];
  if (result.skipped.length > 0) {
    const reasons = new Map<string, number>();
    for (const skip of result.skipped)
      reasons.set(skip.reason, (reasons.get(skip.reason) ?? 0) + 1);
    const why = [...reasons].map(([reason, n]) => `${reason} (${String(n)})`).join(", ");
    parts.push(`${String(result.skipped.length)} skipped: ${why}.`);
  }
  return parts.join(" ");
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
