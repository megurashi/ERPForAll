// SPDX-License-Identifier: MIT OR Apache-2.0
//! Core wallet schema (res.partner, pos.payment.method, pos.order, pos.config,
//! wallet.transaction) and pure validation rules for PIN, recharge, and deduction.

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD_NO_PAD;
use erp_addon_base::ResPartner;
use erp_addon_point_of_sale::{PosConfig, PosOrder, PosPaymentMethod};
use erp_addon_product::ProductTemplate;
use erp_sdk::prelude::*;
use subtle::ConstantTimeEq as _;

const PBKDF2_SHA256_PREFIX: &str = "$pbkdf2-sha256$";
const PBKDF2_SHA256_ROUNDS: u32 = 100_000;
const PBKDF2_SHA256_ROUNDS_MAX: u32 = 10_000_000;
const PBKDF2_SHA256_SALT_BYTES: usize = 16;
const PBKDF2_SHA256_TAG_BYTES: usize = 32;

/// Returns true when `value` already carries the PBKDF2-HMAC-SHA256 prefix.
pub fn is_hashed_pin(value: &str) -> bool {
    value.starts_with(PBKDF2_SHA256_PREFIX)
}

fn parse_pbkdf2_sha256(stored: &str) -> Result<(u32, Vec<u8>, Vec<u8>), &'static str> {
    let rest = stored
        .strip_prefix(PBKDF2_SHA256_PREFIX)
        .ok_or("Wallet PIN hash must use PBKDF2-SHA256.")?;
    let mut parts = rest.split('$');
    let (Some(rounds_str), Some(salt_b64), Some(tag_b64), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err("Malformed wallet PIN hash.");
    };
    if rounds_str.is_empty()
        || !rounds_str.bytes().all(|b| b.is_ascii_digit())
        || (rounds_str.len() > 1 && rounds_str.starts_with('0'))
    {
        return Err("Malformed wallet PIN hash rounds.");
    }
    let rounds: u32 = rounds_str
        .parse()
        .map_err(|_| "Malformed wallet PIN hash rounds.")?;
    if !(1..=PBKDF2_SHA256_ROUNDS_MAX).contains(&rounds) {
        return Err("Wallet PIN hash rounds out of bounds.");
    }
    let salt = STANDARD_NO_PAD
        .decode(salt_b64)
        .map_err(|_| "Malformed wallet PIN salt.")?;
    if !(8..=64).contains(&salt.len()) {
        return Err("Wallet PIN salt length out of bounds.");
    }
    let tag = STANDARD_NO_PAD
        .decode(tag_b64)
        .map_err(|_| "Malformed wallet PIN tag.")?;
    if tag.len() != PBKDF2_SHA256_TAG_BYTES {
        return Err("Wallet PIN tag length must be 32 bytes.");
    }
    Ok((rounds, salt, tag))
}

/// Hash a customer wallet PIN using PBKDF2-HMAC-SHA256 with a 16-byte OS CSPRNG salt.
/// Values already formatted as `$pbkdf2-sha256$...` are validated and returned unchanged.
pub fn hash_pin(raw_pin: &str) -> Result<String, &'static str> {
    let pin = raw_pin.trim();
    if pin.is_empty() {
        return Err("Wallet PIN cannot be empty.");
    }
    if is_hashed_pin(pin) {
        parse_pbkdf2_sha256(pin)?;
        return Ok(pin.to_owned());
    }
    let mut salt = [0u8; PBKDF2_SHA256_SALT_BYTES];
    getrandom::fill(&mut salt).map_err(|_| "Failed to generate random salt for wallet PIN.")?;
    let mut tag = [0u8; PBKDF2_SHA256_TAG_BYTES];
    pbkdf2::pbkdf2_hmac::<sha2::Sha256>(pin.as_bytes(), &salt, PBKDF2_SHA256_ROUNDS, &mut tag);
    Ok(format!(
        "{PBKDF2_SHA256_PREFIX}{PBKDF2_SHA256_ROUNDS}${}${}",
        STANDARD_NO_PAD.encode(salt),
        STANDARD_NO_PAD.encode(tag)
    ))
}

