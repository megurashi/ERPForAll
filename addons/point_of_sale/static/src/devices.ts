/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
/**
 * POS Device Bridge port (`capabilities`, `submitPrint`, `getPrintStatus`, `onScan`, `dispose`),
 * standardized POS80 printer profile persistence, ESC/POS Web Bluetooth & Local Bridge transports,
 * composite auto-fallback bridge, browser print adapter, and deterministic mock bridge adapter.
 */
import type { BridgeScanFrame } from "./scanner.js";
import type { KitchenTicketDocument, PaperWidthMm, ReceiptDocument } from "./receipt.js";
import { receiptContentHash, renderKitchenTicketElement, renderReceiptElement } from "./receipt.js";
import {
  encodeEscPosConnectionProbe,
  encodeEscPosKitchenTicket,
  encodeEscPosReceipt,
  type EscPosEncoding,
} from "./escpos.js";

// Persist only the mechanical width, never a receipt or a printer credential.
export function paperPreference(company: number, register: number, width?: PaperWidthMm): PaperWidthMm {
  const key = "pos.paper.v1:" + company + ":" + register;
  try {
    if (width) localStorage.setItem(key, String(width));
    return localStorage.getItem(key) === "58" ? 58 : 80;
  } catch {
    return width ?? 80;
  }
}

export type PrinterProfileId = "pos80-standard" | "pos58-standard";
export type PrinterTransportKind = "auto" | "web_bluetooth" | "local_bridge" | "browser";

export interface PosPrinterProfile {
  readonly profileId: PrinterProfileId;
  readonly label: string;
  readonly widthMm: PaperWidthMm;
  readonly transport: PrinterTransportKind;
  readonly bluetoothNamePrefix: string;
  readonly bridgeUrl: string;
  readonly cutPaper: boolean;
  readonly openDrawer: boolean;
  readonly encoding: EscPosEncoding;
}

export interface PairedBluetoothDeviceMeta {
  readonly deviceId: string;
  readonly deviceName: string;
  readonly serviceUuid?: string;
  readonly characteristicUuid?: string;
}

export interface PrinterConnectionCheckResult {
  readonly ok: boolean;
  readonly transport: PrinterTransportKind;
  readonly printerId: string;
  readonly printerName: string;
  readonly message: string;
  readonly latencyMs?: number;
}

export interface RegisterPrinterConfigLike {
  readonly id: number;
  readonly company_id: readonly [number, string];
  readonly printer_profile?: string | null;
  readonly printer_width_mm?: number | null;
  readonly printer_transport?: string | null;
  readonly printer_bridge_url?: string | null;
}

export const DEFAULT_LOCAL_BRIDGE_URL = "http://127.0.0.1:19100";

export const POS80_BLUETOOTH_NAME_PREFIXES = ["POS80", "POS-80", "RP80", "MPT", "Printer"] as const;

export const POS80_BLUETOOTH_SERVICE_UUIDS = [
  "000018f0-0000-1000-8000-00805f9b34fb",
  "49535343-fe7d-4ae5-8fa9-9fafd205e455",
  "e7810a71-73ae-499d-8c15-faa9aef0c3f2",
  "0000ff00-0000-1000-8000-00805f9b34fb",
] as const;

export const POS80_STANDARD_PROFILE: PosPrinterProfile = {
  profileId: "pos80-standard",
  label: "POS80 Thermal 80mm (ESC/POS)",
  widthMm: 80,
  transport: "auto",
  bluetoothNamePrefix: "POS80",
  bridgeUrl: DEFAULT_LOCAL_BRIDGE_URL,
  cutPaper: true,
  openDrawer: false,
  encoding: "cp437",
};

export const POS58_STANDARD_PROFILE: PosPrinterProfile = {
  profileId: "pos58-standard",
  label: "POS58 Thermal 58mm (ESC/POS)",
  widthMm: 58,
  transport: "auto",
  bluetoothNamePrefix: "POS80",
  bridgeUrl: DEFAULT_LOCAL_BRIDGE_URL,
  cutPaper: true,
  openDrawer: false,
  encoding: "cp437",
};

export function getPresetPrinterProfile(profileId: PrinterProfileId): PosPrinterProfile {
  return profileId === "pos58-standard" ? { ...POS58_STANDARD_PROFILE } : { ...POS80_STANDARD_PROFILE };
}

export function validateLoopbackBridgeUrl(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) throw new Error("Local bridge URL cannot be empty.");
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(`Invalid local bridge URL "${raw}".`);
  }
  if (parsed.protocol !== "http:") {
    throw new Error("Local bridge URL must use http:// on loopback.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("Local bridge URL must not contain credentials.");
  }
  if (parsed.search || parsed.hash || (parsed.pathname && parsed.pathname !== "/")) {
    throw new Error("Local bridge URL must only include scheme, loopback host, and port.");
  }
  const host = parsed.hostname.toLowerCase();
  if (host !== "127.0.0.1" && host !== "localhost" && host !== "[::1]" && host !== "::1") {
    throw new Error(`Local bridge URL host "${parsed.hostname}" must be loopback (127.0.0.1, localhost, or [::1]).`);
  }
  return parsed.origin;
}

function printerPreferenceKey(companyId: number, registerId: number): string {
  return `pos.printer.v1:${companyId}:${registerId}`;
}

interface StoredPrinterPreference {
  profileId?: PrinterProfileId;
  widthMm?: PaperWidthMm;
  transport?: PrinterTransportKind;
  bluetoothNamePrefix?: string;
  bridgeUrl?: string;
  cutPaper?: boolean;
  openDrawer?: boolean;
  encoding?: EscPosEncoding;
  bluetoothDevice?: PairedBluetoothDeviceMeta | null;
}

function normalizeProfileId(raw: unknown, widthHint?: unknown): PrinterProfileId {
  if (raw === "pos58-standard") return "pos58-standard";
  if (raw === "pos80-standard") return "pos80-standard";
  return widthHint === 58 ? "pos58-standard" : "pos80-standard";
}

function normalizeTransport(raw: unknown): PrinterTransportKind {
  if (raw === "web_bluetooth" || raw === "local_bridge" || raw === "browser" || raw === "auto") {
    return raw;
  }
  return "auto";
}

