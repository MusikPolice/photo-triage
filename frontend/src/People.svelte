<script lang="ts">
  /* Naming the faces (plan §6.9 step 3). Unnamed clusters are cards, largest first,
   * each a grid of face crops. A card can be named (people named before are
   * offered as you type), merged with others (select them, or drag one onto
   * another), or ignored; faces on it can be selected and split out into a card of
   * their own, or marked "not a face". The people named so far are listed above. */
  import {
    afterMerge,
    afterRemoving,
    cropUrl,
    existingPerson,
    faceCount,
    getClusterFaces,
    getClusters,
    getPeople,
    getSuggestions,
    noneAlike,
    SuggestionSearches,
    CountReads,
    countingRuns,
    getPeopleCounts,
    ignoreCluster,
    mergeClusters,
    nearestName,
    personFromSearch,
    personHref,
    nameCluster,
    rejectFaces,
    selectedOn,
    splitFaces,
    suggestions,
    toggledFace,
    withoutCard,
    type ClusterCard,
    type FaceSelection,
    type PersonSummary,
    type Suggestion,
  } from "./lib/people";
  import { toggled } from "./lib/trash";
  import type { ActivityFeed } from "./lib/activity.svelte";
  import { getConfirmCount, toConfirm } from "./lib/confirm";
  import { ROUTE_HREF } from "./lib/route";
  import PersonView from "./PersonView.svelte";
  import SuggestionDialog from "./SuggestionDialog.svelte";

  interface Props {
    /** The page's query: `?person=ID` shows that person's faces. */
    search?: string;
    onNavigate?: (path: string) => void;
    /** The app's activity feed: the counts are read again when recognition or
     * clustering finishes (#258). */
    feed?: ActivityFeed;
  }

  const { search = "", onNavigate = () => {}, feed }: Props = $props();
  const personId = $derived(personFromSearch(search));

  let cards = $state.raw<ClusterCard[]>([]);
  /** Faces waiting in the confirmation queue. */
  let confirming = $state(0);
  let total = $state(0);
  /** Cards of background faces left out (#238), and whether they're shown. */
  let hidden = $state(0);
  let showingBackground = $state(false);
  let people = $state.raw<PersonSummary[]>([]);
  let loaded = $state(false);
  let loadingMore = $state(false);
  let failure = $state<string | null>(null);
  let message = $state<string | null>(null);
  /** Cards ticked for merging. */
  let chosen = $state.raw<ReadonlySet<number>>(new Set());
  /** Faces selected on each card, to split out or mark "not a face". */
  let selection = $state.raw<FaceSelection>(new Map());
  /** What's typed in each card's name field. */
  let typed = $state<Record<number, string>>({});
  /** Cards with an action in flight. */
  let busy = $state.raw<ReadonlySet<number>>(new Set());
  /** After naming: the person, and the cards that may be them too, asked about in
   * a modal ("Is this also NAME?"). The modal opens at once and blocks the page while
   * they're looked for (`suggestions` null), so the answer can't arrive after moving
   * on to another card (#249). */
  let asking = $state.raw<{
    personId: number;
    name: string;
    suggestions: Suggestion[] | null;
  } | null>(null);
  const searches = new SuggestionSearches();
  const countReads = new CountReads();

  /** Show the counts as the server has them now (#258). */
  async function readCounts(): Promise<void> {
    const read = countReads.start();
    try {
      const counts = await getPeopleCounts(showingBackground);
      if (!countReads.isLatest(read)) return;
      total = counts.total;
      hidden = counts.hidden;
      confirming = counts.confirming;
    } catch {
      // The counts catch up on the next change or load.
    }
  }

  // The worker changes the counts after a naming: recognition names faces and marks
  // some to confirm, and clustering regroups the rest.
  const runs = $derived(countingRuns(feed?.activity ?? null));
  let runsSeen = "";
  $effect(() => {
    if (runsSeen !== "" && runs !== runsSeen) void readCounts();
    runsSeen = runs;
  });

  async function askAbout(personId: number, name: string): Promise<void> {
    const search = searches.start();
    asking = { personId, name, suggestions: null };
    let found: Suggestion[];
    try {
      found = await getSuggestions(personId);
    } catch {
      found = []; // suggestions are a help, not a step
    }
    if (!searches.isCurrent(search)) return; // skipped, or another card named since
    if (found.length > 0) {
      asking = { personId, name, suggestions: found };
    } else {
      asking = null;
      message = `${message ?? ""} ${noneAlike(name)}`.trim();
    }
  }

  /** A suggestion answered: the card's faces left to name, or none. */
  function onSuggestedCard(cardId: number, left: ClusterCard | null): void {
    if (left === null) {
      cards = cards.filter((c) => c.id !== cardId);
      forget([cardId]);
    } else {
      cards = cards.map((c) => (c.id === cardId ? left : c));
      selection = withoutCard(selection, cardId);
    }
    void readCounts();
  }

  /** A suggestion's answer taken back: the card as it was. */
  function onRestoredCard(card: ClusterCard): void {
    if (cards.some((c) => c.id === card.id)) {
      cards = cards.map((c) => (c.id === card.id ? card : c));
    } else {
      cards = [card, ...cards];
    }
    void readCounts();
  }

  async function onAsked(summary: string): Promise<void> {
    searches.stop();
    asking = null;
    if (summary !== "") message = `${message ?? ""} ${summary}`.trim();
    void readCounts();
    try {
      people = await getPeople();
    } catch {
      // The people catch up on the next load.
    }
  }

  /** The card being dragged onto another, on desktop. */
  let dragged = $state<number | null>(null);
  let dropTarget = $state<number | null>(null);

  async function load(more: boolean): Promise<void> {
    loadingMore = more;
    failure = null;
    try {
      const [page, named] = await Promise.all([
        getClusters(more ? cards.length : 0, undefined, undefined, showingBackground),
        more ? Promise.resolve(people) : getPeople(),
      ]);
      const known = new Set(more ? cards.map((card) => card.id) : []);
      cards = [...(more ? cards : []), ...page.clusters.filter((card) => !known.has(card.id))];
      total = page.total;
      hidden = page.hidden;
      people = named;
      if (!more) confirming = await getConfirmCount().catch(() => 0);
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      loaded = true;
      loadingMore = false;
    }
  }

  $effect(() => {
    // Load again on coming back from a person, whose changes show here.
    if (personId === null) void load(false);
  });

  function describe(error: unknown): string {
    return error instanceof Error ? error.message : String(error);
  }

  /** Run `action` for the cards, waiting their buttons, and report a failure. */
  async function act(cardIds: number[], what: string, action: () => Promise<void>): Promise<void> {
    busy = new Set([...busy, ...cardIds]);
    message = null;
    try {
      await action();
    } catch (error) {
      message = `Couldn't ${what}: ${describe(error)}`;
    } finally {
      busy = new Set([...busy].filter((id) => !cardIds.includes(id)));
    }
  }

  function forget(cardIds: number[]): void {
    for (const id of cardIds) selection = withoutCard(selection, id);
    typed = Object.fromEntries(
      Object.entries(typed).filter(([id]) => !cardIds.includes(Number(id))),
    );
    chosen = new Set([...chosen].filter((id) => !cardIds.includes(id)));
  }

  function name(card: ClusterCard): Promise<void> {
    const wanted = (typed[card.id] ?? "").trim();
    if (wanted === "") return Promise.resolve();
    return act([card.id], "name them", async () => {
      const result = await nameCluster(card.id, wanted);
      cards = cards.filter((c) => c.id !== card.id);
      void readCounts();
      forget([card.id]);
      people = await getPeople();
      message = `Named ${faceCount(result.faces)} ${result.name ?? wanted}.`;
      void askAbout(result.person_id, result.name ?? wanted);
    });
  }

  function ignore(card: ClusterCard): Promise<void> {
    return act([card.id], "ignore them", async () => {
      const result = await ignoreCluster(card.id);
      cards = cards.filter((c) => c.id !== card.id);
      void readCounts();
      forget([card.id]);
      message = `Ignored ${faceCount(result.faces)}. They won't be asked about again.`;
    });
  }

  function merge(cardIds: number[]): Promise<void> {
    if (cardIds.length < 2) return Promise.resolve();
    return act(cardIds, "merge them", async () => {
      const merged = await mergeClusters(cardIds);
      cards = afterMerge(cards, cardIds, merged);
      void readCounts();
      forget(cardIds);
      message = `Merged ${String(cardIds.length)} cards: ${faceCount(merged.size)}.`;
    });
  }

  function split(card: ClusterCard): Promise<void> {
    const faces = selectedOn(selection, card);
    if (faces.length === 0) return Promise.resolve();
    return act([card.id], "split them out", async () => {
      const added = await splitFaces(faces);
      cards = afterRemoving(cards, card.id, faces, added);
      void readCounts();
      selection = withoutCard(selection, card.id);
      message = `Split ${faceCount(faces.length)} into a card of their own.`;
    });
  }

  function reject(card: ClusterCard): Promise<void> {
    const faces = selectedOn(selection, card);
    if (faces.length === 0) return Promise.resolve();
    return act([card.id], "mark them", async () => {
      await rejectFaces(faces);
      cards = afterRemoving(cards, card.id, faces);
      void readCounts();
      selection = withoutCard(selection, card.id);
      message = `Marked ${faceCount(faces.length)} as not a face.`;
    });
  }

  function showAll(card: ClusterCard): Promise<void> {
    return act([card.id], "load its faces", async () => {
      const faceIds = await getClusterFaces(card.id);
      cards = cards.map((c) => (c.id === card.id ? { ...c, face_ids: faceIds } : c));
    });
  }

  function drop(target: number): void {
    const source = dragged;
    dragged = dropTarget = null;
    if (source !== null && source !== target) void merge([target, source]);
  }
