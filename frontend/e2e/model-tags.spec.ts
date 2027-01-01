import { expect, test } from "@playwright/test";

import type { ModelTags } from "../src/lib/model-tags";
import { waitUntilProcessed } from "./stack";

test("the model's tags are listed, and one is removed from every item and put back", async ({
  page,
  request,
}) => {
  await waitUntilProcessed(request);
  const listed = ((await (await request.get("/api/model-tags")).json()) as ModelTags).tags;
  // The fake tagger gives every item "fake" and its nearest colour.
  const fake = listed.find((t) => t.tag === "fake");
  expect(fake?.items).toBeGreaterThan(0);
  // The least used, so the specs sharing the stack lose as little as possible.
  const target = listed[listed.length - 1];
  if (target === undefined) throw new Error("The model added no tags");

  // Reached from the Activity page's tagging row.
  await page.goto("/activity");
  await page.getByRole("link", { name: "Tags from the model" }).first().click();
  await expect(page.getByRole("heading", { name: "Tags from the model" })).toBeVisible();
  const row = page.getByRole("listitem").filter({ hasText: target.tag });
  await expect(row.first()).toContainText(`${String(target.items)} item`);

  await page.getByRole("button", { name: `Remove ${target.tag}`, exact: true }).click();
  const status = page.getByRole("status");
  await expect(status).toContainText(`Removed “${target.tag}”`);
  await expect(page.getByRole("button", { name: `Remove ${target.tag}`, exact: true })).toHaveCount(
    0,
  );

  await status.getByRole("button", { name: "Undo" }).click();
  await expect(status).toContainText(`“${target.tag}” is back on`);
  await expect(
    page.getByRole("button", { name: `Remove ${target.tag}`, exact: true }),
  ).toBeVisible();

  // Searching narrows the list from the start of each tag.
  await page.getByRole("searchbox", { name: "Find a tag" }).fill("fak");
  await expect(page.getByRole("button", { name: /^Remove / })).toHaveCount(1);
  await expect(page.getByRole("button", { name: "Remove fake", exact: true })).toBeVisible();
});