function readStoredPrinterPreference(companyId: number, registerId: number): StoredPrinterPreference | null {
  try {
    const raw = localStorage.getItem(printerPreferenceKey(companyId, registerId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    return parsed as StoredPrinterPreference;
  } catch {
    return null;
  }
}

export function resolveRegisterPrinterProfile(register: RegisterPrinterConfigLike): {
  profile: PosPrinterProfile;
  bluetoothDevice: PairedBluetoothDeviceMeta | null;
} {
  const companyId = register.company_id[0];
  const registerId = register.id;
  const regProfileId = normalizeProfileId(register.printer_profile, register.printer_width_mm);
  const preset = getPresetPrinterProfile(regProfileId);

  let safeBridgeUrl = DEFAULT_LOCAL_BRIDGE_URL;
  if (typeof register.printer_bridge_url === "string" && register.printer_bridge_url.trim()) {
    try {
      safeBridgeUrl = validateLoopbackBridgeUrl(register.printer_bridge_url);
    } catch {
      safeBridgeUrl = DEFAULT_LOCAL_BRIDGE_URL;
    }
  }

  let profile: PosPrinterProfile = {
    ...preset,
    widthMm: register.printer_width_mm === 58 || regProfileId === "pos58-standard" ? 58 : 80,
    transport: normalizeTransport(register.printer_transport),
    bridgeUrl: safeBridgeUrl,
  };

  const stored = readStoredPrinterPreference(companyId, registerId);
  let bluetoothDevice: PairedBluetoothDeviceMeta | null = null;
  if (stored) {
    const effectiveProfileId = stored.profileId
      ? normalizeProfileId(stored.profileId, stored.widthMm)
      : profile.profileId;
    const effectivePreset = getPresetPrinterProfile(effectiveProfileId);
    const widthMm: PaperWidthMm = stored.widthMm === 58 || stored.widthMm === 80
      ? stored.widthMm
      : effectivePreset.widthMm;
    let bridgeUrl = profile.bridgeUrl;
    if (typeof stored.bridgeUrl === "string" && stored.bridgeUrl.trim()) {
      try {
        bridgeUrl = validateLoopbackBridgeUrl(stored.bridgeUrl);
      } catch {
        bridgeUrl = profile.bridgeUrl;
      }
    }
    profile = {
      profileId: effectiveProfileId,
      label: effectivePreset.label,
      widthMm,
      transport: stored.transport ? normalizeTransport(stored.transport) : profile.transport,
      bluetoothNamePrefix: typeof stored.bluetoothNamePrefix === "string" && stored.bluetoothNamePrefix.trim()
        ? stored.bluetoothNamePrefix.trim()
        : profile.bluetoothNamePrefix,
      bridgeUrl,
      cutPaper: typeof stored.cutPaper === "boolean" ? stored.cutPaper : profile.cutPaper,
      openDrawer: typeof stored.openDrawer === "boolean" ? stored.openDrawer : profile.openDrawer,
      encoding: stored.encoding === "utf8" || stored.encoding === "cp437" ? stored.encoding : profile.encoding,
    };
    if (stored.bluetoothDevice && typeof stored.bluetoothDevice.deviceId === "string" && stored.bluetoothDevice.deviceId) {
      bluetoothDevice = {
        deviceId: stored.bluetoothDevice.deviceId,
        deviceName: typeof stored.bluetoothDevice.deviceName === "string" && stored.bluetoothDevice.deviceName
          ? stored.bluetoothDevice.deviceName
          : "POS80 Bluetooth",
        ...(typeof stored.bluetoothDevice.serviceUuid === "string" ? { serviceUuid: stored.bluetoothDevice.serviceUuid } : {}),
        ...(typeof stored.bluetoothDevice.characteristicUuid === "string"
          ? { characteristicUuid: stored.bluetoothDevice.characteristicUuid }
          : {}),
      };
    }
  } else {
    try {
      const legacyRaw = localStorage.getItem("pos.paper.v1:" + companyId + ":" + registerId);
      if (legacyRaw === "58") {
        profile = {
          ...POS58_STANDARD_PROFILE,
          transport: profile.transport,
          bridgeUrl: profile.bridgeUrl,
        };
      }
    } catch {
      // Ignore storage access errors.
    }
  }
  return { profile, bluetoothDevice };
}

export function savePrinterPreference(
  companyId: number,
  registerId: number,
  patch: Partial<PosPrinterProfile> & { bluetoothDevice?: PairedBluetoothDeviceMeta | null },
): void {
  const existing = readStoredPrinterPreference(companyId, registerId) ?? {};
  const next: StoredPrinterPreference = { ...existing };
  if (patch.profileId !== undefined) {
    next.profileId = normalizeProfileId(patch.profileId, patch.widthMm);
    if (patch.widthMm === undefined) {
      next.widthMm = next.profileId === "pos58-standard" ? 58 : 80;
    }
  }
  if (patch.widthMm === 58 || patch.widthMm === 80) {
    next.widthMm = patch.widthMm;
    if (patch.profileId === undefined) {
      next.profileId = patch.widthMm === 58 ? "pos58-standard" : "pos80-standard";
    }
    paperPreference(companyId, registerId, patch.widthMm);
  }
  if (patch.transport !== undefined) next.transport = normalizeTransport(patch.transport);
  if (patch.bluetoothNamePrefix !== undefined) next.bluetoothNamePrefix = patch.bluetoothNamePrefix.trim() || "POS80";
  if (patch.bridgeUrl !== undefined) next.bridgeUrl = validateLoopbackBridgeUrl(patch.bridgeUrl);
  if (patch.cutPaper !== undefined) next.cutPaper = patch.cutPaper;
  if (patch.openDrawer !== undefined) next.openDrawer = patch.openDrawer;
  if (patch.encoding !== undefined) next.encoding = patch.encoding;
  if (patch.bluetoothDevice !== undefined) next.bluetoothDevice = patch.bluetoothDevice;
  try {
    localStorage.setItem(printerPreferenceKey(companyId, registerId), JSON.stringify(next));
  } catch {
    // Ignore storage quota/availability errors.
  }
}

export function clearPrinterPreference(companyId: number, registerId: number): void {
  try {
    localStorage.removeItem(printerPreferenceKey(companyId, registerId));
  } catch {
    // Ignore storage errors.
  }
}

export type PrintJobStatus =
  | "queued"
  | "handed_off"
  | "confirmed"
  | "failed_before_send"
  | "uncertain";

export type PrintDocumentKind = "receipt" | "test" | "kitchen_ticket";

export interface PrinterInfo {
  readonly id: string;
  readonly name: string;
  readonly role: "receipt" | "kitchen";
  readonly stationId?: number;
  readonly widthMm: PaperWidthMm;
  readonly connected: boolean;
  readonly paperStatus: "ok" | "out" | "busy" | "offline";
}

export interface BridgeCapabilities {
  readonly adapter: "browser" | "mock_bridge" | "local_bridge" | "web_bluetooth" | "composite";
  readonly directPrint: boolean;
  readonly cashDrawer: boolean;
  readonly scannerBridge: boolean;
  readonly printers: readonly PrinterInfo[];
}

export interface PrintJobRequest {
  readonly job_id: string;
  readonly register_id: number;
  readonly printer_id: string;
  readonly document_kind: PrintDocumentKind;
  readonly document_id: number | string;
  readonly template_version: number;
  readonly content_hash: string;
  readonly copy_status: "original" | "duplicate" | "test";
  readonly open_drawer: boolean;
  readonly width_mm: PaperWidthMm;
  readonly receipt?: ReceiptDocument;
  readonly kitchenTicket?: KitchenTicketDocument;
}

export interface PrintJobRecord {
  readonly job_id: string;
  readonly printer_id: string;
  readonly document_kind: PrintDocumentKind;
  readonly document_id: number | string;
  readonly content_hash: string;
  readonly copy_status: "original" | "duplicate" | "test";
  readonly status: PrintJobStatus;
  readonly open_drawer_executed: boolean;
  readonly error?: string;
  readonly updated_at_ms: number;
}

export interface PosDeviceBridge {
  capabilities(): Promise<BridgeCapabilities>;
  submitPrint(job: PrintJobRequest): Promise<PrintJobRecord>;
  getPrintStatus(jobId: string): Promise<PrintJobRecord | null>;
  onScan(listener: (frame: BridgeScanFrame) => void): () => void;
  dispose(): void;
  testConnection?(printerId?: string): Promise<PrinterConnectionCheckResult>;
  getProfile?(): PosPrinterProfile;
  setProfile?(patch: Partial<PosPrinterProfile>): void;
}

export function createPrintJobId(input: {
  printerId: string;
  kind: PrintDocumentKind;
  documentId: number | string;
  templateVersion?: number;
  attemptKey: string;
}): string {
  return `${input.printerId}:${input.kind}:${input.documentId}:v${input.templateVersion ?? 1}:${input.attemptKey}`;
}

export function buildReceiptPrintJob(input: {
  registerId: number;
  printerId: string;
  documentId: number | string;
  receipt: ReceiptDocument;
  widthMm: PaperWidthMm;
  copyStatus: "original" | "duplicate" | "test";
  attemptKey: string;
  openDrawer?: boolean;
}): PrintJobRequest {
  // Policy: reprints and test prints NEVER open the cash drawer.
  const openDrawer = input.copyStatus === "original" && Boolean(input.openDrawer);
  return {
    job_id: createPrintJobId({
      printerId: input.printerId,
      kind: input.copyStatus === "test" ? "test" : "receipt",
      documentId: input.documentId,
      attemptKey: input.attemptKey,
    }),
    register_id: input.registerId,
    printer_id: input.printerId,
    document_kind: input.copyStatus === "test" ? "test" : "receipt",
    document_id: input.documentId,
    template_version: 1,
    content_hash: receiptContentHash(input.receipt, input.widthMm),
    copy_status: input.copyStatus,
    open_drawer: openDrawer,
    width_mm: input.widthMm,
    receipt: input.receipt,
  };
}

export class PrintJobConflictError extends Error {
  constructor(jobId: string) {
    super(`Print job "${jobId}" already exists with different content.`);
    this.name = "PrintJobConflictError";
  }
}

function encodeJobToEscPos(job: PrintJobRequest, profile: PosPrinterProfile): Uint8Array | null {
  const effectiveProfile: PosPrinterProfile = {
    ...profile,
    widthMm: job.width_mm,
  };
  if (job.receipt) {
    const allowDrawer = job.copy_status === "original" && job.open_drawer && !job.receipt.duplicate && job.receipt.state !== "test";
    return encodeEscPosReceipt(job.receipt, effectiveProfile, { openDrawer: allowDrawer });
  }
  if (job.kitchenTicket) {
    return encodeEscPosKitchenTicket(job.kitchenTicket, effectiveProfile);
  }
  return null;
}

const BASE64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

function bytesToBase64(bytes: Uint8Array): string {
  if (typeof btoa === "function") {
    let binary = "";
    for (let i = 0; i < bytes.length; i++) {
      binary += String.fromCharCode(bytes[i]!);
    }
    return btoa(binary);
  }
  let out = "";
  for (let i = 0; i < bytes.length; i += 3) {
    const b0 = bytes[i]!;
    const has1 = i + 1 < bytes.length;
    const has2 = i + 2 < bytes.length;
    const b1 = has1 ? bytes[i + 1]! : 0;
    const b2 = has2 ? bytes[i + 2]! : 0;
    const triplet = (b0 << 16) | (b1 << 8) | b2;
    out += BASE64_ALPHABET[(triplet >> 18) & 0x3f];
    out += BASE64_ALPHABET[(triplet >> 12) & 0x3f];
    out += has1 ? BASE64_ALPHABET[(triplet >> 6) & 0x3f] : "=";
    out += has2 ? BASE64_ALPHABET[triplet & 0x3f] : "=";
  }
  return out;
}

// ---------------------------------------------------------------------------
// Web Bluetooth POS80 Printer Transport
// ---------------------------------------------------------------------------

export interface WebBluetoothCharacteristicLike {
  readonly uuid: string;
  readonly properties: {
    readonly write?: boolean;
    readonly writeWithoutResponse?: boolean;
  };
  writeValueWithoutResponse?(value: BufferSource): Promise<void>;
  writeValueWithResponse?(value: BufferSource): Promise<void>;
  writeValue?(value: BufferSource): Promise<void>;
}

export interface WebBluetoothServiceLike {
  readonly uuid: string;
  getCharacteristics?(): Promise<readonly WebBluetoothCharacteristicLike[]>;
}

export interface WebBluetoothGattServerLike {
  readonly connected: boolean;
  connect(): Promise<WebBluetoothGattServerLike>;
  disconnect?(): void;
  getPrimaryService(service: string): Promise<WebBluetoothServiceLike>;
  getPrimaryServices?(): Promise<readonly WebBluetoothServiceLike[]>;
}

export interface WebBluetoothDeviceLike {
  readonly id: string;
  readonly name?: string;
  readonly gatt?: WebBluetoothGattServerLike;
  addEventListener?(type: string, listener: () => void): void;
  removeEventListener?(type: string, listener: () => void): void;
}

export interface WebBluetoothRequestOptions {
  readonly filters?: readonly ({ readonly namePrefix: string } | { readonly services: readonly string[] })[];
  readonly optionalServices?: readonly string[];
  readonly acceptAllDevices?: boolean;
}

export interface WebBluetoothNavigatorLike {
  requestDevice(options: WebBluetoothRequestOptions): Promise<WebBluetoothDeviceLike>;
  getDevices?(): Promise<readonly WebBluetoothDeviceLike[]>;
}

export function chunkEscPosPayload(bytes: Uint8Array, chunkSize = 20): Uint8Array[] {
  if (!Number.isSafeInteger(chunkSize) || chunkSize < 20 || chunkSize > 100) {
    throw new RangeError(`ATT chunk size must be between 20 and 100 bytes (got ${chunkSize}).`);
  }
  if (bytes.length === 0) return [];
  const chunks: Uint8Array[] = [];
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    chunks.push(bytes.subarray(offset, Math.min(offset + chunkSize, bytes.length)));
  }
  return chunks;
}

function defaultWebBluetoothNavigator(): WebBluetoothNavigatorLike | undefined {
  const nav = globalThis.navigator as unknown as { bluetooth?: WebBluetoothNavigatorLike } | undefined;
  return nav?.bluetooth;
}

export class WebBluetoothPrinterTransport implements PosDeviceBridge {
  private readonly jobs = new Map<string, PrintJobRecord>();
  private readonly scanListeners = new Set<(frame: BridgeScanFrame) => void>();
  private readonly bluetooth: WebBluetoothNavigatorLike | undefined;
  private profile: PosPrinterProfile;
  private readonly chunkSize: number;
  private pairedMeta: PairedBluetoothDeviceMeta | null;
  private activeDevice: WebBluetoothDeviceLike | null = null;
  private activeCharacteristic: WebBluetoothCharacteristicLike | null = null;
  private readonly onDevicePaired?: (meta: PairedBluetoothDeviceMeta) => void;
  private disposed = false;

  private readonly onGattDisconnected = () => {
    this.activeCharacteristic = null;
  };

  constructor(options: {
    readonly bluetooth?: WebBluetoothNavigatorLike;
    readonly profile?: PosPrinterProfile;
    readonly chunkSize?: number;
    readonly pairedDevice?: PairedBluetoothDeviceMeta | null;
    readonly onDevicePaired?: (meta: PairedBluetoothDeviceMeta) => void;
  } = {}) {
    this.bluetooth = options.bluetooth ?? defaultWebBluetoothNavigator();
    this.profile = options.profile ? { ...options.profile } : { ...POS80_STANDARD_PROFILE };
    const size = options.chunkSize ?? 20;
    if (!Number.isSafeInteger(size) || size < 20 || size > 100) {
      throw new RangeError(`ATT chunk size must be between 20 and 100 bytes (got ${size}).`);
    }
    this.chunkSize = size;
    this.pairedMeta = options.pairedDevice ?? null;
    this.onDevicePaired = options.onDevicePaired;
  }

  isSupported(): boolean {
    return Boolean(this.bluetooth && typeof this.bluetooth.requestDevice === "function");
  }

  getProfile(): PosPrinterProfile {
    return { ...this.profile };
  }

  setProfile(patch: Partial<PosPrinterProfile>): void {
    this.profile = { ...this.profile, ...patch };
  }

  getPairedDevice(): PairedBluetoothDeviceMeta | null {
    return this.pairedMeta ? { ...this.pairedMeta } : null;
  }

  setPairedDevice(meta: PairedBluetoothDeviceMeta | null): void {
    if (this.pairedMeta?.deviceId !== meta?.deviceId) {
      this.detachDevice();
    }
    this.pairedMeta = meta ? { ...meta } : null;
  }

  private detachDevice(): void {
    this.activeDevice?.removeEventListener?.("gattserverdisconnected", this.onGattDisconnected);
    this.activeDevice = null;
    this.activeCharacteristic = null;
  }

  disconnect(): void {
    try {
      this.activeDevice?.gatt?.disconnect?.();
    } catch {
      // Ignore disconnect errors.
    }
    this.detachDevice();
  }

  private buildRequestFilters(): readonly ({ readonly namePrefix: string } | { readonly services: readonly string[] })[] {
    const prefixes = new Set<string>([
      ...(this.profile.bluetoothNamePrefix.trim() ? [this.profile.bluetoothNamePrefix.trim()] : []),
      ...POS80_BLUETOOTH_NAME_PREFIXES,
    ]);
    return [
      ...[...prefixes].map(namePrefix => ({ namePrefix })),
      ...POS80_BLUETOOTH_SERVICE_UUIDS.map(uuid => ({ services: [uuid] })),
    ];
  }

  async pairDevice(options: { readonly acceptAllDevices?: boolean; readonly fallbackToAllDevices?: boolean } = {}): Promise<PairedBluetoothDeviceMeta> {
    if (this.disposed) throw new Error("Device bridge has been disposed.");
    if (!this.bluetooth || typeof this.bluetooth.requestDevice !== "function") {
      throw new Error("Web Bluetooth is not supported in this browser. Use Local Bridge or Browser Print.");
    }
    const optionalServices = [...POS80_BLUETOOTH_SERVICE_UUIDS];
    let device: WebBluetoothDeviceLike;
    if (options.acceptAllDevices) {
      device = await this.bluetooth.requestDevice({ acceptAllDevices: true, optionalServices });
    } else {
      try {
        device = await this.bluetooth.requestDevice({
          filters: this.buildRequestFilters(),
          optionalServices,
        });
      } catch (err) {
        const errName = err instanceof Error ? err.name : "";
        const allowFallback = options.fallbackToAllDevices === true || errName === "TypeError" || errName === "NotSupportedError";
        if (!allowFallback) throw err;
        device = await this.bluetooth.requestDevice({ acceptAllDevices: true, optionalServices });
      }
    }

    const connected = await this.connectDeviceGatt(device);
    if (!connected.characteristic) {
      throw new Error(`Connected to "${device.name || device.id}", but no writable ESC/POS GATT characteristic was found.`);
    }
    const meta: PairedBluetoothDeviceMeta = {
      deviceId: device.id,
      deviceName: device.name?.trim() || this.profile.label,
      serviceUuid: connected.serviceUuid,
      characteristicUuid: connected.characteristic.uuid,
    };
    this.pairedMeta = meta;
    this.onDevicePaired?.(meta);
    return meta;
  }

  private async connectDeviceGatt(
    device: WebBluetoothDeviceLike,
  ): Promise<{ serviceUuid?: string; characteristic: WebBluetoothCharacteristicLike | null }> {
    if (!device.gatt) {
      return { characteristic: null };
    }
    const server = device.gatt.connected ? device.gatt : await device.gatt.connect();
    const candidateServices: WebBluetoothServiceLike[] = [];
    const triedUuids = new Set<string>();

    const serviceUuids = [
      ...(this.pairedMeta?.serviceUuid ? [this.pairedMeta.serviceUuid] : []),
      ...POS80_BLUETOOTH_SERVICE_UUIDS,
    ];
    for (const uuid of serviceUuids) {
      if (triedUuids.has(uuid)) continue;
      triedUuids.add(uuid);
      try {
        const svc = await server.getPrimaryService(uuid);
        candidateServices.push(svc);
      } catch {
        // Service UUID not present on this printer; try next UUID.
      }
    }
    if (candidateServices.length === 0 && typeof server.getPrimaryServices === "function") {
      try {
        candidateServices.push(...(await server.getPrimaryServices()));
      } catch {
        // Ignore service enumeration errors.
      }
    }

    let fallbackChar: { serviceUuid: string; char: WebBluetoothCharacteristicLike } | null = null;
    for (const svc of candidateServices) {
      if (typeof svc.getCharacteristics !== "function") continue;
      let chars: readonly WebBluetoothCharacteristicLike[] = [];
      try {
        chars = await svc.getCharacteristics();
      } catch {
        continue;
      }
      for (const char of chars) {
        const writable = Boolean(char.properties.writeWithoutResponse || char.properties.write);
        if (!writable) continue;
        if (this.pairedMeta?.characteristicUuid && char.uuid === this.pairedMeta.characteristicUuid) {
          this.bindActiveDevice(device, char);
          return { serviceUuid: svc.uuid, characteristic: char };
        }
        if (!fallbackChar) {
          fallbackChar = { serviceUuid: svc.uuid, char };
        }
      }
    }

    if (fallbackChar) {
      this.bindActiveDevice(device, fallbackChar.char);
      return { serviceUuid: fallbackChar.serviceUuid, characteristic: fallbackChar.char };
    }
    return { characteristic: null };
  }

  private bindActiveDevice(device: WebBluetoothDeviceLike, char: WebBluetoothCharacteristicLike): void {
    if (this.activeDevice !== device) {
      this.activeDevice?.removeEventListener?.("gattserverdisconnected", this.onGattDisconnected);
      this.activeDevice = device;
      this.activeDevice.addEventListener?.("gattserverdisconnected", this.onGattDisconnected);
    }
    this.activeCharacteristic = char;
  }

  private isMatchForPairedOrPos80(device: WebBluetoothDeviceLike): boolean {
    if (this.pairedMeta && device.id === this.pairedMeta.deviceId) return true;
    const name = device.name?.toUpperCase() ?? "";
    return POS80_BLUETOOTH_NAME_PREFIXES.some(prefix => name.startsWith(prefix.toUpperCase()));
  }

  async reconnectSilently(): Promise<boolean> {
    if (this.disposed || !this.bluetooth) return false;
    if (this.activeDevice?.gatt?.connected && this.activeCharacteristic) {
      return true;
    }
    if (this.activeDevice && this.pairedMeta && this.activeDevice.id === this.pairedMeta.deviceId) {
      try {
        const res = await this.connectDeviceGatt(this.activeDevice);
        if (res.characteristic) return true;
      } catch {
        this.activeCharacteristic = null;
        return false;
      }
    }
    if (typeof this.bluetooth.getDevices !== "function") {
      return false;
    }
    try {
      const devices = await this.bluetooth.getDevices();
      const target =
        (this.pairedMeta ? devices.find(d => d.id === this.pairedMeta!.deviceId) : undefined) ??
        devices.find(d => this.isMatchForPairedOrPos80(d));
      if (!target) return false;
      const res = await this.connectDeviceGatt(target);
      if (!res.characteristic) return false;
      if (!this.pairedMeta) {
        this.pairedMeta = {
          deviceId: target.id,
          deviceName: target.name?.trim() || this.profile.label,
          serviceUuid: res.serviceUuid,
          characteristicUuid: res.characteristic.uuid,
        };
      }
      return true;
    } catch {
      // User gesture required or device out of range: stay disconnected cleanly without throwing.
      this.activeCharacteristic = null;
      return false;
    }
  }

  private async writeBytes(bytes: Uint8Array): Promise<{ ok: boolean; uncertain: boolean; error?: string }> {
    const char = this.activeCharacteristic;
    if (!char || !this.activeDevice?.gatt?.connected) {
      return { ok: false, uncertain: false, error: "Bluetooth printer is not connected." };
    }
    const chunks = chunkEscPosPayload(bytes, this.chunkSize);
    const useWithoutResponse =
      Boolean(char.properties.writeWithoutResponse) && typeof char.writeValueWithoutResponse === "function";

    let sentChunks = 0;
    try {
      for (const chunk of chunks) {
        const buf = new Uint8Array(chunk);
        if (useWithoutResponse && char.writeValueWithoutResponse) {
          await char.writeValueWithoutResponse(buf);
        } else if (typeof char.writeValueWithResponse === "function") {
          await char.writeValueWithResponse(buf);
        } else if (typeof char.writeValue === "function") {
          await char.writeValue(buf);
        } else {
          return { ok: false, uncertain: sentChunks > 0, error: "Bluetooth characteristic is not writable." };
        }
        sentChunks++;
      }
      return { ok: true, uncertain: false };
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Bluetooth GATT write failed.";
      return { ok: false, uncertain: sentChunks > 0, error: msg };
    }
  }

  async capabilities(): Promise<BridgeCapabilities> {
    const connected = await this.reconnectSilently();
    const printerId = this.pairedMeta?.deviceId ?? "pos80-bluetooth";
    const printerName = this.pairedMeta?.deviceName ?? `${this.profile.label} (Bluetooth)`;
    return {
      adapter: "web_bluetooth",
      directPrint: this.isSupported(),
      cashDrawer: true,
      scannerBridge: false,
      printers: [
        {
          id: printerId,
          name: printerName,
          role: "receipt",
          widthMm: this.profile.widthMm,
          connected,
          paperStatus: connected ? "ok" : "offline",
        },
      ],
    };
  }

  async testConnection(printerId?: string): Promise<PrinterConnectionCheckResult> {
    const started = Date.now();
    const id = printerId ?? this.pairedMeta?.deviceId ?? "pos80-bluetooth";
    const name = this.pairedMeta?.deviceName ?? this.profile.label;
    if (!this.isSupported()) {
      return {
        ok: false,
        transport: "web_bluetooth",
        printerId: id,
        printerName: name,
        message: "Web Bluetooth is unavailable in this browser.",
      };
    }
    const connected = await this.reconnectSilently();
    if (!connected) {
      return {
        ok: false,
        transport: "web_bluetooth",
        printerId: id,
        printerName: name,
        message: this.pairedMeta
          ? `Bluetooth printer "${name}" requires pairing or reconnect via user click.`
          : "No POS80 Bluetooth printer paired yet.",
      };
    }
    const writeRes = await this.writeBytes(encodeEscPosConnectionProbe());
    if (!writeRes.ok) {
      return {
        ok: false,
        transport: "web_bluetooth",
        printerId: id,
        printerName: name,
        message: writeRes.error ?? "Failed to probe Bluetooth printer.",
      };
    }
    return {
      ok: true,
      transport: "web_bluetooth",
      printerId: id,
      printerName: name,
      message: `Connected to ${name} (ESC @ probe acknowledged).`,
      latencyMs: Date.now() - started,
    };
  }

  async submitPrint(job: PrintJobRequest): Promise<PrintJobRecord> {
    const existing = this.jobs.get(job.job_id);
    if (existing) {
      if (existing.content_hash !== job.content_hash) throw new PrintJobConflictError(job.job_id);
      if (existing.status !== "failed_before_send") return existing;
    }
    if (this.disposed) {
      return this.store(job, "failed_before_send", false, "Device bridge has been disposed.");
    }
    const payload = encodeJobToEscPos(job, this.profile);
    if (!payload) {
      return this.store(job, "failed_before_send", false, "Missing printable document payload.");
    }
    const connected = await this.reconnectSilently();
    if (!connected) {
      return this.store(
        job,
        "failed_before_send",
        false,
        "Bluetooth printer is disconnected. Pair POS80 printer or switch to Local Bridge.",
      );
    }
    const res = await this.writeBytes(payload);
    if (!res.ok) {
      return this.store(
        job,
        res.uncertain ? "uncertain" : "failed_before_send",
        false,
        res.error ?? "Bluetooth print failed.",
      );
    }
    const drawerExecuted = job.copy_status === "original" && job.open_drawer && !job.receipt?.duplicate && job.receipt?.state !== "test";
    return this.store(job, "confirmed", drawerExecuted);
  }

  private store(
    job: PrintJobRequest,
    status: PrintJobStatus,
    drawerOpened: boolean,
    error?: string,
  ): PrintJobRecord {
    const rec: PrintJobRecord = {
      job_id: job.job_id,
      printer_id: job.printer_id,
      document_kind: job.document_kind,
      document_id: job.document_id,
      content_hash: job.content_hash,
      copy_status: job.copy_status,
      status,
      open_drawer_executed: drawerOpened,
      ...(error ? { error } : {}),
      updated_at_ms: Date.now(),
    };
    this.jobs.set(job.job_id, rec);
    return rec;
  }

  async getPrintStatus(jobId: string): Promise<PrintJobRecord | null> {
    return this.jobs.get(jobId) ?? null;
  }

  onScan(listener: (frame: BridgeScanFrame) => void): () => void {
    this.scanListeners.add(listener);
    return () => this.scanListeners.delete(listener);
  }

  dispose(): void {
    this.disposed = true;
    this.scanListeners.clear();
    this.disconnect();
  }
}

// ---------------------------------------------------------------------------
// Local Bridge POS80 Printer Transport (http://127.0.0.1:19100)
// ---------------------------------------------------------------------------

interface LocalBridgeHealthPayload {
  readonly ok?: boolean;
  readonly backend?: string;
  readonly printer?: {
    readonly id?: string;
    readonly name?: string;
    readonly width_mm?: number;
    readonly connected?: boolean;
    readonly paper_status?: "ok" | "out" | "busy" | "offline";
  };
}

export class LocalBridgePrinterTransport implements PosDeviceBridge {
  private readonly jobs = new Map<string, PrintJobRecord>();
  private readonly scanListeners = new Set<(frame: BridgeScanFrame) => void>();
  private readonly fetchFn: typeof fetch;
  private profile: PosPrinterProfile;
  private bridgeUrl: string;
  private disposed = false;

  constructor(options: {
    readonly bridgeUrl?: string;
    readonly profile?: PosPrinterProfile;
    readonly fetchFn?: typeof fetch;
  } = {}) {
    this.profile = options.profile ? { ...options.profile } : { ...POS80_STANDARD_PROFILE };
    this.bridgeUrl = validateLoopbackBridgeUrl(options.bridgeUrl ?? this.profile.bridgeUrl);
    this.profile = { ...this.profile, bridgeUrl: this.bridgeUrl };
    this.fetchFn = options.fetchFn ?? ((input, init) => globalThis.fetch(input, init));
  }

  getBridgeUrl(): string {
    return this.bridgeUrl;
  }

  getProfile(): PosPrinterProfile {
    return { ...this.profile };
  }

  setProfile(patch: Partial<PosPrinterProfile>): void {
    const nextUrl = patch.bridgeUrl !== undefined ? validateLoopbackBridgeUrl(patch.bridgeUrl) : this.bridgeUrl;
    this.bridgeUrl = nextUrl;
    this.profile = { ...this.profile, ...patch, bridgeUrl: nextUrl };
  }

  async checkHealth(timeoutMs = 1500): Promise<{
    readonly reachable: boolean;
    readonly connected: boolean;
    readonly printerId: string;
    readonly printerName: string;
    readonly paperStatus: "ok" | "out" | "busy" | "offline";
    readonly backend?: string;
    readonly error?: string;
  }> {
    const controller = typeof AbortController === "function" ? new AbortController() : undefined;
    const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : undefined;
    try {
      const res = await this.fetchFn(`${this.bridgeUrl}/health`, {
        method: "GET",
        ...(controller ? { signal: controller.signal } : {}),
      });
      if (!res.ok) {
        return {
          reachable: false,
          connected: false,
          printerId: "pos80-bridge",
          printerName: "POS80 Local Bridge",
          paperStatus: "offline",
          error: `Local bridge returned HTTP ${res.status}.`,
        };
      }
      const data = (await res.json()) as LocalBridgeHealthPayload;
      const connected = Boolean(data.printer?.connected);
      const paperStatus = data.printer?.paper_status ?? (connected ? "ok" : "offline");
      return {
        reachable: Boolean(data.ok),
        connected,
        printerId: data.printer?.id || "pos80-bridge",
        printerName: data.printer?.name || "POS80 Local Bridge",
        paperStatus,
        ...(data.backend ? { backend: data.backend } : {}),
      };
    } catch (err) {
      return {
        reachable: false,
        connected: false,
        printerId: "pos80-bridge",
        printerName: "POS80 Local Bridge",
        paperStatus: "offline",
        error: err instanceof Error ? err.message : "Local bridge unreachable.",
      };
    } finally {
      if (timer !== undefined) clearTimeout(timer);
    }
  }

  async capabilities(): Promise<BridgeCapabilities> {
    const health = await this.checkHealth();
    return {
      adapter: "local_bridge",
      directPrint: health.reachable && health.connected,
      cashDrawer: health.reachable && health.connected,
      scannerBridge: false,
      printers: [
        {
          id: health.printerId,
          name: health.printerName,
          role: "receipt",
          widthMm: this.profile.widthMm,
          connected: health.reachable && health.connected,
          paperStatus: health.reachable ? health.paperStatus : "offline",
        },
      ],
    };
  }

  async testConnection(printerId?: string): Promise<PrinterConnectionCheckResult> {
    const started = Date.now();
    const fallbackId = printerId ?? "pos80-bridge";
    try {
      const res = await this.fetchFn(`${this.bridgeUrl}/test-connection`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          printer_id: fallbackId,
          profile_id: this.profile.profileId,
          width_mm: this.profile.widthMm,
        }),
      });
      const data = (await res.json().catch(() => ({}))) as {
        ok?: boolean;
        connected?: boolean;
        printer_id?: string;
        printer_name?: string;
        message?: string;
        error?: string;
      };
      const ok = res.ok && Boolean(data.ok) && data.connected !== false;
      return {
        ok,
        transport: "local_bridge",
        printerId: data.printer_id || fallbackId,
        printerName: data.printer_name || "POS80 Local Bridge",
        message: data.message || data.error || (ok ? "Local bridge connected." : `HTTP ${res.status}`),
        latencyMs: Date.now() - started,
      };
    } catch (err) {
      return {
        ok: false,
        transport: "local_bridge",
        printerId: fallbackId,
        printerName: "POS80 Local Bridge",
        message: err instanceof Error ? err.message : "Local bridge unreachable.",
      };
    }
  }

  async submitPrint(job: PrintJobRequest): Promise<PrintJobRecord> {
    const existing = this.jobs.get(job.job_id);
    if (existing) {
      if (existing.content_hash !== job.content_hash) throw new PrintJobConflictError(job.job_id);
      if (existing.status !== "failed_before_send") return existing;
    }
    if (this.disposed) {
      return this.store(job, "failed_before_send", false, "Device bridge has been disposed.");
    }
    const payload = encodeJobToEscPos(job, this.profile);
    if (!payload) {
      return this.store(job, "failed_before_send", false, "Missing printable document payload.");
    }

    const drawerRequested = job.copy_status === "original" && job.open_drawer && !job.receipt?.duplicate && job.receipt?.state !== "test";
    try {
      const res = await this.fetchFn(`${this.bridgeUrl}/print`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          job_id: job.job_id,
          register_id: job.register_id,
          printer_id: job.printer_id,
          document_kind: job.document_kind,
          document_id: job.document_id,
          content_hash: job.content_hash,
          copy_status: job.copy_status,
          open_drawer: drawerRequested,
          width_mm: job.width_mm,
          payload_b64: bytesToBase64(payload),
        }),
      });
      if (res.status === 409) {
        throw new PrintJobConflictError(job.job_id);
      }
      const data = (await res.json().catch(() => ({}))) as {
        ok?: boolean;
        status?: PrintJobStatus;
        open_drawer_executed?: boolean;
        error?: string;
        message?: string;
      };
      if (!res.ok || !data.ok) {
        const status: PrintJobStatus = data.status === "uncertain" ? "uncertain" : "failed_before_send";
        return this.store(job, status, false, data.message || data.error || `Local bridge HTTP ${res.status}`);
      }
      const status: PrintJobStatus = data.status === "uncertain" ? "uncertain" : "confirmed";
      return this.store(job, status, Boolean(data.open_drawer_executed && drawerRequested));
    } catch (err) {
      if (err instanceof PrintJobConflictError) throw err;
      return this.store(
        job,
        "failed_before_send",
        false,
        err instanceof Error ? err.message : "Local bridge request failed.",
      );
    }
  }

  private store(
    job: PrintJobRequest,
    status: PrintJobStatus,
    drawerOpened: boolean,
    error?: string,
  ): PrintJobRecord {
    const rec: PrintJobRecord = {
      job_id: job.job_id,
      printer_id: job.printer_id,
      document_kind: job.document_kind,
      document_id: job.document_id,
      content_hash: job.content_hash,
      copy_status: job.copy_status,
      status,
      open_drawer_executed: drawerOpened,
      ...(error ? { error } : {}),
      updated_at_ms: Date.now(),
    };
    this.jobs.set(job.job_id, rec);
    return rec;
  }

  async getPrintStatus(jobId: string): Promise<PrintJobRecord | null> {
    return this.jobs.get(jobId) ?? null;
  }

  onScan(listener: (frame: BridgeScanFrame) => void): () => void {
    this.scanListeners.add(listener);
    return () => this.scanListeners.delete(listener);
  }

  dispose(): void {
    this.disposed = true;
    this.scanListeners.clear();
  }
}