/// Verify a customer's wallet PIN in constant time. Rejects unset, unhashed, or mismatched PINs.
pub fn verify_pin(stored_pin: Option<&str>, input_pin: &str) -> Result<(), &'static str> {
    let stored = stored_pin
        .map(str::trim)
        .filter(|p| !p.is_empty())
        .ok_or("Wallet PIN is not set for this customer.")?;
    let input = input_pin.trim();
    if input.is_empty() {
        return Err("Invalid wallet PIN.");
    }
    if !is_hashed_pin(stored) {
        return Err("Wallet PIN must be reset before use.");
    }
    let (rounds, salt, expected_tag) =
        parse_pbkdf2_sha256(stored).map_err(|_| "Invalid wallet PIN.")?;
    let mut actual_tag = [0u8; PBKDF2_SHA256_TAG_BYTES];
    pbkdf2::pbkdf2_hmac::<sha2::Sha256>(input.as_bytes(), &salt, rounds, &mut actual_tag);
    if bool::from(actual_tag.as_slice().ct_eq(&expected_tag)) {
        Ok(())
    } else {
        Err("Invalid wallet PIN.")
    }
}

fn normalize_wallet_pin_vals(vals: &mut RawVals) -> Result<()> {
    let Some(cell) = vals.get("wallet_pin").cloned() else {
        return Ok(());
    };
    match cell {
        Cell::Null => {
            vals.insert("is_member_active".into(), Cell::Bool(false));
        }
        Cell::Str(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                vals.insert("wallet_pin".into(), Cell::Null);
                vals.insert("is_member_active".into(), Cell::Bool(false));
            } else if is_hashed_pin(trimmed) {
                parse_pbkdf2_sha256(trimmed).map_err(Error::user)?;
                vals.insert("wallet_pin".into(), Cell::Str(trimmed.into()));
                vals.insert("is_member_active".into(), Cell::Bool(true));
            } else {
                let hashed = hash_pin(trimmed).map_err(Error::user)?;
                vals.insert("wallet_pin".into(), Cell::Str(hashed.into()));
                vals.insert("is_member_active".into(), Cell::Bool(true));
            }
        }
        _ => {
            return Err(Error::validation("Wallet PIN must be text or empty."));
        }
    }
    Ok(())
}

/// Signed ledger delta: Credit is positive, Debit is negative.
pub fn compute_signed_amount(tx_type: &str, amount: Decimal) -> Decimal {
    if tx_type == "Debit" { -amount } else { amount }
}

/// Validate a wallet deduction and return the resulting balance.
pub fn validate_deduction(balance: Decimal, amount: Decimal) -> Result<Decimal, &'static str> {
    if amount <= Decimal::ZERO {
        return Err("Deduction amount must be greater than zero.");
    }
    if amount > balance {
        return Err("Insufficient wallet balance.");
    }
    balance
        .checked_sub(amount)
        .ok_or("Wallet balance overflow.")
}

/// Validate a wallet recharge and return the resulting balance.
pub fn validate_recharge(balance: Decimal, amount: Decimal) -> Result<Decimal, &'static str> {
    if amount <= Decimal::ZERO {
        return Err("Recharge amount must be greater than zero.");
    }
    balance
        .checked_add(amount)
        .ok_or("Wallet balance overflow.")
}

#[extend(ResPartner, addon = "sultan_pos_wallet")]
pub struct ResPartnerWallet {
    #[field(float, digits = (16, 2), default = 0, string = "Wallet Balance")]
    pub wallet_balance: Decimal,
    #[field(
        char,
        size = 128,
        copy = false,
        secret = true,
        groups = ".",
        string = "Wallet PIN"
    )]
    pub wallet_pin: Option<Arc<str>>,
    #[field(boolean, default = false, string = "Member Active")]
    pub is_member_active: bool,
}

