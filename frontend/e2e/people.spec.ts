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
  const next = groups(page, 1).first();
  await next.getByRole("combobox").fill(person.toUpperCase());
  await expect(next.getByText(`Adds them to ${person} (1 face).`)).toBeVisible();
  await next.getByRole("button", { name: "Name", exact: true }).click();
  await expect(named.getByRole("listitem").filter({ hasText: person })).toContainText("2 faces");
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