// ---------------------------------------------------------------------------
// Browser System Print Adapter
// ---------------------------------------------------------------------------

/**
 * Browser print adapter: renders a dedicated print container and calls `window.print()`.
 * Because `window.print()` returning does not prove physical paper completion, it honestly
 * records `"handed_off"` rather than claiming `"confirmed"`.
 */
export class BrowserDeviceBridge implements PosDeviceBridge {
  private readonly jobs = new Map<string, PrintJobRecord>();
  private readonly scanListeners = new Set<(frame: BridgeScanFrame) => void>();
  private printHost: HTMLElement | null = null;
  private disposed = false;
  private profile: PosPrinterProfile = { ...POS80_STANDARD_PROFILE, transport: "browser" };

  private cleanupTimer: ReturnType<typeof setTimeout> | undefined;
  private waiting: (() => void)[] = [];
  private readonly printed = () => this.clearPrintHost();

  constructor(private readonly printFn?: () => void) {}

  getProfile(): PosPrinterProfile {
    return { ...this.profile };
  }

  setProfile(patch: Partial<PosPrinterProfile>): void {
    this.profile = { ...this.profile, ...patch };
  }

  async capabilities(): Promise<BridgeCapabilities> {
    const available = !!this.printFn || typeof globalThis.window?.print === "function";
    return {
      adapter: "browser",
      directPrint: false,
      cashDrawer: false,
      scannerBridge: false,
      printers: [
        {
          id: "browser-default",
          name: "Browser System Print",
          role: "receipt",
          widthMm: this.profile.widthMm,
          connected: available,
          paperStatus: available ? "ok" : "offline",
        },
      ],
    };
  }

