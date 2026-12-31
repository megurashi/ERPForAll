/*! SPDX-License-Identifier: MIT OR Apache-2.0 */
/**
 * Standardized ESC/POS binary encoder for 58mm (32-col) and 80mm (48-col) POS thermal printers.
 * Supports Sultan receipt flags, masked member cards, strict cash-drawer gating, and GS V 66 0 cut.
 */
import { t } from "@erpforall/client";
import { Decimal, formatMoney } from "./decimal.js";
import { displayLines } from "./offline-pricing.js";
import {
  buildTestReceiptDocument,
  companyContactLines,
  maskMemberCard,
  type KitchenTicketDocument,
  type PaperWidthMm,
  type ReceiptDocument,
} from "./receipt.js";

export type EscPosEncoding = "cp437" | "utf8";

export interface EscPosEncoderProfile {
  readonly widthMm: PaperWidthMm;
  readonly cutPaper: boolean;
  readonly encoding: EscPosEncoding;
}

export const ESCPOS_COMMANDS = {
  INIT: new Uint8Array([0x1b, 0x40]),
  ALIGN_LEFT: new Uint8Array([0x1b, 0x61, 0x00]),
  ALIGN_CENTER: new Uint8Array([0x1b, 0x61, 0x01]),
  BOLD_ON: new Uint8Array([0x1b, 0x45, 0x01]),
  BOLD_OFF: new Uint8Array([0x1b, 0x45, 0x00]),
  DRAWER_KICK: new Uint8Array([0x1b, 0x70, 0x00, 0x19, 0xfa]),
  CUT_PARTIAL: new Uint8Array([0x1d, 0x56, 0x42, 0x00]),
} as const;

const UTF8_ENCODER = new TextEncoder();

export function escPosColumnsForWidth(widthMm: PaperWidthMm): 32 | 48 {
  return widthMm === 58 ? 32 : 48;
}

function formatIdDate(ts: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2})?.*)?$/.exec(ts.trim());
  if (!m) return ts;
  return m[4] && m[5] ? `${m[3]}/${m[2]}/${m[1]} ${m[4]}:${m[5]}` : `${m[3]}/${m[2]}/${m[1]}`;
}

function normalizeCp437Text(text: string): string {
  const replaced = text
    .replaceAll("\u00d7", "x")
    .replaceAll("\u00b7", "-")
    .replaceAll("\u2014", "-")
    .replaceAll("\u2013", "-")
    .replaceAll("\u2018", "'")
    .replaceAll("\u2019", "'")
    .replaceAll("\u201c", '"')
    .replaceAll("\u201d", '"')
    .replaceAll("\u2026", "...");
  let out = "";
  for (let i = 0; i < replaced.length; i++) {
    const code = replaced.charCodeAt(i);
    if (code === 0x0a || code === 0x0d || (code >= 0x20 && code <= 0x7e)) {
      out += replaced[i]!;
    } else {
      out += "?";
    }
  }
  return out;
}

function normalizeForEncoding(text: string, encoding: EscPosEncoding): string {
  return encoding === "cp437" ? normalizeCp437Text(text) : text;
}

function encodeTextBytes(text: string, encoding: EscPosEncoding): Uint8Array {
  if (encoding === "utf8") {
    return UTF8_ENCODER.encode(text);
  }
  const normalized = normalizeCp437Text(text);
  const out = new Uint8Array(normalized.length);
  for (let i = 0; i < normalized.length; i++) {
    out[i] = normalized.charCodeAt(i);
  }
  return out;
}

function wrapLine(text: string, cols: number): string[] {
  const cleaned = text.replace(/\r?\n/g, " ").trim();
  if (!cleaned) return [""];
  if (cleaned.length <= cols) return [cleaned];
  const words = cleaned.split(/\s+/);
  const lines: string[] = [];
  let current = "";
  for (const word of words) {
    if (word.length > cols) {
      if (current) {
        lines.push(current);
        current = "";
      }
      for (let i = 0; i < word.length; i += cols) {
        lines.push(word.slice(i, i + cols));
      }
      continue;
    }
    const candidate = current ? `${current} ${word}` : word;
    if (candidate.length <= cols) {
      current = candidate;
    } else {
      lines.push(current);
      current = word;
    }
  }
  if (current) lines.push(current);
  return lines;
}

