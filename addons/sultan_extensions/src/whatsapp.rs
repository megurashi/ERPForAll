// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #3 (`its_custom_whatsapp_integration`): WhatsApp sessions (Neonize sidecar outbox),
//! message queue/log, document senders, and per-company unique normalized phone validation.

use erp_addon_account::moves::AccountMove;
use erp_addon_base::ResPartner;
use erp_addon_stock::picking::StockPicking;
use erp_sdk::Operation;
use erp_sdk::prelude::*;

/// Normalize an Indonesian phone number to `62...` digits (returns None if empty/invalid).
pub fn normalize_id_phone(raw: &str) -> Option<String> {
    let digits: String = raw.chars().filter(|c| c.is_ascii_digit()).collect();
    if digits.len() < 7 {
        return None;
    }
    if digits.starts_with("62") {
        Some(digits)
    } else if let Some(rest) = digits.strip_prefix('0') {
        Some(format!("62{rest}"))
    } else {
        Some(format!("62{digits}"))
    }
}

/// Format a wallet mutation WhatsApp notification text.
pub fn format_wallet_wa_message(
    customer_name: &str,
    tx_type: &str,
    amount: Decimal,
    balance: Decimal,
    currency: &str,
) -> String {
    let label = if tx_type == "Credit" {
        "Top Up Saldo"
    } else {
        "Pembayaran Kasir"
    };
    format!(
        "Halo {customer_name}, transaksi {label} sebesar {currency} {amount} berhasil. Saldo saat ini: {currency} {balance}."
    )
}

/// Format a WhatsApp message for manual sending from business documents or contacts.
pub fn format_document_wa_message(
    doc_label: &str,
    doc_name: &str,
    partner_name: &str,
    amount: Option<Decimal>,
    currency: Option<&str>,
) -> String {
    let greeting = if partner_name.trim().is_empty() {
        "Halo".to_owned()
    } else {
        format!("Halo {}", partner_name.trim())
    };
    match amount {
        Some(total) => {
            let cur = currency.unwrap_or("IDR");
            format!(
                "{greeting}, berikut informasi {doc_label} *{doc_name}* dengan total {cur} {total}."
            )
        }
        None => {
            if doc_name.trim().is_empty() {
                format!("{greeting}, terima kasih telah menghubungi kami.")
            } else {
                format!("{greeting}, berikut informasi {doc_label} *{doc_name}*.")
            }
        }
    }
}

/// Enqueue a WhatsApp message into `sultan.whatsapp.log` for the Neonize sidecar worker.
#[allow(clippy::too_many_arguments)]
pub async fn enqueue_whatsapp_log(
    tx: &mut Transaction,
    env: &Env,
    company_id: i64,
    raw_phone: &str,
    message: &str,
    message_type: &str,
    session_id: Option<i64>,
    source_model: &str,
    source_id: i64,
) -> Result<i64> {
    let phone = normalize_id_phone(raw_phone)
        .ok_or_else(|| Error::user("Nomor WhatsApp/telepon tidak valid atau kosong."))?;
    if message.trim().is_empty() {
        return Err(Error::user("Pesan WhatsApp tidak boleh kosong."));
    }
    let sid_i32 = i32::try_from(source_id)
        .map_err(|_| Error::validation("Source record ID melebihi batas integer."))?;
    let mut vals = RawVals::new()
        .set_cell("phone", Cell::Str(phone.into()))
        .set_cell("message", Cell::Str(message.trim().into()))
        .set_cell("status", Cell::Str("queued".into()))
        .set_cell("message_type", Cell::Str(message_type.into()))
        .set_cell("source_model", Cell::Str(source_model.into()))
        .set_cell("source_id", Cell::Int(sid_i32))
        .set_cell("attempts", Cell::Int(0))
        .set_cell("company_id", Cell::Id(company_id));
    if let Some(sid) = session_id {
        vals = vals.set_cell("session_id", Cell::Id(sid));
    }
    let log_model = env.records("sultan.whatsapp.log")?;
    log_model.check_access(tx, Operation::Create).await?;
    let created = log_model.create(tx, vec![vals]).await?;
    created.int()
}

