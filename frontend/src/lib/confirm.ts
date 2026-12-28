/** The confirmation queue (plan §6.9 step 4): borderline faces, one at a time, as "Is
 * this NAME?", leased to this tab's reviewer token, answered yes or no and undone. */

import { getJson, postJson } from "./api";
import type { components } from "./api-types";

type Schemas = components["schemas"];
export type ConfirmNext = Schemas["ConfirmNext"];
export type ConfirmItem = Schemas["ConfirmItem"];
export type ConfirmAnswer = Schemas["ConfirmAnswer"];
export type ConfirmAnswered = Schemas["ConfirmAnswered"];

export function getConfirmCount(fetchFn: typeof fetch = fetch): Promise<number> {
  return getJson<{ count: number }>("/faces/confirm/count", fetchFn).then((body) => body.count);
}

/** The face for this reviewer, now held for them: the one they hold already, or the
 * most alike nobody else holds. */
export function getNextFace(reviewer: string, fetchFn: typeof fetch = fetch): Promise<ConfirmNext> {
  return getJson<ConfirmNext>(
    `/faces/confirm/next?reviewer=${encodeURIComponent(reviewer)}`,
    fetchFn,
  );
}

/** Answer; resolves to the answer's id, for Undo. */
export async function answerFace(
  faceId: number,
  reviewer: string,
  answer: ConfirmAnswer,
  fetchFn: typeof fetch = fetch,
): Promise<number> {
  const body = await postJson<{ confirmation_id: number }>(
    `/faces/confirm/${String(faceId)}/answer`,
    fetchFn,
    { reviewer, answer },
  );
  return body.confirmation_id;
}

/** "No, it's…" (#233): not the person asked about, but `name`, who's given the
 * face (existing, ignoring case, or new). Resolves to the answer's id, for Undo,
 * and who the face went to. */
export function answerSomeoneElse(
  faceId: number,
  reviewer: string,
  name: string,
  fetchFn: typeof fetch = fetch,
): Promise<ConfirmAnswered> {
  return postJson<ConfirmAnswered>(`/faces/confirm/${String(faceId)}/answer`, fetchFn, {
    reviewer,
    answer: "no",
    name,
  });
}

/** Take back an answer: its face waits to be confirmed again. */
export function undoAnswer(
  confirmationId: number,
  fetchFn: typeof fetch = fetch,
): Promise<{ face_id: number }> {
  return postJson<{ face_id: number }>(
    `/faces/confirm/answers/${String(confirmationId)}/undo`,
    fetchFn,
  );
}

/** Let another reviewer have the face, and wait until it's let go: before an Undo
 * asks for the next face, since a reviewer is given back the face it holds. */
export async function releaseFace(
  faceId: number,
  reviewer: string,
  fetchFn: typeof fetch = fetch,
): Promise<void> {
  const response = await fetchFn(`/api/faces/confirm/${String(faceId)}/release`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reviewer }),
  });
  if (!response.ok) throw new Error(`Releasing face ${String(faceId)} failed`);
}

/** Let the face go as the page goes away. A beacon, so it's sent even then. */
export function releaseFaceBeacon(
  faceId: number,
  reviewer: string,
  beacon: (url: string, data: Blob) => boolean = (url, data) => navigator.sendBeacon(url, data),
): void {
  const body = new Blob([JSON.stringify({ reviewer })], { type: "application/json" });
  beacon(`/api/faces/confirm/${String(faceId)}/release`, body);
}

/** The key that answers on a desktop, or null: y, n, o for "No, it's…", and u for
 * Undo. Ignored while typing or with a modifier. */
export interface KeyEvent {
  key: string;
  metaKey: boolean;
  ctrlKey: boolean;
  altKey: boolean;
  target: { tagName?: string } | null;
}

/** Whether a key is for a shortcut: not while typing in a field, nor with a
 * modifier. */
export function isShortcut(event: KeyEvent): boolean {
  if (event.metaKey || event.ctrlKey || event.altKey) return false;
  const tag = event.target?.tagName ?? "";
  return tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT";
}

export function shortcut(event: KeyEvent): "yes" | "no" | "other" | "undo" | null {
  if (!isShortcut(event)) return null;
  switch (event.key.toLowerCase()) {
    case "y":
      return "yes";
    case "n":
      return "no";
    case "o":
      return "other";
    case "u":
      return "undo";
    default:
      return null;
  }
}

/** "3 faces to confirm", "1 face to confirm". */
export function toConfirm(count: number): string {
  return `${String(count)} ${count === 1 ? "face" : "faces"} to confirm`;
}