function formatColumns(left: string, right: string, cols: number): string[] {
  const l = left.trim();
  const r = right.trim();
  if (l.length + 1 + r.length <= cols) {
    return [l + " ".repeat(cols - l.length - r.length) + r];
  }
  const wrapped = wrapLine(l, cols);
  const last = wrapped[wrapped.length - 1] ?? "";
  if (last.length + 1 + r.length <= cols) {
    wrapped[wrapped.length - 1] = last + " ".repeat(cols - last.length - r.length) + r;
    return wrapped;
  }
  for (const rightLine of wrapLine(r, cols)) {
    const pad = Math.max(0, cols - rightLine.length);
    wrapped.push(" ".repeat(pad) + rightLine);
  }
  return wrapped;
}

class EscPosBuffer {
  private readonly chunks: Uint8Array[] = [];

  pushBytes(bytes: Uint8Array): void {
    this.chunks.push(bytes);
  }

  pushLine(text: string, encoding: EscPosEncoding): void {
    this.pushBytes(encodeTextBytes(`${text}\n`, encoding));
  }

  pushWrapped(text: string, cols: number, encoding: EscPosEncoding): void {
    const normalized = normalizeForEncoding(text, encoding);
    for (const line of wrapLine(normalized, cols)) {
      this.pushLine(line, encoding);
    }
  }

  pushColumns(left: string, right: string, cols: number, encoding: EscPosEncoding): void {
    const normLeft = normalizeForEncoding(left, encoding);
    const normRight = normalizeForEncoding(right, encoding);
    for (const line of formatColumns(normLeft, normRight, cols)) {
      this.pushLine(line, encoding);
    }
  }

  pushDivider(cols: number, encoding: EscPosEncoding): void {
    this.pushLine("-".repeat(cols), encoding);
  }

  toUint8Array(): Uint8Array {
    let total = 0;
    for (const chunk of this.chunks) total += chunk.length;
    const out = new Uint8Array(total);
    let offset = 0;
    for (const chunk of this.chunks) {
      out.set(chunk, offset);
      offset += chunk.length;
    }
    return out;
  }
}

export function encodeEscPosConnectionProbe(): Uint8Array {
  return new Uint8Array(ESCPOS_COMMANDS.INIT);
}

