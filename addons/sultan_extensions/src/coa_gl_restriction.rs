// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #8 (`its_coa_general_ledger_view`): per-user General Ledger account restriction.

use erp_sdk::prelude::*;

/// Restrict `all_ids` to `allowed_ids`. An empty `allowed_ids` means no restriction.
pub fn filter_allowed_accounts(all_ids: &[i64], allowed_ids: &[i64]) -> Vec<i64> {
    if allowed_ids.is_empty() {
        return all_ids.to_vec();
    }
    all_ids
        .iter()
        .copied()
        .filter(|id| allowed_ids.contains(id))
        .collect()
}

#[model(
    name = "sultan.gl.restriction",
    description = "General Ledger Account Restriction",
    rec_name = "name",
    company_access = parent(edge = "user_id")
)]
pub struct SultanGlRestriction {
    #[field(char, required = true, string = "Name")]
    pub name: Option<Arc<str>>,
    #[field(many2one, comodel = "res.users", required = true, ondelete = "cascade")]
    pub user_id: Option<RecId>,
    #[field(many2many, comodel = "account.account", string = "Allowed Accounts")]
    pub allowed_account_ids: Vec<RecId>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gl_filter_cases() {
        assert_eq!(filter_allowed_accounts(&[1, 2, 3], &[]), vec![1, 2, 3]);
        assert_eq!(filter_allowed_accounts(&[1, 2, 3], &[2, 4]), vec![2]);
    }
}
