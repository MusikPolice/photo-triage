<script lang="ts">
  /* The Quality page's Tune panel (plan §6.8): a slider for each weight and the two
   * thresholds. As they move it previews how many items would be flagged, by
   * reason; Save stores them for everyone, Reset goes back to the env defaults. */
  import {
    formatSetting,
    getPreview,
    getQualitySettings,
    previewSummary,
    reasonLabel,
    resetQualitySettings,
    sameTuning,
    saveQualitySettings,
    SIGNAL_LABELS,
    SIGNALS,
    tuningProblem,
    type QualityPreview,
    type QualitySettingsView,
    type Tuning,
  } from "./lib/quality";

  interface Props {
    /** After a save or a reset: the queue has changed. */
    onChanged: () => void;
  }

  const { onChanged }: Props = $props();

  /** How long the sliders rest before the preview is asked for. */
  const PREVIEW_DELAY_MS = 150;

  let view = $state.raw<QualitySettingsView | null>(null);
  let draft = $state<Tuning | null>(null);
  let preview = $state.raw<QualityPreview | null>(null);
  let failure = $state<string | null>(null);
  let busy = $state(false);

  const problem = $derived(draft === null ? null : tuningProblem(draft));
  const changed = $derived(view !== null && draft !== null && !sameTuning(draft, view.in_force));
  const atDefaults = $derived(view !== null && view.saved_by === null);

  function adopt(next: QualitySettingsView): void {
    view = next;
    draft = structuredClone(next.in_force);
  }

  $effect(() => {
    getQualitySettings()
      .then(adopt)
      .catch((error: unknown) => {
        failure = error instanceof Error ? error.message : String(error);
      });
  });

  // Preview the draft once the sliders rest; only the latest answer counts.
  let asked = 0;
  $effect(() => {
    if (draft === null || problem !== null) {
      preview = null;
      return;
    }
    const candidate = $state.snapshot(draft);
    const ask = ++asked;
    const timer = setTimeout(() => {
      getPreview(candidate)
        .then((found) => {
          if (ask === asked) preview = found;
        })
        .catch((error: unknown) => {
          if (ask === asked) failure = error instanceof Error ? error.message : String(error);
        });
    }, PREVIEW_DELAY_MS);
    return () => {
      clearTimeout(timer);
    };
  });

  async function run(action: () => Promise<QualitySettingsView>): Promise<void> {
    busy = true;
    failure = null;
    try {
      adopt(await action());
      onChanged();
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      busy = false;
    }
  }
</script>

{#if failure !== null}
  <p class="failure">{failure}</p>
{/if}
{#if draft === null || view === null}
  <p class="muted">Loading…</p>
{:else}
  <div class="panel">
    <fieldset>
      <legend>Weights</legend>
      {#each SIGNALS as signal (signal)}
        <label>
          <span>{SIGNAL_LABELS[signal]}</span>
          <input type="range" min="0" max="1" step="0.05" bind:value={draft.weights[signal]} />
          <output>{formatSetting(draft.weights[signal])}</output>
        </label>
      {/each}
    </fieldset>
    <fieldset>
      <legend>Thresholds</legend>
      <label>
        <span>Quality below</span>
        <input type="range" min="0" max="1" step="0.01" bind:value={draft.quality_threshold} />
        <output>{formatSetting(draft.quality_threshold)}</output>
      </label>
      <label>
        <span>Junk above</span>
        <input type="range" min="0" max="1" step="0.01" bind:value={draft.junk_threshold} />
        <output>{formatSetting(draft.junk_threshold)}</output>
      </label>
    </fieldset>

    <section class="preview" aria-label="Preview" aria-live="polite">
      {#if problem !== null}
        <p class="failure">{problem}</p>
      {:else if preview === null}
        <p class="muted">Counting…</p>
      {:else}
        <p class="count">{previewSummary(preview.flagged)}</p>
        {#if preview.reasons.length > 0}
          <ul>
            {#each preview.reasons as { reason, count } (reason)}
              <li><span>{reasonLabel(reason)}</span> <span class="n">{count}</span></li>
            {/each}
          </ul>
        {/if}
      {/if}
    </section>

    <div class="buttons">
      <button
        type="button"
        class="primary"
        disabled={busy || !changed || problem !== null}
        onclick={() => {
          if (draft !== null) {
            const tuning = $state.snapshot(draft);
            void run(() => saveQualitySettings(tuning));
          }
        }}>Save</button
      >
      <button
        type="button"
        disabled={busy || (atDefaults && !changed)}
        onclick={() => {
          void run(() => resetQualitySettings());
        }}>Reset</button
      >
      <span class="muted note">
        {atDefaults
          ? "Using the defaults from the environment."
          : `Saved by ${view.saved_by ?? "someone"}.`}
      </span>
    </div>
  </div>
{/if}

<style>
  .muted {
    color: var(--muted);
  }

  .failure {
    color: var(--alert);
  }

  .panel {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr));
    gap: 0.75rem 1.5rem;
    font-size: 0.875rem;
  }

  fieldset {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    margin: 0;
    padding: 0;
    border: none;
  }

  legend {
    margin-bottom: 0.25rem;
    padding: 0;
    font-weight: 600;
  }

  label {
    display: grid;
    grid-template-columns: 6.5rem 1fr 2.5rem;
    align-items: center;
    gap: 0.5rem;
  }

  input[type="range"] {
    width: 100%;
    margin: 0;
    accent-color: var(--fg);
  }

  output {
    font-variant-numeric: tabular-nums;
    text-align: right;
  }

  .preview p {
    margin: 0;
  }

  .count {
    font-weight: 600;
  }

  .preview ul {
    margin: 0.25rem 0 0;
    padding: 0;
    list-style: none;
  }

  .preview li {
    display: flex;
    justify-content: space-between;
    max-width: 16rem;
  }

  .n {
    font-variant-numeric: tabular-nums;
  }

  .buttons {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
    align-self: end;
  }

  button {
    min-height: 2.25rem;
    padding: 0.35rem 1rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    color: inherit;
    font: inherit;
    cursor: pointer;
  }

  button.primary {
    color: var(--bg);
    background: var(--fg);
    border-color: var(--fg);
  }

  button:disabled {
    cursor: default;
    opacity: 0.5;
  }

  .note {
    font-size: 0.8125rem;
  }
</style>