export function encodeEscPosReceipt(
  doc: ReceiptDocument,
  profile: EscPosEncoderProfile,
  options?: { readonly openDrawer?: boolean },
): Uint8Array {
  const cols = escPosColumnsForWidth(profile.widthMm);
  const enc = profile.encoding;
  const ss = doc.sultanSettings;
  const money = (v: string): string =>
    formatMoney(v, {
      locale: doc.locale,
      symbol: doc.currencySymbol,
      position: doc.currencyPosition,
      rounding: doc.rounding,
    });

  const effectiveStoreName =
    ss?.its_enable_custom_receipt_name && ss.its_custom_receipt_name?.trim()
      ? ss.its_custom_receipt_name.trim()
      : doc.storeName;
  const effectiveTimestamp = ss?.its_enable_id_date_format
    ? formatIdDate(doc.timestamp)
    : doc.timestamp;

  const buf = new EscPosBuffer();
  buf.pushBytes(ESCPOS_COMMANDS.INIT);

  // Status banners
  buf.pushBytes(ESCPOS_COMMANDS.ALIGN_CENTER);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_ON);
  if (ss?.its_env_mode === "development") {
    buf.pushWrapped("[MODE UJI COBA / DEV]", cols, enc);
  }
  if (doc.state === "test") {
    buf.pushWrapped(t("*** TEST PRINT ***"), cols, enc);
  } else if (doc.state === "offline_pending") {
    buf.pushWrapped(t("Pending sync").toUpperCase(), cols, enc);
  } else if (doc.state === "review") {
    buf.pushWrapped(t("Awaiting manager review").toUpperCase(), cols, enc);
  }
  if (doc.duplicate) {
    const dupText = doc.duplicateReason
      ? `${t("DUPLICATE")} - ${doc.duplicateReason}${doc.duplicateAt ? ` (${doc.duplicateAt})` : ""}`
      : t("DUPLICATE");
    buf.pushWrapped(dupText, cols, enc);
  }

  // Store header
  buf.pushWrapped(effectiveStoreName, cols, enc);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_OFF);
  for (const contactLine of companyContactLines(ss)) {
    buf.pushWrapped(contactLine, cols, enc);
  }
  if (ss?.receipt_header?.trim()) {
    for (const hline of ss.receipt_header.trim().split(/\r?\n/)) {
      if (hline.trim()) buf.pushWrapped(hline.trim(), cols, enc);
    }
  }
  buf.pushWrapped(`${doc.registerCode} - ${effectiveTimestamp}`, cols, enc);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_ON);
  buf.pushWrapped(doc.receiptNumber, cols, enc);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_OFF);

  buf.pushBytes(ESCPOS_COMMANDS.ALIGN_LEFT);
  buf.pushWrapped(`${t("Cashier")}: ${doc.cashierName}`, cols, enc);
  if (doc.customerName) {
    buf.pushWrapped(`${t("Customer")}: ${doc.customerName}`, cols, enc);
  }
  if (doc.originalReceipt) {
    buf.pushWrapped(`${t("Original receipt")}: ${doc.originalReceipt}`, cols, enc);
  }
  if (doc.maskedMemberCard) {
    const masked = /^\*+/.test(doc.maskedMemberCard)
      ? doc.maskedMemberCard
      : (maskMemberCard(doc.maskedMemberCard) ?? "****");
    buf.pushWrapped(`${t("Member Card")}: ${masked}`, cols, enc);
  }
  buf.pushDivider(cols, enc);

  // Line items
  for (const line of displayLines(doc.lines)) {
    const title = line.is_gift ? `[${t("Gift")}] ${line.name}` : line.name;
    buf.pushWrapped(title, cols, enc);
    buf.pushColumns(`${line.qty} x ${money(line.unit_price)}`, money(line.total), cols, enc);
    if (line.lot_name) {
      buf.pushWrapped(`  ${line.lot_name}`, cols, enc);
    }
    if (line.bundle_group) {
      for (const comp of line.bundle_group.contents) {
        buf.pushWrapped(`  ${comp.qty} x ${comp.name}`, cols, enc);
      }
    }
    if (!Decimal.parse(line.discount).isZero()) {
      buf.pushColumns(`  ${t("Discount")}`, `-${money(line.discount)}`, cols, enc);
    }
  }
  buf.pushDivider(cols, enc);

  // Totals
  if (!ss?.its_hide_receipt_subtotal) {
    buf.pushColumns(t("Subtotal"), money(doc.subtotal), cols, enc);
  }
  if (!Decimal.parse(doc.discount).isZero()) {
    buf.pushColumns(t("Discount"), `-${money(doc.discount)}`, cols, enc);
  }
  const taxIsZero = Decimal.parse(doc.tax).isZero();
  if (!taxIsZero || ss?.its_hide_zero_taxes === false) {
    buf.pushColumns(t("Tax"), money(doc.tax), cols, enc);
  }
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_ON);
  buf.pushColumns(t("Total").toUpperCase(), money(doc.total), cols, enc);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_OFF);
  buf.pushDivider(cols, enc);

  // Tenders & wallet balance
  for (const payment of doc.payments) {
    if (ss?.its_hide_wallet_payment_line && payment.isWallet) continue;
    buf.pushColumns(payment.label, money(payment.amount), cols, enc);
  }
  if (ss?.its_show_remaining_wallet_balance && doc.remainingWalletBalance !== undefined) {
    buf.pushColumns("Sisa Saldo Wallet", money(doc.remainingWalletBalance), cols, enc);
  }
  if (!Decimal.parse(doc.change).isZero()) {
    buf.pushColumns(t("Change"), money(doc.change), cols, enc);
  }

  if (doc.issuedVoucherCode) {
    buf.pushDivider(cols, enc);
    buf.pushBytes(ESCPOS_COMMANDS.ALIGN_CENTER);
    buf.pushWrapped(`${t("Voucher")}: ${doc.issuedVoucherCode}`, cols, enc);
    buf.pushBytes(ESCPOS_COMMANDS.ALIGN_LEFT);
  }

  if (ss?.receipt_footer?.trim()) {
    buf.pushDivider(cols, enc);
    buf.pushBytes(ESCPOS_COMMANDS.ALIGN_CENTER);
    for (const fline of ss.receipt_footer.trim().split(/\r?\n/)) {
      if (fline.trim()) buf.pushWrapped(fline.trim(), cols, enc);
    }
    buf.pushBytes(ESCPOS_COMMANDS.ALIGN_LEFT);
  }

  // Feed before cut/drawer
  buf.pushLine("", enc);
  buf.pushLine("", enc);
  buf.pushLine("", enc);

  // Drawer kick policy: ONLY original non-test receipts when explicitly requested.
  if (options?.openDrawer === true && !doc.duplicate && doc.state !== "test") {
    buf.pushBytes(ESCPOS_COMMANDS.DRAWER_KICK);
  }

  if (profile.cutPaper) {
    buf.pushBytes(ESCPOS_COMMANDS.CUT_PARTIAL);
  }

  return buf.toUint8Array();
}

