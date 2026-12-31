/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
/**
 * Minimal POS wallet modal markup and submission controller.
 * Mount into `terminal.ts` when a cashier selects Wallet pay or top-up.
 */
import { deductWallet, rechargeWallet, type RpcCaller } from "./wallet-api.js";

export type WalletModalMode = "pay" | "topup";

export interface WalletActionRequest {
  readonly mode: WalletModalMode;
  readonly partnerId: number;
  readonly amount: string;
  readonly pin?: string;
  readonly posOrder: string;
  readonly description: string;
  readonly idempotencyKey?: string;
}

export type WalletActionResult =
  | { readonly ok: true; readonly newBalance: string }
  | { readonly ok: false; readonly error: string };

function escapeHtml(raw: string): string {
  return raw
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/** Accessible dialog markup for wallet payment (with masked PIN) or top-up. */
export function renderWalletModalHtml(params: {
  mode: WalletModalMode;
  partnerName: string;
  amount: string;
}): string {
  const title = params.mode === "pay" ? "Bayar dengan Saldo" : "Top Up Saldo";
  const pinField =
    params.mode === "pay"
      ? `<label for="sultan-wallet-pin">PIN Customer</label>
<input id="sultan-wallet-pin" name="pin" type="password" inputmode="numeric" autocomplete="off" required />`
      : "";
  return `<dialog class="sultan-wallet-modal" aria-label="${title}">
  <h3>${title}</h3>
  <p>Customer: <strong>${escapeHtml(params.partnerName)}</strong></p>
  <p>Nominal: <strong>${escapeHtml(params.amount)}</strong></p>
  ${pinField}
  <div class="sultan-wallet-actions">
    <button type="button" data-action="cancel">Batal</button>
    <button type="submit" data-action="confirm">Konfirmasi</button>
  </div>
</dialog>`;
}

/** Execute a wallet payment or top-up action against `wallet.transaction` RPC. */
export async function submitWalletAction(
  rpc: RpcCaller,
  req: WalletActionRequest,
): Promise<WalletActionResult> {
  try {
    if (req.mode === "pay") {
      const pin = (req.pin ?? "").trim();
      if (!pin) {
        return { ok: false, error: "PIN customer wajib diisi." };
      }
      const newBalance = await deductWallet(rpc, {
        partnerId: req.partnerId,
        amount: req.amount,
        pin,
        posOrder: req.posOrder,
        description: req.description,
        idempotencyKey: req.idempotencyKey,
      });
      return { ok: true, newBalance };
    }
    const newBalance = await rechargeWallet(rpc, {
      partnerId: req.partnerId,
      amount: req.amount,
      posOrder: req.posOrder,
      description: req.description,
      isBackend: false,
      isPosTopup: true,
      idempotencyKey: req.idempotencyKey,
    });
    return { ok: true, newBalance };
  } catch (err) {
    return {
      ok: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}
