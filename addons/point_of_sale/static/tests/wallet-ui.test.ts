/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
import { describe, expect, test } from "vitest";
import { renderWalletModalHtml, submitWalletAction } from "../src/wallet-ui.js";
import type { RpcCaller } from "../src/wallet-api.js";

function mockRpc(result: unknown) {
  let called = 0;
  const rpc: RpcCaller = {
    async call() {
      called++;
      return result;
    },
  };
  return { rpc, count: () => called };
}

describe("wallet-ui controller", () => {
  test("pay mode calls deduct_v1 with PIN and returns newBalance", async () => {
    const m = mockRpc("50000");
    const res = await submitWalletAction(m.rpc, {
      mode: "pay",
      partnerId: 10,
      amount: "25000",
      pin: "1234",
      posOrder: "CB1/001",
      description: "Bayar CB1",
    });
    expect(res).toEqual({ ok: true, newBalance: "50000" });
    expect(m.count()).toBe(1);
  });

  test("pay mode rejects empty PIN without calling RPC", async () => {
    const m = mockRpc("50000");
    const res = await submitWalletAction(m.rpc, {
      mode: "pay",
      partnerId: 10,
      amount: "25000",
      pin: "   ",
      posOrder: "CB1/001",
      description: "Bayar CB1",
    });
    expect(res.ok).toBe(false);
    expect(m.count()).toBe(0);
  });

  test("topup mode calls recharge_v1 without requiring PIN", async () => {
    const m = mockRpc("125000");
    const res = await submitWalletAction(m.rpc, {
      mode: "topup",
      partnerId: 10,
      amount: "50000",
      posOrder: "CB1/002",
      description: "Top Up CB1",
    });
    expect(res).toEqual({ ok: true, newBalance: "125000" });
    expect(m.count()).toBe(1);
  });

  test("modal markup includes password PIN input only in pay mode", () => {
    const payHtml = renderWalletModalHtml({
      mode: "pay",
      partnerName: "Budi",
      amount: "25000",
    });
    const topupHtml = renderWalletModalHtml({
      mode: "topup",
      partnerName: "Budi",
      amount: "50000",
    });
    expect(payHtml).toContain('type="password"');
    expect(topupHtml).not.toContain('type="password"');
  });
});
