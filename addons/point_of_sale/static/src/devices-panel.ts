/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
/**
 * POS Devices & Diagnostics panel (`Devices` tab): standardized POS80 profile selector,
 * Web Bluetooth pairing & reconnect status, Local Bridge loopback helper URL, Test Connection,
 * Test Print, Test Scan, print job history, and diagnostics/events feed.
 */
import { button, el, icon, newRequestId, t, type ReceiptDecorator } from "@erpforall/client";
import {
  buildReceiptPrintJob,
  CompositePosDeviceBridge,
  POS58_STANDARD_PROFILE,
  POS80_STANDARD_PROFILE,
  resolveRegisterPrinterProfile,
  validateLoopbackBridgeUrl,
  type BridgeCapabilities,
  type PosDeviceBridge,
  type PosPrinterProfile,
  type PrinterConnectionCheckResult,
  type PrinterProfileId,
  type PrinterTransportKind,
  type PrintJobRecord,
  type RegisterPrinterConfigLike,
} from "./devices.js";
import { buildTestReceiptDocument, type PaperWidthMm } from "./receipt.js";
import type { RegisterEventItem } from "./wire.js";

export interface DevicesDiagnosticsSnapshot {
  readonly catalogId: number | null;
  readonly catalogAgeSec: number | null;
  readonly pendingCount: number;
  readonly oldestPendingAgeMs: number | null;
  readonly lastAckLatencyMs: number | null;
  readonly lastRequestId: string | null;
  readonly storageDurable: boolean;
  readonly drainModePaused: boolean;
  readonly eventCursor: number;
  readonly registerEvents: readonly RegisterEventItem[];
}

export interface DevicesPanelContext {
  readonly bridge: PosDeviceBridge;
  readonly bridgeCaps: BridgeCapabilities | null;
  readonly paperWidth: PaperWidthMm;
  readonly activeRegister: (RegisterPrinterConfigLike & { readonly name: string; readonly code: string }) | null;
  readonly cashierName: string;
  readonly timeZone?: string;
  readonly printJobs: readonly PrintJobRecord[];
  readonly lastConnectionCheck: PrinterConnectionCheckResult | null;
  readonly testScanMode: boolean;
  readonly lastTestScan: string;
  readonly diagnostics: DevicesDiagnosticsSnapshot;
  readonly decorate?: ReceiptDecorator;
  readonly onPaperWidthChange: (width: PaperWidthMm) => void;
  readonly onBridgeUpdated: (caps: BridgeCapabilities, check?: PrinterConnectionCheckResult | null) => void;
  readonly onPrintJob: (job: PrintJobRecord) => void;
  readonly onToggleTestScan: () => void;
  readonly onToggleDrainMode: () => void;
  readonly onPollEvents: () => Promise<void> | void;
  readonly onError: (err: unknown) => void;
  readonly onAnnounce?: (msg: string) => void;
}

export async function syncBridgeWithRegister(
  bridge: PosDeviceBridge,
  register: RegisterPrinterConfigLike,
): Promise<{ readonly caps: BridgeCapabilities; readonly widthMm: PaperWidthMm }> {
  if (bridge instanceof CompositePosDeviceBridge) {
    const caps = await bridge.syncRegisterProfile(register);
    return { caps, widthMm: bridge.getProfile().widthMm };
  }
  const { profile } = resolveRegisterPrinterProfile(register);
  bridge.setProfile?.(profile);
  const caps = await bridge.capabilities();
  return { caps, widthMm: profile.widthMm };
}

