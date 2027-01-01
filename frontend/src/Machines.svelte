<script lang="ts">
  /* Other machines that tag photos for the NUC (plan §6.6): what each is doing, and
   * adding or revoking one. A new machine's key is shown once, in the command to run
   * on it. */
  import {
    addMachine,
    getMachines,
    machineState,
    revokeMachine,
    type MachineAdded,
    type MachineInfo,
  } from "./lib/machines";

  let machines = $state.raw<MachineInfo[]>([]);
  let loaded = $state(false);
  let failure = $state<string | null>(null);
  let adding = $state(false);
  let name = $state("");
  let busy = $state(false);
  /** The machine just added, whose key is shown once. */
  let added = $state<MachineAdded | null>(null);

  async function load(): Promise<void> {
    try {
      machines = (await getMachines()).machines;
      failure = null;
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      loaded = true;
    }
  }

  // Again every 20 s, as machines report in.
  $effect(() => {
    void load();
    const timer = setInterval(() => void load(), 20_000);
    return () => {
      clearInterval(timer);
    };
  });

  async function add(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!name.trim()) return;
    busy = true;
    try {
      added = await addMachine(name.trim());
      name = "";
      adding = false;
      await load();
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      busy = false;
    }
  }

  async function revoke(machine: MachineInfo): Promise<void> {
    if (!window.confirm(`Revoke ${machine.name}? Its agent stops getting work.`)) return;
    busy = true;
    try {
      machines = (await revokeMachine(machine.id)).machines;
      if (added?.id === machine.id) added = null;
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    } finally {
      busy = false;
    }
  }
</script>

<section class="machines" aria-labelledby="machines-heading">
  <div class="head">
    <h2 id="machines-heading">Machines</h2>
    {#if !adding}
      <button type="button" onclick={() => (adding = true)}>Add a machine</button>
    {/if}
  </div>
  <p class="muted intro">
    Other computers that tag photos for this one while they're free, such as a desktop with a
    graphics card.
  </p>

  {#if adding}
    <form class="add" onsubmit={add}>
      <label>
        Name
        <input type="text" bind:value={name} maxlength="100" placeholder="e.g. Living room PC" />
      </label>
      <button type="submit" disabled={busy || !name.trim()}>Add</button>
      <button type="button" onclick={() => (adding = false)}>Cancel</button>
    </form>
  {/if}

  {#if added !== null}
    <div class="key" role="status">
      <p>
        <strong>{added.name}</strong> is added. Run this on it; the key is shown only now:
      </p>
      <pre>{added.command}</pre>
      <button type="button" onclick={() => (added = null)}>Done</button>
    </div>
  {/if}

  {#if failure !== null}
    <p class="failure">{failure}</p>
  {:else if loaded && machines.length === 0}
    <p class="muted">None yet.</p>
  {:else}
    <ul>
      {#each machines as machine (machine.id)}
        <li>
          <div class="info">
            <span class="name">{machine.name}</span>
            <span class="state state-{machine.state.replace(' ', '-')}"
              >{machineState(machine)}</span
            >
            {#if machine.gpu}<span class="muted gpu">{machine.gpu}</span>{/if}
          </div>
          <button
            type="button"
            aria-label={`Revoke ${machine.name}`}
            disabled={busy}
            onclick={() => revoke(machine)}>Revoke</button
          >
        </li>
      {/each}
    </ul>
  {/if}
</section>

<style>
  .machines {
    margin-top: 1.25rem;
  }

  .head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem 1rem;
  }

  /* As the Activity page's own section headings. */
  h2 {
    margin: 0;
    font-size: 0.875rem;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }

  .muted {
    color: var(--muted);
  }

  .intro {
    margin: 0.25rem 0 0.75rem;
    font-size: 0.875rem;
  }

  .failure {
    color: var(--alert);
  }

  .add {
    display: flex;
    flex-wrap: wrap;
    align-items: end;
    gap: 0.5rem;
    margin-bottom: 0.75rem;
  }

  .add label {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    font-size: 0.875rem;
  }

  .add input {
    padding: 0.3rem 0.5rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--bg);
    color: inherit;
    font: inherit;
  }

  .key {
    margin-bottom: 0.75rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--header-bg);
    font-size: 0.875rem;
  }

  .key p {
    margin: 0 0 0.5rem;
  }

  .key pre {
    margin: 0 0 0.5rem;
    padding: 0.5rem;
    overflow-x: auto;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    border: 1px solid var(--border);
    border-radius: 0.25rem;
    background: var(--bg);
  }

  ul {
    margin: 0;
    padding: 0;
    list-style: none;
  }

  li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.5rem 0;
    border-bottom: 1px solid var(--border);
  }

  .info {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.25rem 0.75rem;
    min-width: 0;
  }

  .name {
    font-weight: 600;
  }

  .state,
  .gpu {
    font-size: 0.875rem;
  }

  .state-not-seen {
    color: var(--muted);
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
