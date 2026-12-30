/* The People page (plan §6.9 step 3), on the fake face model: it finds one face in
 * each photo, each unlike the rest, so most groups are one face. The desktop and
 * phone runs share the stack, so each names its people after its project. */
import { expect, test, type Locator, type Page } from "@playwright/test";

import { waitUntilProcessed } from "./stack";

async function openPeople(page: Page): Promise<void> {
  await page.goto("/");
  await page.locator("header").getByRole("link", { name: "People" }).click();
  await expect(page.getByRole("heading", { name: "People", level: 1 })).toBeVisible();
  await expect(page.getByText(/groups? of faces to name/)).toBeVisible();
}

/** How many groups the page says are left to name. */
async function groupsLeft(page: Page): Promise<number> {
  const text = await page.getByText(/groups? of faces to name/).textContent();
  return Number((text ?? "").trim().split(" ")[0]);
}

function groups(page: Page, faces: number): Locator {
  return page.getByRole("listitem", {
    name: `Group of ${String(faces)} face${faces === 1 ? "" : "s"}`,
    exact: true,
  });
}

test.beforeEach(async ({ request }) => {
  await waitUntilProcessed(request);
});

test("naming a group lists the person, and naming another after them joins them", async ({
  page,
  request,
}, info) => {
  const person = `Tester ${info.project.name}`;
  await openPeople(page);
  const before = await groupsLeft(page);

  const card = groups(page, 1).first();
  await expect(card.locator("img")).toHaveJSProperty("complete", true);
  expect(await card.locator("img").evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(160);
  await card.getByRole("combobox").fill(person);
  await card.getByRole("button", { name: "Name", exact: true }).click();

  await expect(
    page.getByRole("status").filter({ hasText: `Named 1 face ${person}.` }),
  ).toBeVisible();
  await expect.poll(() => groupsLeft(page)).toBe(before - 1);
  const named = page.getByRole("region", { name: "Named" });
  await expect(named.getByRole("listitem").filter({ hasText: person })).toContainText("1 face");

  // The same name, in other case, joins them: the page says so before naming.
  // Naming queues recognition, which may give them a face just like theirs and
  // take its group off the page (the specs share the stack, so which group is
  // named first varies). So wait for it, and read their count (#254).
  await waitUntilProcessed(request);
  await page.reload();
  await expect(page.getByText(/groups? of faces to name/)).toBeVisible();
  const next = groups(page, 1).first();
  await next.getByRole("combobox").fill(person.toUpperCase());
  const hint = next.getByText(new RegExp(`^Adds them to ${person} \\((\\d+) faces?\\)\\.$`));
  await expect(hint).toBeVisible();
  const had = Number(/\((\d+) face/.exec((await hint.textContent()) ?? "")?.[1]);
  await next.getByRole("button", { name: "Name", exact: true }).click();
  await expect(named.getByRole("listitem").filter({ hasText: person })).toContainText(
    `${String(had + 1)} faces`,
  );
});

test("merging two groups makes one, and a face split out makes its own", async ({ page }) => {
  await openPeople(page);
  const before = await groupsLeft(page);

  const singles = groups(page, 1);
  await singles.nth(0).getByRole("checkbox").check();
  await singles.nth(1).getByRole("checkbox").check();
  await page.getByRole("button", { name: "Merge 2 selected" }).click();

  await expect(
    page.getByRole("status").filter({ hasText: "Merged 2 cards: 2 faces." }),
  ).toBeVisible();
  await expect.poll(() => groupsLeft(page)).toBe(before - 1);

  // Split one face back out of a group of two.
  const pair = groups(page, 2).first();
  await pair
    .getByRole("button", { name: /^Face / })
    .first()
    .click();
  await expect(pair.getByRole("button", { name: /^Face / }).first()).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await pair.getByRole("button", { name: "Split out" }).click();

  await expect(
    page.getByRole("status").filter({ hasText: "Split 1 face into a card of their own." }),
  ).toBeVisible();
  await expect.poll(() => groupsLeft(page)).toBe(before);

  // A reload shows the same: the merge and split were kept.
  await page.reload();
  await expect.poll(() => groupsLeft(page)).toBe(before);
});

test("a face marked not a face leaves the page", async ({ page }) => {
  await openPeople(page);
  const before = await groupsLeft(page);

  const card = groups(page, 1).first();
  await card.getByRole("button", { name: /^Face / }).click();
  await card.getByRole("button", { name: "Not a face" }).click();

  await expect(
    page.getByRole("status").filter({ hasText: "Marked 1 face as not a face." }),
  ).toBeVisible();
  await expect.poll(() => groupsLeft(page)).toBe(before - 1);
  await page.reload();
  await expect.poll(() => groupsLeft(page)).toBe(before - 1);
});

test("on a desktop, dragging a group onto another merges them", async ({ page }, info) => {
  test.skip(info.project.name !== "desktop", "Dragging is for a mouse");
  await openPeople(page);
  const before = await groupsLeft(page);

  const singles = groups(page, 1);
  await singles.nth(1).dragTo(singles.nth(0));

  await expect(
    page.getByRole("status").filter({ hasText: "Merged 2 cards: 2 faces." }),
  ).toBeVisible();
  await expect.poll(() => groupsLeft(page)).toBe(before - 1);
});

test("a person's view renames them, and a face un-named goes back to name", async ({
  page,
}, info) => {
  const person = `Viewed ${info.project.name}`;
  await openPeople(page);
  // Two groups of one face, both named after the person.
  for (let n = 0; n < 2; n++) {
    const card = groups(page, 1).first();
    await card.getByRole("combobox").fill(person);
    await card.getByRole("button", { name: "Name", exact: true }).click();
    await expect(
      page.getByRole("region", { name: "Named" }).getByRole("link", { name: new RegExp(person) }),
    ).toContainText(n === 0 ? "1 face" : "2 faces");
  }
  const before = await groupsLeft(page);

  await page
    .getByRole("region", { name: "Named" })
    .getByRole("link", { name: new RegExp(person) })
    .click();
  await expect(page.getByRole("heading", { name: person, level: 1 })).toBeVisible();
  await page.getByRole("textbox", { name: "Name" }).fill(`${person} Renamed`);
  await page.getByRole("button", { name: "Rename" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: `Renamed to ${person} Renamed.` }),
  ).toBeVisible();
  await expect(page.getByRole("heading", { name: `${person} Renamed`, level: 1 })).toBeVisible();

  await page
    .getByRole("button", { name: /^Face / })
    .first()
    .click();
  await page.getByRole("button", { name: `Not ${person} Renamed` }).click();
  await expect(page.getByRole("status").filter({ hasText: "1 face back to name" })).toBeVisible();

  await page.getByRole("link", { name: "← People" }).click();
  await expect.poll(() => groupsLeft(page)).toBe(before + 1);
});

/** Close "Is this also NAME?" if naming found a card like them: the stack has a
 * few faces in two pictures, so a card named may have a twin. */
async function stopAsking(page: Page): Promise<void> {
  await expect(page.getByRole("dialog", { name: /^Looking for more of / })).toBeHidden();
  const asking = page.getByRole("dialog", { name: /^Is this also / });
  if (await asking.isVisible()) await asking.getByRole("button", { name: "Stop asking" }).click();
  await expect(asking).toBeHidden();
}

test("a near miss of a name is offered as Did you mean", async ({ page }, info) => {
  const person = `Snapped ${info.project.name}`;
  await openPeople(page);
  const first = groups(page, 1).first();
  await first.getByRole("combobox").fill(person);
  await first.getByRole("button", { name: "Name", exact: true }).click();
  await expect(
    page.getByRole("status").filter({ hasText: `Named 1 face ${person}.` }),
  ).toBeVisible();
  await stopAsking(page);

  const card = groups(page, 1).first();
  const field = card.getByRole("combobox");
  await field.fill(person.replace("Snapped", "Snaped"));
  await card.getByRole("button", { name: `Did you mean ${person}?` }).click();
  await expect(field).toHaveValue(person);
  await expect(card.getByText(`Adds them to ${person} (1 face).`)).toBeVisible();
});

test("Don't recognise is turned on in a person's view, and stays on", async ({ page }, info) => {
  // #234: for a pet, whose faces recognition shouldn't look for.
  const person = `Pet ${info.project.name}`;
  await openPeople(page);
  const card = groups(page, 1).first();
  await card.getByRole("combobox").fill(person);
  await card.getByRole("button", { name: "Name", exact: true }).click();
  await page
    .getByRole("region", { name: "Named" })
    .getByRole("link", { name: new RegExp(person) })
    .click();
  const toggle = page.getByRole("checkbox", { name: `Don't recognise ${person}` });
  await expect(toggle).not.toBeChecked();

  await toggle.check();
  await expect(
    page.getByRole("status").filter({ hasText: `Recognition won't look for ${person}` }),
  ).toBeVisible();
  await page.reload();
  await expect(page.getByRole("checkbox", { name: `Don't recognise ${person}` })).toBeChecked();

  await page.getByRole("checkbox", { name: `Don't recognise ${person}` }).uncheck();
  await expect(
    page.getByRole("status").filter({ hasText: `Recognition will look for ${person} again.` }),
  ).toBeVisible();
});

test("on a wide window the groups fill its width", async ({ page }, info) => {
  test.skip(info.project.name === "phone", "the width is a desktop's");
  await page.setViewportSize({ width: 1920, height: 1080 });
  await openPeople(page);
  const columns = await page
    .locator("ul.cards")
    .evaluate((list) => getComputedStyle(list).gridTemplateColumns.split(" ").length);
  expect(columns).toBeGreaterThanOrEqual(5);
});

test("a bar pinned to the window merges groups picked far apart, and Clear unpicks them", async ({
  page,
}) => {
  await openPeople(page);
  const bar = page.getByRole("group", { name: "Groups picked to merge" });
  await expect(bar).toBeHidden();
  const singles = groups(page, 1);

  await singles.first().getByRole("checkbox").check();
  await expect(bar).toContainText("1 selected");
  await expect(bar.getByRole("button", { name: "Merge selected" })).toBeDisabled();
  const last = singles.last();
  await last.scrollIntoViewIfNeeded();
  await last.getByRole("checkbox").check();
  await expect(bar).toBeInViewport();
  await bar.getByRole("button", { name: "Clear" }).click();
  await expect(bar).toBeHidden();
  expect(await page.getByRole("checkbox", { checked: true }).count()).toBe(0);

  const before = await groupsLeft(page);
  const crop = await singles.first().locator("img").getAttribute("src");
  await singles.first().getByRole("checkbox").check();
  await last.scrollIntoViewIfNeeded();
  await last.getByRole("checkbox").check();
  await expect(bar).toBeInViewport();
  await bar.getByRole("button", { name: "Merge 2 selected" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "Merged 2 cards: 2 faces." }),
  ).toBeVisible();
  await expect.poll(() => groupsLeft(page)).toBe(before - 1);
  await expect(bar).toBeHidden();

  // Split them apart again: the specs after this one share the stack, and need
  // its groups of one face (#254).
  const pair = groups(page, 2).filter({ has: page.locator(`img[src="${String(crop)}"]`) });
  await pair
    .getByRole("button", { name: /^Face / })
    .first()
    .click();
  await pair.getByRole("button", { name: "Split out" }).click();
  await expect.poll(() => groupsLeft(page)).toBe(before);
});

