/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
import { afterEach, describe, expect, test, vi } from "vitest";
import {
  buildReceiptPrintJob,
  chunkEscPosPayload,
  clearPrinterPreference,
  CompositePosDeviceBridge,
  LocalBridgePrinterTransport,
  POS58_STANDARD_PROFILE,
  POS80_BLUETOOTH_NAME_PREFIXES,
  POS80_BLUETOOTH_SERVICE_UUIDS,
  POS80_STANDARD_PROFILE,
  PrintJobConflictError,
  resolveRegisterPrinterProfile,
  savePrinterPreference,
  validateLoopbackBridgeUrl,
  WebBluetoothPrinterTransport,
  type WebBluetoothCharacteristicLike,
  type WebBluetoothDeviceLike,
  type WebBluetoothNavigatorLike,
  type WebBluetoothRequestOptions,
} from "../src/devices.js";
import { renderDevicesPanel, syncBridgeWithRegister } from "../src/devices-panel.js";
import {
  encodeEscPosConnectionProbe,
  encodeEscPosKitchenTicket,
  encodeEscPosReceipt,
  encodeEscPosTestPage,
  ESCPOS_COMMANDS,
} from "../src/escpos.js";
import { buildReceiptDocument } from "../src/receipt.js";
import type { SultanPosSettings } from "../src/wire.js";
import { JAKARTA_CATALOG_FIXTURE, JAKARTA_RECEIPT_FIXTURE } from "./fixtures.js";

function indexOfSubarray(haystack: Uint8Array, needle: Uint8Array): number {
  outer: for (let i = 0; i <= haystack.length - needle.length; i++) {
    for (let j = 0; j < needle.length; j++) {
      if (haystack[i + j] !== needle[j]) continue outer;
    }
    return i;
  }
  return -1;
}

function decodeAsciiText(bytes: Uint8Array): string {
  return new TextDecoder("latin1").decode(bytes);
}

function stripEscPosCommands(raw: string): string {
  return raw
    .replace(/\x1b@/g, "")
    .replace(/\x1b[aE][\x00-\xff]/g, "")
    .replace(/\x1bp[\x00-\xff]{3}/g, "")
    .replace(/\x1dV[\x00-\xff]{2}/g, "")
    .replace(/[\x00-\x09\x0b-\x1f]/g, "");
}

afterEach(() => {
  localStorage.clear();
  document.body.replaceChildren();
});

