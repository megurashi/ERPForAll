// SPDX-License-Identifier: MIT OR Apache-2.0
//! Customer wallet balance, PIN verification, and transaction ledger for POS.

erp_sdk::addon!(
    name = "sultan_pos_wallet",
    depends = ["base", "product", "point_of_sale"]
);

#[allow(clippy::too_many_arguments)]
pub mod wallet;