/// Helper called by `sale.order`, `purchase.order`, `account.move`, `stock.picking`.
pub async fn send_document_whatsapp(
    record: &Records,
    tx: &mut Transaction,
    model_name: &str,
    doc_label: &str,
    has_amount: bool,
) -> Result<Value> {
    let rec = record.ensure_one()?;
    rec.check_access(tx, Operation::Read).await?;
    let env = rec.env();
    let rec_id = rec.int()?;
    let doc_name = match rec.cell(tx, "name").await? {
        Cell::Str(s) => s.to_string(),
        _ => format!("{doc_label} #{rec_id}"),
    };
    let company_id = match rec.cell(tx, "company_id").await? {
        Cell::Id(cid) => cid,
        _ => env
            .company_id()?
            .ok_or_else(|| Error::user("Company dokumen tidak ditemukan."))?,
    };
    let partner_id = match rec.cell(tx, "partner_id").await? {
        Cell::Id(pid) => pid,
        _ => {
            return Err(Error::user(
                "Dokumen ini belum memiliki kontak/customer untuk dikirimi WhatsApp.",
            ));
        }
    };
    let partner = env.records("res.partner")?.browse([partner_id])?;
    let partner_name = match partner.cell(tx, "name").await? {
        Cell::Str(s) => s.to_string(),
        _ => String::new(),
    };
    let raw_phone = match partner.cell(tx, "phone").await? {
        Cell::Str(s) => s.to_string(),
        _ => String::new(),
    };
    if raw_phone.trim().is_empty() {
        return Err(Error::user(format!(
            "Kontak '{partner_name}' belum memiliki nomor telepon."
        )));
    }
    let (amount, currency) = if has_amount {
        let amt = match rec.cell(tx, "amount_total").await? {
            Cell::Decimal(d) => Some(d),
            _ => None,
        };
        let cur_name = if let Ok(Cell::Id(cid)) = rec.cell(tx, "currency_id").await {
            env.records("res.currency")?
                .browse([cid])?
                .cell(tx, "name")
                .await
                .ok()
                .and_then(|c| match c {
                    Cell::Str(s) => Some(s.to_string()),
                    _ => None,
                })
        } else {
            None
        };
        (amt, cur_name)
    } else {
        (None, None)
    };
    let msg = format_document_wa_message(
        doc_label,
        &doc_name,
        &partner_name,
        amount,
        currency.as_deref(),
    );
    let _log_id = enqueue_whatsapp_log(
        tx, env, company_id, &raw_phone, &msg, "document", None, model_name, rec_id,
    )
    .await?;
    Ok(Value::Bool(true))
}

#[model(
    name = "sultan.whatsapp.session",
    description = "WhatsApp Session (Neonize Sidecar)",
    rec_name = "name",
    order = "id ASC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct SultanWhatsappSession {
    #[field(char, required = true, string = "Session Name")]
    pub name: Option<Arc<str>>,
    #[field(char, readonly = true, string = "Connected Phone")]
    pub phone_number: Option<Arc<str>>,
    #[field(
        selection,
        selection = [
            ("disconnected", "Disconnected"),
            ("connecting", "Connecting"),
            ("qr", "Waiting QR Scan"),
            ("connected", "Connected"),
            ("error", "Error")
        ],
        default = "disconnected",
        readonly = true,
        string = "State"
    )]
    pub state: Option<Arc<str>>,
    #[field(
        selection,
        selection = [
            ("none", "None"),
            ("connect", "Connect"),
            ("disconnect", "Disconnect"),
            ("reset", "Reset QR")
        ],
        default = "none",
        string = "Pending Action"
    )]
    pub requested_action: Option<Arc<str>>,
    #[field(
        selection,
        selection = [
            ("all", "All Messages"),
            ("wallet", "POS Wallet"),
            ("document", "Documents"),
            ("otp", "OTP")
        ],
        default = "all",
        string = "Message Scope"
    )]
    pub message_type: Option<Arc<str>>,
    #[field(binary, readonly = true, string = "QR Code")]
    pub qr_image: Option<Blob>,
    #[field(text, readonly = true, string = "Last Error")]
    pub last_error: Option<Arc<str>>,
    #[field(char, string = "Test Phone")]
    pub test_phone: Option<Arc<str>>,
    #[field(text, string = "Test Message")]
    pub test_message: Option<Arc<str>>,
    #[field(boolean, default = true, string = "Share Across All Branches")]
    pub allow_all_companies: bool,
    #[field(boolean, default = true, string = "Active")]
    pub active: bool,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub company_id: Option<RecId>,
}