  async testConnection(printerId = "browser-default"): Promise<PrinterConnectionCheckResult> {
    const available = !!this.printFn || typeof globalThis.window?.print === "function";
    return {
      ok: available,
      transport: "browser",
      printerId,
      printerName: "Browser System Print",
      message: available
        ? "Browser system print dialog is available."
        : "System printing is unavailable on this device.",
    };
  }

  async submitPrint(job: PrintJobRequest): Promise<PrintJobRecord> {
    // One course can print at several stations. The next slip waits for the open print dialog.
    while (this.printHost) await new Promise<void>(resolve => { this.waiting.push(resolve); });
    const existing = this.jobs.get(job.job_id);
    if (existing) {
      if (existing.content_hash !== job.content_hash) throw new PrintJobConflictError(job.job_id);
      if (existing.status !== "failed_before_send") return existing;
    }
    if (this.disposed) {
      return this.store(job, "failed_before_send", false, "Device bridge has been disposed.");
    }
    if (!this.printFn && typeof globalThis.window?.print !== "function") {
      return this.store(job, "failed_before_send", false, "System printing is unavailable on this device.");
    }
    const element = job.receipt
      ? renderReceiptElement(job.receipt, job.width_mm)
      : job.kitchenTicket
        ? renderKitchenTicketElement(job.kitchenTicket, job.width_mm)
        : null;
    if (!element) {
      return this.store(job, "failed_before_send", false, "Missing printable document payload.");
    }

    try {
      if (typeof document !== "undefined") {
        this.clearPrintHost();
        const host = document.createElement("div");
        host.className = "pos-print-root";
        host.append(element);
        document.body.append(host);
        this.printHost = host;
      }
      if (this.printFn) {
        this.printFn();
        this.clearPrintHost();
      } else {
        // Android print services can snapshot the page after print() returns.
        window.addEventListener("afterprint", this.printed, { once: true });
        this.cleanupTimer = setTimeout(this.printed, 60_000);
        window.print();
      }
      return this.store(job, "handed_off", false);
    } catch (error) {
      this.clearPrintHost();
      return this.store(
        job,
        "failed_before_send",
        false,
        error instanceof Error ? error.message : "System print dialog failed.",
      );
    }
  }