test("the counts follow the worker: read again when recognition finishes", async ({
  page,
  request,
}) => {
  // #258. The spec plays the event stream: one activity, then the same with
  // recognition finished again. The count it then reads is the spec's too.
  const activity = (await (await request.get("/api/activity")).json()) as {
    stages: { stage: string; last_finished_at: string | null }[];
  };
  const finished = (at: string) => ({
    ...activity,
    stages: activity.stages.map((stage) =>
      stage.stage === "recognize" ? { ...stage, last_finished_at: at } : stage,
    ),
  });
  // The stream ends after each message, and the browser opens it again 200 ms later.
  let again = false;
  await page.route("**/api/events", (route) => {
    const body = finished(again ? "2026-12-30T10:05:00Z" : "2026-12-30T10:00:00Z");
    return route.fulfill({
      contentType: "text/event-stream",
      body: `retry: 200\ndata: ${JSON.stringify(body)}\n\n`,
    });
  });
  await openPeople(page);
  const before = await groupsLeft(page);
  await page.route("**/api/faces/clusters?offset=0&limit=1&faces=0*", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { total: number };
    await route.fulfill({ response, json: { ...body, total: before + 100 } });
  });
  again = true;

  await expect.poll(() => groupsLeft(page)).toBe(before + 100);
});