#[methods(SultanWhatsappSession)]
impl SultanWhatsappSession {
    #[method]
    #[rpc(effect = write)]
    pub async fn action_connect(
        this: &RecordSet<SultanWhatsappSession>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Write).await?;
        let current_state = match rec.cell(tx, "state").await? {
            Cell::Str(s) => s.to_string(),
            _ => String::new(),
        };
        if current_state == "connected" || current_state == "qr" || current_state == "connecting" {
            // Do not overwrite live connection or pending QR when Connect is clicked again.
            return Ok(Value::Bool(true));
        }
        rec.write(
            tx,
            RawVals::new()
                .set_cell("requested_action", Cell::Str("connect".into()))
                .set_cell("state", Cell::Str("connecting".into()))
                .set_cell("last_error", Cell::Null),
        )
        .await?;
        Ok(Value::Bool(true))
    }

    #[method]
    #[rpc(effect = read)]
    pub async fn action_refresh_status(
        this: &RecordSet<SultanWhatsappSession>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Read).await?;
        Ok(Value::Bool(true))
    }

    #[method]
    #[rpc(effect = write)]
    pub async fn action_disconnect(
        this: &RecordSet<SultanWhatsappSession>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Write).await?;
        rec.write(
            tx,
            RawVals::new()
                .set_cell("requested_action", Cell::Str("disconnect".into()))
                .set_cell("qr_image", Cell::Null),
        )
        .await?;
        Ok(Value::Bool(true))
    }

    #[method]
    #[rpc(effect = write)]
    pub async fn action_reset_qr(
        this: &RecordSet<SultanWhatsappSession>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Write).await?;
        rec.write(
            tx,
            RawVals::new()
                .set_cell("requested_action", Cell::Str("reset".into()))
                .set_cell("state", Cell::Str("connecting".into()))
                .set_cell("qr_image", Cell::Null)
                .set_cell("phone_number", Cell::Null)
                .set_cell("last_error", Cell::Null),
        )
        .await?;
        Ok(Value::Bool(true))
    }

    #[method]
    #[rpc(effect = write)]
    pub async fn action_send_test(
        this: &RecordSet<SultanWhatsappSession>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Write).await?;
        let sid = rec.int()?;
        let company_id = match rec.cell(tx, "company_id").await? {
            Cell::Id(cid) => cid,
            _ => return Err(Error::user("Session belum memiliki company.")),
        };
        let raw_phone = match rec.cell(tx, "test_phone").await? {
            Cell::Str(s) => s.to_string(),
            _ => String::new(),
        };
        let msg = match rec.cell(tx, "test_message").await? {
            Cell::Str(s) if !s.trim().is_empty() => s.to_string(),
            _ => "Tes koneksi WhatsApp dari ERPForAll Sultan.".to_owned(),
        };
        let _log_id = enqueue_whatsapp_log(
            tx,
            rec.env(),
            company_id,
            &raw_phone,
            &msg,
            "document",
            Some(sid),
            "sultan.whatsapp.session",
            sid,
        )
        .await?;
        Ok(Value::Bool(true))
    }
}

#[model(
    name = "sultan.whatsapp.log",
    description = "WhatsApp Notification Log",
    rec_name = "phone",
    order = "id DESC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct SultanWhatsappLog {
    #[field(char, required = true, string = "Phone")]
    pub phone: Option<Arc<str>>,
    #[field(text, required = true, string = "Message")]
    pub message: Option<Arc<str>>,
    #[field(
        selection,
        selection = [
            ("queued", "Queued"),
            ("sending", "Sending"),
            ("sent", "Sent"),
            ("failed", "Failed"),
            ("skipped_dev", "Skipped (Dev Mode)")
        ],
        default = "queued",
        string = "Status"
    )]
    pub status: Option<Arc<str>>,
    #[field(
        selection,
        selection = [("wallet", "POS Wallet"), ("document", "Document"), ("otp", "OTP")],
        default = "document",
        string = "Type"
    )]
    pub message_type: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "sultan.whatsapp.session",
        ondelete = "set null",
        string = "Session"
    )]
    pub session_id: Option<RecId>,
    #[field(char, string = "Source Model")]
    pub source_model: Option<Arc<str>>,
    #[field(integer, default = 0, string = "Source ID")]
    pub source_id: i32,
    #[field(integer, default = 0, readonly = true, string = "Attempts")]
    pub attempts: i32,
    #[field(text, readonly = true, string = "Error")]
    pub error_message: Option<Arc<str>>,
    #[field(datetime, readonly = true, string = "Sent At")]
    pub sent_at: Option<DateTime>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub company_id: Option<RecId>,
}