</script>

{#if personId !== null}
  <PersonView {personId} {onNavigate} />
{:else}
  <div class="title">
    <h1>People</h1>
    {#if loaded && failure === null}
      <span class="muted">{total} {total === 1 ? "group" : "groups"} of faces to name</span>
      {#if hidden > 0 || showingBackground}
        <span class="background muted">
          {#if !showingBackground}
            {hidden}
            {hidden === 1 ? "group" : "groups"} of background faces hidden ·
          {/if}
          <button
            type="button"
            class="link"
            onclick={() => {
              showingBackground = !showingBackground;
              void load(false);
            }}>{showingBackground ? "Hide background faces" : "Show background faces"}</button
          >
        </span>
      {/if}
    {/if}
  </div>

  {#if message !== null}
    <p class="message" role="status">{message}</p>
  {/if}

  {#if failure !== null}
    <p class="failure">The faces couldn't be loaded: {failure}</p>
  {:else if !loaded}
    <p class="muted">Loading…</p>
  {:else}
    {#if confirming > 0}
      <p class="confirm-link"><a href={ROUTE_HREF.confirm}>{toConfirm(confirming)}</a></p>
    {/if}

    <section aria-labelledby="named">
      <h2 id="named">Named</h2>
      {#if people.length === 0}
        <p class="muted">No one named yet. Name a group of faces below.</p>
      {:else}
        <ul class="people">
          {#each people as person (person.id)}
            <li>
              <a class="person-link" href={personHref(person.id)}>
                <span class="person-name">{person.name}</span>
                <span class="muted">{faceCount(person.face_count)}</span>
              </a>
            </li>
          {/each}
        </ul>
      {/if}
    </section>

    <section aria-labelledby="to-name">
      <div class="toolbar">
        <h2 id="to-name">To name</h2>
        {#if cards.length > 1 && chosen.size === 0}
          <span class="muted hint-merge">Tick two or more groups to merge them.</span>
        {/if}
      </div>

      {#if cards.length === 0}
        <p class="muted empty">
          No faces to name. Faces are grouped here once they're found; groups you've named are
          above.
        </p>
      {:else}
        <ul class="cards">
          {#each cards as card (card.id)}
            {@const picked = selectedOn(selection, card)}
            {@const field = typed[card.id] ?? ""}
            {@const offered = suggestions(people, field)}
            {@const joins = existingPerson(people, field)}
            {@const snap = joins === undefined ? nearestName(people, field) : null}
            {@const waiting = busy.has(card.id)}
            <li
              class="card"
              class:chosen={chosen.has(card.id)}
              class:drop={dropTarget === card.id}
              aria-label={`Group of ${faceCount(card.size)}`}
              draggable="true"
              ondragstart={(event) => {
                dragged = card.id;
                event.dataTransfer?.setData("text/plain", String(card.id));
              }}
              ondragend={() => {
                dragged = dropTarget = null;
              }}
              ondragover={(event) => {
                if (dragged !== null && dragged !== card.id) {
                  event.preventDefault();
                  dropTarget = card.id;
                }
              }}
              ondragleave={() => {
                if (dropTarget === card.id) dropTarget = null;
              }}
              ondrop={(event) => {
                event.preventDefault();
                drop(card.id);
              }}
            >
              <div class="card-head">
                <label class="pick">
                  <input
                    type="checkbox"
                    aria-label={`Select the group of ${faceCount(card.size)} to merge`}
                    checked={chosen.has(card.id)}
                    onchange={() => {
                      chosen = toggled(chosen, card.id);
                    }}
                  />
                  {faceCount(card.size)}
                </label>
                <button type="button" class="quiet" disabled={waiting} onclick={() => ignore(card)}
                  >Ignore this person</button
                >
              </div>

              <ul class="faces">
                {#each card.face_ids as faceId (faceId)}
                  <li>
                    <button
                      type="button"
                      class="face"
                      aria-pressed={picked.includes(faceId)}
                      aria-label={`Face ${String(faceId)}`}
                      onclick={() => {
                        selection = toggledFace(selection, card.id, faceId);
                      }}
                    >
                      <img src={cropUrl(faceId)} alt="" loading="lazy" draggable="false" />
                    </button>
                  </li>
                {/each}
              </ul>
              {#if card.face_ids.length < card.size}
                <button type="button" class="link" disabled={waiting} onclick={() => showAll(card)}
                  >Show all {card.size}</button
                >
              {/if}

              {#if picked.length > 0}
                <div class="picked" role="group" aria-label="Selected faces">
                  <span class="muted">{picked.length} selected</span>
                  {#if picked.length < card.size}
                    <button type="button" disabled={waiting} onclick={() => split(card)}
                      >Split out</button
                    >
                  {/if}
                  <button type="button" disabled={waiting} onclick={() => reject(card)}
                    >Not a face</button
                  >
                  <button
                    type="button"
                    class="quiet"
                    onclick={() => {
                      selection = withoutCard(selection, card.id);
                    }}>Clear</button
                  >
                </div>
              {/if}

              <form
                class="naming"
                onsubmit={(event) => {
                  event.preventDefault();
                  void name(card);
                }}
              >
                <input
                  type="text"
                  aria-label={`Name for the group of ${faceCount(card.size)}`}
                  placeholder="Who is this?"
                  autocomplete="off"
                  list={`people-${String(card.id)}`}
                  maxlength="255"
                  value={field}
                  oninput={(event) => {
                    typed[card.id] = event.currentTarget.value;
                  }}
                />
                <datalist id={`people-${String(card.id)}`}>
                  {#each offered as person (person.id)}
                    <option value={person.name}></option>
                  {/each}
                </datalist>
                <button type="submit" disabled={waiting || field.trim() === ""}>Name</button>
              </form>
              {#if joins !== undefined}
                <p class="hint muted">Adds them to {joins.name} ({faceCount(joins.face_count)}).</p>
              {:else if snap !== null}
                <p class="hint">
                  <button
                    type="button"
                    class="link"
                    onclick={() => {
                      typed[card.id] = snap.name;
                    }}>Did you mean {snap.name}?</button
                  >
                </p>
              {/if}
            </li>
          {/each}
        </ul>
        {#if chosen.size > 0}
          <!-- Pinned to the bottom of the window while picking, so groups far apart can
               be merged (#250). -->
          <div class="merge-bar" role="group" aria-label="Groups picked to merge">
            <span>{String(chosen.size)} selected</span>
            <button
              type="button"
              class="yes"
              disabled={chosen.size < 2 || busy.size > 0}
              onclick={() => merge([...chosen])}
            >
              Merge {chosen.size >= 2 ? `${String(chosen.size)} selected` : "selected"}
            </button>
            <button
              type="button"
              class="quiet"
              onclick={() => {
                chosen = new Set();
              }}>Clear</button
            >
          </div>
        {/if}

        {#if cards.length < total}
          <button type="button" class="more" disabled={loadingMore} onclick={() => load(true)}>
            {loadingMore ? "Loading…" : `Show more (${String(total - cards.length)} left)`}
          </button>
        {/if}
      {/if}
    </section>
  {/if}
{/if}

{#if asking !== null}
  <SuggestionDialog
    personId={asking.personId}
    name={asking.name}
    suggestions={asking.suggestions}
    onCard={onSuggestedCard}
    onRestore={onRestoredCard}
    onClose={(summary: string) => {
      void onAsked(summary);
    }}
  />
{/if}

<style>
  .title {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.5rem 1rem;
    margin-bottom: 1rem;
  }

  .background {
    font-size: 0.875rem;
  }

  h1 {
    margin: 0;
    font-size: 1.5rem;
  }

  h2 {
    margin: 0;
    font-size: 1.0625rem;
  }

  section {
    margin-bottom: 1.5rem;
  }

  section > h2 {
    margin-bottom: 0.5rem;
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
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    font-size: 0.875rem;
  }

  .confirm-link {
    margin: 0 0 1.25rem;
    font-weight: 600;
  }

  .people {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .people li {
    border: 1px solid var(--border);
    border-radius: 999px;
    font-size: 0.875rem;
  }

  .person-link {
    display: inline-flex;
    align-items: baseline;
    gap: 0.4rem;
    padding: 0.25rem 0.75rem;
    color: inherit;
    text-decoration: none;
  }

  .person-link:hover .person-name {
    text-decoration: underline;
  }

  .person-name {
    font-weight: 600;
  }

  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem 1rem;
    margin-bottom: 0.75rem;
  }

  .hint-merge {
    font-size: 0.875rem;
  }

  .merge-bar {
    position: sticky;
    bottom: 0;
    z-index: 1;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 1rem;
    margin-top: 0.75rem;
    padding: 0.625rem 0.875rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
    background: var(--header-bg);
    box-shadow: 0 -0.25rem 1rem rgb(0 0 0 / 12%);
    font-weight: 600;
  }

  .merge-bar button {
    background: var(--bg);
    font-weight: normal;
  }

  .merge-bar button.yes {
    border-color: var(--map-dot);
  }

  .merge-bar button.quiet {
    background: none;
  }

  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(18rem, 1fr));
    gap: 0.75rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .card {
    display: flex;
    flex-direction: column;
    gap: 0.625rem;
    padding: 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
  }

  .card.chosen {
    outline: 2px solid var(--map-dot);
    outline-offset: -1px;
  }

  .card.drop {
    outline: 2px dashed var(--map-dot);
    outline-offset: -1px;
    background: var(--header-bg);
  }

  .card-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.25rem 0.75rem;
  }

  .pick {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-size: 0.875rem;
    font-weight: 600;
    cursor: pointer;
  }

  .pick input {
    width: 1.125rem;
    height: 1.125rem;
    margin: 0;
  }

  .faces {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 0.25rem;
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

  /* A tick in the corner, so a selected face shows without relying on colour. */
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

  .picked {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.375rem;
    font-size: 0.875rem;
  }

  .picked .quiet {
    padding-inline: 0.4rem;
  }

  .naming {
    display: flex;
    gap: 0.5rem;
  }

  .naming input {
    flex: 1;
    min-width: 0;
    padding: 0.3rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--bg);
    color: inherit;
    font: inherit;
    font-size: 0.9375rem;
  }

  .hint {
    margin: -0.25rem 0 0;
    font-size: 0.8125rem;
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
    align-self: flex-start;
    padding: 0;
    border: 0;
    background: none;
    color: var(--map-dot);
    text-decoration: underline;
    text-underline-offset: 0.2em;
  }

  .more {
    display: block;
    margin: 1rem auto 0;
  }
</style>