  private store(
    job: PrintJobRequest,
    status: PrintJobStatus,
    drawerOpened: boolean,
    error?: string,
  ): PrintJobRecord {
    const rec: PrintJobRecord = {
      job_id: job.job_id,
      printer_id: job.printer_id,
      document_kind: job.document_kind,
      document_id: job.document_id,
      content_hash: job.content_hash,
      copy_status: job.copy_status,
      status,
      open_drawer_executed: drawerOpened,
      ...(error ? { error } : {}),
      updated_at_ms: Date.now(),
    };
    this.jobs.set(job.job_id, rec);
    return rec;
  }

  async getPrintStatus(jobId: string): Promise<PrintJobRecord | null> {
    return this.jobs.get(jobId) ?? null;
  }

  onScan(listener: (frame: BridgeScanFrame) => void): () => void {
    this.scanListeners.add(listener);
    return () => this.scanListeners.delete(listener);
  }

  private clearPrintHost(): void {
    clearTimeout(this.cleanupTimer);
    if (typeof window !== "undefined") window.removeEventListener("afterprint", this.printed);
    this.printHost?.remove();
    this.printHost = null;
    for (const resume of this.waiting.splice(0)) resume();
  }

  dispose(): void {
    this.disposed = true;
    this.scanListeners.clear();
    this.clearPrintHost();
  }
}

