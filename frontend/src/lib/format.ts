/** Words and numbers for the status indicator and the Activity page (plan §7). */

import type { Activity, Stage, StageActivity, WorkerActivity } from "./api";
import type { Connection } from "./activity.svelte";

/** Where the formatting comes from. Tests fix both; the app uses the browser's. */
export interface Locale {
  locale?: string;
  timeZone?: string;
}

const STAGE_NAMES: Record<Stage, string> = {
  metadata_write: "Metadata writes",
  walk: "Library walk",
  scan: "Scan",
  metadata_read: "Metadata reads",
  frames: "Video frames",
  thumbnail: "Thumbnails",
  clip: "CLIP",
  quality: "Quality",
  faces: "Faces",
  face_clusters: "Face clustering",
  recognize: "Recognition",
  layout: "Layout re-fit",
  duplicates: "Duplicate grouping",
  purge: "Trash purge",
  atlases: "Atlases",
  llm_tag: "LLM tagging",
  noop: "Noop (dev)",
};

export function stageName(stage: Stage): string {
  return STAGE_NAMES[stage];
}

export function formatCount(n: number, { locale }: Locale = {}): string {
  return new Intl.NumberFormat(locale).format(n);
}

/** Done as a share of total, rounded down so it reads 100% only when all are done. */
export function formatPercent(done: number, total: number): string {
  if (total === 0) return "–";
  if (done >= total) return "100%";
  return `${(Math.floor((done * 1000) / total) / 10).toFixed(1)}%`;
}

/** For the progress bar's width: 0 to 1, and 0 when there's nothing to do. */
export function fraction(done: number, total: number): number {
  return total === 0 ? 0 : Math.min(done / total, 1);
}

export function doneOfTotal(stage: StageActivity, locale: Locale = {}): string {
  return `${formatCount(stage.done, locale)} / ${formatCount(stage.total, locale)}`;
}

/** The non-zero counts, e.g. "3 pending · 1 running · 2 parked". */
export function stageCounts(stage: StageActivity, locale: Locale = {}): string {
  const counts: [number, string][] = [
    [stage.pending, "pending"],
    [stage.running, "running"],
    [stage.errored, "errored"],
    [stage.parked, "parked"],
  ];
  return counts
    .filter(([n]) => n > 0)
    .map(([n, label]) => `${formatCount(n, locale)} ${label}`)
    .join(" · ");
}

function dayKey(at: Date, timeZone: string | undefined): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone, dateStyle: "short" }).format(at);
}