describe("ESC/POS binary encoder invariants", () => {
  const sultanSettings: SultanPosSettings = {
    its_enable_custom_receipt_name: true,
    its_custom_receipt_name: "Demo Laundry & Coffee",
    its_enable_id_date_format: true,
    its_hide_receipt_subtotal: true,
    its_hide_wallet_payment_line: true,
    its_show_remaining_wallet_balance: true,
    its_hide_zero_taxes: true,
  };

  const originalDoc = buildReceiptDocument({
    storeName: "CB1",
    registerCode: "CB1",
    cashierName: "Cashier A",
    referenceKey: "cb1-ref-001",
    receipt: {
      ...JAKARTA_RECEIPT_FIXTURE,
      business_date: "2026-12-26",
      payments: [
        { method_id: 8, amount: "50000" },
        { method_id: 99, amount: "40000" },
      ],
    },
    paymentMethods: [
      ...JAKARTA_CATALOG_FIXTURE.payment_methods,
      { id: 99, code: "WALLET", name: "Saldo Wallet", kind: "bank", is_wallet_journal: true },
    ],
    memberCard: "SAHABAT-0001",
    sultanSettings,
    remainingWalletBalance: "110000",
  });

  test("emits ESC @ header, GS V 66 0 cut, respects 48/32 columns and Sultan flags", () => {
    const bytes80 = encodeEscPosReceipt(originalDoc, POS80_STANDARD_PROFILE, { openDrawer: true });
    expect(bytes80.slice(0, 2)).toEqual(ESCPOS_COMMANDS.INIT);
    expect(bytes80.slice(-4)).toEqual(ESCPOS_COMMANDS.CUT_PARTIAL);
    expect(indexOfSubarray(bytes80, ESCPOS_COMMANDS.DRAWER_KICK)).toBeGreaterThan(0);

    const text80 = decodeAsciiText(bytes80);
    expect(text80).toContain("Demo Laundry & Coffee");
    expect(text80).toContain("26/12/2026");
    expect(text80).toContain("********0001");
    expect(text80).not.toContain("SAHABAT-0001");
    expect(text80).not.toContain("Subtotal");
    expect(text80).not.toMatch(/^Saldo Wallet/m);
    expect(text80).toContain("Sisa Saldo Wallet");
    expect(text80).toContain("Rp110.000");

    // Every printable line in 80mm mode fits within 48 columns and 58mm within 32 columns
    const plainLines80 = stripEscPosCommands(text80).split("\n");
    expect(Math.max(...plainLines80.map(l => l.length))).toBeLessThanOrEqual(48);

    const bytes58 = encodeEscPosReceipt(originalDoc, POS58_STANDARD_PROFILE, { openDrawer: false });
    const plainLines58 = stripEscPosCommands(decodeAsciiText(bytes58)).split("\n");
    expect(Math.max(...plainLines58.map(l => l.length))).toBeLessThanOrEqual(32);

    // No cut when cutPaper is false
    const noCut = encodeEscPosReceipt(originalDoc, { ...POS80_STANDARD_PROFILE, cutPaper: false });
    expect(indexOfSubarray(noCut, ESCPOS_COMMANDS.CUT_PARTIAL)).toBe(-1);
  });

  test("strictly gates cash drawer kick on original non-test receipts", () => {
    const noDrawer = encodeEscPosReceipt(originalDoc, POS80_STANDARD_PROFILE, { openDrawer: false });
    expect(indexOfSubarray(noDrawer, ESCPOS_COMMANDS.DRAWER_KICK)).toBe(-1);

    const dupDoc = { ...originalDoc, duplicate: true, duplicateReason: "Reprint" };
    const dupBytes = encodeEscPosReceipt(dupDoc, POS80_STANDARD_PROFILE, { openDrawer: true });
    expect(indexOfSubarray(dupBytes, ESCPOS_COMMANDS.DRAWER_KICK)).toBe(-1);
    expect(decodeAsciiText(dupBytes)).toContain("DUPLICATE");

    const testDoc = { ...originalDoc, state: "test" as const };
    const testBytes = encodeEscPosReceipt(testDoc, POS80_STANDARD_PROFILE, { openDrawer: true });
    expect(indexOfSubarray(testBytes, ESCPOS_COMMANDS.DRAWER_KICK)).toBe(-1);

    const testPageBytes = encodeEscPosTestPage("CB1", "CB1", "Cashier A", POS80_STANDARD_PROFILE);
    expect(testPageBytes.slice(0, 2)).toEqual(ESCPOS_COMMANDS.INIT);
    expect(indexOfSubarray(testPageBytes, ESCPOS_COMMANDS.DRAWER_KICK)).toBe(-1);
    expect(decodeAsciiText(testPageBytes)).toContain("*** TEST PRINT ***");

    expect(encodeEscPosConnectionProbe()).toEqual(new Uint8Array([0x1b, 0x40]));
  });

  test("encodes kitchen tickets with ESC @ and GS V 66 0 and never kicks drawer", () => {
    const ticket = encodeEscPosKitchenTicket(
      {
        stationName: "Dapur Utama",
        tableLabel: "Meja 4",
        checkName: "Order #4",
        course: 1,
        ticketId: 12,
        timestamp: "2026-12-26 10:00",
        items: [{ name: "Kopi Susu", qty: "2", note: "Less ice" }],
      },
      POS80_STANDARD_PROFILE,
    );
    expect(ticket.slice(0, 2)).toEqual(ESCPOS_COMMANDS.INIT);
    expect(ticket.slice(-4)).toEqual(ESCPOS_COMMANDS.CUT_PARTIAL);
    expect(indexOfSubarray(ticket, ESCPOS_COMMANDS.DRAWER_KICK)).toBe(-1);
    expect(decodeAsciiText(ticket)).toContain("Less ice");
  });

  test("normalizes cp437 ellipsis before wrapping so 58mm/80mm lines never exceed column budget", () => {
    const ellipsisDoc = buildReceiptDocument({
      storeName: "CB1",
      registerCode: "CB1",
      cashierName: "Cashier A",
      referenceKey: "cb1-ref-ellipsis",
      receipt: {
        ...JAKARTA_RECEIPT_FIXTURE,
        lines: [
          {
            ...JAKARTA_RECEIPT_FIXTURE.lines[0]!,
            name: `${"A".repeat(31)}\u2026`,
          },
          {
            ...JAKARTA_RECEIPT_FIXTURE.lines[0]!,
            key: "line-80",
            name: `${"B".repeat(47)}\u2026`,
          },
        ],
      },
      paymentMethods: JAKARTA_CATALOG_FIXTURE.payment_methods,
    });

    const lines58 = stripEscPosCommands(
      decodeAsciiText(encodeEscPosReceipt(ellipsisDoc, POS58_STANDARD_PROFILE)),
    ).split("\n");
    expect(Math.max(...lines58.map(l => l.length))).toBeLessThanOrEqual(32);

    const lines80 = stripEscPosCommands(
      decodeAsciiText(encodeEscPosReceipt(ellipsisDoc, POS80_STANDARD_PROFILE)),
    ).split("\n");
    expect(Math.max(...lines80.map(l => l.length))).toBeLessThanOrEqual(48);

    const kitchen58 = encodeEscPosKitchenTicket(
      {
        stationName: "Dapur Utama",
        tableLabel: "Meja 4",
        checkName: "Order #4",
        course: 1,
        ticketId: 13,
        timestamp: "2026-12-26 10:00",
        items: [{ name: `${"K".repeat(30)}\u2026`, qty: "1", note: `${"N".repeat(31)}\u2026` }],
      },
      POS58_STANDARD_PROFILE,
    );
    const kitchenLines58 = stripEscPosCommands(decodeAsciiText(kitchen58)).split("\n");
    expect(Math.max(...kitchenLines58.map(l => l.length))).toBeLessThanOrEqual(32);

    const test58 = encodeEscPosTestPage(`${"S".repeat(31)}\u2026`, "CB1", `${"C".repeat(31)}\u2026`, POS58_STANDARD_PROFILE);
    const testLines58 = stripEscPosCommands(decodeAsciiText(test58)).split("\n");
    expect(Math.max(...testLines58.map(l => l.length))).toBeLessThanOrEqual(32);
  });
});

