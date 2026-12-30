/* "Is this also NAME?" after naming a card (plan §6.9 step 3, #232), asked in a modal.
 * The fake face model gives every face its own vector, so naming suggests nothing:
 * the spec answers the suggestions request itself (`page.route`) with other real
 * cards on the page, whose crops load, and answering and undoing go to the real
 * backend. The answers themselves are the integration tests'
 * (`test_suggestion_answers.py`). */
import { expect, test, type Page } from "@playwright/test";

import { waitUntilProcessed } from "./stack";

interface Card {
  id: number;
  size: number;
  face_ids: number[];
}

test.beforeEach(async ({ request }) => {
  await waitUntilProcessed(request);
});

/** The people these tests name, by the start of their names. */
const NAMED_HERE = /^(Suggested|Waited|Alone) /;

// Un-name them again: the specs share the stack's few groups of one face, and the
// phone run comes after the desktop one (#254).
test.afterEach(async ({ request }) => {
  const people = (await (await request.get("/api/people")).json()) as {
    id: number;
    name: string;
  }[];
  for (const person of people.filter((p) => NAMED_HERE.test(p.name))) {
    const unnamed = await request.post(`/api/people/${String(person.id)}/unname`);
    expect(unnamed.ok()).toBe(true);
  }
});

test("naming a card asks about others in a modal, which can be answered, undone and stopped", async ({
  page,
  request,
}, info) => {
  const person = `Suggested ${info.project.name}`;
  const page1 = (await (await request.get("/api/faces/clusters")).json()) as { clusters: Card[] };
  const singles = page1.clusters.filter((card) => card.size === 1);
  expect(singles.length).toBeGreaterThanOrEqual(3);
  const [toName, ...others] = singles;
  const suggested = others.slice(0, 2).map((card, n) => ({ card, similarity: 0.5 - n / 10 }));
  await page.route("**/api/people/*/suggestions", (route) => route.fulfill({ json: suggested }));

  await page.goto("/");
  await page.locator("header").getByRole("link", { name: "People" }).click();
  const left = page.getByText(/groups? of faces to name/);
  await expect(left).toBeVisible();
  const before = Number(((await left.textContent()) ?? "").trim().split(" ")[0]);
  const card = page.getByRole("listitem", { name: "Group of 1 face", exact: true }).first();
  await expect(card.locator("img")).toHaveAttribute(
    "src",
    `/api/faces/${String(toName?.face_ids[0])}/crop`,
  );
  await card.getByRole("combobox").fill(person);
  await card.getByRole("button", { name: "Name", exact: true }).click();

  const dialog = page.getByRole("dialog", { name: `Is this also ${person}?` });
  await expect(dialog).toBeVisible();
  await expect(dialog).toBeFocused();
  await expect(dialog.getByText("1 of 2")).toBeVisible();
  await expect(dialog.locator("img")).toHaveJSProperty("complete", true);

  await dialog.getByRole("button", { name: `Yes, ${person}` }).click();
  await expect(dialog.getByText("2 of 2")).toBeVisible();
  await dialog.getByRole("button", { name: /^Undo/ }).click();
  await expect(dialog.getByText("1 of 2")).toBeVisible();
  // Its faces load again before it can be answered (#256).
  await expect(dialog.getByRole("button", { name: /^No/ })).toBeEnabled();

  if (info.project.name === "desktop") await page.keyboard.press("n");
  else await dialog.getByRole("button", { name: /^No/ }).click();
  await expect(dialog.getByText("2 of 2")).toBeVisible();

  await dialog.getByRole("button", { name: "Stop asking" }).click();
  await expect(dialog).toBeHidden();
  // Only the card named is gone: the yes was undone, the no and the one not asked
  // about stay to be named.
  await expect
    .poll(async () => Number(((await left.textContent()) ?? "").trim().split(" ")[0]))
    .toBe(before - 1);
});

/** Answers the suggestions request only once `release` is called, as a slow
 * search on the real library does (#249). */
