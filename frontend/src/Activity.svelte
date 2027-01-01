<script lang="ts">
  import Machines from "./Machines.svelte";
  import StageButtons from "./StageButtons.svelte";
  import type { ActivityFeed } from "./lib/activity.svelte";
  import { thumbnailUrl, type Stage, type StageActivity } from "./lib/api";
  import { ROUTE_HREF } from "./lib/route";
  import {
    barTone,
    coverageLine,
    doneOfTotal,
    formatCount,
    formatPercent,
    fraction,
    groupStages,
    libraryEta,
    stageCounts,
    stageName,
    stageRuns,
    stageSpeed,
    stageWaiting,
    workerHold,
  } from "./lib/format";

  let { feed }: { feed: ActivityFeed } = $props();

  const activity = $derived(feed.activity);
  const groups = $derived(groupStages(activity?.stages ?? []));
  /** For "today" and weekdays in the times shown; a minute out is close enough. */
  let now = $state(new Date());
  $effect(() => {
    const timer = setInterval(() => (now = new Date()), 60_000);
    return () => {
      clearInterval(timer);
    };
  });
  const hold = $derived(activity === null ? null : workerHold(activity.worker, now));

  /** What an idle stage has to show: its done and parked counts. */
  function idleSummary(stage: StageActivity): string {
    const parts = [];
    if (stage.done > 0) parts.push(`${formatCount(stage.done)} done`);
    if (stage.parked > 0) parts.push(`${formatCount(stage.parked)} parked`);
    return parts.length > 0 ? parts.join(" · ") : "Nothing yet";
  }

  /** The pause, resume or scan in flight: "all", a stage, "scan", or null. */
  let busy = $state<Stage | "all" | "scan" | null>(null);
  let failure = $state<string | null>(null);

  async function toggle(paused: boolean, stage: Stage | null): Promise<void> {
    busy = stage ?? "all";
    failure = null;
    try {
      await feed.setPaused(paused, stage);
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      busy = null;
    }
  }

  async function scan(): Promise<void> {
    busy = "scan";
    failure = null;
    try {
      await feed.scanNow();
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      busy = null;
    }
  }
</script>

<!-- The worker's status is in the header's status indicator. This page says only
     when it holds every stage up. -->
