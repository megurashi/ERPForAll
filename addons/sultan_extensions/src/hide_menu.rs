// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #9 (`its_hide_menu_user`): hide specific menus per user.

use erp_sdk::prelude::*;

/// Returns false if `menu_xml_id` is in the user's hidden menu list.
pub fn is_menu_visible(menu_xml_id: &str, hidden_menus: &[&str]) -> bool {
    !hidden_menus.contains(&menu_xml_id)
}

#[model(
    name = "sultan.hidden.menu",
    description = "Hidden Menu Per User",
    rec_name = "menu_xml_id",
    company_access = parent(edge = "user_id")
)]
pub struct SultanHiddenMenu {
    #[field(many2one, comodel = "res.users", required = true, ondelete = "cascade")]
    pub user_id: Option<RecId>,
    #[field(char, required = true, string = "Menu XML ID")]
    pub menu_xml_id: Option<Arc<str>>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hidden_menu_cases() {
        let hidden = ["account.menu_finance", "stock.menu_stock_root"];
        assert!(!is_menu_visible("account.menu_finance", &hidden));
        assert!(is_menu_visible("point_of_sale.menu_root", &hidden));
    }
}
