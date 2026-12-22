/** A thin client for the backend's `/api` routes. */

import type { components } from "./api-types";

// Generated from the backend's OpenAPI schema by `scripts/api_types.sh`.
type Schemas = components["schemas"];
export type Health = Schemas["Health"];
export type Activity = Schemas["Activity"];
export type WorkerActivity = Schemas["WorkerActivity"];
export type StageActivity = Schemas["StageActivity"];
export type Stage = Schemas["Stage"];
export type WorkerStatus = Schemas["WorkerStatus"];
export type CurrentItem = Schemas["CurrentItem"];

/** An item's thumbnail: 64 px (the map's) or `THUMBNAIL_SIZE`. */
export function thumbnailUrl(itemId: number, size: number): string {
  return `/api/items/${String(itemId)}/thumbnail?size=${String(size)}`;
}

/** The Server-Sent Events stream of `Activity` (plan §7 "Live updates"). */
export const EVENTS_URL = "/api/events";

type Method = "GET" | "POST" | "PUT" | "DELETE";

export class ApiError extends Error {
  constructor(
    readonly method: Method,
    readonly path: string,
    readonly status: number,
  ) {
    super(`${method} ${path} failed with HTTP ${String(status)}`);
  }
}

async function request<T>(
  method: Method,
  path: string,
  fetchFn: typeof fetch,
  body?: unknown,
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const init: RequestInit = { method, headers };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const response = await fetchFn(`/api${path}`, init);
  if (!response.ok) throw new ApiError(method, path, response.status);
  return (await response.json()) as T;
}

export function getJson<T>(path: string, fetchFn: typeof fetch = fetch): Promise<T> {
  return request<T>("GET", path, fetchFn);
}

/** POST, with `body` as JSON if it's given. */
export function postJson<T>(
  path: string,
  fetchFn: typeof fetch = fetch,
  body?: unknown,
): Promise<T> {
  return request<T>("POST", path, fetchFn, body);
}

/** PUT `body` as JSON. */
export function putJson<T>(path: string, body: unknown, fetchFn: typeof fetch = fetch): Promise<T> {
  return request<T>("PUT", path, fetchFn, body);
}

export function deleteJson<T>(path: string, fetchFn: typeof fetch = fetch): Promise<T> {
  return request<T>("DELETE", path, fetchFn);
}

export function getHealth(fetchFn: typeof fetch = fetch): Promise<Health> {
  return getJson<Health>("/health", fetchFn);
}

export function getActivity(fetchFn: typeof fetch = fetch): Promise<Activity> {
  return getJson<Activity>("/activity", fetchFn);
}

/** Pause or resume the whole worker (`stage` null) or one stage. Answers with the
 * activity after the change. */
export function setPaused(
  paused: boolean,
  stage: Stage | null,
  fetchFn: typeof fetch = fetch,
): Promise<Activity> {
  const scope = stage === null ? "/worker" : `/worker/stages/${encodeURIComponent(stage)}`;
  return postJson<Activity>(`${scope}/${paused ? "pause" : "resume"}`, fetchFn);
}

/** Queue a walk of the library ("Scan now"), unless one is waiting or running.
 * Answers with the activity after it. */
export function scanNow(fetchFn: typeof fetch = fetch): Promise<Activity> {
  return postJson<Activity>("/scan", fetchFn);
}