#[methods(ResPartner, addon = "sultan_pos_wallet")]
impl ResPartnerWallet {
    #[method(override)]
    async fn create(
        this: &RecordSet<ResPartner>,
        tx: &mut Transaction,
        mut vals_list: Vec<RawVals>,
        sup: Super,
    ) -> Result<Records> {
        for vals in &mut vals_list {
            normalize_wallet_pin_vals(vals)?;
        }
        sup.call(tx, this.as_records(), (vals_list,)).await
    }

    #[method(override)]
    async fn write(
        this: &RecordSet<ResPartner>,
        tx: &mut Transaction,
        mut vals: RawVals,
        sup: Super,
    ) -> Result<()> {
        normalize_wallet_pin_vals(&mut vals)?;
        sup.call(tx, this.as_records(), (vals,)).await
    }

    #[method]
    #[rpc(effect = write)]
    async fn set_wallet_pin_v1(
        this: &RecordSet<ResPartner>,
        tx: &mut Transaction,
        pin: String,
    ) -> Result<Value> {
        let partner = this.ensure_one()?.as_records();
        let trimmed = pin.trim();
        if trimmed.is_empty() {
            return Err(Error::user("Wallet PIN cannot be empty."));
        }
        partner.check_access(tx, erp_sdk::Operation::Write).await?;
        partner
            .sudo(true)
            .write(
                tx,
                RawVals::new().set_cell("wallet_pin", Cell::Str(trimmed.into())),
            )
            .await?;
        Ok(Value::Bool(true))
    }
}

#[extend(PosPaymentMethod, addon = "sultan_pos_wallet")]
pub struct PosPaymentMethodWallet {
    #[field(boolean, default = false, string = "Is Wallet Payment Method")]
    pub is_wallet_journal: bool,
}

#[extend(PosOrder, addon = "sultan_pos_wallet")]
pub struct PosOrderWallet {
    #[field(boolean, default = false, string = "Wallet Deducted")]
    pub is_wallet_deducted: bool,
    #[field(boolean, default = false, string = "Wallet Recharged")]
    pub is_wallet_recharged: bool,
}

#[extend(ProductTemplate, addon = "sultan_pos_wallet")]
pub struct ProductTemplateWallet {
    #[field(boolean, default = false, string = "Is Wallet Recharge")]
    pub is_wallet_recharge: bool,
}

#[extend(PosConfig, addon = "sultan_pos_wallet")]
pub struct PosConfigWallet {
    #[field(
        many2one,
        comodel = "product.product",
        string = "Wallet Deposit Product"
    )]
    pub deposit_product_id: Option<RecId>,
    #[field(boolean, default = true, string = "Show Remaining Wallet Balance")]
    pub its_show_remaining_wallet_balance: bool,
    #[field(boolean, default = false, string = "Hide Wallet Payment Line")]
    pub its_hide_wallet_payment_line: bool,
    #[field(boolean, default = false, string = "Bypass Customer Wallet PIN")]
    pub its_bypass_wallet_pin: bool,
}

#[model(
    name = "wallet.transaction",
    description = "Wallet Transaction",
    rec_name = "name",
    order = "id DESC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct WalletTransaction {
    #[field(char, string = "Name")]
    pub name: Option<Arc<str>>,
    #[field(
        selection,
        selection = [("Credit", "Credit"), ("Debit", "Debit")],
        required = true,
        string = "Type"
    )]
    pub tx_type: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "res.partner",
        required = true,
        ondelete = "restrict",
        string = "Customer"
    )]
    pub customer_id: Option<RecId>,
    #[field(char, string = "POS Order")]
    pub pos_order: Option<Arc<str>>,
    #[field(float, digits = (16, 2), default = 0, string = "Amount")]
    pub amount: Decimal,
    #[field(float, digits = (16, 2), default = 0, string = "Amount (Signed)")]
    pub signed_amount: Decimal,
    #[field(text, string = "Description")]
    pub description: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict",
        string = "Company"
    )]
    pub company_id: Option<RecId>,
    #[field(char, size = 16, string = "Currency")]
    pub currency: Option<Arc<str>>,
    #[field(boolean, default = false, string = "Is Backend Operation")]
    pub is_backend: bool,
    #[field(boolean, default = false, string = "Is POS Top Up")]
    pub is_pos_topup: bool,
}

