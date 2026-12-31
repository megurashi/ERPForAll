/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
/**
 * Minimal typed JSON-2 client wrapper for `wallet.transaction` RPC endpoints.
 * Compatible with `@erpforall/client` `RpcClient`.
 */

export interface RpcCallOptions {
  readonly write?: boolean;
  readonly idempotencyKey?: string;
}

export interface RpcCaller {
  call(
    model: string,
    method: string,
    kwargs?: Record<string, unknown>,
    options?: RpcCallOptions,
  ): Promise<unknown>;
}

export interface WalletRechargeInput {
  readonly partnerId: number;
  readonly amount: string;
  readonly posOrder: string;
  readonly description: string;
  readonly isBackend?: boolean;
  readonly isPosTopup?: boolean;
  readonly idempotencyKey?: string;
}

export interface WalletDeductInput {
  readonly partnerId: number;
  readonly amount: string;
  readonly pin: string;
  readonly posOrder: string;
  readonly description: string;
  readonly idempotencyKey?: string;
}

function requirePositiveId(id: number, label: string): void {
  if (!Number.isInteger(id) || id <= 0) {
    throw new Error(`${label} must be a positive integer.`);
  }
}

function requireNonEmpty(value: string, label: string): string {
  const trimmed = value.trim();
  if (!trimmed) {
    throw new Error(`${label} must not be empty.`);
  }
  return trimmed;
}

export async function verifyWalletPin(
  rpc: RpcCaller,
  partnerId: number,
  pin: string,
): Promise<boolean> {
  requirePositiveId(partnerId, "partnerId");
  const cleanPin = requireNonEmpty(pin, "pin");
  const res = await rpc.call("wallet.transaction", "verify_pin_v1", {
    partner_id: partnerId,
    pin: cleanPin,
  });
  return Boolean(res);
}

export async function rechargeWallet(
  rpc: RpcCaller,
  input: WalletRechargeInput,
): Promise<string> {
  requirePositiveId(input.partnerId, "partnerId");
  const amount = requireNonEmpty(input.amount, "amount");
  const res = await rpc.call(
    "wallet.transaction",
    "recharge_v1",
    {
      partner_id: input.partnerId,
      amount,
      pos_order: input.posOrder,
      description: input.description,
      is_backend: input.isBackend ?? false,
      is_pos_topup: input.isPosTopup ?? true,
    },
    { write: true, idempotencyKey: input.idempotencyKey },
  );
  return String(res);
}

export async function deductWallet(
  rpc: RpcCaller,
  input: WalletDeductInput,
): Promise<string> {
  requirePositiveId(input.partnerId, "partnerId");
  const amount = requireNonEmpty(input.amount, "amount");
  const pin = requireNonEmpty(input.pin, "pin");
  const res = await rpc.call(
    "wallet.transaction",
    "deduct_v1",
    {
      partner_id: input.partnerId,
      amount,
      pin,
      pos_order: input.posOrder,
      description: input.description,
    },
    { write: true, idempotencyKey: input.idempotencyKey },
  );
  return String(res);
}
