import { expect, test } from "@playwright/test";

import { waitUntilProcessed } from "./stack";

test("a machine is added with a key shown once, reports in, and is revoked", async ({
  page,
  request,
}, testInfo) => {
  await waitUntilProcessed(request);
  // Each width adds its own, since they share the stack.
  const name = `E2E ${testInfo.project.name}`;
  page.on("dialog", (dialog) => void dialog.accept());

  await page.goto("/activity");
  const section = page.getByRole("region", { name: "Machines" });
  await section.getByRole("button", { name: "Add a machine" }).click();
  await section.getByLabel("Name").fill(name);
  await section.getByRole("button", { name: "Add", exact: true }).click();

  const shown = section.getByRole("status");
  await expect(shown).toContainText(`${name} is added`);
  const command = await shown.locator("pre").innerText();
  const key = /--key (\S+)/.exec(command)?.[1];
  expect(key).toBeTruthy();
  const row = section.getByRole("listitem").filter({ hasText: name });
  await expect(row).toContainText("Not connected yet");

  // Its agent reports in with the key.
  const beat = await request.post("/api/agents/heartbeat", {
    headers: { Authorization: `Bearer ${String(key)}` },
    data: { free: false, reason: "Someone is using the PC", gpu: "RTX 5060" },
  });
  expect(beat.status()).toBe(204);
  await page.reload();
  await expect(row).toContainText("Busy: Someone is using the PC");
  await expect(row).toContainText("RTX 5060");

  await row.getByRole("button", { name: `Revoke ${name}` }).click();
  await expect(row).toHaveCount(0);
  const refused = await request.post("/api/agents/heartbeat", {
    headers: { Authorization: `Bearer ${String(key)}` },
    data: { free: true },
  });
  expect(refused.status()).toBe(401);
});