#[methods(WalletTransaction, addon = "sultan_pos_wallet")]
impl WalletTransaction {
    #[method]
    #[rpc(effect = read)]
    async fn verify_pin_v1(
        this: &RecordSet<WalletTransaction>,
        tx: &mut Transaction,
        partner_id: i64,
        pin: String,
    ) -> Result<Value> {
        let env = this.as_records().env();
        if !env.su() {
            this.as_records()
                .check_access(tx, erp_sdk::Operation::Read)
                .await?;
            env.records("res.partner")?
                .browse([partner_id])?
                .check_access(tx, erp_sdk::Operation::Read)
                .await?;
        }
        let partner = env
            .sudo(true)
            .records("res.partner")?
            .browse([partner_id])?;
        let stored = match partner.cell(tx, "wallet_pin").await? {
            Cell::Str(s) => Some(s),
            _ => None,
        };
        verify_pin(stored.as_deref(), &pin).map_err(Error::user)?;
        Ok(Value::Bool(true))
    }

    #[method]
    #[rpc(effect = write)]
    async fn recharge_v1(
        this: &RecordSet<WalletTransaction>,
        tx: &mut Transaction,
        partner_id: i64,
        amount: String,
        pos_order: String,
        description: String,
        is_backend: bool,
        is_pos_topup: bool,
    ) -> Result<Value> {
        let env = this.as_records().env();
        let partner = env.records("res.partner")?.browse([partner_id])?;
        let amt: Decimal = amount
            .trim()
            .parse()
            .map_err(|_| Error::user("Invalid recharge amount."))?;
        let current = match partner.cell(tx, "wallet_balance").await? {
            Cell::Decimal(d) => d,
            _ => Decimal::ZERO,
        };
        let company_id = match partner.cell(tx, "company_id").await? {
            Cell::Id(id) => id,
            _ => env
                .company_id()?
                .ok_or_else(|| Error::user("Active company is required for wallet recharge."))?,
        };
        let next = validate_recharge(current, amt).map_err(Error::user)?;
        partner
            .write(
                tx,
                RawVals::new().set_cell("wallet_balance", Cell::Decimal(next)),
            )
            .await?;
        let signed = compute_signed_amount("Credit", amt);
        env.records("wallet.transaction")?
            .create(
                tx,
                vec![
                    RawVals::new()
                        .set_cell("tx_type", Cell::Str("Credit".into()))
                        .set_cell("customer_id", Cell::Id(partner.int()?))
                        .set_cell("pos_order", Cell::Str(pos_order.into()))
                        .set_cell("amount", Cell::Decimal(amt))
                        .set_cell("signed_amount", Cell::Decimal(signed))
                        .set_cell("description", Cell::Str(description.into()))
                        .set_cell("company_id", Cell::Id(company_id))
                        .set_cell("is_backend", Cell::Bool(is_backend))
                        .set_cell("is_pos_topup", Cell::Bool(is_pos_topup)),
                ],
            )
            .await?;
        Ok(Value::str(next.to_string()))
    }