async function heldSuggestions(page: Page, json: unknown): Promise<() => void> {
  let release = (): void => undefined;
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/people/*/suggestions", async (route) => {
    await released;
    await route.fulfill({ json });
  });
  return release;
}

async function nameFirstSingle(page: Page, person: string): Promise<void> {
  const card = page.getByRole("listitem", { name: "Group of 1 face", exact: true }).first();
  await card.getByRole("combobox").fill(person);
  await card.getByRole("button", { name: "Name", exact: true }).click();
}

test("the modal opens at once and blocks the page while it looks for more", async ({
  page,
  request,
}, info) => {
  const person = `Waited ${info.project.name}`;
  const page1 = (await (await request.get("/api/faces/clusters")).json()) as { clusters: Card[] };
  const others = page1.clusters.filter((card) => card.size === 1).slice(1, 3);
  const release = await heldSuggestions(
    page,
    others.map((card, n) => ({ card, similarity: 0.5 - n / 10 })),
  );

  await page.goto("/");
  await page.locator("header").getByRole("link", { name: "People" }).click();
  await expect(page.getByText(/groups? of faces to name/)).toBeVisible();
  await nameFirstSingle(page, person);

  const looking = page.getByRole("dialog", { name: `Looking for more of ${person}…` });
  await expect(looking).toBeVisible();
  await expect(looking.getByRole("status")).toContainText(`faces like ${person}'s`);
  // Modal: the cards behind it can't be used until it closes.
  expect(await page.evaluate(() => document.querySelector("dialog:modal") !== null)).toBe(true);

  release();
  const asking = page.getByRole("dialog", { name: `Is this also ${person}?` });
  await expect(asking).toBeVisible();
  await expect(asking.getByText("1 of 2")).toBeVisible();
  await asking.getByRole("button", { name: "Stop asking" }).click();
  await expect(asking).toBeHidden();
});

test("with nothing alike the modal closes and says so; Skip stops waiting", async ({
  page,
}, info) => {
  const person = `Alone ${info.project.name}`;
  const release = await heldSuggestions(page, []);

  await page.goto("/");
  await page.locator("header").getByRole("link", { name: "People" }).click();
  await expect(page.getByText(/groups? of faces to name/)).toBeVisible();
  await nameFirstSingle(page, person);
  const looking = page.getByRole("dialog", { name: `Looking for more of ${person}…` });
  await expect(looking).toBeVisible();
  release();
  await expect(looking).toBeHidden();
  await expect(page.getByText(`No other cards look like ${person}.`)).toBeVisible();

  // Skipped while looking: a late answer doesn't open it again.
  await page.unroute("**/api/people/*/suggestions");
  const later = `${person} again`;
  const releaseLater = await heldSuggestions(page, [
    { card: { id: 1, size: 1, face_ids: [1] }, similarity: 0.5 },
  ]);
  await nameFirstSingle(page, later);
  const waiting = page.getByRole("dialog", { name: `Looking for more of ${later}…` });
  await expect(waiting).toBeVisible();
  await waiting.getByRole("button", { name: /^Skip/ }).click();
  await expect(waiting).toBeHidden();
  const answered = page.waitForResponse("**/api/people/*/suggestions");
  releaseLater();
  await answered;
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByText(`No other cards look like ${later}.`)).toHaveCount(0);
});

test("a suggested card the worker emptied meanwhile is skipped, not shown empty", async ({
  page,
  request,
}, info) => {
  const person = `Suggested changed ${info.project.name}`;
  const page1 = (await (await request.get("/api/faces/clusters")).json()) as { clusters: Card[] };
  const [kept, emptied] = page1.clusters.filter((card) => card.size === 1).slice(1, 3);
  if (kept === undefined || emptied === undefined) throw new Error("Too few groups of one face");
  // Re-clustering moved the faces of one card elsewhere, so the backend has none left
  // for it; another card went away altogether, so the backend answers 404 (#256).
  const gone = { id: 2 ** 30, size: 1, face_ids: emptied.face_ids };
  const suggested = [kept, emptied, gone].map((card, n) => ({ card, similarity: 0.5 - n / 10 }));
  await page.route("**/api/people/*/suggestions", (route) => route.fulfill({ json: suggested }));
  await page.route(`**/api/faces/clusters/${String(emptied.id)}/faces?*`, (route) =>
    route.fulfill({ json: [] }),
  );

  await page.goto("/");
  await page.locator("header").getByRole("link", { name: "People" }).click();
  await expect(page.getByText(/groups? of faces to name/)).toBeVisible();
  await nameFirstSingle(page, person);

  const dialog = page.getByRole("dialog", { name: `Is this also ${person}?` });
  await expect(dialog.getByText("1 of 3")).toBeVisible();
  await expect(dialog.locator("img")).toHaveJSProperty("complete", true);
  await dialog.getByRole("button", { name: /^Skip/ }).click();

  await expect(dialog).toBeHidden();
  await expect(page.getByText("2 groups changed while you were answering.")).toBeVisible();
});

test("answering about a card not on the page keeps the groups count right, and Undo too", async ({
  page,
  request,
}, info) => {
  const person = `Suggested elsewhere ${info.project.name}`;
  const page1 = (await (await request.get("/api/faces/clusters")).json()) as { clusters: Card[] };
  const [elsewhere, next] = page1.clusters.filter((card) => card.size === 1).slice(1, 3);
  if (elsewhere === undefined || next === undefined) throw new Error("Too few groups of one face");
  // The card is further down than the page has loaded: leave it out of the cards
  // the page shows. The counts come from the backend as they are (#258).
  await page.route("**/api/faces/clusters?offset=0&limit=30*", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { clusters: Card[] };
    await route.fulfill({
      response,
      json: { ...body, clusters: body.clusters.filter((card) => card.id !== elsewhere.id) },
    });
  });
  await page.route("**/api/people/*/suggestions", (route) =>
    route.fulfill({
      json: [
        { card: elsewhere, similarity: 0.5 },
        { card: next, similarity: 0.4 },
      ],
    }),
  );

  await page.goto("/");
  await page.locator("header").getByRole("link", { name: "People" }).click();
  const left = page.getByText(/groups? of faces to name/);
  await expect(left).toBeVisible();
  const count = async () => Number(((await left.textContent()) ?? "").trim().split(" ")[0]);
  const before = await count();
  await nameFirstSingle(page, person);

  const dialog = page.getByRole("dialog", { name: `Is this also ${person}?` });
  await expect(dialog.getByText("1 of 2")).toBeVisible();
  await expect.poll(count).toBe(before - 1);
  await expect(dialog.locator("img")).toHaveJSProperty("complete", true);
  await dialog.getByRole("button", { name: `Yes, ${person}` }).click();
  await expect(dialog.getByText("2 of 2")).toBeVisible();
  await expect.poll(count).toBe(before - 2);
  await dialog.getByRole("button", { name: /^Undo/ }).click();
  await expect(dialog.getByText("1 of 2")).toBeVisible();
  await expect.poll(count).toBe(before - 1);
  await dialog.getByRole("button", { name: "Stop asking" }).click();
  await expect(dialog).toBeHidden();
});