#[methods(SultanWhatsappLog)]
impl SultanWhatsappLog {
    #[method]
    #[rpc(effect = write)]
    pub async fn action_retry(
        this: &RecordSet<SultanWhatsappLog>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Write).await?;
        rec.write(
            tx,
            RawVals::new()
                .set_cell("status", Cell::Str("queued".into()))
                .set_cell("error_message", Cell::Null),
        )
        .await?;
        Ok(Value::Bool(true))
    }
}

async fn check_partner_phone_unique(
    env: &Env,
    tx: &mut Transaction,
    exclude_ids: &[i64],
    company_id: Option<i64>,
    raw_phone: &str,
) -> Result<()> {
    let Some(norm) = normalize_id_phone(raw_phone) else {
        return Ok(());
    };
    let domain = match company_id {
        Some(cid) => Domain::condition("company_id", Operator::Eq, cid)?,
        None => Domain::condition("company_id", Operator::Eq, None::<i64>)?,
    };
    let existing = env
        .sudo(true)
        .records("res.partner")?
        .search(tx, &domain)
        .await?;
    for other in existing.iter() {
        let oid = other.int()?;
        if exclude_ids.contains(&oid) {
            continue;
        }
        if let Cell::Str(p) = other.cell(tx, "phone").await?
            && normalize_id_phone(&p).as_deref() == Some(norm.as_str())
        {
            let oname = match other.cell(tx, "name").await? {
                Cell::Str(n) => n.to_string(),
                _ => format!("#{oid}"),
            };
            return Err(Error::user(format!(
                "Nomor telepon '{raw_phone}' ({norm}) sudah dipakai oleh kontak '{oname}' pada perusahaan yang sama."
            )));
        }
    }
    Ok(())
}

#[extend(ResPartner, addon = "sultan_extensions")]
pub struct ResPartnerWhatsapp {}

#[methods(ResPartner, addon = "sultan_extensions")]
impl ResPartnerWhatsapp {
    #[method(override)]
    async fn create(
        this: &RecordSet<ResPartner>,
        tx: &mut Transaction,
        vals_list: Vec<RawVals>,
        sup: Super,
    ) -> Result<Records> {
        let env = this.env();
        let mut seen: Vec<(Option<i64>, String)> = Vec::new();
        for vals in &vals_list {
            if let Some(Cell::Str(raw)) = vals.get("phone")
                && let Some(norm) = normalize_id_phone(raw)
            {
                let cid = match vals.get("company_id") {
                    Some(Cell::Id(id)) => Some(*id),
                    Some(Cell::Null) => None,
                    _ => env.company_id()?,
                };
                if seen.iter().any(|(c, p)| *c == cid && p == &norm) {
                    return Err(Error::user(format!(
                        "Duplikat nomor telepon '{raw}' ({norm}) dalam satu penyimpanan."
                    )));
                }
                check_partner_phone_unique(env, tx, &[], cid, raw).await?;
                seen.push((cid, norm));
            }
        }
        sup.call(tx, this.as_records(), (vals_list,)).await
    }

