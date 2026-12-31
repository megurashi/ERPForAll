// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #5 (`its_global_discount`): global discount for Sales & Purchase orders.

use erp_addon_purchase::order::PurchaseOrder;
use erp_addon_sale::SaleOrder;
use erp_sdk::prelude::*;

/// Compute a validated global discount amount (`percent` or `amount`).
pub fn compute_global_discount(
    subtotal: Decimal,
    discount_type: &str,
    rate: Decimal,
) -> Result<Decimal, &'static str> {
    if subtotal < Decimal::ZERO {
        return Err("Subtotal cannot be negative.");
    }
    if rate < Decimal::ZERO {
        return Err("Discount rate cannot be negative.");
    }
    let discount = match discount_type {
        "percent" => {
            if rate > Decimal::from(100) {
                return Err("Percentage discount cannot exceed 100%.");
            }
            subtotal * rate / Decimal::from(100)
        }
        "amount" => {
            if rate > subtotal {
                return Err("Fixed discount cannot exceed subtotal.");
            }
            rate
        }
        _ => return Err("Invalid discount type."),
    };
    Ok(discount)
}

#[extend(SaleOrder, addon = "sultan_extensions")]
pub struct SaleOrderGlobalDiscount {
    #[field(
        selection,
        selection = [("percent", "Percentage"), ("amount", "Fixed Amount")],
        default = "percent",
        string = "Discount Type"
    )]
    pub sultan_discount_type: Option<Arc<str>>,
    #[field(float, digits = (16, 2), default = 0, string = "Discount Rate")]
    pub sultan_discount_rate: Decimal,
    #[field(float, digits = (16, 2), default = 0, string = "Discount Amount")]
    pub sultan_amount_discount: Decimal,
}

#[methods(SaleOrder, addon = "sultan_extensions")]
impl SaleOrderGlobalDiscount {
    #[method(override)]
    async fn create(
        this: &RecordSet<SaleOrder>,
        tx: &mut Transaction,
        vals_list: Vec<RawVals>,
        sup: Super,
    ) -> Result<Records> {
        create_with_discount_validation(this.as_records(), tx, vals_list, sup).await
    }

    #[method(override)]
    async fn write(
        this: &RecordSet<SaleOrder>,
        tx: &mut Transaction,
        vals: RawVals,
        sup: Super,
    ) -> Result<()> {
        write_with_discount_validation(this.as_records(), tx, vals, sup).await
    }

    #[method]
    #[rpc(effect = write)]
    pub async fn action_send_whatsapp(
        this: &RecordSet<SaleOrder>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        crate::whatsapp::send_document_whatsapp(
            this.as_records(),
            tx,
            "sale.order",
            "Sales Order",
            true,
        )
        .await
    }
}

#[extend(PurchaseOrder, addon = "sultan_extensions")]
pub struct PurchaseOrderGlobalDiscount {
    #[field(
        selection,
        selection = [("percent", "Percentage"), ("amount", "Fixed Amount")],
        default = "percent",
        string = "Discount Type"
    )]
    pub sultan_discount_type: Option<Arc<str>>,
    #[field(float, digits = (16, 2), default = 0, string = "Discount Rate")]
    pub sultan_discount_rate: Decimal,
    #[field(float, digits = (16, 2), default = 0, string = "Discount Amount")]
    pub sultan_amount_discount: Decimal,
}

#[methods(PurchaseOrder, addon = "sultan_extensions")]
impl PurchaseOrderGlobalDiscount {
    #[method(override)]
    async fn create(
        this: &RecordSet<PurchaseOrder>,
        tx: &mut Transaction,
        vals_list: Vec<RawVals>,
        sup: Super,
    ) -> Result<Records> {
        create_with_discount_validation(this.as_records(), tx, vals_list, sup).await
    }

    #[method(override)]
    async fn write(
        this: &RecordSet<PurchaseOrder>,
        tx: &mut Transaction,
        vals: RawVals,
        sup: Super,
    ) -> Result<()> {
        write_with_discount_validation(this.as_records(), tx, vals, sup).await
    }

    #[method]
    #[rpc(effect = write)]
    pub async fn action_send_whatsapp(
        this: &RecordSet<PurchaseOrder>,
        tx: &mut Transaction,
    ) -> Result<Value> {
        crate::whatsapp::send_document_whatsapp(
            this.as_records(),
            tx,
            "purchase.order",
            "Purchase Order",
            true,
        )
        .await
    }
}

fn parse_discount_type(cell: Option<&Cell>) -> Result<Option<&str>> {
    match cell {
        None => Ok(None),
        Some(Cell::Null) => Ok(Some("percent")),
        Some(Cell::Str(s)) => match s.as_ref() {
            "percent" | "amount" => Ok(Some(s.as_ref())),
            _ => Err(Error::user("Invalid discount type.")),
        },
        Some(_) => Err(Error::user("Invalid discount type.")),
    }
}

