// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #7 (`its_inventory_extended`): stock opname model & variance helper.

use erp_sdk::prelude::*;

/// Variance between counted quantity and theoretical on-hand quantity.
pub fn compute_opname_variance(theoretical: Decimal, counted: Decimal) -> Decimal {
    counted - theoretical
}

#[model(
    name = "sultan.stock.opname",
    description = "Stock Opname Line",
    rec_name = "reference",
    order = "id DESC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct SultanStockOpname {
    #[field(char, required = true, string = "Reference")]
    pub reference: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub company_id: Option<RecId>,
    #[field(many2one, comodel = "stock.location", ondelete = "restrict")]
    pub location_id: Option<RecId>,
    #[field(many2one, comodel = "product.product", ondelete = "restrict")]
    pub product_id: Option<RecId>,
    #[field(float, digits = (16, 2), default = 0, string = "Theoretical Qty")]
    pub theoretical_qty: Decimal,
    #[field(float, digits = (16, 2), default = 0, string = "Counted Qty")]
    pub counted_qty: Decimal,
    #[field(float, digits = (16, 2), default = 0, string = "Variance Qty")]
    pub variance_qty: Decimal,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn variance_cases() {
        assert_eq!(
            compute_opname_variance("10".parse().unwrap(), "8".parse().unwrap()),
            "-2".parse().unwrap()
        );
        assert_eq!(
            compute_opname_variance("10".parse().unwrap(), "12.5".parse().unwrap()),
            "2.5".parse().unwrap()
        );
    }
}