// ---------------------------------------------------------------------------
// Composite POS Device Bridge (Web Bluetooth -> Local Bridge -> Browser Print)
// ---------------------------------------------------------------------------

export interface CompositeBridgeDiagnosticSnapshot {
  readonly profile: PosPrinterProfile;
  readonly resolvedTransport: Exclude<PrinterTransportKind, "auto">;
  readonly bluetoothSupported: boolean;
  readonly bluetoothConnected: boolean;
  readonly pairedBluetoothDevice: PairedBluetoothDeviceMeta | null;
  readonly localBridgeReachable: boolean;
  readonly localBridgeConnected: boolean;
}

export class CompositePosDeviceBridge implements PosDeviceBridge {
  private readonly scanListeners = new Set<(frame: BridgeScanFrame) => void>();
  private readonly jobs = new Map<string, PrintJobRecord>();
  private readonly bluetooth: WebBluetoothPrinterTransport;
  private readonly localBridge: LocalBridgePrinterTransport;
  private readonly browser: BrowserDeviceBridge;
  private profile: PosPrinterProfile;
  private companyId: number | null = null;
  private registerId: number | null = null;
  private lastResolvedTransport: Exclude<PrinterTransportKind, "auto"> = "browser";
  private lastLocalBridgeReachable = false;
  private lastLocalBridgeConnected = false;
  private lastBluetoothConnected = false;

