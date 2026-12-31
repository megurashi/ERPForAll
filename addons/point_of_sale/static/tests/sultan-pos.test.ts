/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
import { describe, expect, test, vi } from "vitest";
const { MockClientError } = vi.hoisted(() => {
  class MockClientError extends Error {
    constructor(message: string, readonly kind: string = "validation") {
      super(message);
      this.name = "ClientError";
    }
  }
  return { MockClientError };
});
vi.mock("@erpforall/client", () => ({
  ClientError: MockClientError,
  newRequestId: () => "00000000-0000-4000-8000-000000000001",
  el: (tag: string, text?: string, cls?: string) => ({ tag, text, cls, children: [], setAttribute() {}, append(...c: unknown[]) { this.children.push(...c); } }),
  t: (s: string) => s,
}));
import { PosApi } from "../src/api.js";
import {
  decodeCatalogResponse,
  decodeSubmitResponse,
  encodeCartPayload,
  type SultanPosSettings,
} from "../src/wire.js";
import { JAKARTA_CATALOG_FIXTURE, JAKARTA_RECEIPT_FIXTURE, JAKARTA_SUBMIT_FIXTURE } from "./fixtures.js";

const CB1_SETTINGS: SultanPosSettings = {
  deposit_product_id: 5,
  its_show_remaining_wallet_balance: true,
  its_hide_wallet_payment_line: true,
  its_hide_close_register_cash_overview: true,
  its_hide_close_register_non_cash_overview: true,
  its_hide_close_register_non_cash: true,
  its_hide_close_register_cash_copy: true,
  its_hide_close_register_payment_delete: true,
  its_enable_id_date_format: true,
  its_hide_zero_taxes: true,
  its_enable_custom_receipt_name: true,
  its_custom_receipt_name: "Demo Laundry & Coffee",
  its_hide_receipt_subtotal: true,
  its_hide_receipt_qr_code: true,
};