fn parse_discount_rate(cell: Option<&Cell>) -> Result<Option<Decimal>> {
    match cell {
        None => Ok(None),
        Some(Cell::Null) => Ok(Some(Decimal::ZERO)),
        Some(Cell::Decimal(d)) => Ok(Some(*d)),
        Some(Cell::Int(i)) => Ok(Some(Decimal::from(*i))),
        Some(_) => Err(Error::user("Invalid discount rate.")),
    }
}

fn validate_create_discount_vals(vals: &RawVals) -> Result<bool> {
    let dtype = parse_discount_type(vals.get("sultan_discount_type"))?.unwrap_or("percent");
    let rate = parse_discount_rate(vals.get("sultan_discount_rate"))?.unwrap_or(Decimal::ZERO);
    if rate < Decimal::ZERO {
        return Err(Error::user("Discount rate cannot be negative."));
    }
    if dtype == "percent" && rate > Decimal::from(100) {
        return Err(Error::user("Percentage discount cannot exceed 100%."));
    }
    let has_lines = vals.contains("order_line") || vals.commands("order_line").is_some();
    if dtype == "amount" && !has_lines {
        let subtotal = parse_discount_rate(vals.get("amount_untaxed"))?.unwrap_or(Decimal::ZERO);
        compute_global_discount(subtotal, dtype, rate).map_err(Error::user)?;
    }
    Ok(vals.contains("sultan_discount_type") || vals.contains("sultan_discount_rate"))
}

fn validate_write_discount_vals_only(vals: &RawVals) -> Result<(Option<&str>, Option<Decimal>)> {
    let new_dtype = parse_discount_type(vals.get("sultan_discount_type"))?;
    let new_rate = parse_discount_rate(vals.get("sultan_discount_rate"))?;
    if let Some(rate) = new_rate {
        if rate < Decimal::ZERO {
            return Err(Error::user("Discount rate cannot be negative."));
        }
        if new_dtype == Some("percent") && rate > Decimal::from(100) {
            return Err(Error::user("Percentage discount cannot exceed 100%."));
        }
    }
    Ok((new_dtype, new_rate))
}

#[cfg(test)]
fn resolve_write_discount(
    subtotal: Decimal,
    existing_dtype: Option<&str>,
    existing_rate: Decimal,
    vals: &RawVals,
) -> Result<Decimal> {
    let (new_dtype, new_rate) = validate_write_discount_vals_only(vals)?;
    let eff_dtype = new_dtype.unwrap_or_else(|| existing_dtype.unwrap_or("percent"));
    let eff_rate = new_rate.unwrap_or(existing_rate);
    compute_global_discount(subtotal, eff_dtype, eff_rate).map_err(Error::user)
}

async fn create_with_discount_validation(
    records: &Records,
    tx: &mut Transaction,
    vals_list: Vec<RawVals>,
    sup: Super<(Vec<RawVals>,), Records>,
) -> Result<Records> {
    let mut needs_sync = Vec::with_capacity(vals_list.len());
    for vals in &vals_list {
        let sync = validate_create_discount_vals(vals)?;
        needs_sync.push(sync && !vals.contains("sultan_amount_discount"));
    }
    let created = sup.call(tx, records, (vals_list,)).await?;
    for (order, should_sync) in created.iter().zip(needs_sync) {
        if !should_sync {
            continue;
        }
        let subtotal = match order.cell(tx, "amount_untaxed").await? {
            Cell::Decimal(d) => d,
            _ => Decimal::ZERO,
        };
        let dtype = match order.cell(tx, "sultan_discount_type").await? {
            Cell::Str(s) => s,
            _ => "percent".into(),
        };
        let rate = match order.cell(tx, "sultan_discount_rate").await? {
            Cell::Decimal(d) => d,
            _ => Decimal::ZERO,
        };
        let amount = compute_global_discount(subtotal, &dtype, rate).map_err(Error::user)?;
        order
            .write(
                tx,
                RawVals::new().set_cell("sultan_amount_discount", Cell::Decimal(amount)),
            )
            .await?;
    }
    Ok(created)
}

