<script lang="ts">
  /* "Is this also NAME?" after naming a card (plan §6.9 step 3), as a modal, so it's
   * answered wherever the page is scrolled. Each suggested card in turn, nearest
   * first, with all of its faces. Yes names the card; No remembers that its faces
   * aren't them; "Some of them" names the faces picked and remembers the rest as
   * not them, for a card that's partly them; Skip moves on and records nothing.
   * Undo takes back the last answer. On a desktop, y, n, s and u do the same, and
   * Escape stops asking. It opens as soon as the card is named, while the cards are
   * still being looked for (`suggestions` null), so nothing else on the page can be
   * used until it's answered or skipped (#249). A card the worker emptied while the
   * earlier ones were answered is skipped without asking (#256). */
  import {
    answerSuggestion,
    changedNote,
    cropUrl,
    faceCount,
    suggestedFaces,
    suggestionKey,
    suggestionPlace,
    undoSuggestion,
    type ClusterCard,
    type Suggestion,
    type SuggestionAnswer,
    type SuggestionAnswered,
  } from "./lib/people";
  import { toggled } from "./lib/trash";

  interface Props {
    personId: number;
    name: string;
    /** Null while they're being looked for. */
    suggestions: readonly Suggestion[] | null;
    /** An answer changed the card: what's left of it to name, or null if none is. */
    onCard: (cardId: number, left: ClusterCard | null) => void;
    /** An answer was taken back: the card as it was before. */
    onRestore: (card: ClusterCard) => void;
    onClose: (summary: string) => void;
  }

  const { personId, name, suggestions, onCard, onRestore, onClose }: Props = $props();

  let dialog = $state<HTMLDialogElement | null>(null);
  let at = $state(0);
  let faces = $state.raw<number[] | null>(null);
  let picking = $state(false);
  let picked = $state.raw<ReadonlySet<number>>(new Set());
  let busy = $state(false);
  let failure = $state<string | null>(null);
  /** The answers given, latest last, for Undo. */
  let given = $state.raw<{ at: number; answer: SuggestionAnswer; done: SuggestionAnswered }[]>([]);
  let named = $state(0);
  /** The suggestions found to have no faces left, by index. */
  let changed = $state.raw<ReadonlySet<number>>(new Set());

  const looking = $derived(suggestions === null);
  const asking = $derived(suggestions?.[at] ?? null);
  const place = $derived(suggestionPlace(at, suggestions?.length ?? 0, changed));

  $effect(() => {
    if (dialog === null || dialog.open) return;
    dialog.showModal();
    dialog.focus();
  });

  $effect(() => {
    // All of the card's faces, to judge and pick from.
    const card = asking?.card;
    faces = null;
    picking = false;
    picked = new Set();
    if (card === undefined) return;
    const index = at;
    let current = true;
    void suggestedFaces(card).then((ids) => {
      if (!current) return;
      if (ids === null) {
        changed = new Set([...changed, index]);
        next();
      } else {
        faces = ids;
      }
    });
    return () => {
      current = false;
    };
  });

  function describe(error: unknown): string {
    return error instanceof Error ? error.message : String(error);
  }

  function summary(): string {
    const done = named > 0 ? `Named ${faceCount(named)} more ${name}.` : "";
    return `${done} ${changedNote(changed.size)}`.trim();
  }

  function next(): void {
    if (suggestions === null) {
      stop();
    } else if (at + 1 >= suggestions.length) {
      at = suggestions.length;
      onClose(summary());
    } else {
      at += 1;
    }
  }

  async function answer(what: SuggestionAnswer): Promise<void> {
    if (asking === null || busy || faces === null) return;
    const card = asking.card;
    const ids = what === "some" ? [...picked] : [];
    if (what === "some" && ids.length === 0) return;
    busy = true;
    failure = null;
    try {
      const done = await answerSuggestion(personId, card.id, what, ids);
      given = [...given, { at, answer: what, done }];
      named += done.named.length;
      const leaving = new Set(done.named);
      const left = faces.filter((id) => !leaving.has(id));
      onCard(
        card.id,
        what === "yes" || left.length === 0
          ? null
          : { ...card, size: card.size - done.named.length, face_ids: left.slice(0, 12) },
      );
      next();
    } catch (error) {
      failure = `Couldn't answer: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  async function undo(): Promise<void> {
    const last = given.at(-1);
    if (last === undefined || busy) return;
    busy = true;
    failure = null;
    try {
      const card = suggestions?.[last.at]?.card;
      if (card === undefined) return;
      await undoSuggestion(personId, card.id, last.done);
      given = given.slice(0, -1);
      named -= last.done.named.length;
      onRestore(card);
      at = last.at;
      dialog?.focus(); // Undo is disabled now, and would take the focus with it
    } catch (error) {
      failure = `Couldn't undo: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  function stop(): void {
    dialog?.close();
    onClose(summary());
  }

  function onKey(event: KeyboardEvent): void {
    const action = suggestionKey({
      key: event.key,
      metaKey: event.metaKey,
      ctrlKey: event.ctrlKey,
      altKey: event.altKey,
      target: event.target instanceof HTMLElement ? event.target : null,
    });
    if (action === null) return;
    event.preventDefault();
    if (looking) {
      if (action === "skip") stop();
    } else if (action === "undo") void undo();
    else if (action === "skip") {
      if (!busy) next();
    } else if (!picking) void answer(action);
  }

  function toggle(faceId: number): void {
    picked = toggled(picked, faceId);
  }
</script>

<svelte:window onkeydown={onKey} />

<dialog
  bind:this={dialog}
  class="suggest"
  tabindex="-1"
  aria-labelledby="suggest-title"
  oncancel={(event) => {
    event.preventDefault();
    stop();
  }}
>
  {#if looking}
    <div class="head">
      <h2 id="suggest-title">Looking for more of {name}…</h2>
    </div>
    <p class="looking muted" role="status">
      <span class="spinner" aria-hidden="true"></span>
      Checking the other groups for faces like {name}'s.
    </p>
    <div class="answers">
      <button type="button" onclick={stop}>Skip<span class="key" aria-hidden="true">s</span></button
      >
    </div>
  {:else if asking !== null}
    <div class="head">
      <h2 id="suggest-title">
        {picking ? `Which are ${name}?` : `Is this also ${name}?`}
      </h2>
      <span class="muted">{String(place.at)} of {String(place.of)}</span>
    </div>
    <p class="muted">
      {faceCount(asking.card.size)}{picking ? ". Tap the faces that are them." : ""}
    </p>
    {#if faces === null}
      <p class="muted">Loading…</p>
    {:else}
      <ul class="faces" class:picking>
        {#each faces as faceId (faceId)}
          <li>
            {#if picking}
              <button
                type="button"
                class="face"
                aria-pressed={picked.has(faceId)}
                aria-label={picked.has(faceId)
                  ? `Face ${String(faceId)}, picked`
                  : `Face ${String(faceId)}`}
                onclick={() => {
                  toggle(faceId);
                }}
              >
                <img src={cropUrl(faceId)} alt="" loading="lazy" />
              </button>
            {:else}
              <img src={cropUrl(faceId)} alt="" loading="lazy" />
            {/if}
          </li>
        {/each}
      </ul>
    {/if}
    {#if failure !== null}
      <p class="failure" role="alert">{failure}</p>
    {/if}
    <div class="answers">
      {#if picking}
        <button
          type="button"
          class="yes"
          disabled={busy || picked.size === 0}
          onclick={() => answer("some")}>Name these {String(picked.size)}</button
        >
        <button
          type="button"
          disabled={busy}
          onclick={() => {
            picking = false;
            picked = new Set();
          }}>Back</button
        >
      {:else}
        <button
          type="button"
          class="yes"
          disabled={busy || faces === null}
          onclick={() => answer("yes")}
          >Yes, {name}<span class="key" aria-hidden="true">y</span></button
        >
        <button
          type="button"
          disabled={busy || faces === null || faces.length < 2}
          onclick={() => {
            picking = true;
          }}>Some of them</button
        >
        <button type="button" disabled={busy || faces === null} onclick={() => answer("no")}
          >No<span class="key" aria-hidden="true">n</span></button
        >
        <button type="button" disabled={busy} onclick={next}
          >Skip<span class="key" aria-hidden="true">s</span></button
        >
      {/if}
    </div>
    <div class="foot">
      <button type="button" class="link" disabled={busy || given.length === 0} onclick={undo}
        >Undo<span class="key" aria-hidden="true">u</span></button
      >
      <button type="button" class="link" onclick={stop}>Stop asking</button>
    </div>
  {/if}
</dialog>

<style>
  .suggest {
    width: min(40rem, calc(100vw - 2rem));
    max-height: calc(100dvh - 2rem);
    padding: 1rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
    background: var(--bg);
    color: inherit;
  }

  .suggest::backdrop {
    background: rgb(0 0 0 / 50%);
  }

  .suggest:focus {
    outline: none;
  }

  .head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.25rem 1rem;
  }

  h2 {
    margin: 0;
    font-size: 1.25rem;
  }

  p {
    margin: 0.25rem 0 0.75rem;
  }

  .muted {
    color: var(--muted);
  }

  .failure {
    color: var(--alert);
  }

  .looking {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    margin: 0.75rem 0 1rem;
  }

  .spinner {
    flex: none;
    width: 1.25rem;
    height: 1.25rem;
    border: 2px solid var(--border);
    border-top-color: var(--map-dot);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }

  @keyframes spin {
    to {
      transform: rotate(1turn);
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .spinner {
      animation-duration: 2.4s;
    }
  }

  .faces {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(4.5rem, 1fr));
    gap: 0.375rem;
    max-height: 50dvh;
    margin: 0 0 1rem;
    padding: 0;
    overflow-y: auto;
    list-style: none;
  }

  .faces img {
    display: block;
    width: 100%;
    aspect-ratio: 1;
    border-radius: 0.375rem;
    object-fit: cover;
  }

  .face {
    display: block;
    width: 100%;
    padding: 0;
    border: 3px solid transparent;
    border-radius: 0.5rem;
    background: none;
    cursor: pointer;
  }

  .face[aria-pressed="true"] {
    border-color: var(--map-dot);
  }

  .face[aria-pressed="false"] img {
    opacity: 0.6;
  }

  .answers,
  .foot {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem 0.75rem;
  }

  .foot {
    justify-content: space-between;
    margin-top: 0.75rem;
  }

  .answers button {
    display: inline-flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.5rem 1rem;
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

  button.yes {
    border-color: var(--map-dot);
  }

  button:disabled {
    cursor: default;
    opacity: 0.6;
  }

  button.link {
    display: inline-flex;
    gap: 0.4rem;
    padding: 0;
    border: 0;
    background: none;
    color: var(--map-dot);
    text-decoration: underline;
    text-underline-offset: 0.2em;
  }

  .key {
    padding: 0 0.3rem;
    border: 1px solid var(--border);
    border-radius: 0.25rem;
    color: var(--muted);
    font-size: 0.75rem;
    text-decoration: none;
  }

  @media (pointer: coarse) {
    .key {
      display: none;
    }
  }
</style>