<div class="title">
  <h1>Activity</h1>
  {#if activity !== null}
    <button
      type="button"
      disabled={busy !== null}
      onclick={() => toggle(!activity.worker.paused, null)}
    >
      {activity.worker.paused ? "Resume all" : "Pause all"}
    </button>
  {/if}
</div>

{#if activity === null}
  <p class="muted">
    {feed.connection === "lost" ? "Can't reach the API. Retrying…" : "Loading…"}
  </p>
{:else}
  {#if hold !== null}
    <p class="notice tone-{hold.tone}" role="status">{hold.notice}</p>
  {/if}
  {#if failure !== null}
    <p class="failure" role="alert">{failure}</p>
  {/if}

  {@const coverage = coverageLine(activity.coverage)}
  {#if coverage !== null}<p class="coverage">{coverage}</p>{/if}

  <h2>Working</h2>
  {@const library = libraryEta(activity.library_eta, now)}
  {#if library !== null}
    <p class="library">
      {library}{#if activity.library_eta?.eta_is_minimum}<span class="muted">
          · some stages have no pace yet</span
        >{/if}
    </p>
  {/if}
  {#if groups.working.length === 0}
    <p class="muted">Nothing queued.</p>
  {:else}
    <ul class="stages">
      {#each groups.working as stage (stage.stage)}
        {@const counts = stageCounts(stage)}
        {@const runs = stageRuns(stage, now)}
        {@const speed = stageSpeed(stage, now)}
        {@const waiting = stageWaiting(stage, now)}
        <li>
          <div class="head">
            <div class="label">
              <span class="name">{stageName(stage.stage)}</span>
              {#if stage.kind === "batch"}<span class="tag">batch</span>{/if}
              {#if stage.paused}<span class="tag">paused</span>{/if}
              {#if stage.waiting != null}<span class="tag">waiting</span>{/if}
            </div>
            <StageButtons
              {stage}
              disabled={busy !== null}
              onToggle={() => toggle(!stage.paused, stage.stage)}
              onScan={scan}
            />
          </div>
          <div
            class="bar tone-{barTone(stage, hold)}"
            role="progressbar"
            aria-label={stageName(stage.stage)}
            aria-valuemin={0}
            aria-valuemax={stage.total}
            aria-valuenow={stage.done}
          >
            <div style:width="{fraction(stage.done, stage.total) * 100}%"></div>
          </div>
          <div class="numbers">
            <span>{doneOfTotal(stage)} · {formatPercent(stage.done, stage.total)}</span>
            <span class="muted">{counts}</span>
          </div>
          {#if waiting !== null}<p class="runs waiting">{waiting}</p>{/if}
          {#if speed !== null}<p class="runs muted">{speed}</p>{/if}
          {#if stage.current}
            <div class="current">
              {#if stage.current.has_thumbnail}
                <img src={thumbnailUrl(stage.current.id, 64)} alt="" width="40" height="40" />
              {/if}
              <span class="path" title={stage.current.path}>{stage.current.path}</span>
            </div>
          {/if}
          {#if runs !== null}<p class="runs muted">{runs}</p>{/if}
          {#if stage.stage === "metadata_write"}
            <p class="runs"><a href={ROUTE_HREF.writes}>Write log</a></p>
          {/if}
          {#if stage.stage === "llm_tag"}
            <p class="runs"><a href={ROUTE_HREF.tags}>Tags from the model</a></p>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}

  {#if groups.idle.length > 0}
    <h2>Idle</h2>
    <ul class="stages idle">
      {#each groups.idle as stage (stage.stage)}
        {@const runs = stageRuns(stage, now)}
        <li>
          <div class="head">
            <div class="label">
              <span class="name">{stageName(stage.stage)}</span>
              {#if stage.kind === "batch"}<span class="tag">batch</span>{/if}
              {#if stage.paused}<span class="tag">paused</span>{/if}
              <span class="muted summary">{idleSummary(stage)}</span>
            </div>
            <StageButtons
              {stage}
              disabled={busy !== null}
              onToggle={() => toggle(!stage.paused, stage.stage)}
              onScan={scan}
            />
          </div>
          {#if runs !== null}<p class="runs muted">{runs}</p>{/if}
          {#if stage.stage === "metadata_write"}
            <p class="runs"><a href={ROUTE_HREF.writes}>Write log</a></p>
          {/if}
          {#if stage.stage === "llm_tag"}
            <p class="runs"><a href={ROUTE_HREF.tags}>Tags from the model</a></p>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}

  <Machines />
{/if}

<style>
  .title {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem 1rem;
    margin-bottom: 1rem;
  }

  h1 {
    margin: 0;
    font-size: 1.5rem;
  }

  .muted {
    color: var(--muted);
  }

  .failure {
    color: var(--alert);
  }

  .library {
    margin: 0 0 0.75rem;
    font-size: 0.875rem;
  }

  h2 {
    margin: 1.25rem 0 0.5rem;
    font-size: 0.875rem;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }

  /* Columns of stages on a wide window (#250). */
  .stages {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(100%, 36rem), 1fr));
    gap: 0.75rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  li {
    padding: 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
  }

  /* The button keeps the top right; the label wraps in the space to its left. */
  .head {
    display: flex;
    align-items: baseline;
    gap: 0.5rem;
  }

  .label {
    display: flex;
    flex: 1;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.25rem 0.5rem;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .idle {
    gap: 0.375rem;
  }

  .idle li {
    padding: 0.375rem 0.75rem;
    opacity: 0.6;
  }

  .idle li:hover,
  .idle li:focus-within {
    opacity: 1;
  }

  .summary {
    font-size: 0.875rem;
  }

  .name {
    font-weight: 600;
  }

  .waiting {
    overflow-wrap: anywhere;
  }

  .coverage {
    margin: 0 0 0.75rem;
    font-size: 0.875rem;
  }

  .tag {
    padding: 0 0.4rem;
    border: 1px solid var(--border);
    border-radius: 0.25rem;
    color: var(--muted);
    font-size: 0.75rem;
  }

  /* The item being worked on: its thumbnail, cropped square, and its path, which
     wraps anywhere rather than widening the card on a phone. */
  .current {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    margin-top: 0.5rem;
    font-size: 0.875rem;
  }

  .current img {
    flex-shrink: 0;
    object-fit: cover;
    border-radius: 0.25rem;
    background: var(--border);
  }

  .path {
    min-width: 0;
    overflow-wrap: anywhere;
    font-family: ui-monospace, monospace;
    font-size: 0.8125rem;
  }

  .runs {
    margin: 0.25rem 0 0;
    font-size: 0.875rem;
  }

  .bar {
    height: 0.5rem;
    margin: 0.5rem 0;
    overflow: hidden;
    border-radius: 0.25rem;
    background: var(--border);
  }

  .bar div {
    height: 100%;
    background: var(--tone);
  }

  .tone-ok {
    --tone: var(--ok);
  }

  .tone-idle {
    --tone: var(--idle);
  }

  .tone-alert {
    --tone: var(--alert);
  }

  /* A bar of the tone's colour down the left, so the line reads as a notice. */
  .notice {
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border-left: 0.25rem solid var(--tone);
    border-radius: 0.25rem;
    background: var(--header-bg);
  }

  .numbers {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 0 1rem;
    font-size: 0.875rem;
  }

  button {
    padding: 0.3rem 0.8rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    color: inherit;
    font: inherit;
    font-size: 0.875rem;
    cursor: pointer;
  }

  button:disabled {
    cursor: wait;
    opacity: 0.6;
  }
</style>
