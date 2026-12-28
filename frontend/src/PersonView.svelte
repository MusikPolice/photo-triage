<script lang="ts">
  /* One person's faces (#219): rename them (a name someone else has merges the two,
   * and a near miss of one is offered as "Did you mean"), un-name all of them, or
   * select faces and say they're not this person. Un-named faces go back to the
   * People page as one card to name. "Don't recognise" (#234) keeps recognition
   * from giving anyone's face to them, for a pet the face model can't tell from
   * junk. */
  import {
    cropUrl,
    existingPerson,
    faceCount,
    getPeople,
    getPerson,
    getPersonFaces,
    nearestName,
    personHref,
    renamePerson,
    setRecognition,
    unnameFaces,
    unnamePerson,
    type PersonSummary,
  } from "./lib/people";
  import { ROUTE_HREF } from "./lib/route";
  import { toggled } from "./lib/trash";

  interface Props {
    personId: number;
    /** Shows another page of the app, as a link would. */
    onNavigate: (path: string) => void;
  }

  const { personId, onNavigate }: Props = $props();

  let person = $state.raw<PersonSummary | null>(null);
  let faces = $state.raw<number[]>([]);
  let people = $state.raw<PersonSummary[]>([]);
  let failure = $state<string | null>(null);
  let message = $state<string | null>(null);
  let busy = $state(false);
  let selected = $state.raw<ReadonlySet<number>>(new Set());
  let name = $state("");
  let confirming = $state(false);

  async function load(id: number): Promise<void> {
    failure = null;
    selected = new Set();
    confirming = false;
    try {
      const [found, ids, everyone] = await Promise.all([
        getPerson(id),
        getPersonFaces(id),
        getPeople(),
      ]);
      person = found;
      faces = ids;
      people = everyone;
      name = found.name;
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    }
  }

  $effect(() => {
    void load(personId);
  });

  const others = $derived(people.filter((p) => p.id !== personId));
  const trimmed = $derived(name.trim());
  const mergesInto = $derived(existingPerson(others, trimmed));
  const snap = $derived(mergesInto === undefined ? nearestName(people, trimmed, personId) : null);
  const unchanged = $derived(person !== null && trimmed === person.name);

  function describe(error: unknown): string {
    return error instanceof Error ? error.message : String(error);
  }

  async function rename(): Promise<void> {
    if (person === null || trimmed === "" || unchanged) return;
    busy = true;
    message = null;
    try {
      const result = await renamePerson(person.id, trimmed);
      if (result.merged) {
        onNavigate(personHref(result.person_id));
      } else {
        person = { ...person, name: result.name };
        name = result.name;
        people = await getPeople();
        message = `Renamed to ${result.name}.`;
      }
    } catch (error) {
      message = `Couldn't rename: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  async function toggleRecognition(recognise: boolean): Promise<void> {
    if (person === null) return;
    busy = true;
    message = null;
    try {
      const before = person.face_count;
      person = await setRecognition(person.id, recognise);
      if (person.face_count !== before) faces = await getPersonFaces(person.id);
      const taken = before - person.face_count;
      message = recognise
        ? `Recognition will look for ${person.name} again.`
        : `Recognition won't look for ${person.name}` +
          (taken > 0 ? `, and took them off ${faceCount(taken)} it had given them.` : ".");
    } catch (error) {
      message = `Couldn't change that: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }

  async function unnameAll(): Promise<void> {
    if (person === null) return;
    busy = true;
    message = null;
    try {
      await unnamePerson(person.id);
      onNavigate(ROUTE_HREF.people);
    } catch (error) {
      message = `Couldn't un-name them: ${describe(error)}`;
      busy = false;
    }
  }

  async function notThem(): Promise<void> {
    if (person === null || selected.size === 0) return;
    const ids = faces.filter((id) => selected.has(id));
    busy = true;
    message = null;
    try {
      const result = await unnameFaces(ids);
      if (!result.person_left) {
        onNavigate(ROUTE_HREF.people);
        return;
      }
      faces = faces.filter((id) => !selected.has(id));
      person = { ...person, face_count: person.face_count - ids.length };
      selected = new Set();
      message = `${faceCount(ids.length)} back to name on the People page.`;
    } catch (error) {
      message = `Couldn't un-name them: ${describe(error)}`;
    } finally {
      busy = false;
    }
  }
</script>

<p class="back"><a href={ROUTE_HREF.people}>← People</a></p>

