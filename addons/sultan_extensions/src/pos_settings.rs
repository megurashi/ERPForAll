// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #2 (`its_pos_extended_settings`): close-register visibility flags and receipt options.

use erp_addon_point_of_sale::PosConfig;
use erp_sdk::prelude::*;

#[extend(PosConfig, addon = "sultan_extensions")]
pub struct PosConfigExtendedSettings {
    #[field(boolean, default = false, string = "Hide Close Register Cash Overview")]
    pub its_hide_close_register_cash_overview: bool,
    #[field(
        boolean,
        default = false,
        string = "Hide Close Register Non-Cash Overview"
    )]
    pub its_hide_close_register_non_cash_overview: bool,
    #[field(boolean, default = false, string = "Hide Close Register Non-Cash")]
    pub its_hide_close_register_non_cash: bool,
    #[field(boolean, default = false, string = "Hide Close Register Cash Copy")]
    pub its_hide_close_register_cash_copy: bool,
    #[field(
        boolean,
        default = false,
        string = "Hide Close Register Payment Delete"
    )]
    pub its_hide_close_register_payment_delete: bool,
    #[field(boolean, default = false, string = "Merge Transactions on Close")]
    pub its_merge_transactions_on_close: bool,
    #[field(boolean, default = false, string = "Enable Indonesian Date Format")]
    pub its_enable_id_date_format: bool,
    #[field(boolean, default = false, string = "Hide Zero Taxes")]
    pub its_hide_zero_taxes: bool,
    #[field(boolean, default = false, string = "Enable Custom Receipt Name")]
    pub its_enable_custom_receipt_name: bool,
    #[field(char, string = "Custom Receipt Name")]
    pub its_custom_receipt_name: Option<Arc<str>>,
    #[field(boolean, default = false, string = "Hide Receipt Subtotal")]
    pub its_hide_receipt_subtotal: bool,
    #[field(boolean, default = false, string = "Hide Receipt QR Code")]
    pub its_hide_receipt_qr_code: bool,
    #[field(
        selection,
        selection = [("production", "Production"), ("development", "Development / Testing")],
        default = "production",
        string = "Environment Mode"
    )]
    pub its_env_mode: Option<Arc<str>>,
    #[field(char, size = 32, string = "Dev WA Redirect Phone")]
    pub its_dev_wa_phone: Option<Arc<str>>,
    #[field(text, string = "Receipt Header")]
    pub receipt_header: Option<Arc<str>>,
    #[field(text, string = "Receipt Footer")]
    pub receipt_footer: Option<Arc<str>>,
}