    #[method]
    #[rpc(effect = write)]
    async fn deduct_v1(
        this: &RecordSet<WalletTransaction>,
        tx: &mut Transaction,
        partner_id: i64,
        amount: String,
        pin: String,
        pos_order: String,
        description: String,
    ) -> Result<Value> {
        let env = this.as_records().env();
        let partner = env.records("res.partner")?.browse([partner_id])?;
        let partner_su = env
            .sudo(true)
            .records("res.partner")?
            .browse([partner_id])?;
        let stored = match partner_su.cell(tx, "wallet_pin").await? {
            Cell::Str(s) => Some(s),
            _ => None,
        };
        verify_pin(stored.as_deref(), &pin).map_err(Error::user)?;
        let amt: Decimal = amount
            .trim()
            .parse()
            .map_err(|_| Error::user("Invalid deduction amount."))?;
        let current = match partner.cell(tx, "wallet_balance").await? {
            Cell::Decimal(d) => d,
            _ => Decimal::ZERO,
        };
        let company_id = match partner.cell(tx, "company_id").await? {
            Cell::Id(id) => id,
            _ => env
                .company_id()?
                .ok_or_else(|| Error::user("Active company is required for wallet deduction."))?,
        };
        let next = validate_deduction(current, amt).map_err(Error::user)?;
        partner
            .write(
                tx,
                RawVals::new().set_cell("wallet_balance", Cell::Decimal(next)),
            )
            .await?;
        let signed = compute_signed_amount("Debit", amt);
        env.records("wallet.transaction")?
            .create(
                tx,
                vec![
                    RawVals::new()
                        .set_cell("tx_type", Cell::Str("Debit".into()))
                        .set_cell("customer_id", Cell::Id(partner.int()?))
                        .set_cell("pos_order", Cell::Str(pos_order.into()))
                        .set_cell("amount", Cell::Decimal(amt))
                        .set_cell("signed_amount", Cell::Decimal(signed))
                        .set_cell("description", Cell::Str(description.into()))
                        .set_cell("company_id", Cell::Id(company_id))
                        .set_cell("is_backend", Cell::Bool(false))
                        .set_cell("is_pos_topup", Cell::Bool(false)),
                ],
            )
            .await?;
        Ok(Value::str(next.to_string()))
    }
}

/// Compute wallet cashback for an eligible spend amount (excludes top-up lines at caller).
pub fn compute_cashback(
    eligible_spend: Decimal,
    min_spend: Decimal,
    percent: Decimal,
    max_cashback: Decimal,
    active: bool,
) -> Decimal {
    if !active || eligible_spend <= Decimal::ZERO || percent <= Decimal::ZERO {
        return Decimal::ZERO;
    }
    if eligible_spend < min_spend {
        return Decimal::ZERO;
    }
    let raw = (eligible_spend * percent / Decimal::from(100)).floor();
    if max_cashback > Decimal::ZERO && raw > max_cashback {
        max_cashback
    } else {
        raw
    }
}