{#if failure !== null}
  <p class="failure">This person couldn't be loaded: {failure}</p>
{:else if person === null}
  <p class="muted">Loading…</p>
{:else}
  <div class="title">
    <h1>{person.name}</h1>
    <span class="muted">{faceCount(person.face_count)}</span>
  </div>

  {#if message !== null}
    <p class="message" role="status">{message}</p>
  {/if}

  <form
    class="rename"
    onsubmit={(event) => {
      event.preventDefault();
      void rename();
    }}
  >
    <label for="rename">Name</label>
    <div class="row">
      <input id="rename" type="text" autocomplete="off" maxlength="255" bind:value={name} />
      <button type="submit" disabled={busy || trimmed === "" || unchanged}>Rename</button>
    </div>
    {#if mergesInto !== undefined}
      <p class="hint">
        Merges them into {mergesInto.name} ({faceCount(mergesInto.face_count)}).
      </p>
    {:else if snap !== null}
      <p class="hint">
        <button
          type="button"
          class="link"
          onclick={() => {
            name = snap.name;
          }}>Did you mean {snap.name}?</button
        >
      </p>
    {/if}
  </form>

  <div class="recognition">
    <label>
      <input
        type="checkbox"
        checked={!person.recognised}
        disabled={busy}
        onchange={(event) => {
          void toggleRecognition(!event.currentTarget.checked);
        }}
      />
      Don't recognise {person.name}
    </label>
    <p class="hint">
      Recognition won't give anyone's faces to {person.name}, or ask about them. For a pet: the face
      model is made for people, so a pet draws in faces that aren't them. The faces named by hand
      keep the name.
    </p>
  </div>

  <div class="toolbar">
    {#if selected.size > 0}
      <span class="muted">{selected.size} selected</span>
      <button type="button" disabled={busy} onclick={notThem}>Not {person.name}</button>
      <button
        type="button"
        class="quiet"
        onclick={() => {
          selected = new Set();
        }}>Clear</button
      >
    {:else if confirming}
      <span>Un-name all {faceCount(person.face_count)}?</span>
      <button type="button" disabled={busy} onclick={unnameAll}>Un-name</button>
      <button
        type="button"
        class="quiet"
        onclick={() => {
          confirming = false;
        }}>Cancel</button
      >
    {:else}
      <span class="muted">Select faces that aren't {person.name}, or</span>
      <button
        type="button"
        onclick={() => {
          confirming = true;
        }}>Un-name all</button
      >
    {/if}
  </div>

  <ul class="faces">
    {#each faces as faceId (faceId)}
      <li>
        <button
          type="button"
          class="face"
          aria-pressed={selected.has(faceId)}
          aria-label={`Face ${String(faceId)}`}
          onclick={() => {
            selected = toggled(selected, faceId);
          }}
        >
          <img src={cropUrl(faceId)} alt="" loading="lazy" />
        </button>
      </li>
    {/each}
  </ul>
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

  .muted {
    color: var(--muted);
  }

  .failure {
    color: var(--alert);
  }

  .message {
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    font-size: 0.875rem;
  }

  .rename {
    margin-bottom: 1.25rem;
  }

  .rename label {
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
    color: var(--muted);
    font-size: 0.875rem;
  }

  .recognition {
    margin-bottom: 1.25rem;
    font-size: 0.875rem;
  }

  .recognition label {
    display: inline-flex;
    align-items: center;
    gap: 0.5rem;
    cursor: pointer;
  }

  .recognition .hint {
    max-width: 36rem;
  }

  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.375rem 0.5rem;
    margin-bottom: 0.75rem;
    font-size: 0.875rem;
  }

  .faces {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(5.5rem, 1fr));
    gap: 0.375rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .face {
    position: relative;
    display: block;
    width: 100%;
    padding: 0;
    overflow: hidden;
    aspect-ratio: 1;
    border: 0;
    border-radius: 0.375rem;
    background: var(--border);
    cursor: pointer;
  }

  .face img {
    display: block;
    width: 100%;
    height: 100%;
    object-fit: cover;
  }

  .face[aria-pressed="true"] {
    outline: 3px solid var(--map-dot);
    outline-offset: -3px;
  }

  .face[aria-pressed="true"] img {
    opacity: 0.7;
  }

  .face[aria-pressed="true"]::after {
    content: "✓";
    position: absolute;
    top: 0.25rem;
    right: 0.25rem;
    width: 1.25rem;
    height: 1.25rem;
    border-radius: 50%;
    background: var(--map-dot);
    color: #ffffff;
    font-size: 0.8125rem;
    font-weight: 700;
    line-height: 1.25rem;
    text-align: center;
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
