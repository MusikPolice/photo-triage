<script lang="ts">
  /* Confirming borderline faces (plan §6.9 step 4): one at a time, "Is this NAME?",
   * the face beside some of theirs. Yes gives it the person; No means it won't be
   * asked about them again; "No, it's…" (#233) says so and names who it is instead,
   * with the card naming field's suggestions; Undo takes the last answer back. On a
   * desktop, y, n, o and u do the same. The face is held for this tab while it's
   * shown. */
  import {
    answerFace,
    answerSomeoneElse,
    getNextFace,
    releaseFace,
    releaseFaceBeacon,
    shortcut,
    toConfirm,
    undoAnswer,
    type ConfirmAnswer,
    type ConfirmItem,
  } from "./lib/confirm";
  import { reviewerToken } from "./lib/duplicates";
  import {
    cropUrl,
    existingPerson,
    faceCount,
    getPeople,
    nearestName,
    suggestions,
    type PersonSummary,
  } from "./lib/people";
  import { ROUTE_HREF } from "./lib/route";

  const reviewer = reviewerToken(sessionStorageOrNull());

  function sessionStorageOrNull(): Storage | null {
    try {
      return sessionStorage;
    } catch {
      return null;
    }
  }

  let item = $state.raw<ConfirmItem | null>(null);
  let remaining = $state(0);
  let loaded = $state(false);
  let busy = $state(false);
  let failure = $state<string | null>(null);
  let message = $state<string | null>(null);
  /** The last answer, for Undo. */
  let last = $state.raw<{ id: number } | null>(null);
  /** "No, it's…": the name field is open, with what's typed. */
  let naming = $state(false);
  let typed = $state("");
  let people = $state.raw<PersonSummary[]>([]);
  let field = $state<HTMLInputElement | null>(null);

  const trimmed = $derived(typed.trim());
  const offered = $derived(suggestions(people, typed));
  const joins = $derived(existingPerson(people, trimmed));
  const snap = $derived(joins === undefined ? nearestName(people, trimmed) : null);
  const isAsked = $derived(
    item !== null && trimmed.toLowerCase() === item.person.name.toLowerCase(),
  );

  function describe(error: unknown): string {
    return error instanceof Error ? error.message : String(error);
  }

  async function load(): Promise<void> {
    failure = null;
    naming = false;
    typed = "";
    try {
      const next = await getNextFace(reviewer);
      item = next.item;
      remaining = next.remaining;
    } catch (error) {
      failure = describe(error);
    } finally {
      loaded = true;
    }
  }

  $effect(() => {
    void load();
    const leave = () => {
      if (item !== null) releaseFaceBeacon(item.face_id, reviewer);
    };
    window.addEventListener("pagehide", leave);
    return () => {
      window.removeEventListener("pagehide", leave);
      leave();
    };
  });

  async function openNaming(): Promise<void> {
    if (item === null || busy) return;
    naming = true;
    try {
      people = await getPeople();
    } catch {
      people = []; // naming still works, without suggestions
    }
  }

  $effect(() => {
    if (naming) field?.focus();
  });

  async function someoneElse(): Promise<void> {
    if (item === null || busy || trimmed === "" || isAsked) return;
    const asked = item;
    busy = true;
    message = null;
    try {
      const answered = await answerSomeoneElse(asked.face_id, reviewer, trimmed);
      last = { id: answered.confirmation_id };
      message = `Not ${asked.person.name}: named ${answered.named?.name ?? trimmed}.`;
      await load();
    } catch (error) {
      message = `Couldn't answer: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  async function respond(answer: ConfirmAnswer): Promise<void> {
    if (item === null || busy) return;
    const asked = item;
    busy = true;
    message = null;
    try {
      const id = await answerFace(asked.face_id, reviewer, answer);
      last = { id };
      message =
        answer === "yes" ? `Named ${asked.person.name}.` : `Not ${asked.person.name}: noted.`;
      await load();
    } catch (error) {
      message = `Couldn't answer: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  async function undo(): Promise<void> {
    if (last === null || busy) return;
    const answered = last;
    busy = true;
    message = null;
    try {
      // Let the face shown go first, so the one taken back comes next.
      if (item !== null) await releaseFace(item.face_id, reviewer);
      await undoAnswer(answered.id);
      last = null;
      message = "Undone.";
      await load();
    } catch (error) {
      message = `Couldn't undo: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  function onKey(event: KeyboardEvent): void {
    const action = shortcut({
      key: event.key,
      metaKey: event.metaKey,
      ctrlKey: event.ctrlKey,
      altKey: event.altKey,
      target: event.target instanceof HTMLElement ? event.target : null,
    });
    if (action === null || naming) return;
    event.preventDefault();
    if (action === "undo") void undo();
    else if (action === "other") void openNaming();
    else void respond(action);
  }
</script>

<svelte:window onkeydown={onKey} />

<p class="back"><a href={ROUTE_HREF.people}>← People</a></p>

<div class="title">
  <h1>Confirm faces</h1>
  {#if loaded && failure === null}
    <span class="muted">{toConfirm(remaining)}</span>
  {/if}
</div>

{#if message !== null}
  <p class="message" role="status">
    {message}
    {#if last !== null}
      <button type="button" class="link" disabled={busy} onclick={undo}>Undo</button>
    {/if}
  </p>
{/if}

{#if failure !== null}
  <p class="failure">The queue couldn't be loaded: {failure}</p>
{:else if !loaded}
  <p class="muted">Loading…</p>
{:else if item === null}
  <p class="muted empty">
    Nothing to confirm. Faces recognition isn't sure about come here, to be asked about one at a
    time.
  </p>
{:else}
  <section class="ask" aria-label="Face to confirm">
    <h2>Is this {item.person.name}?</h2>
    <div class="faces">
      <figure class="asked">
        <img src={cropUrl(item.face_id)} alt="The face asked about" />
      </figure>
      <div class="theirs">
        <p class="muted">{item.person.name}</p>
        <ul>
          {#each item.person_face_ids as faceId (faceId)}
            <li><img src={cropUrl(faceId)} alt="" loading="lazy" /></li>
          {/each}
        </ul>
      </div>
    </div>
    <div class="answers">
      <button type="button" class="yes" disabled={busy} onclick={() => respond("yes")}
        >Yes<span class="key" aria-hidden="true">y</span></button
      >
      <button type="button" disabled={busy} onclick={() => respond("no")}
        >No<span class="key" aria-hidden="true">n</span></button
      >
      <button type="button" disabled={busy || naming} onclick={openNaming}
        >No, it's…<span class="key" aria-hidden="true">o</span></button
      >
    </div>
    {#if naming}
      <form
        class="naming"
        onsubmit={(event) => {
          event.preventDefault();
          void someoneElse();
        }}
      >
        <label for="someone-else">Who is it?</label>
        <div class="row">
          <input
            id="someone-else"
            bind:this={field}
            type="text"
            autocomplete="off"
            list="someone-else-people"
            maxlength="255"
            bind:value={typed}
            onkeydown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                naming = false;
                typed = "";
              }
            }}
          />
          <datalist id="someone-else-people">
            {#each offered as person (person.id)}
              <option value={person.name}></option>
            {/each}
          </datalist>
          <button type="submit" class="yes" disabled={busy || trimmed === "" || isAsked}
            >Name</button
          >
          <button
            type="button"
            class="quiet"
            onclick={() => {
              naming = false;
              typed = "";
            }}>Cancel</button
          >
        </div>
        {#if isAsked}
          <p class="hint muted">That's who it's asking about: answer Yes.</p>
        {:else if joins !== undefined}
          <p class="hint muted">Adds it to {joins.name} ({faceCount(joins.face_count)}).</p>
        {:else if snap !== null}
          <p class="hint">
            <button
              type="button"
              class="link"
              onclick={() => {
                typed = snap.name;
              }}>Did you mean {snap.name}?</button
            >
          </p>
        {/if}
      </form>
    {/if}
  </section>
{/if}

<style>
  .back {
    margin: 0 0 0.75rem;
    font-size: 0.875rem;
  }

  .back a {
    color: var(--muted);
  }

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

  h2 {
    margin: 0 0 0.75rem;
    font-size: 1.25rem;
  }

  .muted {
    color: var(--muted);
  }

  .failure {
    color: var(--alert);
  }

  .empty {
    max-width: 32rem;
  }

  .message {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.5rem;
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    font-size: 0.875rem;
  }

  .faces {
    display: flex;
    flex-wrap: wrap;
    gap: 1rem;
    margin-bottom: 1rem;
  }

  .asked {
    width: min(14rem, 100%);
    margin: 0;
  }

  .asked img {
    display: block;
    width: 100%;
    aspect-ratio: 1;
    border-radius: 0.5rem;
    object-fit: cover;
  }

  .theirs {
    flex: 1;
    min-width: 12rem;
  }

  .theirs p {
    margin: 0 0 0.375rem;
    font-size: 0.875rem;
  }

  .theirs ul {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 5rem));
    gap: 0.375rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .theirs img {
    display: block;
    width: 100%;
    aspect-ratio: 1;
    border-radius: 0.375rem;
    object-fit: cover;
  }

  .answers {
    display: flex;
    flex-wrap: wrap;
    gap: 0.75rem;
  }

  .naming {
    margin-top: 1rem;
  }

  .naming label {
    display: block;
    margin-bottom: 0.25rem;
    color: var(--muted);
    font-size: 0.875rem;
  }

  .row {
    display: flex;
    gap: 0.5rem;
    max-width: 28rem;
  }

  .row input {
    flex: 1;
    min-width: 0;
    padding: 0.3rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--bg);
    color: inherit;
    font: inherit;
  }

  .hint {
    margin: 0.375rem 0 0;
    font-size: 0.875rem;
  }

  .answers button {
    display: inline-flex;
    align-items: center;
    gap: 0.5rem;
    min-width: 7rem;
    justify-content: center;
    padding: 0.6rem 1.25rem;
    font-size: 1rem;
  }

  .key {
    padding: 0 0.3rem;
    border: 1px solid var(--border);
    border-radius: 0.25rem;
    color: var(--muted);
    font-size: 0.75rem;
  }

  @media (pointer: coarse) {
    .key {
      display: none;
    }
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

  button.quiet {
    border-color: transparent;
    background: none;
    color: var(--muted);
  }

  button.link {
    padding: 0;
    border: 0;
    background: none;
    color: var(--map-dot);
    text-decoration: underline;
    text-underline-offset: 0.2em;
  }
</style>