export function renderDevicesPanel(ctx: DevicesPanelContext): HTMLElement {
  const { bridge, bridgeCaps, activeRegister } = ctx;
  const profile: PosPrinterProfile = bridge.getProfile?.() ?? {
    ...(ctx.paperWidth === 58 ? POS58_STANDARD_PROFILE : POS80_STANDARD_PROFILE),
  };
  const compositeDiag = bridge instanceof CompositePosDeviceBridge ? bridge.getDiagnosticSnapshot() : null;

  const body = el("div", undefined, "pos-body");
  const split = el("div", undefined, "pos-split-screen");

  // Left: Standardized POS80 Printer, Bluetooth, Local Bridge & Scanner panel
  const devCard = el("div", undefined, "pos-card");
  const devHead = el("div", undefined, "pos-card-header");
  devHead.append(
    el("h2", t("Devices"), "pos-title"),
    el("span", profile.label, "pos-badge pos-badge-accent"),
  );
  devCard.append(devHead);

  // 1. Standardized Profile selector (POS80 80mm / POS58 58mm)
  const profileField = el("div", undefined, "pos-field");
  profileField.append(el("label", t("Receipt Printer")));
  const profileSelect = document.createElement("select");
  profileSelect.className = "pos-select";
  profileSelect.setAttribute("aria-label", t("Receipt Printer"));
  const profileOptions: readonly { id: PrinterProfileId; label: string; width: PaperWidthMm }[] = [
    { id: "pos80-standard", label: POS80_STANDARD_PROFILE.label, width: 80 },
    { id: "pos58-standard", label: POS58_STANDARD_PROFILE.label, width: 58 },
  ];
  for (const optDef of profileOptions) {
    const opt = document.createElement("option");
    opt.value = optDef.id;
    opt.textContent = optDef.label;
    opt.selected = profile.profileId === optDef.id;
    profileSelect.append(opt);
  }
  profileSelect.addEventListener("change", () => {
    void (async () => {
      try {
        const nextId = (profileSelect.value === "pos58-standard" ? "pos58-standard" : "pos80-standard") as PrinterProfileId;
        const nextWidth: PaperWidthMm = nextId === "pos58-standard" ? 58 : 80;
        bridge.setProfile?.({ profileId: nextId, widthMm: nextWidth });
        ctx.onPaperWidthChange(nextWidth);
        const caps = await bridge.capabilities();
        ctx.onBridgeUpdated(caps, null);
      } catch (err) {
        ctx.onError(err);
      }
    })();
  });
  profileField.append(profileSelect);
  devCard.append(profileField);

  // 2. Transport selector (Auto / Direct Bluetooth / Local Bridge / Browser Print)
  if (bridge.setProfile) {
    const transportField = el("div", undefined, "pos-field");
    transportField.append(el("label", t("Printer Transport")));
    const transportSelect = document.createElement("select");
    transportSelect.className = "pos-select";
    transportSelect.setAttribute("aria-label", t("Printer Transport"));
    const transportOptions: readonly { value: PrinterTransportKind; label: string }[] = [
      { value: "auto", label: t("Auto (Bluetooth -> Local Bridge -> Browser)") },
      { value: "web_bluetooth", label: t("Direct Bluetooth (POS80 Web Bluetooth)") },
      { value: "local_bridge", label: t("Local Bridge (127.0.0.1 Helper)") },
      { value: "browser", label: t("Browser System Print") },
    ];
    for (const optDef of transportOptions) {
      const opt = document.createElement("option");
      opt.value = optDef.value;
      opt.textContent = optDef.label;
      opt.selected = profile.transport === optDef.value;
      transportSelect.append(opt);
    }
    transportSelect.addEventListener("change", () => {
      void (async () => {
        try {
          const transport = transportSelect.value as PrinterTransportKind;
          bridge.setProfile?.({ transport });
          const caps = await bridge.capabilities();
          ctx.onBridgeUpdated(caps, null);
        } catch (err) {
          ctx.onError(err);
        }
      })();
    });
    transportField.append(transportSelect);
    devCard.append(transportField);
  }

  // 3. Bluetooth pairing controls (when CompositePosDeviceBridge is active)
  if (bridge instanceof CompositePosDeviceBridge && compositeDiag) {
    const btPanel = el("div", undefined, "pos-subpanel");
    const btHead = el("div", undefined, "pos-row-between");
    const btLabel = compositeDiag.pairedBluetoothDevice
      ? `${compositeDiag.pairedBluetoothDevice.deviceName}`
      : t("No Bluetooth printer paired");
    const btBadgeText = !compositeDiag.bluetoothSupported
      ? t("Bluetooth unavailable")
      : compositeDiag.bluetoothConnected
        ? t("Connected")
        : compositeDiag.pairedBluetoothDevice
          ? t("Reconnect needed")
          : t("Not paired");
    const btBadgeCls = compositeDiag.bluetoothConnected
      ? "pos-badge pos-badge-ok"
      : compositeDiag.bluetoothSupported
        ? "pos-badge pos-badge-warn"
        : "pos-badge";
    btHead.append(el("strong", btLabel), el("span", btBadgeText, btBadgeCls));
    btPanel.append(btHead);

    const btBtns = el("div", undefined, "pos-row");
    const pairBtn = button(t("Pair POS80 Bluetooth"), () => {
      void (async () => {
        try {
          const meta = await bridge.pairBluetoothDevice({ fallbackToAllDevices: false });
          const caps = await bridge.capabilities();
          ctx.onAnnounce?.(`${t("Paired")}: ${meta.deviceName}`);
          ctx.onBridgeUpdated(caps, null);
        } catch (err) {
          ctx.onError(err);
        }
      })();
    }, "pos-btn pos-btn-primary");
    pairBtn.disabled = !compositeDiag.bluetoothSupported;
    btBtns.append(pairBtn);

    const scanAllBtn = button(t("Scan All Bluetooth"), () => {
      void (async () => {
        try {
          const meta = await bridge.pairBluetoothDevice({ acceptAllDevices: true });
          const caps = await bridge.capabilities();
          ctx.onAnnounce?.(`${t("Paired")}: ${meta.deviceName}`);
          ctx.onBridgeUpdated(caps, null);
        } catch (err) {
          ctx.onError(err);
        }
      })();
    }, "pos-btn");
    scanAllBtn.disabled = !compositeDiag.bluetoothSupported;
    btBtns.append(scanAllBtn);

    if (compositeDiag.pairedBluetoothDevice) {
      btBtns.append(button(t("Forget Device"), () => {
        void (async () => {
          bridge.forgetBluetoothDevice();
          const caps = await bridge.capabilities();
          ctx.onBridgeUpdated(caps, null);
        })();
      }, "pos-btn"));
    }
    btPanel.append(btBtns);
    devCard.append(btPanel);

    // 4. Local Bridge loopback URL configuration
    const bridgeField = el("div", undefined, "pos-field");
    const bridgeHeader = el("div", undefined, "pos-row-between");
    bridgeHeader.append(
      el("label", t("Local Bridge URL")),
      el(
        "span",
        compositeDiag.localBridgeReachable
          ? (compositeDiag.localBridgeConnected ? t("Bridge Ready") : t("Bridge Online (Printer Offline)"))
          : t("Bridge Offline"),
        compositeDiag.localBridgeReachable && compositeDiag.localBridgeConnected
          ? "pos-badge pos-badge-ok"
          : "pos-badge pos-badge-warn",
      ),
    );
    bridgeField.append(bridgeHeader);
    const bridgeRow = el("div", undefined, "pos-row");
    const bridgeInput = document.createElement("input");
    bridgeInput.type = "url";
    bridgeInput.className = "pos-input pos-input-grow";
    bridgeInput.value = profile.bridgeUrl;
    bridgeInput.placeholder = "http://127.0.0.1:19100";
    bridgeInput.setAttribute("aria-label", t("Local Bridge URL"));
    const saveBridgeBtn = button(t("Save Bridge URL"), () => {
      void (async () => {
        try {
          const validUrl = validateLoopbackBridgeUrl(bridgeInput.value);
          bridgeInput.value = validUrl;
          bridge.setProfile({ bridgeUrl: validUrl });
          const caps = await bridge.capabilities();
          ctx.onBridgeUpdated(caps, null);
        } catch (err) {
          ctx.onError(err);
        }
      })();
    }, "pos-btn");
    bridgeRow.append(bridgeInput, saveBridgeBtn);
    bridgeField.append(bridgeRow);
    devCard.append(bridgeField);
  }

  // 5. Browser fallback width pills when running pure browser print
  if (bridgeCaps?.adapter === "browser") {
    const widths = el("div", undefined, "pos-segmented");
    for (const mm of [58, 80] as const) {
      widths.append(button(`${mm} mm`, () => ctx.onPaperWidthChange(mm), ctx.paperWidth === mm ? "pos-btn pos-btn-active" : "pos-btn"));
    }
    devCard.append(
      widths,
      el("p", t("Select the thermal printer in the system dialog. On iMin, enable the compatible Android print service first."), "pos-subtitle"),
    );
  }

  // 6. Active printer list
  for (const p of bridgeCaps?.printers ?? []) {
    const row = el("div", undefined, "pos-tender-row");
    const cls = p.connected && p.paperStatus === "ok" ? "pos-badge pos-badge-ok" : "pos-badge pos-badge-err";
    if (bridgeCaps?.adapter === "browser" && p.connected) {
      row.append(el("strong", t("System print")), el("span", `${ctx.paperWidth} mm`, "pos-badge"));
    } else {
      row.append(el("strong", p.name), el("span", `${p.widthMm}mm · ${p.paperStatus}`, cls));
    }
    devCard.append(row);
  }

  // 7. Test Connection, Test Print & Test Scan actions
  const testRow = el("div", undefined, "pos-row");
  if (bridge.testConnection) {
    const testConnBtn = button(t("Test Connection"), () => {
      void (async () => {
        try {
          const printerId = bridgeCaps?.printers.find(p => p.role === "receipt")?.id;
          const check = await bridge.testConnection!(printerId);
          const caps = await bridge.capabilities();
          ctx.onAnnounce?.(check.message);
          ctx.onBridgeUpdated(caps, check);
        } catch (err) {
          ctx.onError(err);
        }
      })();
    }, "pos-btn");
    testRow.append(testConnBtn);
  }

  const testPrintBtn = button(t("Test Print"), () => {
    void (async () => {
      if (!activeRegister) return;
      try {
        const doc = buildTestReceiptDocument(
          activeRegister.name,
          activeRegister.code,
          ctx.cashierName,
          ctx.timeZone ?? "Asia/Jakarta",
          ctx.decorate,
        );
        const printer = bridgeCaps?.printers.find(p => p.role === "receipt")?.id ?? "browser-default";
        const job = buildReceiptPrintJob({
          registerId: activeRegister.id,
          printerId: printer,
          documentId: "test",
          receipt: doc,
          widthMm: ctx.paperWidth,
          copyStatus: "test",
          attemptKey: newRequestId().slice(0, 8),
          openDrawer: false,
        });
        const rec = await bridge.submitPrint(job);
        ctx.onPrintJob(rec);
      } catch (err) {
        ctx.onError(err);
      }
    })();
  }, "pos-btn");
  testPrintBtn.prepend(icon("printer"));

  const testScanBtn = button(ctx.testScanMode ? t("Exit Test Scan") : t("Test Scan"), () => {
    ctx.onToggleTestScan();
  }, ctx.testScanMode ? "pos-btn pos-btn-active" : "pos-btn");
  testScanBtn.prepend(icon("scan-barcode"));
  testRow.append(testPrintBtn, testScanBtn);
  devCard.append(testRow);

  if (ctx.lastConnectionCheck) {
    const check = ctx.lastConnectionCheck;
    devCard.append(
      el(
        "div",
        `${check.printerName}: ${check.message}`,
        check.ok ? "pos-badge pos-badge-ok" : "pos-badge pos-badge-err",
      ),
    );
  }

  if (ctx.testScanMode || ctx.lastTestScan) {
    devCard.append(
      el(
        "div",
        t("Last test scan: {value}", { value: ctx.lastTestScan || t("(scan a barcode now)") }),
        "pos-badge pos-badge-accent",
      ),
    );
  }

  if (ctx.printJobs.length > 0) {
    devCard.append(el("span", t("Recent Print Jobs"), "pos-section-label"));
    const jobList = el("div", undefined, "pos-tender-list");
    for (const job of ctx.printJobs.slice(0, 10)) {
      const row = el("div", undefined, "pos-tender-row");
      row.append(
        el("span", `${job.document_kind} #${job.document_id} (${job.copy_status})`),
        el("span", job.status, job.status === "confirmed" || job.status === "handed_off" ? "pos-badge pos-badge-ok" : "pos-badge pos-badge-err"),
      );
      if (job.error) row.append(el("span", job.error, "pos-subtitle"));
      jobList.append(row);
    }
    devCard.append(jobList);
  }

  // Right: Diagnostics & Register Events Feed
  const diagCard = el("div", undefined, "pos-card");
  const diagHead = el("div", undefined, "pos-card-header");
  diagHead.append(el("h2", t("Diagnostics"), "pos-title"));
  diagCard.append(diagHead);
  const dl = el("dl", undefined, "pos-card-meta");
  const add = (k: string, v: string) => { dl.append(el("dt", k), el("dd", v)); };
  const d = ctx.diagnostics;
  add(t("Catalog age"), d.catalogId !== null ? `#${d.catalogId} · ${d.catalogAgeSec ?? 0}s` : "—");
  add(t("Queue depth"), `${d.pendingCount}${d.oldestPendingAgeMs !== null ? ` (${Math.round(d.oldestPendingAgeMs / 1000)}s)` : ""}`);
  add(t("Last ACK latency"), d.lastAckLatencyMs !== null ? `${d.lastAckLatencyMs} ms` : "—");
  add(t("Last Request ID"), d.lastRequestId ?? "—");
  add(t("Persistent storage"), d.storageDurable ? "IndexedDB" : t("Memory (offline cash blocked)"));
  add(t("Active Printer Transport"), compositeDiag ? compositeDiag.resolvedTransport : (bridgeCaps?.adapter ?? "browser"));
  diagCard.append(dl);

  const drainBtn = button(
    d.drainModePaused ? t("Resume sales") : t("Pause new sales (drain mode)"),
    () => { ctx.onToggleDrainMode(); },
    d.drainModePaused ? "pos-btn pos-btn-primary" : "pos-btn",
  );
  diagCard.append(drainBtn);

  const evHead = el("div", undefined, "pos-row-between");
  evHead.append(
    el("span", `${t("Register Events")} (cursor ${d.eventCursor})`, "pos-section-label"),
    button(t("Poll Events"), () => { void ctx.onPollEvents(); }, "pos-btn pos-btn-sm"),
  );
  diagCard.append(evHead);
  if (d.registerEvents.length > 0) {
    const wrap = el("div", undefined, "pos-table-wrap");
    const tbl = el("table", undefined, "pos-table");
    const tb = el("tbody");
    for (const ev of d.registerEvents.slice(0, 15)) {
      const tr = el("tr");
      tr.append(
        el("td", String(ev.sequence)),
        el("td", ev.type),
        el("td", `${ev.resource.model}#${ev.resource.id}`),
      );
      tb.append(tr);
    }
    tbl.append(tb);
    wrap.append(tbl);
    diagCard.append(wrap);
  }

  split.append(devCard, diagCard);
  body.append(split);
  return body;
}