export function encodeEscPosKitchenTicket(
  doc: KitchenTicketDocument,
  profile: EscPosEncoderProfile,
): Uint8Array {
  const cols = escPosColumnsForWidth(profile.widthMm);
  const enc = profile.encoding;
  const buf = new EscPosBuffer();

  buf.pushBytes(ESCPOS_COMMANDS.INIT);
  buf.pushBytes(ESCPOS_COMMANDS.ALIGN_CENTER);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_ON);
  buf.pushWrapped(doc.stationName.toUpperCase(), cols, enc);
  buf.pushWrapped(`${doc.tableLabel} - ${doc.checkName}`, cols, enc);
  buf.pushBytes(ESCPOS_COMMANDS.BOLD_OFF);
  buf.pushWrapped(`${t("Course {n}", { n: doc.course })} #${doc.ticketId} ${doc.timestamp}`, cols, enc);
  buf.pushBytes(ESCPOS_COMMANDS.ALIGN_LEFT);
  buf.pushDivider(cols, enc);

  for (const item of doc.items) {
    buf.pushBytes(ESCPOS_COMMANDS.BOLD_ON);
    buf.pushWrapped(`${item.qty} x ${item.name}`, cols, enc);
    buf.pushBytes(ESCPOS_COMMANDS.BOLD_OFF);
    if (item.note) {
      buf.pushWrapped(`  ${t("Kitchen note")}: ${item.note}`, cols, enc);
    }
  }

  buf.pushLine("", enc);
  buf.pushLine("", enc);
  buf.pushLine("", enc);

  if (profile.cutPaper) {
    buf.pushBytes(ESCPOS_COMMANDS.CUT_PARTIAL);
  }

  return buf.toUint8Array();
}

export function encodeEscPosTestPage(
  storeName: string,
  registerCode: string,
  cashierName: string,
  profile: EscPosEncoderProfile,
  timeZone = "Asia/Jakarta",
): Uint8Array {
  const doc = buildTestReceiptDocument(storeName, registerCode, cashierName, timeZone);
  return encodeEscPosReceipt(doc, profile, { openDrawer: false });
}
