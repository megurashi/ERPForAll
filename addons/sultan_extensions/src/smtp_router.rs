// SPDX-License-Identifier: MIT OR Apache-2.0
//! Module #10 (`its_custom_smtp_router`): dynamic SMTP sender routing & priority failover.

use erp_sdk::prelude::*;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SmtpRouteCandidate {
    pub sender_domain: String,
    pub host: String,
    pub priority: i32,
    pub active: bool,
}

/// Select matching active SMTP routes for `sender_email`, ordered by priority ascending (failover).
pub fn select_smtp_routes<'a>(
    sender_email: &str,
    routes: &'a [SmtpRouteCandidate],
) -> Vec<&'a SmtpRouteCandidate> {
    let domain = sender_email
        .rsplit('@')
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    let mut matched: Vec<&SmtpRouteCandidate> = routes
        .iter()
        .filter(|r| {
            r.active && (r.sender_domain.eq_ignore_ascii_case(&domain) || r.sender_domain == "*")
        })
        .collect();
    matched.sort_by_key(|r| (r.sender_domain == "*", r.priority));
    matched
}

#[model(
    name = "sultan.smtp.route",
    description = "Dynamic SMTP Route",
    rec_name = "sender_domain",
    order = "priority, id"
)]
pub struct SultanSmtpRoute {
    #[field(char, required = true, string = "Sender Domain")]
    pub sender_domain: Option<Arc<str>>,
    #[field(char, required = true, string = "SMTP Host")]
    pub smtp_host: Option<Arc<str>>,
    #[field(integer, default = 587, string = "SMTP Port")]
    pub smtp_port: i32,
    #[field(integer, default = 10, string = "Priority")]
    pub priority: i32,
    #[field(boolean, default = true, string = "Active")]
    pub active: bool,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selects_exact_domain_before_wildcard_by_priority() {
        let routes = vec![
            SmtpRouteCandidate {
                sender_domain: "*".into(),
                host: "fallback.example.com".into(),
                priority: 1,
                active: true,
            },
            SmtpRouteCandidate {
                sender_domain: "example.com".into(),
                host: "secondary.example.com".into(),
                priority: 20,
                active: true,
            },
            SmtpRouteCandidate {
                sender_domain: "example.com".into(),
                host: "primary.example.com".into(),
                priority: 10,
                active: true,
            },
            SmtpRouteCandidate {
                sender_domain: "example.com".into(),
                host: "disabled.example.com".into(),
                priority: 1,
                active: false,
            },
        ];
        let picked: Vec<&str> = select_smtp_routes("cashier@example.com", &routes)
            .into_iter()
            .map(|r| r.host.as_str())
            .collect();
        assert_eq!(
            picked,
            vec![
                "primary.example.com",
                "secondary.example.com",
                "fallback.example.com"
            ]
        );
    }
}
