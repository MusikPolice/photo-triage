/** The tags the model added (plan §6.6): listing them, removing one from every item
 * the model gave it to, and undoing that. */

import { getJson, postJson } from "./api";
import type { components } from "./api-types";

export type ModelTag = components["schemas"]["ModelTag"];
export type ModelTags = components["schemas"]["ModelTags"];
export type TagRemoved = components["schemas"]["TagRemoved"];
export type RemovalUndone = components["schemas"]["RemovalUndone"];

export function getModelTags(query = "", fetchFn: typeof fetch = fetch): Promise<ModelTags> {
  const q = query.trim();
  return getJson<ModelTags>(q ? `/model-tags?q=${encodeURIComponent(q)}` : "/model-tags", fetchFn);
}

export function removeModelTag(tag: string, fetchFn: typeof fetch = fetch): Promise<TagRemoved> {
  return postJson<TagRemoved>("/model-tags/remove", fetchFn, { tag });
}

export function undoRemoval(
  removalId: number,
  fetchFn: typeof fetch = fetch,
): Promise<RemovalUndone> {
  return postJson<RemovalUndone>(`/model-tags/removals/${String(removalId)}/undo`, fetchFn);
}

function items(count: number): string {
  return `${String(count)} ${count === 1 ? "item" : "items"}`;
}

/** What a removal did, for people: "Removed "beach" from 12 items. 2 keep it: the
 * file or a person has it too." */
export function removedSummary(tag: string, result: TagRemoved): string {
  const kept =
    result.kept > 0 ? ` ${items(result.kept)} keep it: the file or a person has it too.` : "";
  return `Removed “${tag}” from ${items(result.removed)}.${kept}`;
}

/** What an undo did: "“beach” is back on 12 items." */
export function undoneSummary(tag: string, result: RemovalUndone): string {
  return `“${tag}” is back on ${items(result.restored)}.`;
}
