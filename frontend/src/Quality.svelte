<script lang="ts">
  /* Quality review (plan §6.8): one flagged item at a time, worst first, held for
   * this tab while it's open. Keep says the flag was wrong; Delete moves the item to
   * the trash. The last decision can be undone, which brings the item back. */
  import Tune from "./Tune.svelte";
  import { reviewerToken } from "./lib/duplicates";
  import { fileName, formatTakenAt } from "./lib/item";
  import {
    decideItem,
    getNextItem,
    reasonLabels,
    releaseItem,
    releaseItemBeacon,
    remainingSummary,
    scoreFacts,
    shortcut,
    undoReview,
    type QualityAction,
    type QualityNext,
  } from "./lib/quality";

  const reviewer = reviewerToken(safeSessionStorage());

  function safeSessionStorage(): Storage | null {
    try {
      return sessionStorage;
    } catch {
      return null;
    }
  }

  let next = $state.raw<QualityNext | null>(null);
  let failure = $state<string | null>(null);
  let busy = $state(false);
  let message = $state<string | null>(null);
  /** The last decision, while it can be undone. */
  let last = $state.raw<{ reviewId: number; name: string } | null>(null);
  let mediaFailed = $state(false);

  const item = $derived(next?.item ?? null);
  const reasons = $derived(item === null ? [] : reasonLabels(item.quality));
  const scores = $derived(item === null ? [] : scoreFacts(item.quality));

  async function load(): Promise<void> {
    failure = null;
    try {
      next = await getNextItem(reviewer);
      mediaFailed = false;
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    }
  }

  $effect(() => {
    void load();
  });

  // Let the item go when the page is left, in the app or by closing the tab.
  $effect(() => {
    const id = item?.id;
    if (id === undefined) return;
    const release = () => {
      releaseItemBeacon(id, reviewer);
    };
    window.addEventListener("pagehide", release);
    return () => {
      window.removeEventListener("pagehide", release);
      // Not after a decision or an undo: the page has let it go already.
      if (id !== letGo) release();
    };
  });
  /** The item last decided or released here, which needs no release. Not state:
   * the effect reads it only as it ends. */
  let letGo: number | null = null;

  async function decide(action: QualityAction): Promise<void> {
    if (item === null || busy) return;
    busy = true;
    message = null;
    const name = fileName(item.path);
    try {
      const result = await decideItem(item.id, reviewer, action);
      letGo = item.id;
      if (result.review_id === null) {
        last = null;
        message = `Couldn't move ${name} to the trash: ${result.skipped[0]?.reason ?? "unknown"}`;
      } else {
        last = { reviewId: result.review_id, name };
        message = action === "keep" ? `Kept ${name}.` : `Moved ${name} to the trash.`;
      }
      await load();
    } catch (error) {
      message = `Couldn't do that: ${error instanceof Error ? error.message : String(error)}`;
    } finally {
      busy = false;
    }
  }

  async function undo(): Promise<void> {
    if (last === null || busy) return;
    busy = true;
    const { reviewId, name } = last;
    try {
      const result = await undoReview(reviewId);
      last = null;
      if (result.skipped.length > 0) {
        message = `Couldn't restore ${name}: ${result.skipped[0]?.reason ?? "unknown"}`;
        return;
      }
      message = `Brought back ${name}.`;
      // A reviewer is given back the item it holds, so let it go first: the item
      // brought back is the worse, and comes next.
      if (item !== null) {
        letGo = item.id;
        await releaseItem(item.id, reviewer);
      }
      await load();
    } catch (error) {
      message = `Couldn't undo that: ${error instanceof Error ? error.message : String(error)}`;
    } finally {
      busy = false;
    }
  }

  function onKeydown(event: KeyboardEvent): void {
    const action = shortcut(event);
    if (action === null) return;
    event.preventDefault();
    if (action === "undo") void undo();
    else void decide(action);
  }
</script>

<svelte:window onkeydown={onKeydown} />

