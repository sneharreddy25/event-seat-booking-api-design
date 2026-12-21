# Azure deployment (proposal)

> **Status: proposal only.** Nothing has been deployed to or tested on Azure. Every result in
> [REPORT.md](../REPORT.md) comes from a single Linux container running PostgreSQL and Redis
> locally. This repository has no Azure deployment files yet: no Dockerfile, no Bicep or
> Terraform templates, and no CI/CD workflow.

The tested design maps directly onto managed Azure services. PostgreSQL stays the single place
where seats are decided, so adding API replicas never affects correctness.

## Architecture

```mermaid
flowchart TB
    users["Ticket buyers"]
    fd["Azure Front Door + WAF<br/>TLS, global entry, attack filtering"]
    apim["Azure API Management<br/>validates user token, rate limits,<br/>waiting room for bursts"]
    aca["Azure Container Apps: booking API<br/>2+ replicas across zones, stateless"]
    pg[("Azure Database for PostgreSQL<br/>Flexible Server, zone-redundant HA<br/>system of record")]

    entra["Microsoft Entra ID<br/>signs in users, issues tokens"]
    kv["Azure Key Vault<br/>DB credentials via managed identity"]
    mon["Azure Monitor / Application Insights<br/>logs, metrics, alerts"]
    redis[("Azure Cache for Redis<br/>optional fast store, persistence on")]

    users --> fd --> apim --> aca --> pg
    entra -->|tokens| apim
    aca -->|secrets| kv
    aca -.->|telemetry| mon
    pg -.->|telemetry| mon
    aca -.->|optional| redis

    classDef rec fill:#e3efff,stroke:#2563eb,stroke-width:2px
    class pg rec
```

## Services and their roles

| Layer | Azure service | Role in this system | Why it is needed |
|---|---|---|---|
| Edge | Azure Front Door + WAF | TLS termination, global entry point, web attack filtering | The tested API runs plain HTTP with no attack filtering |
| Gateway | Azure API Management | Validates the user's token, applies rate limits, queues launch bursts | Today `user_id` is taken from the request body and nothing limits request rates |
| Identity | Microsoft Entra ID | Signs users in and issues tokens | Makes every hold and booking belong to a verified person |
| Compute | Azure Container Apps | Runs the FastAPI service, 2+ replicas across availability zones | The API is stateless, so replicas scale without affecting correctness (tested with 4 processes) |
| Data | Azure Database for PostgreSQL – Flexible Server | System of record for seats, holds and bookings; row locks and the database clock decide every seat | The recommended store in [REPORT.md](../REPORT.md) §7; zone-redundant HA covers a database outage |
| Data (optional) | Azure Cache for Redis | Alternative fast store | Correct in tests, but only with persistence on, so a crash cannot lose bookings |
| Secrets | Azure Key Vault + managed identity | Holds the database credentials; the app gets them without a stored password | Replaces the local default password used in `scripts/run_all.sh` |
| Operations | Azure Monitor / Application Insights | Logs, metrics, alerts, and a scheduled invariant check | Detects error spikes, 409 surges and any data inconsistency in production |
| Validation | Azure Load Testing | Reruns the 500-user scenarios against the deployed system | Current timings come from one 4-core container, not a capacity plan |

## How the tested guarantees carry over

| Guarantee proven in tests | What keeps it true on Azure |
|---|---|
| No seat held or booked twice | All replicas share one PostgreSQL server; the row lock and guarded `UPDATE` run inside it |
| A hold lasts exactly 2 minutes | Time comes from the database clock (`clock_timestamp()`), so replica clock drift cannot expire a hold early |
| Retries and double-clicks are safe | Idempotent confirm, and `bookings.seat_id` as a primary key |
| Works with many app processes | The app keeps no seat state; tested with 4 server processes |

## Security, identity and personal data

| Area | Today in this repository | On Azure |
|---|---|---|
| Authentication | None: `user_id` comes from the request body | Entra ID token, validated in API Management; the API reads the user from the token |
| Abuse protection | None | API Management rate limits, a per-user hold limit, a waiting room for launches |
| Admin endpoint | `/admin/holds` is open | Restricted to operators by Entra ID role |
| Secrets | Local default database password | Key Vault and managed identity; no password in code or configuration |
| Transport | Plain HTTP in tests | TLS end to end |
| Personal data | Only an opaque user ID is stored; hold history is kept indefinitely | Encryption at rest (on by default), a retention period, deletion on request, user IDs masked in logs |

## What is needed to make this real

- [ ] `Dockerfile` for the API
- [ ] Bicep templates for Container Apps, PostgreSQL Flexible Server, Key Vault and Application Insights
- [ ] GitHub Actions workflow: run the tests on every push, then deploy
- [ ] Read the user from the Entra ID token instead of the request body
- [ ] Rate limits and a per-user hold limit in API Management
- [ ] Database credentials from Key Vault through managed identity
- [ ] A retention period for hold history
- [ ] Rerun the 500-user scenarios with Azure Load Testing and compare with [REPORT.md](../REPORT.md)
- [ ] An Azure subscription and a person approved to deploy to it

## Open decisions

- Should a user be allowed to hold more than one seat at a time?
- How long must hold history be kept for audit before it is deleted?
- Is a waiting room needed at launch, or are rate limits enough?
- Is Redis needed at all, or is PostgreSQL alone fast enough at the expected scale?

Related: [architecture and flow diagrams](architecture.md) · [test report](../REPORT.md)
