/** Reviewing flagged items (plan §6.8 "Review UI"): the next one, leased to this
 * page, the decision on it, and undoing the last decision. */

import { deleteJson, getJson, postJson, putJson } from "./api";
import type { components } from "./api-types";
import type { Locale } from "./format";

export type QualityNext = components["schemas"]["QualityNext"];
export type QueuedItem = components["schemas"]["QueuedItem"];
export type QualityDecided = components["schemas"]["QualityDecided"];
export type QualityUndone = components["schemas"]["QualityUndone"];
export type QualityAction = components["schemas"]["QualityAction"];
export type ItemQuality = components["schemas"]["ItemQuality"];

export function getNextItem(reviewer: string, fetchFn: typeof fetch = fetch): Promise<QualityNext> {
  return postJson<QualityNext>("/quality/next", fetchFn, { reviewer });
}

export function decideItem(
  itemId: number,
  reviewer: string,
  action: QualityAction,
  fetchFn: typeof fetch = fetch,
): Promise<QualityDecided> {
  return postJson<QualityDecided>(`/quality/${String(itemId)}/decide`, fetchFn, {
    reviewer,
    action,
  });
}

export function undoReview(
  reviewId: number,
  fetchFn: typeof fetch = fetch,
): Promise<QualityUndone> {
  return postJson<QualityUndone>(`/quality/reviews/${String(reviewId)}/undo`, fetchFn);
}

/** Let another reviewer have the item, and wait until it's let go: before an Undo
 * asks for the next item, since a reviewer is given back the item it holds. */
export async function releaseItem(
  itemId: number,
  reviewer: string,
  fetchFn: typeof fetch = fetch,
): Promise<void> {
  const response = await fetchFn(`/api/quality/${String(itemId)}/release`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reviewer }),
  });
  if (!response.ok) throw new Error(`Releasing item ${String(itemId)} failed`);
}

/** Let the item go as the page goes away. A beacon, so it's sent even then. */
export function releaseItemBeacon(
  itemId: number,
  reviewer: string,
  beacon: (url: string, data: Blob) => boolean = (url, data) => navigator.sendBeacon(url, data),
): void {
  const body = new Blob([JSON.stringify({ reviewer })], { type: "application/json" });
  beacon(`/api/quality/${String(itemId)}/release`, body);
}

/** "12 left to review", "1 left to review". */
export function remainingSummary(remaining: number, { locale }: Locale = {}): string {
  return `${new Intl.NumberFormat(locale).format(remaining)} left to review`;
}

/** A reason as a label: "Likely screenshot". */
export function reasonLabel(reason: string): string {
  return reason.charAt(0).toUpperCase() + reason.slice(1);
}

/** Each reason as a label: "Blurry", "Likely screenshot". */
export function reasonLabels(quality: ItemQuality): string[] {
  return quality.reasons.map(reasonLabel);
}

/** A score as a percentage: "31%". */
function percent(score: number, locale: string | undefined): string {
  return new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 0 }).format(
    score,
  );
}

/** The scores behind the flag, as name and value, each 0–100% with 100% the best but
 * the junk score, a likelihood: "Quality 31%", "Blur 12%", "Screenshot 87%". Empty
 * until the item is scored. */
export function scoreFacts(quality: ItemQuality, { locale }: Locale = {}): [string, string][] {
  const facts: [string, string][] = [];
  if (quality.composite !== null) facts.push(["Quality", percent(quality.composite, locale)]);
  const s = quality.signals;
  if (s === null) return facts;
  facts.push(["Sharpness", percent(s.blur, locale)]);
  facts.push(["Exposure", percent(s.exposure, locale)]);
  facts.push(["Resolution", percent(s.resolution, locale)]);
  if (s.aesthetic !== null) facts.push(["Aesthetic", percent(s.aesthetic, locale)]);
  if (s.junk_label !== null && s.junk_score !== null) {
    const label = s.junk_label.charAt(0).toUpperCase() + s.junk_label.slice(1);
    facts.push([`${label} likelihood`, percent(s.junk_score, locale)]);
  }
  return facts;
}