<div class="title">
  <h1>Quality</h1>
  {#if next !== null && next.remaining > 0}
    <span class="muted">{remainingSummary(next.remaining)}</span>
  {/if}
</div>

<details class="tune">
  <summary>Tune</summary>
  <Tune onChanged={() => void load()} />
</details>

{#if message !== null}
  <div class="message" role="status">
    <span>{message}</span>
    {#if last !== null}
      <button type="button" class="undo" disabled={busy} onclick={undo}>Undo</button>
    {/if}
  </div>
{/if}

{#if failure !== null}
  <p class="failure">The review queue couldn't be loaded: {failure}</p>
{:else if next === null}
  <p class="muted">Loading…</p>
{:else if item === null}
  {#if next.remaining > 0}
    <p class="muted">The items left are open in another window.</p>
  {:else}
    <p class="empty">Nothing to review</p>
    <p class="muted">Flagged photos and videos appear here as the library is scored.</p>
  {/if}
{:else}
  {@const name = fileName(item.path)}
  <article class="item" aria-label={name}>
    <div class="media">
      {#if mediaFailed}
        <p class="note">This {item.media_type} can't be shown.</p>
      {:else if item.media_type === "video"}
        <!-- Home videos come with no captions to show. -->
        <!-- svelte-ignore a11y_media_has_caption -->
        <video
          src={item.view_url}
          poster={item.thumbnail_url}
          controls
          playsinline
          preload="metadata"
          onerror={() => {
            mediaFailed = true;
          }}
        ></video>
      {:else}
        <img
          src={item.view_url}
          alt={name}
          onerror={() => {
            mediaFailed = true;
          }}
        />
      {/if}
    </div>

    <ul class="reasons" aria-label="Why it's flagged">
      {#each reasons as reason (reason)}
        <li>{reason}</li>
      {/each}
    </ul>

    <div class="actions">
      <button type="button" class="keep" disabled={busy} onclick={() => decide("keep")}>
        Keep
      </button>
      <button type="button" class="delete" disabled={busy} onclick={() => decide("delete")}>
        Delete
      </button>
    </div>
    <p class="keys muted">K keeps, D deletes, U undoes.</p>

    <p class="path">{item.path}</p>
    <p class="muted facts">
      {item.taken_at_local === null ? "No date" : formatTakenAt(item.taken_at_local)}
    </p>
    {#if scores.length > 0}
      <dl class="scores" aria-label="Scores">
        {#each scores as [label, value] (label)}
          <div>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        {/each}
      </dl>
    {/if}
  </article>
{/if}

<style>
  .title {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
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

  .tune {
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
  }

  .tune summary {
    font-size: 0.875rem;
    font-weight: 600;
    cursor: pointer;
  }

  .tune[open] summary {
    margin-bottom: 0.75rem;
  }

  .empty {
    margin: 0 0 0.25rem;
    font-size: 1.125rem;
    font-weight: 600;
  }

  .message {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    font-size: 0.875rem;
    overflow-wrap: anywhere;
  }

  .item {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  .media {
    display: flex;
    align-items: center;
    justify-content: center;
    height: min(60vh, 36rem);
    overflow: hidden;
    border-radius: 0.5rem;
    background: #0b0c0d;
  }

  .media img,
  .media video {
    max-width: 100%;
    max-height: 100%;
    object-fit: contain;
  }

  .note {
    color: #c9ccd1;
  }

  .reasons {
    display: flex;
    flex-wrap: wrap;
    gap: 0.375rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .reasons li {
    padding: 0.15rem 0.6rem;
    border: 1px solid var(--idle);
    border-radius: 999px;
    font-size: 0.875rem;
    font-weight: 600;
  }

  /* Thumb-sized on a phone, but not a pair of 900 px bars on a wide window (#250). */
  .actions {
    display: flex;
    gap: 0.75rem;
    max-width: 40rem;
  }

  button {
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    color: inherit;
    font: inherit;
    cursor: pointer;
  }

  button:disabled {
    cursor: default;
    opacity: 0.5;
  }

  /* Big enough for a thumb. */
  .actions button {
    flex: 1 1 0;
    min-height: 3.25rem;
    font-size: 1.0625rem;
    font-weight: 600;
  }

  .actions .keep {
    color: #ffffff;
    background: var(--ok);
    border-color: var(--ok);
  }

  .actions .delete {
    color: #ffffff;
    background: var(--alert);
    border-color: var(--alert);
  }

  .undo {
    flex: none;
    padding: 0.3rem 0.8rem;
    font-size: 0.875rem;
    font-weight: 600;
  }

  .keys {
    margin: -0.25rem 0 0;
    font-size: 0.8125rem;
  }

  .item > p {
    margin: 0;
    font-size: 0.875rem;
  }

  .path {
    overflow-wrap: anywhere;
  }

  .scores {
    display: flex;
    flex-wrap: wrap;
    gap: 0.25rem 1.25rem;
    margin: 0;
    font-size: 0.875rem;
  }

  .scores div {
    display: flex;
    gap: 0.375rem;
  }

  .scores dt {
    color: var(--muted);
  }

  .scores dd {
    margin: 0;
    font-variant-numeric: tabular-nums;
  }

  /* Phones: no keyboard, and the picture leaves room for the buttons. */
  @media (max-width: 720px) {
    .keys {
      display: none;
    }

    .media {
      height: 55vh;
    }
  }
</style>