#[model(
    name = "sultan.wallet.cashback.rule",
    description = "Wallet Cashback Promo Rule",
    rec_name = "name",
    order = "id DESC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct SultanWalletCashbackRule {
    #[field(char, required = true, string = "Rule Name")]
    pub name: Option<Arc<str>>,
    #[field(boolean, default = true, string = "Active")]
    pub active: bool,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict",
        string = "Company"
    )]
    pub company_id: Option<RecId>,
    #[field(
        many2one,
        comodel = "pos.config",
        ondelete = "set null",
        string = "POS Register (optional)"
    )]
    pub pos_config_id: Option<RecId>,
    #[field(float, digits = (16, 2), default = 100000, string = "Minimum Spend")]
    pub min_spend: Decimal,
    #[field(float, digits = (5, 2), default = 10, string = "Cashback (%)")]
    pub cashback_percent: Decimal,
    #[field(float, digits = (16, 2), default = 0, string = "Max Cashback (0 = unlimited)")]
    pub max_cashback: Decimal,
    #[field(char, size = 16, string = "Start Date (YYYY-MM-DD)")]
    pub date_start: Option<Arc<str>>,
    #[field(char, size = 16, string = "End Date (YYYY-MM-DD)")]
    pub date_end: Option<Arc<str>>,
    #[field(boolean, default = true, string = "Exclude Wallet Payment")]
    pub exclude_wallet_payment: bool,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(s: &str) -> Decimal {
        s.parse().expect("valid decimal")
    }

    #[test]
    fn pin_verification_cases() {
        let hashed = hash_pin("1234").expect("hash_pin");
        assert!(hashed.starts_with("$pbkdf2-sha256$100000$"));
        assert!(verify_pin(Some(&hashed), "1234").is_ok());
        assert!(verify_pin(Some(&hashed), " 1234 ").is_ok());
        assert!(verify_pin(Some(&hashed), "9999").is_err());
        assert!(verify_pin(Some(&hashed), "").is_err());
        // Rejects unhashed stored plaintext PINs and empty/unset PINs cleanly.
        assert!(verify_pin(Some("1234"), "1234").is_err());
        assert!(verify_pin(Some("   "), "1234").is_err());
        assert!(verify_pin(None, "1234").is_err());
        // Rejects malformed hash strings.
        assert!(verify_pin(Some("$pbkdf2-sha256$bad$salt$tag"), "1234").is_err());
        // Prevents double-hashing already-hashed values.
        assert_eq!(hash_pin(&hashed).expect("idempotent hash"), hashed);
    }

    #[test]
    fn normalize_wallet_pin_vals_cases() {
        let mut plain = RawVals::new().set_cell("wallet_pin", Cell::Str(" 311212 ".into()));
        normalize_wallet_pin_vals(&mut plain).expect("hash plaintext");
        assert_eq!(plain.get("is_member_active"), Some(&Cell::Bool(true)));
        let stored_hash = match plain.get("wallet_pin") {
            Some(Cell::Str(s)) => s.clone(),
            other => panic!("expected hashed string, got {other:?}"),
        };
        assert!(is_hashed_pin(&stored_hash));
        assert!(verify_pin(Some(&stored_hash), "311212").is_ok());

        let mut already_hashed =
            RawVals::new().set_cell("wallet_pin", Cell::Str(stored_hash.clone()));
        normalize_wallet_pin_vals(&mut already_hashed).expect("preserve valid hash");
        assert_eq!(
            already_hashed.get("wallet_pin"),
            Some(&Cell::Str(stored_hash))
        );
        assert_eq!(
            already_hashed.get("is_member_active"),
            Some(&Cell::Bool(true))
        );

        let mut cleared = RawVals::new().set_cell("wallet_pin", Cell::Str("   ".into()));
        normalize_wallet_pin_vals(&mut cleared).expect("clear empty pin");
        assert_eq!(cleared.get("wallet_pin"), Some(&Cell::Null));
        assert_eq!(cleared.get("is_member_active"), Some(&Cell::Bool(false)));

        let mut nulled = RawVals::new().set_cell("wallet_pin", Cell::Null);
        normalize_wallet_pin_vals(&mut nulled).expect("clear null pin");
        assert_eq!(nulled.get("is_member_active"), Some(&Cell::Bool(false)));
    }

    #[test]
    fn signed_amount_cases() {
        assert_eq!(compute_signed_amount("Credit", d("50000")), d("50000"));
        assert_eq!(compute_signed_amount("Debit", d("25000")), d("-25000"));
    }

    #[test]
    fn deduction_cases() {
        assert_eq!(validate_deduction(d("100000"), d("40000")), Ok(d("60000")));
        assert_eq!(validate_deduction(d("100000"), d("100000")), Ok(d("0")));
        assert!(validate_deduction(d("10000"), d("20000")).is_err());
        assert!(validate_deduction(d("10000"), d("0")).is_err());
        assert!(validate_deduction(d("10000"), d("-500")).is_err());
    }

    #[test]
    fn recharge_cases() {
        assert_eq!(validate_recharge(d("50000"), d("25000")), Ok(d("75000")));
        assert!(validate_recharge(d("50000"), d("0")).is_err());
        assert!(validate_recharge(d("50000"), d("-1000")).is_err());
        assert_eq!(
            validate_recharge(Decimal::MAX, d("1")),
            Err("Wallet balance overflow.")
        );
    }

    #[test]
    fn cashback_rule_cases() {
        assert_eq!(
            compute_cashback(d("100000"), d("100000"), d("10"), d("0"), false),
            d("0")
        );
        assert_eq!(
            compute_cashback(d("99999"), d("100000"), d("10"), d("0"), true),
            d("0")
        );
        assert_eq!(
            compute_cashback(d("100000"), d("100000"), d("10"), d("0"), true),
            d("10000")
        );
        assert_eq!(
            compute_cashback(d("250000"), d("100000"), d("10"), d("20000"), true),
            d("20000")
        );
    }
}
