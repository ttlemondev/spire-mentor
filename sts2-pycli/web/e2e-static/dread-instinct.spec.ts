import { test, expect } from "@playwright/test";

/**
 * Instinct's Dread student in the browser-only build: a Dread run watched as
 * Ironclad fetches the Dread net (and no other), plays on v0.114.0 in Dread,
 * and survives a reload.
 */
test("Instinct plays a Dread run as Ironclad with its own net", async ({ page }) => {
  const nets: string[] = [];
  page.on("request", (r) => {
    const m = /\/e2e\/([^/?]+\.e2ew)/.exec(r.url());
    if (m) nets.push(m[1]);
  });
  await page.goto("/");
  await page.getByLabel("version").selectOption("v0.114.0");
  await page.getByRole("radio", { name: "Dread" }).click();
  await page.getByLabel("brain").selectOption("e2e");
  await expect(page.getByRole("radio", { name: "Dread" })).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("e2e-note")).toContainText("Ironclad · v0.114.0");
  await page.getByLabel("seed", { exact: true }).fill("DREAD00001");
  const shots = process.env.DREAD_SHOTS;
  if (shots) await page.screenshot({ path: `${shots}/1-launcher.png` });
  await page.getByRole("button", { name: "Watch the AI play" }).click();

  const tag = page.getByTestId("run-game-version");
  await expect(tag).toContainText("v0.114.0", { timeout: 60_000 });
  await expect.poll(() => nets, { timeout: 60_000 }).toContain("ironclad_dread_e2e_v0114_d200_ema0999.e2ew");
  await page.waitForTimeout(15_000);
  if (shots) await page.screenshot({ path: `${shots}/2-running.png` });
  expect(nets.filter((n) => !n.startsWith("ironclad_dread"))).toEqual([]);

  await page.reload();
  await expect(tag).toContainText("v0.114.0", { timeout: 60_000 });
  await page.waitForTimeout(5_000);
  if (shots) await page.screenshot({ path: `${shots}/3-reloaded.png` });
});