/** The keyboard shortcuts, on a desktop: K to keep, D or Delete to delete, U or
 * Ctrl/⌘+Z to undo. Null for any other key, or when typing in a field. */
export function shortcut(event: {
  key: string;
  ctrlKey: boolean;
  metaKey: boolean;
  altKey: boolean;
  target: EventTarget | null;
}): "keep" | "delete" | "undo" | null {
  const target = event.target as { tagName?: unknown; isContentEditable?: unknown } | null;
  const tag = typeof target?.tagName === "string" ? target.tagName.toUpperCase() : "";
  if (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    target?.isContentEditable === true
  ) {
    return null;
  }
  if (event.altKey) return null;
  const key = event.key.toLowerCase();
  if (event.ctrlKey || event.metaKey) return key === "z" ? "undo" : null;
  if (key === "k") return "keep";
  if (key === "d" || key === "delete") return "delete";
  if (key === "u") return "undo";
  return null;
}

export type Tuning = components["schemas"]["Tuning"];
export type QualitySettingsView = components["schemas"]["QualitySettingsView"];
export type QualityPreview = components["schemas"]["QualityPreview"];

/** The signals the composite weighs, in the order the panel shows them. */
export const SIGNALS = ["blur", "exposure", "resolution", "aesthetic"] as const;
export type Signal = (typeof SIGNALS)[number];

/** Each weight's label in the Tune panel. */
export const SIGNAL_LABELS: Record<Signal, string> = {
  blur: "Sharpness",
  exposure: "Exposure",
  resolution: "Resolution",
  aesthetic: "Aesthetic",
};

export function getQualitySettings(fetchFn: typeof fetch = fetch): Promise<QualitySettingsView> {
  return getJson<QualitySettingsView>("/quality/settings", fetchFn);
}

export function saveQualitySettings(
  tuning: Tuning,
  fetchFn: typeof fetch = fetch,
): Promise<QualitySettingsView> {
  return putJson<QualitySettingsView>("/quality/settings", tuning, fetchFn);
}

export function resetQualitySettings(fetchFn: typeof fetch = fetch): Promise<QualitySettingsView> {
  return deleteJson<QualitySettingsView>("/quality/settings", fetchFn);
}

/** How many items candidate values would flag, by reason, before they're saved. */
export function getPreview(tuning: Tuning, fetchFn: typeof fetch = fetch): Promise<QualityPreview> {
  const params = new URLSearchParams();
  for (const signal of SIGNALS) params.set(signal, String(tuning.weights[signal]));
  params.set("quality_threshold", String(tuning.quality_threshold));
  params.set("junk_threshold", String(tuning.junk_threshold));
  return getJson<QualityPreview>(`/quality/preview?${params.toString()}`, fetchFn);
}

/** Why candidate values can't be used, or null if they can: an item with no
 * aesthetic score is scored on the other signals, so one of them must count. */
export function tuningProblem(tuning: Tuning): string | null {
  const { blur, exposure, resolution } = tuning.weights;
  return blur > 0 || exposure > 0 || resolution > 0
    ? null
    : "Sharpness, exposure or resolution needs a weight above 0.";
}

export function sameTuning(a: Tuning, b: Tuning): boolean {
  return (
    SIGNALS.every((s) => a.weights[s] === b.weights[s]) &&
    a.quality_threshold === b.quality_threshold &&
    a.junk_threshold === b.junk_threshold
  );
}

/** "142 would be flagged", "1 would be flagged". */
export function previewSummary(flagged: number, { locale }: Locale = {}): string {
  return `${new Intl.NumberFormat(locale).format(flagged)} would be flagged`;
}

/** A 0–1 value as the panel shows it: "0.35". */
export function formatSetting(value: number): string {
  return value.toFixed(2);
}
