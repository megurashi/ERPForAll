// SPDX-License-Identifier: MIT OR Apache-2.0
//! Sultan ERP Extensions: ports the remaining 9 its-odoo custom modules.

erp_sdk::addon!(
    name = "sultan_extensions",
    depends = [
        "base",
        "point_of_sale",
        "sale",
        "purchase",
        "stock",
        "account",
        "mail"
    ]
);

pub mod bank_import;
pub mod coa_gl_restriction;
pub mod global_discount;
pub mod hide_menu;
pub mod intercompany_transfer;
pub mod inventory_opname;
pub mod pos_settings;
pub mod smtp_router;
pub mod whatsapp;