/** "23:00" if `at` is on the same local day as `now`, else "Sat 07:00". */
export function formatTime(at: Date, now: Date, { locale, timeZone }: Locale = {}): string {
  const sameDay = dayKey(at, timeZone) === dayKey(now, timeZone);
  return new Intl.DateTimeFormat(locale, {
    timeZone,
    weekday: sameDay ? undefined : "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(at);
}

const DAY_MS = 24 * 60 * 60 * 1000;

/** A time on the Activity page: "today 02:00", "Sat 02:00" within six days of
 * `now`, else "Nov 3 02:00" (in the browser's locale). */
export function formatWhen(at: Date, now: Date, { locale, timeZone }: Locale = {}): string {
  const time = new Intl.DateTimeFormat(locale, {
    timeZone,
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(at);
  if (dayKey(at, timeZone) === dayKey(now, timeZone)) return `today ${time}`;
  const near = Math.abs(at.getTime() - now.getTime()) < 6 * DAY_MS;
  const day = new Intl.DateTimeFormat(
    locale,
    near ? { timeZone, weekday: "short" } : { timeZone, day: "numeric", month: "short" },
  ).format(at);
  return `${day} ${time}`;
}

/** The walk's last and next runs, e.g. "Last run today 02:04 · Next Tue 02:00".
 * A run someone asked for says who. Null for stages with neither. */
export function stageRuns(stage: StageActivity, now: Date, locale: Locale = {}): string | null {
  const parts = [];
  if (stage.last_finished_at != null) {
    const by = stage.last_actor == null ? "" : `, by ${stage.last_actor}`;
    parts.push(`Last run ${formatWhen(new Date(stage.last_finished_at), now, locale)}${by}`);
  } else if (stage.next_scheduled_at != null) {
    parts.push("Never run");
  }
  if (stage.next_scheduled_at != null) {
    parts.push(`Next ${formatWhen(new Date(stage.next_scheduled_at), now, locale)}`);
  }
  return parts.length > 0 ? parts.join(" · ") : null;
}

/** Why a stage isn't running, while something it needs isn't answering: "Waiting:
 * Ollama at … can't be reached. Trying again at 14:05." Null when it isn't waiting. */
export function stageWaiting(stage: StageActivity, now: Date, locale: Locale = {}): string | null {
  if (stage.waiting == null) return null;
  const reason = stage.waiting.replace(/[.\s]+$/, "");
  const again =
    stage.waiting_until_at == null
      ? ""
      : ` Trying again at ${formatTime(new Date(stage.waiting_until_at), now, locale)}.`;
  return `Waiting: ${reason}.${again}`;
}

/** "350/min", "2.3/min", or "12/h" below one a minute. */
export function formatRate(perMin: number, { locale }: Locale = {}): string {
  const number = (n: number) =>
    new Intl.NumberFormat(
      locale,
      n < 10 ? { maximumSignificantDigits: 2 } : { maximumFractionDigits: 0 },
    ).format(n);
  return perMin >= 1 ? `${number(perMin)}/min` : `${number(perMin * 60)}/h`;
}

/** A length of time, roughly: "<1 min", "45 min", "3 h", "2.5 days". */
export function formatSpan(ms: number, { locale }: Locale = {}): string {
  const minutes = ms / 60_000;
  if (minutes < 1) return "<1 min";
  if (minutes < 90) return `${String(Math.round(minutes))} min`;
  const hours = minutes / 60;
  if (hours < 36) return `${String(Math.round(hours))} h`;
  const days = hours / 24;
  if (days <= 14) {
    return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(days)} days`;
  }
  // Long spans are estimates: weeks, then months, rounded, not "48.5 days".
  if (days <= 61) return `${String(Math.round(days / 7))} weeks`;
  const months = Math.round(days / 30.44);
  return `${String(months)} ${months === 1 ? "month" : "months"}`;
}

/** When a stage will be done, after the work queued ahead of it: "~3 h left"
 * without quiet hours; with them, "done ~today 23:40" in this working window, or
 * "~23 working windows, done ~Dec 5 04:00" across several. When a stage ahead has
 * no pace yet, the estimate is a minimum: "3 h+ left", "done after …". Null
 * without an estimate (no throughput yet, nothing left, or paused or stopped). */
export function formatEta(stage: EtaFields, now: Date, locale: Locale = {}): string | null {
  if (stage.eta_at == null) return null;
  const at = new Date(stage.eta_at);
  const minimum = stage.eta_is_minimum;
  if (stage.eta_windows == null) {
    const span = formatSpan(at.getTime() - now.getTime(), locale);
    if (minimum) return span.startsWith("<") ? "1 min+ left" : `${span}+ left`;
    return span.startsWith("<") ? `${span} left` : `~${span} left`;
  }
  const when = formatWhen(at, now, locale);
  const done = minimum ? `done after ${when}` : `done ~${when}`;
  if (stage.eta_windows <= 1) return done;
  const windows = `${formatCount(stage.eta_windows, locale)}${minimum ? "+" : ""}`;
  return `~${windows} working windows, ${done}`;
}

/** The estimate fields a stage and the whole library share. */
export type EtaFields = Pick<StageActivity, "eta_at" | "eta_windows" | "eta_is_minimum">;

/** When the worker will be through all the work queued now, every stage's: "All
 * queued work: ~5 h left", or with quiet hours "All queued work: ~23 working
 * windows, done ~Dec 5 04:00". Null without an estimate. */
export function libraryEta(
  eta: EtaFields | null | undefined,
  now: Date,
  locale: Locale = {},
): string | null {
  if (eta == null) return null;
  const text = formatEta(eta, now, locale);
  return text === null ? null : `All queued work: ${text}`;
}

/** A working stage's pace and estimate, e.g. "350/min · ~3 h left". Null for a
 * stage with neither. */
export function stageSpeed(stage: StageActivity, now: Date, locale: Locale = {}): string | null {
  const parts = [];
  if (stage.throughput_per_min != null) parts.push(formatRate(stage.throughput_per_min, locale));
  const eta = formatEta(stage, now, locale);
  if (eta !== null) parts.push(eta);
  return parts.length > 0 ? parts.join(" · ") : null;
}

/** Whether "Scan now" would add nothing: a walk is already waiting or running. */
export function walkQueued(stage: StageActivity): boolean {
  return stage.pending + stage.running + stage.errored > 0;
}

export type Tone = "ok" | "idle" | "alert";

export interface WorkerLabel {
  text: string;
  /** For the indicator's colour: working, holding back on purpose, or a problem. */
  tone: Tone;
}

/** What the header's status indicator says. */
export function workerLabel(
  worker: WorkerActivity | null,
  connection: Connection,
  now: Date,
  locale: Locale = {},
): WorkerLabel {
  if (connection === "lost") return { text: "Offline", tone: "alert" };
  if (worker === null) return { text: "Connecting…", tone: "idle" };
  switch (worker.status) {
    case "running":
      return { text: "Running", tone: "ok" };
    case "paused":
      return { text: "Paused", tone: "idle" };
    case "quiet":
      return worker.quiet_until_at === null
        ? { text: "Quiet hours", tone: "idle" }
        : {
            text: `Quiet until ${formatTime(new Date(worker.quiet_until_at), now, locale)}`,
            tone: "idle",
          };
    case "stopped":
      return { text: "Stopped", tone: "alert" };
  }
}

export interface WorkerHold {
  /** One line under the Activity heading, giving the reason. */
  notice: string;
  /** For every working stage's progress bar, matching the status indicator. */
  tone: Exclude<Tone, "ok">;
}

/** Why no stage can run, or null while the worker is running. A stage's own
 * pause is separate, and shown on its card. */
export function workerHold(
  worker: WorkerActivity,
  now: Date,
  locale: Locale = {},
): WorkerHold | null {
  switch (worker.status) {
    case "running":
      return null;
    case "paused":
      return { notice: "Everything is paused.", tone: "idle" };
    case "quiet":
      return worker.quiet_until_at === null
        ? { notice: "Quiet hours: nothing runs until they end.", tone: "idle" }
        : {
            notice: `Quiet hours: nothing runs until ${formatTime(new Date(worker.quiet_until_at), now, locale)}.`,
            tone: "idle",
          };
    case "stopped":
      return { notice: "The worker isn't running, so nothing is being processed.", tone: "alert" };
  }
}

/** The progress bar's colour: the worker's hold if there is one, else amber for
 * the stage's own pause. */
export function barTone(stage: StageActivity, hold: WorkerHold | null): Tone {
  return hold?.tone ?? (stage.paused ? "idle" : "ok");
}

export interface StageGroups {
  /** Stages with work: running first, then queued, then paused. */
  working: StageActivity[];
  /** Stages with nothing queued, running or waiting to retry. */
  idle: StageActivity[];
}

function workRank(stage: StageActivity): number {
  if (stage.running > 0) return 0;
  return stage.paused ? 2 : 1;
}

/** Splits the stages for the Activity page. Each group keeps priority order
 * within a rank. */
export function groupStages(stages: StageActivity[]): StageGroups {
  const working = stages.filter((s) => s.pending + s.running + s.errored > 0);
  return {
    working: working.toSorted((a, b) => workRank(a) - workRank(b)),
    idle: stages.filter((s) => !working.includes(s)),
  };
}

type Coverage = NonNullable<Activity["coverage"]>;

/** A share of the library, for people: "100%", "64%", "<1%", or "not started". */
function share(done: number, total: number): string {
  if (done === 0) return "not started";
  if (done >= total) return "100%";
  const percent = Math.floor((done / total) * 100);
  return percent < 1 ? "<1%" : `${String(percent)}%`;
}

/** What can be done yet (plan §7): "Map & search: 100% · Faces detected: 64% ·
 * Tagged: 8% · Duplicates reviewed: 12 of 140 groups". Null before anything is in
 * the library. A share rounds down, so 100% means all of it. */
export function coverageLine(
  coverage: Coverage | null | undefined,
  locale: Locale = {},
): string | null {
  if (coverage == null || coverage.active_items === 0) return null;
  const total = coverage.active_items;
  const groups =
    coverage.duplicate_groups === 0
      ? "none found yet"
      : `${formatCount(coverage.duplicate_groups_reviewed, locale)} of ${formatCount(coverage.duplicate_groups, locale)} groups`;
  return [
    `Map & search: ${share(coverage.embedded, total)}`,
    `Faces detected: ${share(coverage.faces, total)}`,
    `Tagged: ${share(coverage.tagged, total)}`,
    `Duplicates reviewed: ${groups}`,
  ].join(" · ");
}
