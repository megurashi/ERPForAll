// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #4 (`its_custom_bank_import`): bank statement CSV line parser and import batch model.

use erp_sdk::prelude::*;

#[derive(Debug, Clone, PartialEq)]
pub struct BankCsvLine {
    pub date: String,
    pub description: String,
    pub amount: Decimal,
}

/// Parse simple bank CSV lines (`date,description,amount`), skipping empty lines and header.
pub fn parse_bank_csv_lines(csv: &str) -> Result<Vec<BankCsvLine>, String> {
    let mut out = Vec::new();
    for (idx, raw) in csv.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() || (idx == 0 && line.to_ascii_lowercase().starts_with("date,")) {
            continue;
        }
        let mut parts = line.splitn(3, ',');
        let date = parts.next().unwrap_or("").trim().to_string();
        let description = parts.next().unwrap_or("").trim().to_string();
        let amount_raw = parts.next().unwrap_or("").trim().replace([' ', '"'], "");
        let amount: Decimal = amount_raw
            .parse()
            .map_err(|_| format!("Invalid amount on line {}: '{amount_raw}'", idx + 1))?;
        out.push(BankCsvLine {
            date,
            description,
            amount,
        });
    }
    Ok(out)
}

#[model(
    name = "sultan.bank.import.batch",
    description = "Bank Statement Import Batch",
    rec_name = "filename",
    order = "id DESC",
    company_access = direct(field = "company_id", branch = "exact", empty = "deny")
)]
pub struct SultanBankImportBatch {
    #[field(char, required = true, string = "Filename")]
    pub filename: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "account.journal",
        ondelete = "restrict",
        string = "Journal"
    )]
    pub journal_id: Option<RecId>,
    #[field(integer, default = 0, string = "Line Count")]
    pub line_count: i32,
    #[field(
        selection,
        selection = [("draft", "Draft"), ("imported", "Imported"), ("failed", "Failed")],
        default = "draft",
        string = "State"
    )]
    pub state: Option<Arc<str>>,
    #[field(
        many2one,
        comodel = "res.company",
        required = true,
        ondelete = "restrict"
    )]
    pub company_id: Option<RecId>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_csv_with_header() {
        let data = "date,description,amount\n2026-12-01,Transfer Masuk,150000.50\n2026-12-02,Biaya Admin,-2500\n";
        let rows = parse_bank_csv_lines(data).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].amount, "150000.50".parse().unwrap());
        assert_eq!(rows[1].amount, "-2500".parse().unwrap());
    }

    #[test]
    fn rejects_invalid_amount() {
        assert!(parse_bank_csv_lines("2026-12-01,Test,abc").is_err());
    }
}