describe("Sultan POS CB1 wire & receipt integration", () => {
  test("encodeCartPayload preserves wallet_pin", () => {
    const raw = encodeCartPayload({
      key: "cb1-test-1",
      lines: [{ key: "l1", product_id: 33, qty: "1" }],
      payments: [{ method_id: 9, amount: "10000" }],
      partner_id: 100,
      wallet_pin: "1234",
    });
    expect(JSON.parse(raw).wallet_pin).toBe("1234");
  });

  test("decodeCatalogResponse preserves is_wallet_journal and sultan_settings", () => {
    const input = {
      ...JAKARTA_CATALOG_FIXTURE,
      payment_methods: [
        ...JAKARTA_CATALOG_FIXTURE.payment_methods,
        { id: 99, code: "WALLET", name: "Saldo Wallet", kind: "bank", is_wallet_journal: true },
      ],
      sultan_settings: CB1_SETTINGS,
    };
    const decoded = decodeCatalogResponse(input);
    const walletMethod = decoded.payment_methods.find(m => m.id === 99);
    expect(walletMethod?.is_wallet_journal).toBe(true);
    expect(decoded.sultan_settings?.its_custom_receipt_name).toBe("Demo Laundry & Coffee");
  });

  test("decodeSubmitResponse preserves remaining_wallet_balance", () => {
    const decoded = decodeSubmitResponse({
      ...JAKARTA_SUBMIT_FIXTURE,
      remaining_wallet_balance: "90000",
    });
    expect(decoded.remaining_wallet_balance).toBe("90000");
  });

  test("buildReceiptDocument applies CB1 custom name, ID date format, and wallet flags", async () => {
    const { buildReceiptDocument } = await import("../src/receipt.js");
    const doc = buildReceiptDocument({
      storeName: "CB1",
      registerCode: "CB1",
      cashierName: "Kasir",
      referenceKey: "cb1-ref-1",
      receipt: {
        ...JAKARTA_RECEIPT_FIXTURE,
        business_date: "2026-12-22",
        payments: [{ method_id: 9, amount: "10000" }],
      },
      paymentMethods: [{ id: 9, code: "WALLET", name: "Saldo Wallet", kind: "bank", is_wallet_journal: true }],
      sultanSettings: CB1_SETTINGS,
      remainingWalletBalance: "90000",
    });
    expect(doc.storeName).toBe("Demo Laundry & Coffee");
    expect(doc.timestamp).toBe("22/12/2026");
    expect(doc.payments[0]?.isWallet).toBe(true);
    expect(doc.remainingWalletBalance).toBe("90000");
    expect(doc.sultanSettings?.its_hide_wallet_payment_line).toBe(true);
    expect(doc.sultanSettings?.its_hide_receipt_subtotal).toBe(true);
  });

  test("Odoo-style receipt renders company contact, customer, header/footer, dev banner, and omits Ref & ERPForAll watermark", async () => {
    const { buildReceiptDocument, renderReceiptElement } = await import("../src/receipt.js");
    const { encodeEscPosReceipt } = await import("../src/escpos.js");
    const { POS80_STANDARD_PROFILE } = await import("../src/devices.js");
    const doc = buildReceiptDocument({
      storeName: "POS-01",
      registerCode: "POS-01",
      cashierName: "Cashier A",
      customerName: "Customer A",
      referenceKey: "internal-uuid-hidden",
      receipt: JAKARTA_RECEIPT_FIXTURE,
      paymentMethods: [{ id: 2, code: "WLT", name: "Saldo Wallet", kind: "bank", is_wallet_journal: true }],
      timestamp: "2026-12-31 10:15:42",
      remainingWalletBalance: "144000",
      sultanSettings: {
        its_enable_custom_receipt_name: true,
        its_custom_receipt_name: "Demo Laundry & Coffee",
        its_enable_id_date_format: true,
        its_hide_receipt_subtotal: true,
        its_hide_zero_taxes: true,
        its_show_remaining_wallet_balance: true,
        its_env_mode: "development",
        company_street: "Jl. Contoh No. 10",
        company_city: "Jakarta",
        company_zip: "10110",
        company_phone: "081200000000",
        receipt_header: "Selamat Datang",
        receipt_footer: "Terima kasih atas kunjungan Anda",
      },
    });
    const flatten = (node: unknown): string => {
      if (!node || typeof node !== "object") return String(node ?? "");
      const n = node as { text?: string; children?: unknown[] };
      return [n.text ?? "", ...(n.children ?? []).map(flatten)].filter(Boolean).join("\n");
    };
    const html = flatten(renderReceiptElement(doc, 80));
    expect(html).toContain("[MODE UJI COBA / DEV]");
    expect(html).toContain("Demo Laundry & Coffee");
    expect(html).toContain("Jl. Contoh No. 10");
    expect(html).toContain("Jakarta 10110");
    expect(html).toContain("Tel: 081200000000");
    expect(html).toContain("Selamat Datang");
    expect(html).toContain("31/12/2026 10:15");
    expect(html).toContain("Customer: Customer A");
    expect(html).toContain("Sisa Saldo Wallet");
    expect(html).toContain("Terima kasih atas kunjungan Anda");
    expect(html).not.toContain("internal-uuid-hidden");
    expect(html.toLowerCase()).not.toContain("erpforall");

    const escText = new TextDecoder("latin1").decode(encodeEscPosReceipt(doc, POS80_STANDARD_PROFILE));
    expect(escText).toContain("[MODE UJI COBA / DEV]");
    expect(escText).toContain("Jl. Contoh No. 10");
    expect(escText).toContain("Tel: 081200000000");
    expect(escText).toContain("Customer: Customer A");
    expect(escText).toContain("Sisa Saldo Wallet");
    expect(escText).toContain("Terima kasih atas kunjungan Anda");
    expect(escText).not.toContain("internal-uuid-hidden");
  });

  test("PosApi.searchPartners fetches wallet_balance and is_member_active without wallet_pin", async () => {
    const seenFields: string[][] = [];
    const rpc = {
      async call(_model: string, _method: string, kwargs: Record<string, unknown>) {
        seenFields.push(kwargs["fields"] as string[]);
        return [
          {
            id: 193,
            name: "Customer A",
            phone: "0812",
            email: "r@example.com",
            wallet_balance: "150000",
            is_member_active: true,
          },
        ];
      },
    };
    const api = new PosApi(rpc as never, { allowed_company_ids: [34] });
    const partners = await api.searchPartners("Customer A", 34);
    expect(seenFields[0]).toEqual(["id", "name", "phone", "email", "wallet_balance", "is_member_active"]);
    expect(seenFields[0]).not.toContain("wallet_pin");
    expect(partners).toEqual([
      {
        id: 193,
        name: "Customer A",
        phone: "0812",
        email: "r@example.com",
        wallet_balance: "150000",
        is_member_active: true,
      },
    ]);
  });

  test("PosApi.searchPartners falls back cleanly if wallet fields are not installed", async () => {
    const seenFields: string[][] = [];
    const rpc = {
      async call(_model: string, _method: string, kwargs: Record<string, unknown>) {
        const fields = kwargs["fields"] as string[];
        seenFields.push(fields);
        if (fields.includes("wallet_balance")) {
          throw new MockClientError("Unknown field wallet_balance", "validation");
        }
        return [{ id: 10, name: "Walkin", phone: "", email: "" }];
      },
    };
    const api = new PosApi(rpc as never, { allowed_company_ids: [1] });
    const partners = await api.searchPartners("Walkin", 1);
    expect(seenFields).toHaveLength(2);
    expect(seenFields[1]).toEqual(["id", "name", "phone", "email"]);
    expect(partners).toEqual([{ id: 10, name: "Walkin", phone: "", email: "" }]);
  });

  test("decodeReceiptResponse and register events support cashier handover fields", async () => {
    const { decodeReceiptResponse, decodeRegisterEventsResponse } = await import("../src/wire.js");
    const receipt = decodeReceiptResponse({
      ...JAKARTA_RECEIPT_FIXTURE,
      employee_id: 2,
      employee_name: "Cashier A",
    });
    expect(receipt.employee_id).toBe(2);
    expect(receipt.employee_name).toBe("Cashier A");

    const feed = decodeRegisterEventsResponse({
      version: 1,
      events: [
        {
          event_id: "pos/1/10",
          sequence: 10,
          type: "cashier.switched",
          company_id: 34,
          config_id: 1,
          session_id: 50,
          occurred_at_ms: 1795910500000,
          resource: { model: "hr.employee", id: 2 },
        },
      ],
      next_cursor: 10,
      has_more: false,
    });
    expect(feed.events[0]?.type).toBe("cashier.switched");
  });

  test("PosApi instant open, PIN resolution, and switchCashier call expected endpoints", async () => {
    const calls: { model: string; method: string; kwargs: Record<string, unknown> }[] = [];
    const rpc = {
      async call(model: string, method: string, kwargs: Record<string, unknown>) {
        calls.push({ model, method, kwargs });
        if (method === "resolve_employee_pin_v1") {
          return { status: "unique", employee: { id: 2, name: "Cashier A", role: "basic" } };
        }
        if (method === "instant_open_v1") {
          return {
            id: 701,
            name: "POS/CB1/now",
            config_id: [1, "CB1"],
            company_id: [34, "Demo Company"],
            cashier_id: [8, "Manager A"],
            employee_id: [2, "Cashier A"],
            active_employee_name: "Cashier A",
            employee_role: "basic",
            currency_id: [12, "IDR"],
            state: "open",
            starts_at: "2026-12-26 08:00:00",
            ends_at: "2026-12-26 20:00:00",
            opening_cash: "100000",
            opening_note: "Float",
            counted_cash: "0",
            expected_cash: "0",
            cash_difference: "0",
            sales: "0",
            refunds: "0",
            closing_note: "",
            closing_journal_id: null,
          };
        }
        if (method === "switch_cashier_v1") {
          return { session_id: 701, employee_id: 10, employee_name: "Cashier B", role: "advanced" };
        }
        throw new Error(`Unexpected ${model}.${method}`);
      },
    };
    const api = new PosApi(rpc as never, { allowed_company_ids: [34] });
    const res = await api.resolveEmployeePin(1, 34, "9011");
    expect(res).toEqual({ status: "unique", employee: { id: 2, name: "Cashier A", role: "basic" } });
    const session = await api.instantOpen(1, 34, {
      openingCash: "100000",
      openingNote: "Float",
      employeeId: 2,
      employeePin: "9011",
    });
    expect(session.employee_role).toBe("basic");
    expect(session.active_employee_name).toBe("Cashier A");
    const switched = await api.switchCashier(701, 34, { employeeId: 10, employeePin: "9022" });
    expect(switched).toEqual({ session_id: 701, employee_id: 10, employee_name: "Cashier B", role: "advanced" });
    expect(calls.map(c => `${c.model}.${c.method}`)).toEqual([
      "pos.config.resolve_employee_pin_v1",
      "pos.config.instant_open_v1",
      "pos.session.switch_cashier_v1",
    ]);
  });
});
