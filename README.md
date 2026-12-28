# Insider tracker

Daily (weekdays 07:00 New York) scan of:
- SEC Form 4 open-market buys (code P) of $250,000+
- House periodic transaction reports, purchases of $250,000+ (bottom of range)
- 13F new/added positions for Berkshire, Citadel and Duquesne
- Clusters: 3+ insiders buying the same stock within 30 days, any size

Web app: GitHub Pages (add to home screen). Alerts: ntfy.

Secrets: `EDGAR_IDENTITY` (SEC contact), `NTFY_TOPIC`.
State (database, caches) lives on the `state` branch.