    #[method(override)]
    async fn write(
        this: &RecordSet<ResPartner>,
        tx: &mut Transaction,
        vals: RawVals,
        sup: Super,
    ) -> Result<()> {
        if let Some(Cell::Str(raw)) = vals.get("phone")
            && normalize_id_phone(raw).is_some()
        {
            let env = this.env();
            let recs = this.as_records();
            let ids: Vec<i64> = recs.ids().to_vec();
            if ids.len() > 1 {
                return Err(Error::user(
                    "Tidak dapat menetapkan nomor telepon yang sama ke lebih dari satu kontak sekaligus.",
                ));
            }
            if let Some(&pid) = ids.first() {
                let cid = match vals.get("company_id") {
                    Some(Cell::Id(id)) => Some(*id),
                    Some(Cell::Null) => None,
                    _ => match recs.cell(tx, "company_id").await? {
                        Cell::Id(id) => Some(id),
                        _ => None,
                    },
                };
                check_partner_phone_unique(env, tx, &[pid], cid, raw).await?;
            }
        }
        sup.call(tx, this.as_records(), (vals,)).await
    }

    #[method]
    #[rpc(effect = write)]
    pub async fn action_send_whatsapp(
        this: &RecordSet<ResPartner>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        let rec = this.ensure_one()?.as_records();
        rec.check_access(tx, Operation::Read).await?;
        let env = rec.env();
        let pid = rec.int()?;
        let name = match rec.cell(tx, "name").await? {
            Cell::Str(s) => s.to_string(),
            _ => String::new(),
        };
        let raw_phone = match rec.cell(tx, "phone").await? {
            Cell::Str(s) => s.to_string(),
            _ => String::new(),
        };
        let company_id = match rec.cell(tx, "company_id").await? {
            Cell::Id(cid) => cid,
            _ => env
                .company_id()?
                .ok_or_else(|| Error::user("Company aktif tidak ditemukan."))?,
        };
        let msg = format_document_wa_message("Kontak", "", &name, None, None);
        enqueue_whatsapp_log(
            tx,
            env,
            company_id,
            &raw_phone,
            &msg,
            "document",
            None,
            "res.partner",
            pid,
        )
        .await?;
        Ok(Value::Bool(true))
    }
}

#[extend(AccountMove, addon = "sultan_extensions")]
pub struct AccountMoveWhatsapp {}

#[methods(AccountMove, addon = "sultan_extensions")]
impl AccountMoveWhatsapp {
    #[method]
    #[rpc(effect = write)]
    pub async fn action_send_whatsapp(
        this: &RecordSet<AccountMove>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        send_document_whatsapp(this.as_records(), tx, "account.move", "Invoice", true).await
    }
}

#[extend(StockPicking, addon = "sultan_extensions")]
pub struct StockPickingWhatsapp {}

#[methods(StockPicking, addon = "sultan_extensions")]
impl StockPickingWhatsapp {
    #[method]
    #[rpc(effect = write)]
    pub async fn action_send_whatsapp(
        this: &RecordSet<StockPicking>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        send_document_whatsapp(this.as_records(), tx, "stock.picking", "Surat Jalan", false).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn phone_normalization_cases() {
        assert_eq!(
            normalize_id_phone("0812-3456-7890").as_deref(),
            Some("6281234567890")
        );
        assert_eq!(
            normalize_id_phone("+62 812 3456").as_deref(),
            Some("628123456")
        );
        assert_eq!(
            normalize_id_phone("628123456").as_deref(),
            Some("628123456")
        );
        assert_eq!(normalize_id_phone("   "), None);
        assert_eq!(normalize_id_phone("123"), None);
    }

    #[test]
    fn wallet_message_contains_key_info() {
        let msg = format_wallet_wa_message(
            "Budi",
            "Credit",
            "50000".parse().unwrap(),
            "150000".parse().unwrap(),
            "IDR",
        );
        assert!(msg.contains("Budi"));
        assert!(msg.contains("Top Up Saldo"));
        assert!(msg.contains("150000"));
    }

    #[test]
    fn document_message_formats_with_and_without_amount() {
        let so = format_document_wa_message(
            "Sales Order",
            "SO001",
            "Siti",
            Some("250000".parse().unwrap()),
            Some("IDR"),
        );
        assert!(so.contains("Siti"));
        assert!(so.contains("SO001"));
        assert!(so.contains("250000"));

        let sj = format_document_wa_message("Surat Jalan", "WH/OUT/001", "Siti", None, None);
        assert!(sj.contains("WH/OUT/001"));
        assert!(!sj.contains("total"));
    }
}
