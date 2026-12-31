// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #6 (`its_stock_intercompany_transfer`): inter-company stock transfer model & checks.

use erp_sdk::prelude::*;

/// Validate that an inter-company transfer moves positive quantity between two distinct companies.
pub fn validate_intercompany_transfer(
    source_company_id: i64,
    dest_company_id: i64,
    qty: Decimal,
) -> Result<(), &'static str> {
    if source_company_id == dest_company_id {
        return Err("Source and destination companies must be different.");
    }
    if qty <= Decimal::ZERO {
        return Err("Transfer quantity must be greater than zero.");
    }
    Ok(())
}

#[model(
    name = "sultan.intercompany.transfer",
    description = "Inter-Company Stock Transfer",
    rec_name = "name",
    order = "id DESC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct SultanIntercompanyTransfer {
    #[field(char, required = true, string = "Reference")]
    pub name: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub company_id: Option<RecId>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub source_company_id: Option<RecId>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub dest_company_id: Option<RecId>,
    #[field(
        selection,
        selection = [("draft", "Draft"), ("done", "Done"), ("cancel", "Cancelled")],
        default = "draft",
        string = "State"
    )]
    pub state: Option<Arc<str>>,
    #[field(text, string = "Notes")]
    pub note: Option<Arc<str>>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn intercompany_validation_cases() {
        assert!(validate_intercompany_transfer(1, 2, "5".parse().unwrap()).is_ok());
        assert!(validate_intercompany_transfer(1, 1, "5".parse().unwrap()).is_err());
        assert!(validate_intercompany_transfer(1, 2, "0".parse().unwrap()).is_err());
    }
}