  constructor(options: {
    readonly profile?: PosPrinterProfile;
    readonly bluetooth?: WebBluetoothPrinterTransport;
    readonly localBridge?: LocalBridgePrinterTransport;
    readonly browser?: BrowserDeviceBridge;
  } = {}) {
    this.profile = options.profile ? { ...options.profile } : { ...POS80_STANDARD_PROFILE };
    this.bluetooth = options.bluetooth ?? new WebBluetoothPrinterTransport({
      profile: this.profile,
      onDevicePaired: meta => {
        if (this.companyId !== null && this.registerId !== null) {
          savePrinterPreference(this.companyId, this.registerId, { bluetoothDevice: meta });
        }
      },
    });
    this.localBridge = options.localBridge ?? new LocalBridgePrinterTransport({ profile: this.profile });
    this.browser = options.browser ?? new BrowserDeviceBridge();
  }

  getProfile(): PosPrinterProfile {
    return { ...this.profile };
  }

  setProfile(patch: Partial<PosPrinterProfile>): void {
    const nextBridgeUrl = patch.bridgeUrl !== undefined
      ? validateLoopbackBridgeUrl(patch.bridgeUrl)
      : this.profile.bridgeUrl;
    const nextProfileId = patch.profileId !== undefined
      ? normalizeProfileId(patch.profileId, patch.widthMm)
      : patch.widthMm !== undefined
        ? (patch.widthMm === 58 ? "pos58-standard" : "pos80-standard")
        : this.profile.profileId;
    const preset = getPresetPrinterProfile(nextProfileId);
    const nextWidth: PaperWidthMm = patch.widthMm === 58 || patch.widthMm === 80
      ? patch.widthMm
      : patch.profileId !== undefined
        ? preset.widthMm
        : this.profile.widthMm;

    this.profile = {
      ...this.profile,
      ...patch,
      profileId: nextProfileId,
      label: patch.label ?? preset.label,
      widthMm: nextWidth,
      transport: patch.transport ? normalizeTransport(patch.transport) : this.profile.transport,
      bridgeUrl: nextBridgeUrl,
    };
    this.bluetooth.setProfile(this.profile);
    this.localBridge.setProfile(this.profile);
    this.browser.setProfile(this.profile);
    if (this.companyId !== null && this.registerId !== null) {
      savePrinterPreference(this.companyId, this.registerId, this.profile);
    }
  }

  async syncRegisterProfile(register: RegisterPrinterConfigLike): Promise<BridgeCapabilities> {
    this.companyId = register.company_id[0];
    this.registerId = register.id;
    const { profile, bluetoothDevice } = resolveRegisterPrinterProfile(register);
    this.profile = profile;
    this.bluetooth.setProfile(profile);
    this.bluetooth.setPairedDevice(bluetoothDevice);
    this.localBridge.setProfile(profile);
    this.browser.setProfile(profile);
    return this.capabilities();
  }

  getPairedBluetoothDevice(): PairedBluetoothDeviceMeta | null {
    return this.bluetooth.getPairedDevice();
  }

  async pairBluetoothDevice(options?: { readonly acceptAllDevices?: boolean; readonly fallbackToAllDevices?: boolean }): Promise<PairedBluetoothDeviceMeta> {
    const meta = await this.bluetooth.pairDevice(options);
    if (this.companyId !== null && this.registerId !== null) {
      savePrinterPreference(this.companyId, this.registerId, { bluetoothDevice: meta });
    }
    this.lastBluetoothConnected = true;
    return meta;
  }

  disconnectBluetooth(): void {
    this.bluetooth.disconnect();
    this.lastBluetoothConnected = false;
  }

  forgetBluetoothDevice(): void {
    this.bluetooth.disconnect();
    this.bluetooth.setPairedDevice(null);
    this.lastBluetoothConnected = false;
    if (this.companyId !== null && this.registerId !== null) {
      savePrinterPreference(this.companyId, this.registerId, { bluetoothDevice: null });
    }
  }

  getDiagnosticSnapshot(): CompositeBridgeDiagnosticSnapshot {
    return {
      profile: this.getProfile(),
      resolvedTransport: this.lastResolvedTransport,
      bluetoothSupported: this.bluetooth.isSupported(),
      bluetoothConnected: this.lastBluetoothConnected,
      pairedBluetoothDevice: this.bluetooth.getPairedDevice(),
      localBridgeReachable: this.lastLocalBridgeReachable,
      localBridgeConnected: this.lastLocalBridgeConnected,
    };
  }

  private async resolveActiveTransport(): Promise<{
    kind: Exclude<PrinterTransportKind, "auto">;
    bridge: PosDeviceBridge;
    caps: BridgeCapabilities;
  }> {
    if (this.profile.transport === "web_bluetooth") {
      const caps = await this.bluetooth.capabilities();
      this.lastBluetoothConnected = Boolean(caps.printers[0]?.connected);
      this.lastResolvedTransport = "web_bluetooth";
      return { kind: "web_bluetooth", bridge: this.bluetooth, caps };
    }
    if (this.profile.transport === "local_bridge") {
      const health = await this.localBridge.checkHealth();
      this.lastLocalBridgeReachable = health.reachable;
      this.lastLocalBridgeConnected = health.connected;
      const caps = await this.localBridge.capabilities();
      this.lastResolvedTransport = "local_bridge";
      return { kind: "local_bridge", bridge: this.localBridge, caps };
    }
    if (this.profile.transport === "browser") {
      const caps = await this.browser.capabilities();
      this.lastResolvedTransport = "browser";
      return { kind: "browser", bridge: this.browser, caps };
    }

    // "auto" precedence: paired connected Web Bluetooth -> reachable Local Bridge -> Browser Print
    const btConnected = await this.bluetooth.reconnectSilently();
    this.lastBluetoothConnected = btConnected;
    if (btConnected) {
      const caps = await this.bluetooth.capabilities();
      this.lastResolvedTransport = "web_bluetooth";
      return { kind: "web_bluetooth", bridge: this.bluetooth, caps };
    }

    const bridgeHealth = await this.localBridge.checkHealth();
    this.lastLocalBridgeReachable = bridgeHealth.reachable;
    this.lastLocalBridgeConnected = bridgeHealth.connected;
    if (bridgeHealth.reachable && bridgeHealth.connected) {
      const caps = await this.localBridge.capabilities();
      this.lastResolvedTransport = "local_bridge";
      return { kind: "local_bridge", bridge: this.localBridge, caps };
    }

    const browserCaps = await this.browser.capabilities();
    this.lastResolvedTransport = "browser";
    return { kind: "browser", bridge: this.browser, caps: browserCaps };
  }