async fn write_with_discount_validation(
    records: &Records,
    tx: &mut Transaction,
    vals: RawVals,
    sup: Super<(RawVals,), ()>,
) -> Result<()> {
    validate_write_discount_vals_only(&vals)?;
    let discount_changed =
        vals.contains("sultan_discount_type") || vals.contains("sultan_discount_rate");
    let lines_changed = vals.contains("order_line") || vals.commands("order_line").is_some();
    let explicit_amount = vals.contains("sultan_amount_discount");

    if discount_changed && records.is_empty() {
        let _ = validate_create_discount_vals(&vals)?;
    }

    sup.call(tx, records, (vals,)).await?;

    if (discount_changed || lines_changed) && !explicit_amount && !records.is_empty() {
        for order in records.iter() {
            let subtotal = match order.cell(tx, "amount_untaxed").await? {
                Cell::Decimal(d) => d,
                _ => Decimal::ZERO,
            };
            let dtype = match order.cell(tx, "sultan_discount_type").await? {
                Cell::Str(s) => s,
                _ => "percent".into(),
            };
            let rate = match order.cell(tx, "sultan_discount_rate").await? {
                Cell::Decimal(d) => d,
                _ => Decimal::ZERO,
            };
            let current_amount = match order.cell(tx, "sultan_amount_discount").await? {
                Cell::Decimal(d) => d,
                _ => Decimal::ZERO,
            };
            let amount = compute_global_discount(subtotal, &dtype, rate).map_err(Error::user)?;
            if discount_changed || amount != current_amount {
                order
                    .write(
                        tx,
                        RawVals::new().set_cell("sultan_amount_discount", Cell::Decimal(amount)),
                    )
                    .await?;
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(s: &str) -> Decimal {
        s.parse().unwrap()
    }

    #[test]
    fn discount_cases() {
        assert_eq!(
            compute_global_discount(d("100000"), "percent", d("10")),
            Ok(d("10000"))
        );
        assert_eq!(
            compute_global_discount(d("100000"), "amount", d("15000")),
            Ok(d("15000"))
        );
        assert!(compute_global_discount(d("100000"), "percent", d("101")).is_err());
        assert!(compute_global_discount(d("100000"), "amount", d("120000")).is_err());
        assert!(compute_global_discount(d("100000"), "amount", d("-1")).is_err());
    }

    #[test]
    fn create_validation_cases() {
        // Omitted sultan_discount_type defaults to "percent", so rate > 100 must be rejected.
        let omitted_over_100 =
            RawVals::new().set_cell("sultan_discount_rate", Cell::Decimal(d("150")));
        assert!(validate_create_discount_vals(&omitted_over_100).is_err());

        // Omitted sultan_discount_type with valid percent rate passes.
        let omitted_valid = RawVals::new().set_cell("sultan_discount_rate", Cell::Decimal(d("15")));
        assert!(validate_create_discount_vals(&omitted_valid).unwrap());

        // Invalid sultan_discount_type is rejected regardless of rate/subtotal.
        let invalid_type = RawVals::new()
            .set_cell("sultan_discount_type", Cell::Str("bogus".into()))
            .set_cell("sultan_discount_rate", Cell::Decimal(d("10")));
        assert!(validate_create_discount_vals(&invalid_type).is_err());

        // Negative rate is rejected.
        let negative_rate = RawVals::new().set_cell("sultan_discount_rate", Cell::Decimal(d("-5")));
        assert!(validate_create_discount_vals(&negative_rate).is_err());

        // Fixed amount > 0 without lines (subtotal = 0) is rejected.
        let fixed_over_zero = RawVals::new()
            .set_cell("sultan_discount_type", Cell::Str("amount".into()))
            .set_cell("sultan_discount_rate", Cell::Decimal(d("5000")));
        assert!(validate_create_discount_vals(&fixed_over_zero).is_err());
    }

    #[test]
    fn write_validation_with_zero_and_nonzero_subtotal() {
        // Existing percent order with amount_untaxed == 0 rejects rate > 100.
        let over_100 = RawVals::new().set_cell("sultan_discount_rate", Cell::Decimal(d("120")));
        assert!(resolve_write_discount(d("0"), Some("percent"), d("0"), &over_100).is_err());

        // Switching from amount (rate = 500) to percent on amount_untaxed == 0 rejects rate > 100.
        let switch_to_percent =
            RawVals::new().set_cell("sultan_discount_type", Cell::Str("percent".into()));
        assert!(
            resolve_write_discount(d("0"), Some("amount"), d("500"), &switch_to_percent).is_err()
        );

        // Invalid type on amount_untaxed == 0 is rejected.
        let invalid_type =
            RawVals::new().set_cell("sultan_discount_type", Cell::Str("flat".into()));
        assert!(resolve_write_discount(d("0"), Some("percent"), d("0"), &invalid_type).is_err());

        // Fixed discount > subtotal when amount_untaxed == 0 is rejected.
        let fixed_over_zero = RawVals::new()
            .set_cell("sultan_discount_type", Cell::Str("amount".into()))
            .set_cell("sultan_discount_rate", Cell::Decimal(d("1000")));
        assert!(resolve_write_discount(d("0"), Some("percent"), d("0"), &fixed_over_zero).is_err());

        // Valid percent on amount_untaxed == 0 returns 0 cleanly.
        let valid_zero = RawVals::new().set_cell("sultan_discount_rate", Cell::Decimal(d("10")));
        assert_eq!(
            resolve_write_discount(d("0"), Some("percent"), d("0"), &valid_zero).unwrap(),
            d("0")
        );

        // Valid fixed amount on nonzero subtotal computes exact discount.
        assert_eq!(
            resolve_write_discount(d("25000"), Some("percent"), d("0"), &fixed_over_zero).unwrap(),
            d("1000")
        );
    }
}