describe("POS80 profile persistence & loopback validation", () => {
  test("resolves register defaults and isolates per-register local overrides", () => {
    const reg = {
      id: 1,
      company_id: [34, "Sultan"] as const,
      printer_profile: "pos80-standard",
      printer_width_mm: 80,
      printer_transport: "auto",
      printer_bridge_url: "http://127.0.0.1:19100",
    };
    const initial = resolveRegisterPrinterProfile(reg);
    expect(initial.profile.profileId).toBe("pos80-standard");
    expect(initial.profile.widthMm).toBe(80);
    expect(initial.profile.transport).toBe("auto");
    expect(initial.profile.bridgeUrl).toBe("http://127.0.0.1:19100");
    expect(initial.bluetoothDevice).toBeNull();

    savePrinterPreference(34, 1, {
      profileId: "pos58-standard",
      transport: "local_bridge",
      bridgeUrl: "http://localhost:19101/",
      bluetoothDevice: { deviceId: "bt-1", deviceName: "POS80-BT" },
    });

    const updated = resolveRegisterPrinterProfile(reg);
    expect(updated.profile.profileId).toBe("pos58-standard");
    expect(updated.profile.widthMm).toBe(58);
    expect(updated.profile.transport).toBe("local_bridge");
    expect(updated.profile.bridgeUrl).toBe("http://localhost:19101");
    expect(updated.bluetoothDevice?.deviceName).toBe("POS80-BT");

    // Different register does not inherit override
    const other = resolveRegisterPrinterProfile({ ...reg, id: 2 });
    expect(other.profile.profileId).toBe("pos80-standard");
    expect(other.bluetoothDevice).toBeNull();

    clearPrinterPreference(34, 1);
    expect(resolveRegisterPrinterProfile(reg).profile.profileId).toBe("pos80-standard");
  });

  test("rejects non-loopback local bridge URLs", () => {
    expect(validateLoopbackBridgeUrl("http://127.0.0.1:19100/")).toBe("http://127.0.0.1:19100");
    expect(validateLoopbackBridgeUrl("http://localhost:19100")).toBe("http://localhost:19100");
    expect(validateLoopbackBridgeUrl("http://[::1]:19100")).toBe("http://[::1]:19100");
    expect(() => validateLoopbackBridgeUrl("https://127.0.0.1:19100")).toThrow();
    expect(() => validateLoopbackBridgeUrl("http://192.168.1.25:19100")).toThrow();
    expect(() => validateLoopbackBridgeUrl("http://user:pass@127.0.0.1:19100")).toThrow();
    expect(() => validateLoopbackBridgeUrl("http://127.0.0.1:19100/extra")).toThrow();
  });
});

