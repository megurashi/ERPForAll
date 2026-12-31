/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
import { describe, expect, test } from "vitest";
import {
  deductWallet,
  rechargeWallet,
  verifyWalletPin,
  type RpcCallOptions,
  type RpcCaller,
} from "../src/wallet-api.js";

function mockRpc(returnValue: unknown) {
  const calls: Array<{
    model: string;
    method: string;
    kwargs?: Record<string, unknown>;
    options?: RpcCallOptions;
  }> = [];
  const rpc: RpcCaller = {
    async call(model, method, kwargs, options) {
      calls.push({ model, method, kwargs, options });
      return returnValue;
    },
  };
  return { rpc, calls };
}

describe("wallet-api RPC client", () => {
  test("verifyWalletPin calls verify_pin_v1", async () => {
    const { rpc, calls } = mockRpc(true);
    expect(await verifyWalletPin(rpc, 42, " 1234 ")).toBe(true);
    expect(calls[0]).toEqual({
      model: "wallet.transaction",
      method: "verify_pin_v1",
      kwargs: { partner_id: 42, pin: "1234" },
      options: undefined,
    });
  });

  test("rechargeWallet sends write: true and idempotencyKey", async () => {
    const { rpc, calls } = mockRpc("150000");
    const next = await rechargeWallet(rpc, {
      partnerId: 7,
      amount: "50000",
      posOrder: "POS/001",
      description: "Top Up CB1",
      idempotencyKey: "key-1",
    });
    expect(next).toBe("150000");
    expect(calls[0]).toEqual({
      model: "wallet.transaction",
      method: "recharge_v1",
      kwargs: {
        partner_id: 7,
        amount: "50000",
        pos_order: "POS/001",
        description: "Top Up CB1",
        is_backend: false,
        is_pos_topup: true,
      },
      options: { write: true, idempotencyKey: "key-1" },
    });
  });

  test("deductWallet sends PIN, write: true, and idempotencyKey", async () => {
    const { rpc, calls } = mockRpc("75000");
    const next = await deductWallet(rpc, {
      partnerId: 7,
      amount: "25000",
      pin: "4321",
      posOrder: "POS/002",
      description: "Bayar CB1",
      idempotencyKey: "key-2",
    });
    expect(next).toBe("75000");
    expect(calls[0]).toEqual({
      model: "wallet.transaction",
      method: "deduct_v1",
      kwargs: {
        partner_id: 7,
        amount: "25000",
        pin: "4321",
        pos_order: "POS/002",
        description: "Bayar CB1",
      },
      options: { write: true, idempotencyKey: "key-2" },
    });
  });

  test("rejects invalid partnerId or empty pin/amount", async () => {
    const { rpc } = mockRpc(true);
    await expect(verifyWalletPin(rpc, 0, "1234")).rejects.toThrow();
    await expect(verifyWalletPin(rpc, 1, "   ")).rejects.toThrow();
    await expect(
      rechargeWallet(rpc, { partnerId: 1, amount: "", posOrder: "", description: "" }),
    ).rejects.toThrow();
    await expect(
      deductWallet(rpc, { partnerId: 1, amount: "100", pin: "", posOrder: "", description: "" }),
    ).rejects.toThrow();
  });
});
