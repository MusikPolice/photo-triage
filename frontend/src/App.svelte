<script lang="ts">
  import Activity from "./Activity.svelte";
  import Confirm from "./Confirm.svelte";
  import Duplicates from "./Duplicates.svelte";
  import Home from "./Home.svelte";
  import ModelTags from "./ModelTags.svelte";
  import People from "./People.svelte";
  import Quality from "./Quality.svelte";
  import StatusIndicator from "./StatusIndicator.svelte";
  import Trash from "./Trash.svelte";
  import WriteLog from "./WriteLog.svelte";
  import { ActivityFeed } from "./lib/activity.svelte";
  import { itemFromSearch, withItem } from "./lib/item";
  import { inAppPath, parseRoute, ROUTE_HREF } from "./lib/route";

  let pathname = $state(location.pathname);
  let search = $state(location.search);
  const route = $derived(parseRoute(pathname));
  /** The item open in the lightbox, from `?item=`, so a reload reopens it. */
  const openItem = $derived(route === "home" ? itemFromSearch(search) : null);

  function readLocation(): void {
    pathname = location.pathname;
    search = location.search;
  }

  /** History entries the lightbox pushed, so closing it goes back to the map. */
  const LIGHTBOX_STATE = "lightbox";

  function openLightbox(itemId: number): void {
    // Each item opened from the map is its own entry; one opened from another
    // (the neighbours, later) replaces it, so back always returns to the map.
    const url = location.pathname + withItem(location.search, itemId);
    if (history.state === LIGHTBOX_STATE) history.replaceState(LIGHTBOX_STATE, "", url);
    else history.pushState(LIGHTBOX_STATE, "", url);
    readLocation();
  }

  function closeLightbox(): void {
    if (history.state === LIGHTBOX_STATE) {
      history.back(); // popstate reads the location
    } else {
      // Opened by a link or a reload: there's no map entry behind it to go back to.
      history.replaceState(null, "", location.pathname + withItem(location.search, null));
      readLocation();
    }
  }

  /** Show another page, as a link within the app would. */
  function navigate(path: string): void {
    history.pushState(null, "", path);
    readLocation();
  }

  /** Follow links within the app without reloading it. */
  function followLink(event: MouseEvent): void {
    const link = event.target instanceof Element ? event.target.closest("a") : null;
    if (link === null) return;
    const path = inAppPath({ ...pick(event), link }, location.origin);
    if (path === null) return;
    event.preventDefault();
    if (path !== location.pathname + location.search + location.hash) {
      history.pushState(null, "", path);
    }
    readLocation();
  }

  function pick(event: MouseEvent) {
    const { button, metaKey, ctrlKey, shiftKey, altKey, defaultPrevented } = event;
    return { button, metaKey, ctrlKey, shiftKey, altKey, defaultPrevented };
  }

  // One feed for the whole app, since the header shows it on every view.
  const feed = new ActivityFeed();
  $effect(() => {
    feed.start();
    return () => {
      feed.stop();
    };
  });
</script>

<svelte:window onclick={followLink} onpopstate={readLocation} />

<header>
  <a class="name" href={ROUTE_HREF.home}>photo-triage</a>
  <nav>
    <a
      class="link"
      href={ROUTE_HREF.duplicates}
      aria-current={route === "duplicates" ? "page" : undefined}>Duplicates</a
    >
    <a
      class="link"
      href={ROUTE_HREF.people}
      aria-current={route === "people" || route === "confirm" ? "page" : undefined}>People</a
    >
    <a
      class="link"
      href={ROUTE_HREF.quality}
      aria-current={route === "quality" ? "page" : undefined}>Quality</a
    >
    <a class="link" href={ROUTE_HREF.trash} aria-current={route === "trash" ? "page" : undefined}
      >Trash</a
    >
    <StatusIndicator {feed} />
  </nav>
</header>

<main class:full={route === "home"}>
  <!-- Alphabetical after home, so PRs adding different pages edit different lines. -->
  {#if route === "home"}
    <Home {feed} {openItem} onOpen={openLightbox} onClose={closeLightbox} />
  {:else if route === "activity"}
    <Activity {feed} />
  {:else if route === "confirm"}
    <Confirm />
  {:else if route === "duplicates"}
    <Duplicates />
  {:else if route === "people"}
    <People {search} onNavigate={navigate} {feed} />
  {:else if route === "quality"}
    <Quality />
  {:else if route === "tags"}
    <ModelTags />
  {:else if route === "trash"}
    <Trash />
  {:else if route === "writes"}
    <WriteLog />
  {:else}
    <h1>No page here</h1>
    <p><a href={ROUTE_HREF.home}>Back to your library</a></p>
  {/if}
</main>

<style>
  header {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 0.5rem 1rem;
    padding: 0.75rem 1rem;
    background: var(--header-bg);
    border-bottom: 1px solid var(--border);
  }

  .name {
    color: inherit;
    font-weight: 600;
    white-space: nowrap;
    text-decoration: none;
  }

  nav {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 1rem;
  }

  .link {
    color: inherit;
    font-size: 0.875rem;
    text-decoration: none;
  }

  .link:hover,
  .link[aria-current="page"] {
    text-decoration: underline;
    text-underline-offset: 0.25em;
  }

  /* Every page uses the window's full width; grids add columns as it widens (#250).
   * Prose keeps a readable line length instead. */
  main {
    padding: 1rem;
  }

  main :global(p) {
    max-width: 48rem;
  }

  /* The map fills the screen under the header. */
  main.full {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-height: 0;
    max-width: none;
    padding: 0;
  }
</style>