describe("Web Bluetooth, Local Bridge & Composite POS device transports", () => {
  function createMockBluetooth(options: {
    writeWithoutResponse?: boolean;
    requireGestureOnReconnect?: boolean;
    failAtChunk?: number;
  } = {}) {
    const writes: Uint8Array[] = [];
    let connected = false;
    let offline = false;
    let requestOptionsSeen: WebBluetoothRequestOptions[] = [];

    const char: WebBluetoothCharacteristicLike = {
      uuid: "00002af1-0000-1000-8000-00805f9b34fb",
      properties: {
        writeWithoutResponse: options.writeWithoutResponse ?? true,
        write: true,
      },
      async writeValueWithoutResponse(val: BufferSource) {
        const chunk = new Uint8Array(val as ArrayBufferView["buffer"] extends never ? never : Uint8Array);
        if (options.failAtChunk !== undefined && writes.length === options.failAtChunk) {
          throw new Error("GATT write interrupted");
        }
        writes.push(chunk);
      },
      async writeValueWithResponse(val: BufferSource) {
        const chunk = new Uint8Array(val as Uint8Array);
        if (options.failAtChunk !== undefined && writes.length === options.failAtChunk) {
          throw new Error("GATT write interrupted");
        }
        writes.push(chunk);
      },
    };

    const device: WebBluetoothDeviceLike = {
      id: "bt-pos80-1",
      name: "POS80-Printer",
      gatt: {
        get connected() { return connected; },
        async connect() {
          if (offline) {
            throw new Error("Bluetooth printer powered off / out of range");
          }
          if (options.requireGestureOnReconnect && !connected && requestOptionsSeen.length === 0) {
            throw new Error("User gesture required");
          }
          connected = true;
          return this;
        },
        disconnect() {
          connected = false;
        },
        async getPrimaryService(uuid: string) {
          if (uuid !== POS80_BLUETOOTH_SERVICE_UUIDS[0]) throw new Error("Service not found");
          return {
            uuid,
            async getCharacteristics() {
              return [char];
            },
          };
        },
      },
    };

    const navigatorBt: WebBluetoothNavigatorLike = {
      async requestDevice(opts) {
        requestOptionsSeen.push(opts);
        return device;
      },
      async getDevices() {
        return [device];
      },
    };

    return {
      navigatorBt,
      writes,
      requestOptionsSeen,
      setConnected: (v: boolean) => { connected = v; },
      setOffline: (v: boolean) => { offline = v; if (v) connected = false; },
    };
  }

  test("chunks ESC/POS payloads into 20..100 byte ATT chunks and pairs POS80 with filters + fallback", async () => {
    expect(() => chunkEscPosPayload(new Uint8Array(10), 19)).toThrow(RangeError);
    expect(() => chunkEscPosPayload(new Uint8Array(10), 101)).toThrow(RangeError);
    const chunks = chunkEscPosPayload(new Uint8Array(45), 20);
    expect(chunks.map(c => c.length)).toEqual([20, 20, 5]);

    const mockBt = createMockBluetooth({ writeWithoutResponse: true });
    const bt = new WebBluetoothPrinterTransport({ bluetooth: mockBt.navigatorBt, chunkSize: 20 });

    const meta = await bt.pairDevice();
    expect(meta.deviceName).toBe("POS80-Printer");
    const firstCall = mockBt.requestOptionsSeen[0]!;
    for (const prefix of POS80_BLUETOOTH_NAME_PREFIXES) {
      expect(firstCall.filters).toContainEqual({ namePrefix: prefix });
    }
    expect(firstCall.optionalServices).toEqual([...POS80_BLUETOOTH_SERVICE_UUIDS]);

    await bt.pairDevice({ acceptAllDevices: true });
    expect(mockBt.requestOptionsSeen[1]).toMatchObject({ acceptAllDevices: true });

    const check = await bt.testConnection();
    expect(check.ok).toBe(true);
    expect(mockBt.writes[0]).toEqual(new Uint8Array([0x1b, 0x40]));

    mockBt.writes.length = 0;
    const doc = buildReceiptDocument({
      storeName: "CB1",
      registerCode: "CB1",
      cashierName: "Cashier A",
      referenceKey: "bt-ref-1",
      receipt: JAKARTA_RECEIPT_FIXTURE,
      paymentMethods: JAKARTA_CATALOG_FIXTURE.payment_methods,
    });
    const job = buildReceiptPrintJob({
      registerId: 1,
      printerId: meta.deviceId,
      documentId: 81,
      receipt: doc,
      widthMm: 80,
      copyStatus: "original",
      attemptKey: "bt1",
      openDrawer: true,
    });

    const res = await bt.submitPrint(job);
    expect(res.status).toBe("confirmed");
    expect(res.open_drawer_executed).toBe(true);
    expect(mockBt.writes.length).toBeGreaterThan(1);
    expect(mockBt.writes.every(chunk => chunk.length <= 20)).toBe(true);

    // Retry same job -> cached without duplicate GATT write
    const sentCount = mockBt.writes.length;
    const resRetry = await bt.submitPrint(job);
    expect(resRetry.status).toBe("confirmed");
    expect(mockBt.writes.length).toBe(sentCount);
    await expect(bt.submitPrint({ ...job, content_hash: "altered" })).rejects.toThrow(PrintJobConflictError);
  });

  test("silent reconnect never throws when user gesture is required and reports uncertain on mid-stream failure", async () => {
    const mockBt = createMockBluetooth({ requireGestureOnReconnect: true });
    const btNoGesture = new WebBluetoothPrinterTransport({
      bluetooth: mockBt.navigatorBt,
      pairedDevice: { deviceId: "bt-pos80-1", deviceName: "POS80-Printer" },
    });
    const caps = await btNoGesture.capabilities();
    expect(caps.printers[0]?.connected).toBe(false);
    const check = await btNoGesture.testConnection();
    expect(check.ok).toBe(false);

    // Mid-stream chunk failure returns "uncertain"
    const failBt = createMockBluetooth({ writeWithoutResponse: false, failAtChunk: 1 });
    const btFail = new WebBluetoothPrinterTransport({ bluetooth: failBt.navigatorBt });
    await btFail.pairDevice();
    const doc = buildReceiptDocument({
      storeName: "CB1",
      registerCode: "CB1",
      cashierName: "Cashier A",
      referenceKey: "bt-ref-2",
      receipt: JAKARTA_RECEIPT_FIXTURE,
      paymentMethods: JAKARTA_CATALOG_FIXTURE.payment_methods,
    });
    const job = buildReceiptPrintJob({
      registerId: 1,
      printerId: "bt-pos80-1",
      documentId: 82,
      receipt: doc,
      widthMm: 80,
      copyStatus: "original",
      attemptKey: "bt2",
    });
    const failedRec = await btFail.submitPrint(job);
    expect(failedRec.status).toBe("uncertain");
  });

  test("LocalBridgePrinterTransport calls health, test-connection, and idempotent print", async () => {
    const calls: { url: string; method: string; body?: string }[] = [];
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({ url, method, ...(typeof init?.body === "string" ? { body: init.body } : {}) });
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({
          ok: true,
          backend: "mock",
          printer: { id: "pos80-bridge", name: "POS80 USB", width_mm: 80, connected: true, paper_status: "ok" },
        }));
      }
      if (url.endsWith("/test-connection")) {
        return new Response(JSON.stringify({
          ok: true,
          connected: true,
          printer_id: "pos80-bridge",
          printer_name: "POS80 USB",
          message: "Connected",
        }));
      }
      if (url.endsWith("/print")) {
        return new Response(JSON.stringify({
          ok: true,
          status: "confirmed",
          open_drawer_executed: false,
        }));
      }
      return new Response("Not Found", { status: 404 });
    });

    const local = new LocalBridgePrinterTransport({ fetchFn: fetchFn as typeof fetch });
    const caps = await local.capabilities();
    expect(caps.adapter).toBe("local_bridge");
    expect(caps.printers[0]?.connected).toBe(true);

    const check = await local.testConnection();
    expect(check.ok).toBe(true);

    const doc = buildReceiptDocument({
      storeName: "CB1",
      registerCode: "CB1",
      cashierName: "Cashier A",
      referenceKey: "lb-ref-1",
      receipt: JAKARTA_RECEIPT_FIXTURE,
      paymentMethods: JAKARTA_CATALOG_FIXTURE.payment_methods,
    });
    const job = buildReceiptPrintJob({
      registerId: 1,
      printerId: "pos80-bridge",
      documentId: 83,
      receipt: doc,
      widthMm: 80,
      copyStatus: "duplicate",
      attemptKey: "lb1",
      openDrawer: true,
    });
    const printed = await local.submitPrint(job);
    expect(printed.status).toBe("confirmed");
    expect(printed.open_drawer_executed).toBe(false);

    const printReq = JSON.parse(calls.find(c => c.url.endsWith("/print"))!.body!);
    expect(printReq.open_drawer).toBe(false);
    expect(typeof printReq.payload_b64).toBe("string");
  });

  test("CompositePosDeviceBridge falls back Bluetooth -> Local Bridge -> Browser Print and wires devices panel", async () => {
    const mockBt = createMockBluetooth({ requireGestureOnReconnect: true });
    const bt = new WebBluetoothPrinterTransport({ bluetooth: mockBt.navigatorBt });
    let bridgeOnline = true;
    const fetchFn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (!bridgeOnline) throw new Error("ECONNREFUSED");
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({
          ok: true,
          printer: { id: "pos80-bridge", name: "POS80 Bridge", connected: true, paper_status: "ok" },
        }));
      }
      if (url.endsWith("/test-connection")) {
        return new Response(JSON.stringify({ ok: true, connected: true, printer_name: "POS80 Bridge", message: "Bridge OK" }));
      }
      return new Response(JSON.stringify({ ok: true, status: "confirmed", open_drawer_executed: false }));
    });
    const local = new LocalBridgePrinterTransport({ fetchFn: fetchFn as typeof fetch });
    const printSpy = vi.fn();
    const { BrowserDeviceBridge } = await import("../src/devices.js");
    const browser = new BrowserDeviceBridge(printSpy);

    const composite = new CompositePosDeviceBridge({ bluetooth: bt, localBridge: local, browser });
    const reg = {
      id: 1,
      company_id: [34, "Sultan"] as const,
      name: "CB1",
      code: "CB1",
      printer_profile: "pos80-standard",
      printer_width_mm: 80,
      printer_transport: "auto",
      printer_bridge_url: "http://127.0.0.1:19100",
    };
    const synced = await syncBridgeWithRegister(composite, reg);
    expect(synced.caps.adapter).toBe("local_bridge");
    expect(synced.widthMm).toBe(80);

    // When Bluetooth pairs, auto switches to Web Bluetooth
    await composite.pairBluetoothDevice();
    expect((await composite.capabilities()).adapter).toBe("web_bluetooth");

    // When Bluetooth goes offline and local bridge is still online, auto falls back to Local Bridge
    mockBt.setOffline(true);
    composite.disconnectBluetooth();
    expect((await composite.capabilities()).adapter).toBe("local_bridge");

    // When both Bluetooth and local bridge are offline, auto falls back to Browser print
    bridgeOnline = false;
    expect((await composite.capabilities()).adapter).toBe("browser");

    // Render devices-panel and verify profile/test actions work cleanly
    const onWidth = vi.fn();
    const onBridgeUpdated = vi.fn();
    const onPrintJob = vi.fn();
    const panel = renderDevicesPanel({
      bridge: composite,
      bridgeCaps: await composite.capabilities(),
      paperWidth: 80,
      activeRegister: reg,
      cashierName: "Cashier A",
      printJobs: [],
      lastConnectionCheck: null,
      testScanMode: false,
      lastTestScan: "",
      diagnostics: {
        catalogId: 1,
        catalogAgeSec: 12,
        pendingCount: 0,
        oldestPendingAgeMs: null,
        lastAckLatencyMs: 25,
        lastRequestId: "req-1",
        storageDurable: true,
        drainModePaused: false,
        eventCursor: 0,
        registerEvents: [],
      },
      onPaperWidthChange: onWidth,
      onBridgeUpdated,
      onPrintJob,
      onToggleTestScan: vi.fn(),
      onToggleDrainMode: vi.fn(),
      onPollEvents: vi.fn(),
      onError: vi.fn(),
    });
    document.body.append(panel);
    const buttons = [...panel.querySelectorAll("button")];
    const testPrintBtn = buttons.find(b => b.textContent?.includes("Test Print"));
    expect(testPrintBtn).toBeDefined();
    testPrintBtn!.click();
    await vi.waitFor(() => expect(onPrintJob).toHaveBeenCalledOnce());
    expect(printSpy).toHaveBeenCalledOnce();
    composite.dispose();
  });
});
