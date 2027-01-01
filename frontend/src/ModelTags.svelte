<script lang="ts">
  /* The tags the model added (plan §6.6), most used first, to find a wrong one and
   * take it off every item the model gave it to. The file or a person may have the
   * same word: those items keep it. Undo puts a removal back. */
  import {
    getModelTags,
    removeModelTag,
    removedSummary,
    undoneSummary,
    undoRemoval,
    type ModelTag,
  } from "./lib/model-tags";

  let tags = $state.raw<ModelTag[]>([]);
  let query = $state("");
  let loaded = $state(false);
  let failure = $state<string | null>(null);
  /** The tag being removed, so its button waits. */
  let busy = $state<string | null>(null);
  let message = $state<string | null>(null);
  /** The last removal, for Undo. */
  let last = $state<{ id: number; tag: string } | null>(null);

  async function load(search: string = query): Promise<void> {
    failure = null;
    try {
      tags = (await getModelTags(search)).tags;
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      loaded = true;
    }
  }

  // Again as the search changes, a moment after typing stops.
  $effect(() => {
    const search = query;
    const timer = setTimeout(() => void load(search), 150);
    return () => {
      clearTimeout(timer);
    };
  });

  async function remove(tag: string): Promise<void> {
    busy = tag;
    message = null;
    try {
      const result = await removeModelTag(tag);
      last = { id: result.removal_id, tag };
      message = removedSummary(tag, result);
      await load();
    } catch (error) {
      last = null;
      message = `Couldn't remove “${tag}”: ${error instanceof Error ? error.message : String(error)}`;
    } finally {
      busy = null;
    }
  }

  async function undo(): Promise<void> {
    if (last === null) return;
    const { id, tag } = last;
    busy = tag;
    try {
      message = undoneSummary(tag, await undoRemoval(id));
      last = null;
      await load();
    } catch (error) {
      message = `Couldn't undo: ${error instanceof Error ? error.message : String(error)}`;
    } finally {
      busy = null;
    }
  }
</script>

<div class="title">
  <h1>Tags from the model</h1>
  {#if loaded && failure === null}
    <span class="muted">{tags.length} {tags.length === 1 ? "tag" : "tags"}</span>
  {/if}
</div>
<p class="muted intro">
  What the tagging model added, most used first. Removing one takes it off every photo the model
  gave it to, and from their files; photos whose file or a person has the same tag keep it.
</p>

{#if message !== null}
  <p class="message" role="status">
    {message}
    {#if last !== null}
      <button type="button" class="undo" disabled={busy !== null} onclick={undo}>Undo</button>
    {/if}
  </p>
{/if}

<input
  class="search"
  type="search"
  placeholder="Find a tag"
  aria-label="Find a tag"
  bind:value={query}
/>

{#if failure !== null}
  <p class="failure">The tags couldn't be loaded: {failure}</p>
{:else if !loaded}
  <p class="muted">Loading…</p>
{:else if tags.length === 0}
  <p class="muted">
    {query.trim()
      ? "No tag from the model starts with that."
      : "The model hasn't added any tags yet."}
  </p>
{:else}
  <ul class="tags">
    {#each tags as { tag, items } (tag)}
      <li>
        <span class="tag">{tag}</span>
        <span class="muted count">{items} {items === 1 ? "item" : "items"}</span>
        <button
          type="button"
          aria-label={`Remove ${tag}`}
          disabled={busy !== null}
          onclick={() => remove(tag)}>Remove</button
        >
      </li>
    {/each}
  </ul>
{/if}

<style>
  .title {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.5rem 1rem;
  }

  h1 {
    margin: 0;
    font-size: 1.5rem;
  }

  .muted {
    color: var(--muted);
  }

  .intro {
    max-width: 40rem;
    margin: 0.5rem 0 1rem;
    font-size: 0.875rem;
  }

  .failure {
    color: var(--alert);
  }

  .message {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 1rem;
    margin: 0 0 1rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    font-size: 0.875rem;
  }

  .search {
    box-sizing: border-box;
    width: 100%;
    max-width: 24rem;
    margin-bottom: 1rem;
    padding: 0.4rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--bg);
    color: inherit;
    font: inherit;
  }

  .tags {
    max-width: 40rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .tags li {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    padding: 0.5rem 0;
    border-bottom: 1px solid var(--border);
  }

  .tag {
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .count {
    font-size: 0.875rem;
    white-space: nowrap;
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
</style>