  async capabilities(): Promise<BridgeCapabilities> {
    const resolved = await this.resolveActiveTransport();
    return resolved.caps;
  }

  async testConnection(printerId?: string): Promise<PrinterConnectionCheckResult> {
    if (this.profile.transport === "web_bluetooth") {
      return this.bluetooth.testConnection(printerId);
    }
    if (this.profile.transport === "local_bridge") {
      return this.localBridge.testConnection(printerId);
    }
    if (this.profile.transport === "browser") {
      return this.browser.testConnection(printerId);
    }
    const resolved = await this.resolveActiveTransport();
    if (resolved.kind === "web_bluetooth") return this.bluetooth.testConnection(printerId);
    if (resolved.kind === "local_bridge") return this.localBridge.testConnection(printerId);
    return this.browser.testConnection(printerId);
  }

  async submitPrint(job: PrintJobRequest): Promise<PrintJobRecord> {
    const existing = this.jobs.get(job.job_id);
    if (existing) {
      if (existing.content_hash !== job.content_hash) throw new PrintJobConflictError(job.job_id);
      if (existing.status !== "failed_before_send") return existing;
    }
    const resolved = await this.resolveActiveTransport();
    const record = await resolved.bridge.submitPrint(job);
    this.jobs.set(job.job_id, record);
    return record;
  }

  async getPrintStatus(jobId: string): Promise<PrintJobRecord | null> {
    return (
      this.jobs.get(jobId) ??
      (await this.bluetooth.getPrintStatus(jobId)) ??
      (await this.localBridge.getPrintStatus(jobId)) ??
      (await this.browser.getPrintStatus(jobId))
    );
  }

  onScan(listener: (frame: BridgeScanFrame) => void): () => void {
    this.scanListeners.add(listener);
    const unsubs = [
      this.bluetooth.onScan(listener),
      this.localBridge.onScan(listener),
      this.browser.onScan(listener),
    ];
    return () => {
      this.scanListeners.delete(listener);
      for (const unsub of unsubs) unsub();
    };
  }

  dispose(): void {
    this.scanListeners.clear();
    this.bluetooth.dispose();
    this.localBridge.dispose();
    this.browser.dispose();
  }
}

// ---------------------------------------------------------------------------
// Deterministic Mock Bridge
// ---------------------------------------------------------------------------

/**
 * Configurable mock bridge for pilot simulation and unit tests:
 * supports printer offline/paper-out/disconnect-after-spooling, cash drawer verification,
 * kitchen station routing, and synthetic bridge scan frames.
 */
export class MockDeviceBridge implements PosDeviceBridge {
  private readonly jobs = new Map<string, PrintJobRecord>();
  private readonly scanListeners = new Set<(frame: BridgeScanFrame) => void>();
  private printers: PrinterInfo[];
  private disconnectAfterSpool = new Set<string>();
  private profile: PosPrinterProfile = { ...POS80_STANDARD_PROFILE };
  readonly executedJobs: PrintJobRequest[] = [];

  constructor(printers?: readonly PrinterInfo[]) {
    this.printers = printers
      ? [...printers]
      : [
          { id: "receipt-80", name: "Thermal 80mm", role: "receipt", widthMm: 80, connected: true, paperStatus: "ok" },
          { id: "kitchen-main", name: "Dapur Utama", role: "kitchen", stationId: 1, widthMm: 80, connected: true, paperStatus: "ok" },
          { id: "kitchen-bar", name: "Bar Minuman", role: "kitchen", stationId: 2, widthMm: 58, connected: true, paperStatus: "ok" },
        ];
  }

  getProfile(): PosPrinterProfile {
    return { ...this.profile };
  }

  setProfile(patch: Partial<PosPrinterProfile>): void {
    this.profile = { ...this.profile, ...patch };
  }

  setPrinterStatus(printerId: string, patch: Partial<Pick<PrinterInfo, "connected" | "paperStatus">>): void {
    this.printers = this.printers.map(p => (p.id === printerId ? { ...p, ...patch } : p));
  }

  setDisconnectAfterSpool(printerId: string, enabled: boolean): void {
    if (enabled) this.disconnectAfterSpool.add(printerId);
    else this.disconnectAfterSpool.delete(printerId);
  }

  emitScan(frame: BridgeScanFrame): void {
    for (const listener of [...this.scanListeners]) listener(frame);
  }

  async capabilities(): Promise<BridgeCapabilities> {
    return {
      adapter: "mock_bridge",
      directPrint: true,
      cashDrawer: true,
      scannerBridge: true,
      printers: [...this.printers],
    };
  }

  async testConnection(printerId?: string): Promise<PrinterConnectionCheckResult> {
    const target = printerId
      ? this.printers.find(p => p.id === printerId)
      : this.printers.find(p => p.role === "receipt") ?? this.printers[0];
    if (!target) {
      return {
        ok: false,
        transport: "auto",
        printerId: printerId ?? "none",
        printerName: "Unknown",
        message: "Printer not configured.",
      };
    }
    const ok = target.connected && target.paperStatus === "ok";
    return {
      ok,
      transport: "auto",
      printerId: target.id,
      printerName: target.name,
      message: ok ? `Connected to ${target.name}.` : `Printer ${target.name} is ${target.paperStatus}.`,
    };
  }

  async submitPrint(job: PrintJobRequest): Promise<PrintJobRecord> {
    const existing = this.jobs.get(job.job_id);
    if (existing) {
      if (existing.content_hash !== job.content_hash) throw new PrintJobConflictError(job.job_id);
      if (existing.status !== "failed_before_send") return existing;
    }
    const printer = this.printers.find(p => p.id === job.printer_id);
    if (!printer || !printer.connected || printer.paperStatus === "offline") {
      return this.record(job, "failed_before_send", false, "Printer is offline.");
    }
    if (printer.paperStatus === "out") {
      return this.record(job, "failed_before_send", false, "Printer paper is out.");
    }
    if (printer.paperStatus === "busy") {
      return this.record(job, "failed_before_send", false, "Printer is busy.");
    }
    this.executedJobs.push(job);
    if (this.disconnectAfterSpool.has(job.printer_id)) {
      return this.record(job, "uncertain", false, "Connection lost after spooler accepted job. Check physical paper before printing a duplicate.");
    }
    const drawer = job.copy_status === "original" && job.open_drawer;
    return this.record(job, "confirmed", drawer);
  }

  private record(job: PrintJobRequest, status: PrintJobStatus, drawer: boolean, error?: string): PrintJobRecord {
    const rec: PrintJobRecord = {
      job_id: job.job_id,
      printer_id: job.printer_id,
      document_kind: job.document_kind,
      document_id: job.document_id,
      content_hash: job.content_hash,
      copy_status: job.copy_status,
      status,
      open_drawer_executed: drawer,
      ...(error ? { error } : {}),
      updated_at_ms: Date.now(),
    };
    this.jobs.set(job.job_id, rec);
    return rec;
  }

  async getPrintStatus(jobId: string): Promise<PrintJobRecord | null> {
    return this.jobs.get(jobId) ?? null;
  }

  onScan(listener: (frame: BridgeScanFrame) => void): () => void {
    this.scanListeners.add(listener);
    return () => this.scanListeners.delete(listener);
  }

  dispose(): void {
    this.scanListeners.clear();
  }
}
