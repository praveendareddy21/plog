# Commerce Command Center: Implementation Document

| | |
|---|---|
| Status | Draft for engineering review |
| Date | 27 December 2026 |
| Audience | Engineering lead, backend, frontend and platform engineers, security reviewer |
| Baseline | Angular 22, Node.js 24 LTS, PostgreSQL, AWS, Shopify Admin GraphQL API `2026-10` |

## Contents

1. [Summary and decisions needed](#1-summary-and-decisions-needed)
2. [Scope](#2-scope)
3. [Platform constraints that shape the design](#3-platform-constraints-that-shape-the-design)
4. [Architecture](#4-architecture)
5. [Authentication](#5-authentication)
6. [Authorization](#6-authorization)
7. [Angular application](#7-angular-application)
8. [Data model](#8-data-model)
9. [Webhook ingestion and sync](#9-webhook-ingestion-and-sync)
10. [Shopify API gateway and commands](#10-shopify-api-gateway-and-commands)
11. [Merchandising rules, bundles and upsells](#11-merchandising-rules-bundles-and-upsells)
12. [Vendor integrations](#12-vendor-integrations)
13. [Internal API](#13-internal-api)
14. [Infrastructure and delivery](#14-infrastructure-and-delivery)
15. [Security and privacy](#15-security-and-privacy)
16. [Observability and operations](#16-observability-and-operations)
17. [Testing](#17-testing)
18. [Delivery plan](#18-delivery-plan)
19. [Risks](#19-risks)
20. [Confirm before building](#20-confirm-before-building)
21. [Sources](#21-sources)

---

## 1. Summary and decisions needed

We will build one Angular application, served from our own AWS account, in which the team runs orders, customers, merchandising, email, loyalty and support across every store. It opens in two places: inside Shopify Admin (embedded, limited to the store being viewed) and on our own SSO domain (all stores the user is granted).

Shopify remains the system of record for commerce. Vendors keep running email, loyalty and helpdesk. We own the layer between them: identity, permissions, rules, workflows, audit history and a queryable copy of the data.

**The approach in five points**

- **One Angular build, two hosts.** The embedded and SSO hosts differ only in how they authenticate and which stores they can show.
- **A modular monolith in NestJS**, deployed as an API service and a worker service from one codebase. The team does not need microservices to integrate three vendors.
- **Reads come from our PostgreSQL copy; writes go to the owning system.** Webhooks keep the copy fresh and scheduled reconciliation repairs it.
- **Every write is a recorded command** with an actor, permission check, idempotency key and audit entry.
- **Merchandising rules compile to configuration** read by a small, fixed set of Shopify Functions. Changing a rule does not require a deployment.

**Two parts cannot be Angular.** Checkout and customer account extensions run in Shopify's sandbox using Preact and Polaris web components. Shopify Functions compile to WebAssembly; we will write them in Rust. Angular covers the whole operator interface and none of the buyer-facing surfaces.

**Decisions needed before Phase 1**

| # | Decision | Recommendation | Why it matters |
|---|---|---|---|
| D1 | Are all stores on Shopify Plus, in one Shopify organization? | Confirm first; the design assumes yes | A custom app cannot ship Functions to a non-Plus store, or span organizations. See [3.1](#31-plan-and-distribution) |
| D2 | Which ESP, loyalty and helpdesk vendors? | Klaviyo, Smile.io and Gorgias are used as reference examples; keep existing vendors if they pass the [12.4](#124-vendor-selection-checklist) checklist | Sets adapter effort and the feasible actions |
| D3 | Which corporate identity provider? | Any OIDC provider with groups and MFA | Drives SSO, role mapping and offboarding |
| D4 | Is a post-purchase (after payment, before confirmation) offer required at launch? | No; launch with pre-purchase and thank-you offers | Post-purchase extensions are in beta and need Shopify's approval |
| D5 | Which region holds the data? | One region, chosen with legal counsel | Hard to change later |

---

## 2. Scope

### 2.1 Users

| Role | Main jobs | Default scope |
|---|---|---|
| Owner / admin | Users, stores, integrations, approvals | All stores |
| Operations manager | Orders, inventory, exceptions, refunds | Assigned stores |
| Merchandiser | Bundles, upsells, discount rules | Assigned stores |
| Support agent | Customer timeline, tickets, small refunds, loyalty adjustments | Assigned stores |
| Marketer | Segments, consent status, campaign results | Assigned stores |
| Analyst | Read-only reporting, no personal data | Assigned stores |

### 2.2 In scope

| Module | Capabilities |
|---|---|
| Overview | Cross-store sales, exceptions queue, sync health |
| Orders | Search, detail, tags, notes, cancel, refund with approval limits |
| Customers | Single timeline of orders, tickets, points and email engagement |
| Catalog and inventory | Cross-store lookup, low-stock view, inventory adjustment |
| Merchandising | Bundles, discounts, upsell offers; draft, simulate, approve, publish, roll back |
| Engagement | ESP profile and consent, campaign results, loyalty balance and adjustment |
| Support | Ticket list, thread, reply, commerce context beside the ticket |
| Admin | Users, roles, store grants, integrations, audit log, failed-job replay |

### 2.3 Out of scope

- Replacing Shopify checkout, payments, tax, or inventory logic
- Building an email sender, points ledger or ticketing engine
- Selling the product to other companies. The design serves **one operating company with many stores**. Serving several companies would need a tenant boundary above the store.
- A data warehouse. Data can be exported to one; the operational database is not one.

### 2.4 Success measures

| Measure | Target |
|---|---|
| Webhook received to visible in the UI | p95 under 30 s, p99 under 5 min |
| Read API latency, cached or local data | p95 under 400 ms |
| Command accepted by the API | p95 under 500 ms (execution is asynchronous) |
| Command center monthly availability | 99.9% |
| Copy drift found by nightly reconciliation | Under 0.1% of records changed that day |
| Checkout failures caused by our extensions | Zero; checkout never depends on our servers |

Targets are starting proposals; validate them against a baseline in Phase 1.

---

## 3. Platform constraints that shape the design

Facts here were checked in December 2026 through search results over Shopify's documentation. The pages themselves could not be opened from the authoring environment, so [section 20](#20-confirm-before-building) lists what to re-read at the source. Reference numbers point to [section 21](#21-sources).

### 3.1 Plan and distribution

| Constraint | Consequence |
|---|---|
| Custom apps containing Functions run only on Plus stores; public App Store apps with Functions run on any plan [1] | If any store is not on Plus, its bundles and discounts must use native Shopify features or an App Store app |
| A custom-distribution app installs on one store, or on several stores in the same Plus organization [2] | Stores in a second organization need a second app registration. The schema supports this from day one |
| The distribution method cannot be changed after selection [2] | Resolve D1 before creating the production app |
| Checkout extensions in the information, shipping and payment steps are Plus-only; thank-you and order status pages are open to other plans [3] | Non-Plus stores can show offers only after purchase |

**Capability by store plan**

| Capability | Plus | Non-Plus |
|---|---|---|
| Command center UI, orders, customers, vendor integrations | Yes | Yes |
| Native Shopify discounts managed from our UI | Yes | Yes |
| Our discount Function and cart transform | Yes | No, with a custom app |
| Offers inside checkout | Yes | No |
| Offers on thank-you and order status pages | Yes | Yes |

The UI reads each store's plan and hides unavailable actions, with an explanation. The API enforces the same check.

### 3.2 Access tokens

- Custom apps created **on or after 1 December 2026** must use expiring offline tokens [4]. Our app falls under this rule.
- An expiring offline token lasts 1 hour and its refresh token 90 days. Each refresh returns a new pair, which must be saved atomically [5].
- For stores in the organization that owns the app, the client credentials grant issues 24-hour tokens from a server with no refresh token to manage [6].

### 3.3 API behaviour

| Constraint | Design response |
|---|---|
| GraphQL limits are per app and store: 100 points/s Standard, 200 Advanced, 1,000 Plus. One query may cost at most 1,000 points [7] | Per-store rate governor that reads the live `throttleStatus` |
| From `2026-01`, five bulk queries can run at once per app and store [8] | Backfill with bulk operations |
| From `2026-04`, refund and inventory mutations require the `@idempotent` directive [9] | The command ID is the idempotency key |
| From `2026-10`, filtering by a metafield not set up for filtering returns an error [10] | Define filterable metafields explicitly |
| `OrderDisplayFulfillmentStatus` can return `FULFILLMENT_NOT_REQUIRED` from `2026-10` [10] | Unknown enum values must render, not crash |
| Orders older than 60 days need `read_all_orders` [11] | Request it before backfill |
| Webhook delivery and ordering are not guaranteed [12] | Version guards and reconciliation |

### 3.4 Functions and extensions

| Limit | Value |
|---|---|
| Discount Functions active per store | 25, running concurrently and unaware of each other [13] |
| Cart transform Functions | One per app per store [14] |
| Instructions per run | 11 million, for carts up to 200 lines [15] |
| Function input | 128 kB; input query cost at most 30 [15] |
| Metafield value readable by a Function | 10,000 bytes; larger values are not returned [15] |
| Network calls from a Function | Restricted to approved custom apps on Enterprise stores [15]. We assume none |
| Cart transform with a selling plan | `lineExpand`, `linesMerge` and `lineUpdate` are rejected [14] |
| Fixed bundle | 30 components, three options [16] |
| Extension bundle | 64 kB, enforced at deployment; 128 kB for full-page customer account extensions [17] |

---

## 4. Architecture

```mermaid
flowchart TB
  subgraph Clients
    ADM["Shopify Admin iframe"]
    SSO["Browser on SSO domain"]
    BUY["Buyer: checkout and account pages"]
  end

  subgraph Shopify
    GQL["Admin GraphQL API"]
    WH["Webhooks"]
    FN["Functions (Rust to Wasm)"]
    EXT["UI extensions (Preact)"]
    MF["App metafields"]
  end

  subgraph AWS["Our AWS account"]
    EDGE["CloudFront and WAF"]
    API["API service (NestJS)"]
    EB["EventBridge"]
    Q["SQS queues and DLQs"]
    WRK["Worker service (NestJS)"]
    PG[("PostgreSQL")]
    RD[("Redis")]
  end

  subgraph Vendors
    ESP["ESP"]
    LOY["Loyalty"]
    HD["Helpdesk"]
  end

  ADM --> EDGE
  SSO --> EDGE
  EDGE --> API
  API --> PG
  API --> RD
  WH --> EB --> Q
  Vendors -- "vendor webhooks" --> EDGE
  API -- "verified webhooks" --> Q
  PG -- "outbox relay" --> Q
  Q --> WRK
  WRK --> PG
  WRK --> RD
  WRK --> GQL
  WRK --> Vendors
  GQL --> MF
  MF --> FN
  MF --> EXT
  BUY --> EXT
  BUY --> FN
```

The buyer path at the bottom never touches our servers. If our AWS account is down, checkout, discounts and bundles continue with the last published configuration.

### 4.1 Technology choices

| Layer | Choice | Reason |
|---|---|---|
| Operator UI | Angular 22, standalone components, signals, zoneless | Requested framework; current major |
| UI toolkit | Angular CDK with our own component library | Same UI in both hosts. App Bridge supplies admin navigation and toasts when embedded |
| Backend | NestJS on Node.js 24 LTS | TypeScript shared with Angular; similar module and DI model |
| Database | PostgreSQL on RDS, Multi-AZ | Relational reporting, JSONB, row-level security |
| Queue | SQS standard queues with dead-letter queues | Managed, durable, simple replay |
| Shopify event intake | EventBridge | No public endpoint, HMAC or five-second response limit to manage |
| Cache and rate state | Redis (ElastiCache) | Shared rate limits and short-lived cache; nothing unique is stored there |
| Functions | Rust | Efficient against the instruction limit |
| Extensions | Preact and Polaris web components | Required by the current extension platform |
| Monorepo | Nx | Angular and Node in one graph, enforced module boundaries |
| Infrastructure | Terraform, ECS Fargate | Own cloud without operating Kubernetes |

**Version compatibility.** On the npm registry on 27 December 2026, `@angular/compiler-cli` 22.3.4 requires TypeScript `>=6.0 <6.1`, while the latest TypeScript is 7.1. Pin TypeScript 6.0. Angular 22 supports Node `^24.15.0`; use that as the minimum.

**AWS is an assumption.** On Google Cloud, use Cloud Run, Cloud SQL and Pub/Sub; Shopify delivers to Pub/Sub directly. On Azure, there is no direct Shopify event bus, so receive webhooks over HTTPS.

### 4.2 Source of truth

Each piece of data has one owner. Our copy is for reading; changes go to the owner first.

| Data | Owner | Our copy |
|---|---|---|
| Orders, products, inventory, customers | Shopify | Mirrored |
| Email and SMS consent | Shopify | Mirrored; ESP synchronized from it |
| Email engagement, campaigns | ESP | Summary, refreshed on demand |
| Points balance and ledger | Loyalty engine | Cached with a visible timestamp |
| Tickets and messages | Helpdesk | Metadata only; message bodies fetched live |
| Rules, offers, approvals | **Command center** | Primary |
| Users, roles, audit log | **Command center** | Primary |

If the current ESP is the working consent record today, agree on the migration before enabling synchronization. Two-way consent sync risks emailing someone who has opted out; when sources conflict, the opt-out wins.

### 4.3 Repository layout

Use a dedicated repository.

```text
command-center/
├── apps/
│   ├── web/                 # Angular: both hosts
│   ├── api/                 # NestJS HTTP entry point
│   ├── worker/              # NestJS queue consumers and schedules
│   └── shopify/             # Shopify CLI project
│       ├── shopify.app.toml
│       └── extensions/
│           ├── discount-engine/      # Rust Function
│           ├── bundle-transform/     # Rust Function
│           ├── checkout-offer/       # Preact
│           ├── thank-you-offer/      # Preact
│           └── account-loyalty/      # Preact
├── libs/
│   ├── contracts/           # API types and validation schemas
│   ├── domain/              # orders, customers, merchandising, identity
│   ├── integrations/        # ports and vendor adapters
│   ├── shopify-gateway/     # tokens, GraphQL client, rate governor
│   ├── persistence/         # migrations, repositories
│   └── web/                 # UI kit, data-access, feature libraries
├── infra/                   # Terraform modules and environments
└── tests/                   # end-to-end, load, contract
```

Nx boundary rules: `domain` must not import an adapter; web features must not import each other; only `shopify-gateway` may call Shopify.

---

## 5. Authentication

There are three separate questions, each with its own mechanism:

| Question | Mechanism |
|---|---|
| Who is using the app inside Shopify Admin? | App Bridge ID token (formerly "session token") |
| Who is using the app on our domain? | OIDC with our identity provider, then a server session |
| How does our server call Shopify? | A store-level access token, never sent to the browser |

### 5.1 Two hosts

| | `cc.example.com` (SSO) | `embed.cc.example.com` (embedded) |
|---|---|---|
| Credential | `HttpOnly; Secure; SameSite=Lax` session cookie | `Authorization: Bearer <ID token>` |
| Store scope | All granted stores | Only the store in the token |
| `frame-ancestors` | `'none'` | That store's domain and `https://admin.shopify.com` |
| CSRF protection | Origin check and custom header | Not needed; no ambient credential |

Separate hosts prevent mixing the two rules: the embedded host ignores cookies, and the SSO host rejects ID tokens. Third-party cookies are not dependable inside an iframe.

Restricting embedded sessions to one store is deliberate. Someone looking at Store A in Shopify Admin should not reach Store B because a link was changed.

### 5.2 Embedded sign-in

```mermaid
sequenceDiagram
  participant U as Staff member
  participant A as Shopify Admin
  participant W as Angular (embedded)
  participant B as API service
  participant D as PostgreSQL
  U->>A: Open app
  A->>B: GET / with shop and host
  B->>D: Is this shop registered?
  B-->>W: HTML with per-shop frame-ancestors
  W->>W: shopify.idToken()
  W->>B: GET /v1/me with bearer token
  B->>B: Verify signature, audience, expiry, issuer
  B->>D: Find user linked to (shop, sub)
  alt Linked and active
    B-->>W: Permissions for this store
  else Not linked
    B-->>W: 403 identity_not_linked
    W->>U: Show "Link your account"
  end
```

Requirements:

- ID tokens live for one minute [18]. Fetch one per request; never store it.
- Verify on every request. A valid signature proves a Shopify staff identity, **not** permission in our app.
- On an invalid token, return `401` with `X-Shopify-Retry-Invalid-Session-Request: 1`, so App Bridge can retry with a new token [18].
- Do not log query strings on the HTML route; they can contain a token.

```ts
import { jwtVerify } from 'jose';

const SHOP = /^[a-z0-9][a-z0-9-]*\.myshopify\.com$/;

export async function verifyShopifyIdToken(token: string, app: AppRegistration) {
  const { payload } = await jwtVerify(
    token,
    new TextEncoder().encode(app.clientSecret),
    { algorithms: ['HS256'], audience: app.clientId, clockTolerance: 5 },
  );
  if (!payload.exp || !payload.sub) throw new UnauthorizedException('missing_claim');

  const dest = new URL(String(payload['dest']));
  const iss = new URL(String(payload.iss));
  if (dest.protocol !== 'https:' || !SHOP.test(dest.hostname)) {
    throw new UnauthorizedException('invalid_shop');
  }
  if (iss.hostname !== dest.hostname) throw new UnauthorizedException('issuer_mismatch');

  return { shop: dest.hostname, shopifyUserId: payload.sub };
}
```

With several app registrations, choose the candidate by reading the unverified `aud`, look it up in our own table, then verify with that registration's secret.

### 5.3 Linking a Shopify user to an employee

1. The embedded page opens a top-level window on the SSO domain with a single-use, five-minute link code bound to `(shop, sub)`.
2. The user signs in through SSO and sees the store and Shopify account being linked.
3. After confirmation, we save `(shop, sub) → app_user` and write an audit entry.

Do not link by matching email addresses. They change, can be shared, and are not in the ID token. Offboarding works in one place: disabling the employee blocks both hosts.

### 5.4 SSO sign-in

Authorization code flow with PKCE, handled by the API service. The browser receives only an opaque session cookie. Sessions idle out after 30 minutes and end after 12 hours. MFA is enforced by the identity provider. Sensitive actions require a sign-in within the last 15 minutes. SCIM or a scheduled group sync disables departed employees.

### 5.5 Server access to Shopify

| Store situation | Method |
|---|---|
| Store in the organization that owns the app (**default**) | Client credentials grant; 24-hour token, renewed on demand |
| Anything else | Authorization code or token exchange with `expiring=1`; refresh token rotation |

Both sit behind one `TokenProvider`:

- Encrypt tokens with a KMS data key. Decrypt only in `shopify-gateway`.
- Allow one renewal per store at a time using a PostgreSQL row lock.
- Save the new access and refresh tokens in one transaction, before first use.
- If renewal is rejected, mark the store `REAUTH_REQUIRED`, pause its jobs and alert. Do not retry in a loop.
- Alert when a refresh token is within 14 days of expiry.

Phase 0 must prove the client credentials grant against two real stores. Shopify's distribution guide describes an authorization code flow for each installed store, while its authentication guide recommends client credentials within an organization.

**Actions appear in Shopify as the app, not the employee.** Our audit log is the only record of which person acted, so it must be complete.

### 5.6 Access scopes

Request a scope when the feature using it ships.

| Phase | Scopes |
|---|---|
| 1–2 | `read_orders`, `read_all_orders`, `read_products`, `read_inventory`, `read_locations`, `read_customers` |
| 3 | `write_orders`, `write_inventory`, `write_customers` |
| 5 | `write_products`, `write_discounts`, `write_cart_transforms` |

---

## 6. Authorization

Access is granted as **role + store scope**, and denied by default. A person can be a merchandiser on one store and an analyst on another.

| Permission | Admin | Ops | Merch | Support | Marketing | Analyst |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| `orders.read` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `customers.read` (names masked) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `catalog.read` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `rules.read` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `tickets.read` | ✓ | ✓ | – | ✓ | – | – |
| `orders.refund` | ✓ | to limit | – | to limit | – | – |
| `orders.cancel` | ✓ | ✓ | – | – | – | – |
| `customers.pii.read` | ✓ | ✓ | – | ✓ | ✓ | – |
| `inventory.adjust` | ✓ | ✓ | – | – | – | – |
| `rules.edit` | ✓ | – | ✓ | – | – | – |
| `rules.approve` | ✓ | ✓ | – | – | – | – |
| `loyalty.adjust` | ✓ | – | – | to limit | to limit | – |
| `tickets.reply` | ✓ | ✓ | – | ✓ | – | – |
| `integrations.manage` | ✓ | – | – | – | – | – |
| `users.manage` | ✓ | – | – | – | – | – |
| `audit.read` | ✓ | – | – | – | – | – |

**Enforcement, in order**

1. **API guard.** Every route declares a permission; a route without one fails at startup.
2. **Service policy.** Checks amounts, resource state and approval rules.
3. **Response mapping.** Removes personal fields without `customers.pii.read`. Search by email requires the same permission.
4. **PostgreSQL row-level security.** Limits rows to the request's stores, even if a query forgets the filter.
5. **Angular guards.** Hide what the user cannot do. This is usability, not security.

**Limits and approval.** Limits are set per role and store currency, for example 100 per refund and 500 per day for support. A request above the limit becomes an approval item. Requesters cannot approve their own requests, including admins. The daily total is calculated under a lock so parallel requests cannot exceed it.

**Cache.** Effective permissions can be cached for at most 60 seconds and are cleared on grant changes. Refunds, approvals and user changes always read the database.

---

## 7. Angular application

### 7.1 Structure

| Library | Contents |
|---|---|
| `web/shell` | Layout, navigation, store switcher, command palette |
| `web/host` | `HostContext` with embedded and SSO implementations |
| `web/data-access` | Typed API clients and interceptors |
| `web/ui` | Tables, filters, money, dates, states, forms |
| `web/feature-*` | One lazy-loaded library per module |

Rules: standalone components, `OnPush`, signals for local state, RxJS for streams and cancellation. Filters and pagination live in the URL so views can be shared. There is no global store until a concrete need appears.

### 7.2 Host context

The rest of the application depends on this interface and never checks whether it is in an iframe.

```ts
export abstract class HostContext {
  abstract readonly mode: 'embedded' | 'sso';
  /** The only accessible store when embedded; null on the SSO domain. */
  abstract readonly lockedStoreDomain: string | null;
  abstract authHeaders(): Promise<Record<string, string>>;
  abstract toast(message: string, tone?: 'info' | 'error'): void;
  abstract onUnauthenticated(): void;
}
```

```ts
export const hostAuthInterceptor: HttpInterceptorFn = (req, next) => {
  // Relative API paths only: never send a credential to another origin.
  if (!req.url.startsWith('/v1/')) return next(req);

  const host = inject(HostContext);
  return from(host.authHeaders()).pipe(
    switchMap((setHeaders) => next(req.clone({ setHeaders }))),
    catchError((error: unknown) => {
      if (error instanceof HttpErrorResponse && error.status === 401) {
        host.onUnauthenticated();
      }
      return throwError(() => error);
    }),
  );
};
```

The embedded implementation returns `{ Authorization: 'Bearer ' + await shopify.idToken() }`. The SSO implementation returns `{ 'X-CC-Request': '1' }`, which the API checks together with `Origin`.

### 7.3 HTML shell

The API service returns `index.html`; hashed JavaScript and CSS come from CloudFront. A static HTML file is unsuitable because `frame-ancestors` must name the current shop.

```html
<head>
  <meta charset="utf-8">
  <meta name="cc-mode" content="embedded">
  <meta name="shopify-api-key" content="{{clientId}}">
  <!-- Embedded host only. First script; no async or defer. -->
  <script src="https://cdn.shopify.com/shopifycloud/app-bridge.js"></script>
  <base href="/">
</head>
```

- Validate `shop` against registered stores before placing it in a header. For an unknown shop, send `frame-ancestors 'none'`.
- Send `Cache-Control: no-store` for HTML and one-year immutable caching for hashed assets.
- Keep the previous two releases' assets so open tabs do not break during a deployment.
- Preserve `shop` and `host` when a full page load occurs inside the iframe.

### 7.4 Routes

| Route | Permission |
|---|---|
| `/overview` | `orders.read` |
| `/orders`, `/orders/:storeId/:id` | `orders.read` |
| `/customers`, `/customers/:storeId/:id` | `customers.read` |
| `/catalog`, `/inventory` | `catalog.read` |
| `/merchandising/rules`, `/merchandising/rules/:id/versions/:v` | `rules.read` |
| `/support` | `tickets.read` |
| `/approvals` | any `*.approve` |
| `/admin/users`, `/admin/integrations`, `/admin/audit`, `/admin/jobs` | matching admin permission |

### 7.5 Interface behaviour

- **Always show the store.** Every cross-store row has a store label. Destructive dialogs repeat the store, order number and amount.
- **Never add different currencies together silently.** Show totals per currency, or a converted total with its rate date.
- **Show data age.** Each vendor panel shows when it was refreshed.
- **Fail by panel.** A helpdesk outage must not blank the customer page.
- **Do not show success early.** Refunds and publishing show `Queued`, `Running`, then the final state. Optimistic updates are limited to tags and notes.
- **Updates.** Poll a `changes?since=` endpoint every 15 seconds while the tab is visible. Add streaming only if this proves insufficient.
- **Large tables.** Cursor pagination on the server and CDK virtual scrolling.
- **Accessibility.** WCAG 2.2 AA, full keyboard operation, focus restored after dialogs.
- **Performance budget.** 250 kB compressed initial JavaScript, enforced in CI.

---

## 8. Data model

```mermaid
erDiagram
  APP_REGISTRATION ||--o{ STORE : installs
  STORE ||--|| STORE_CREDENTIAL : has
  STORE ||--o{ ORDER_MIRROR : contains
  STORE ||--o{ CUSTOMER_MIRROR : contains
  STORE ||--o{ WEBHOOK_DELIVERY : receives
  CUSTOMER_MIRROR ||--o{ CUSTOMER_LINK : maps_to_vendor
  APP_USER ||--o{ SHOPIFY_IDENTITY : links
  APP_USER ||--o{ ROLE_GRANT : receives
  STORE ||--o{ ROLE_GRANT : scopes
  RULE ||--o{ RULE_VERSION : has
  RULE_VERSION ||--o{ RULE_PUBLICATION : deployed_as
  STORE ||--o{ RULE_PUBLICATION : targets
  APP_USER ||--o{ COMMAND : issues
  COMMAND ||--o{ OUTBOX : emits
```

### 8.1 Core schema

This is the starting migration, abbreviated to the tables whose shape affects correctness.

```sql
CREATE TABLE app_registration (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  client_id    text NOT NULL UNIQUE,
  secret_arn   text NOT NULL,
  org_label    text NOT NULL
);

CREATE TABLE store (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  app_registration_id uuid NOT NULL REFERENCES app_registration (id),
  shop_domain         text NOT NULL UNIQUE,
  display_name        text NOT NULL,
  currency            char(3) NOT NULL,
  timezone            text NOT NULL,
  is_plus             boolean NOT NULL DEFAULT false,
  status              text NOT NULL DEFAULT 'ACTIVE'
    CHECK (status IN ('ACTIVE', 'REAUTH_REQUIRED', 'UNINSTALLED'))
);

CREATE TABLE store_credential (
  store_id           uuid PRIMARY KEY REFERENCES store (id),
  grant_type         text NOT NULL CHECK (grant_type IN ('CLIENT_CREDENTIALS', 'OFFLINE_REFRESH')),
  access_token_enc   bytea,
  access_expires_at  timestamptz,
  refresh_token_enc  bytea,
  refresh_expires_at timestamptz,
  updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE app_user (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  oidc_subject text NOT NULL UNIQUE,
  email        text NOT NULL,
  active       boolean NOT NULL DEFAULT true
);

CREATE TABLE shopify_identity (
  store_id        uuid NOT NULL REFERENCES store (id),
  shopify_user_id text NOT NULL,
  app_user_id     uuid NOT NULL REFERENCES app_user (id),
  linked_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (store_id, shopify_user_id)
);

-- store_id NULL means every store.
CREATE TABLE role_grant (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  app_user_id uuid NOT NULL REFERENCES app_user (id),
  role        text NOT NULL,
  store_id    uuid REFERENCES store (id),
  granted_by  uuid REFERENCES app_user (id),
  UNIQUE NULLS NOT DISTINCT (app_user_id, role, store_id)
);

CREATE TABLE order_mirror (
  store_id           uuid NOT NULL REFERENCES store (id),
  shopify_gid        text NOT NULL,
  order_name         text NOT NULL,
  customer_gid       text,
  financial_status   text,
  fulfillment_status text,
  currency           char(3) NOT NULL,
  total_amount       numeric(20, 4) NOT NULL,
  created_at         timestamptz NOT NULL,
  shopify_updated_at timestamptz NOT NULL,
  synced_at          timestamptz NOT NULL DEFAULT now(),
  payload            jsonb NOT NULL,
  PRIMARY KEY (store_id, shopify_gid)
);
CREATE INDEX order_mirror_recent ON order_mirror (store_id, created_at DESC, shopify_gid);
CREATE INDEX order_mirror_customer ON order_mirror (store_id, customer_gid);

CREATE TABLE customer_link (
  store_id     uuid NOT NULL REFERENCES store (id),
  customer_gid text NOT NULL,
  provider     text NOT NULL,
  external_id  text NOT NULL,
  match_method text NOT NULL CHECK (match_method IN ('SHOPIFY_ID', 'EMAIL', 'MANUAL')),
  PRIMARY KEY (store_id, customer_gid, provider)
);

CREATE TABLE webhook_delivery (
  source       text NOT NULL,
  delivery_id  text NOT NULL,
  store_id     uuid REFERENCES store (id),
  topic        text NOT NULL,
  triggered_at timestamptz,
  processed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (source, delivery_id)
);

CREATE TABLE command (
  id           uuid PRIMARY KEY,
  store_id     uuid NOT NULL REFERENCES store (id),
  actor_id     uuid NOT NULL REFERENCES app_user (id),
  type         text NOT NULL,
  input        jsonb NOT NULL,
  input_hash   bytea NOT NULL,
  status       text NOT NULL DEFAULT 'QUEUED' CHECK (status IN
    ('PENDING_APPROVAL', 'REJECTED', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN')),
  approved_by  uuid REFERENCES app_user (id),
  result       jsonb,
  created_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  CHECK (approved_by IS NULL OR approved_by <> actor_id)
);

CREATE TABLE outbox (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  topic        text NOT NULL,
  payload      jsonb NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  published_at timestamptz
);
CREATE INDEX outbox_pending ON outbox (id) WHERE published_at IS NULL;

CREATE TABLE rule (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind       text NOT NULL CHECK (kind IN ('DISCOUNT', 'BUNDLE', 'OFFER')),
  name       text NOT NULL,
  created_by uuid NOT NULL REFERENCES app_user (id)
);

CREATE TABLE rule_version (
  rule_id     uuid NOT NULL REFERENCES rule (id),
  version     integer NOT NULL,
  definition  jsonb NOT NULL,
  state       text NOT NULL DEFAULT 'DRAFT'
    CHECK (state IN ('DRAFT', 'IN_REVIEW', 'APPROVED', 'RETIRED')),
  author_id   uuid NOT NULL REFERENCES app_user (id),
  approved_by uuid REFERENCES app_user (id),
  PRIMARY KEY (rule_id, version),
  CHECK (approved_by IS NULL OR approved_by <> author_id)
);

CREATE TABLE rule_publication (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  store_id      uuid NOT NULL REFERENCES store (id),
  rule_id       uuid NOT NULL,
  version       integer NOT NULL,
  artifact_hash text NOT NULL,
  status        text NOT NULL CHECK (status IN ('PUBLISHING', 'LIVE', 'SUPERSEDED', 'FAILED')),
  published_at  timestamptz,
  FOREIGN KEY (rule_id, version) REFERENCES rule_version (rule_id, version)
);
CREATE UNIQUE INDEX one_live_version ON rule_publication (store_id, rule_id) WHERE status = 'LIVE';

CREATE TABLE audit_log (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  actor_id    uuid,
  store_id    uuid,
  action      text NOT NULL,
  target      text NOT NULL,
  detail      jsonb NOT NULL DEFAULT '{}'
);
```

Also required: `customer_mirror`, `product_mirror`, `variant_mirror`, `inventory_mirror`, `refund_mirror`, `sync_cursor`, and `integration_connection`. The mirror tables follow the `order_mirror` pattern.

### 8.2 Row-level security

```sql
ALTER TABLE order_mirror ENABLE ROW LEVEL SECURITY;
ALTER TABLE order_mirror FORCE ROW LEVEL SECURITY;

CREATE POLICY store_scope ON order_mirror
  USING (store_id = ANY (NULLIF(current_setting('app.store_ids', true), '')::uuid[]))
  WITH CHECK (store_id = ANY (NULLIF(current_setting('app.store_ids', true), '')::uuid[]));
```

Each request runs in a transaction that first calls `set_config('app.store_ids', $1, true)`. The `true` makes the value local to the transaction, so it cannot leak through a pooled connection. When no value is set, the policy returns no rows.

- The API's database role must not own tables, be a superuser or have `BYPASSRLS`.
- Workers set the scope to the single store of the job they are processing.
- Apply the policy to every table with a `store_id` that is read for users. CI fails if a new one has no policy.

### 8.3 Rules

- Use `numeric` in the database and decimal strings in JSON. Never use floating point for money.
- Store UTC; display store-local time. Daily reports use each store's timezone.
- Shopify GIDs are unique only with their `store_id`. Always use both.
- The same person in two stores is two customers. Show a possible match by email, but do not merge automatically.
- `audit_log` is insert-only for the application role and copied daily to S3 with Object Lock.

---

## 9. Webhook ingestion and sync

### 9.1 Flow

```mermaid
flowchart LR
  S["Shopify"] --> EB["EventBridge"] --> Q1["ingest queue"]
  V["Vendors"] --> H["HTTPS endpoint: verify signature"] --> Q1
  Q1 --> D["Deduplicate and coalesce"]
  D --> F["Fetch current record via GraphQL"]
  F --> U["Version-guarded upsert"]
  U --> P[("PostgreSQL")]
  Q1 -. "5 failures" .-> DLQ["Dead-letter queue"]
  R["Nightly reconciliation"] --> F
```

A webhook means "this record changed", not "this is the record". The worker fetches the current record, which removes most ordering problems and keeps one mapping path for webhooks, reconciliation and backfill.

### 9.2 Subscriptions

Declare subscriptions in `shopify.app.toml` so that they are versioned and apply to every store.

```toml
[webhooks]
api_version = "2026-10"

[[webhooks.subscriptions]]
topics = [
  "orders/create", "orders/updated", "refunds/create",
  "products/create", "products/update", "products/delete",
  "customers/create", "customers/update", "customers/delete",
  "inventory_levels/update", "bulk_operations/finish",
  "app/uninstalled", "app/scopes_update",
]
uri = "arn:aws:events:<region>::event-source/aws.partner/shopify.com/<app_id>/<source_name>"

[[webhooks.subscriptions]]
compliance_topics = ["customers/data_request", "customers/redact", "shop/redact"]
uri = "https://hooks.cc.example.com/shopify/compliance"
```

After the pipeline works, use `include_fields` to reduce payloads to identifiers and timestamps.

The HTTPS endpoint for compliance topics verifies the HMAC over the **raw** request body with a constant-time comparison, queues the message, and responds within Shopify's five-second limit [19].

### 9.3 Processing rules

1. **Deduplicate** on `X-Shopify-Webhook-Id`, which stays the same across retries [19]. Insert into `webhook_delivery` in the same transaction as the data change. If the insert conflicts, acknowledge and stop.
2. **Coalesce.** One order can produce many events in seconds. Hold a five-second Redis window per `(store, record)` and fetch once. Because Redis can fail, coalescing is an optimization and never the only record of pending work: a message is deleted from SQS only after a fetch that started after the message arrived.
3. **Guard versions.** An older record must not overwrite a newer one:

   ```sql
   -- Remaining mutable columns follow the same pattern.
   INSERT INTO order_mirror AS o (store_id, shopify_gid, order_name, currency,
                                  total_amount, created_at, shopify_updated_at, payload)
   VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
   ON CONFLICT (store_id, shopify_gid) DO UPDATE
     SET order_name = EXCLUDED.order_name,
         currency = EXCLUDED.currency,
         total_amount = EXCLUDED.total_amount,
         shopify_updated_at = EXCLUDED.shopify_updated_at,
         payload = EXCLUDED.payload,
         synced_at = now()
     WHERE o.shopify_updated_at <= EXCLUDED.shopify_updated_at;
   ```

4. **Handle deletion.** Record a tombstone so that a late update cannot recreate a deleted record.
5. **Retry** with exponential backoff and jitter. After five failures, move to the dead-letter queue and alert. Admins can inspect and replay from the UI.
6. **Isolate stores.** Limit concurrency per store so that one store's sale does not delay the others.

Keep `webhook_delivery` rows for 14 days, at least as long as the dead-letter queue's retention, so replays are still deduplicated.

### 9.4 Backfill and reconciliation

**Backfill**, per store: record the start time, enable webhooks, run bulk queries, stream the JSONL results into staging, upsert with the version guard, then reconcile from the recorded start time. Enabling webhooks first closes the gap between snapshot and live updates.

**Reconciliation**

| Job | Frequency | Method |
|---|---|---|
| Recent orders | Every 15 minutes | `updated_at` since the last cursor, with a 10-minute overlap |
| Products, customers, inventory | Nightly | Bulk query of changed records |
| Counts and missing IDs | Weekly | Full ID comparison, detects missed deletions |
| App subscriptions and scopes | Daily | Compare actual with expected |

Report the number of repaired records. A rising number means the webhook path is failing.

### 9.5 Capacity check

An illustrative load; replace with real volumes.

- 10 stores × 5,000 orders per day = 50,000 orders per day
- At about 8 events per order: 400,000 events per day, or 4.6 per second on average
- At a 20× peak: about 93 per second, or 9.3 per second per store

If each event triggered a fetch costing 30 points, one store would use about 280 points per second at peak. That fits the Plus limit of 1,000 but exceeds the Standard limit of 100, which is why coalescing and batching with `nodes(ids:)` are required.

---

## 10. Shopify API gateway and commands

### 10.1 Gateway

All Shopify calls go through `libs/shopify-gateway`, which provides:

- **Pinned version and generated types.** CI validates every GraphQL document against the `2026-10` schema.
- **Rate governor.** A per-store budget in Redis, corrected from `extensions.cost.throttleStatus` in every response. If Redis is unavailable, fall back to a conservative limit in each process.
- **Priority.** Operator commands first, webhook fetches second, reconciliation last. Background work stops when under 30% of the budget remains.
- **Error classification.** A `200` response can still contain a failure, so check HTTP status, top-level `errors` and `userErrors` every time.

| Error | Action |
|---|---|
| `THROTTLED`, `5xx`, network failure on a read | Retry with backoff |
| `401` | Renew the token once, then mark `REAUTH_REQUIRED` |
| `userErrors` | Do not retry; show to the operator |
| Timeout on a write | Outcome is **unknown**; see below |

### 10.2 Command lifecycle

```mermaid
stateDiagram-v2
  [*] --> PENDING_APPROVAL: over limit
  [*] --> QUEUED: within limit
  PENDING_APPROVAL --> QUEUED: approved by another user
  PENDING_APPROVAL --> REJECTED
  QUEUED --> RUNNING
  RUNNING --> SUCCEEDED
  RUNNING --> FAILED: userErrors
  RUNNING --> UNKNOWN: timeout
  UNKNOWN --> RUNNING: retry with same key
  UNKNOWN --> SUCCEEDED: found on lookup
  SUCCEEDED --> [*]
  FAILED --> [*]
  REJECTED --> [*]
```

1. Angular creates a UUID when the confirmation dialog opens and sends it as `Idempotency-Key`. A double-click reuses it.
2. The API checks permission and limits, then writes `command`, `outbox` and `audit_log` in one transaction. It returns `202`.
3. Reusing a key with different input returns `409`.
4. The outbox relay sends the message to SQS. A message sent twice is harmless because the worker claims the command with a conditional status update.
5. The worker checks again that the actor is active and permitted, then calls Shopify.

```graphql
mutation Refund($input: RefundInput!, $key: String!) {
  refundCreate(input: $input) @idempotent(key: $key) {
    refund { id }
    userErrors { field message }
  }
}
```

The key is the command ID, so retrying after a timeout does not refund twice. For mutations and vendor calls without idempotency support, look up the outcome before retrying; if it cannot be determined, leave the command in `UNKNOWN` for a person to resolve.

A worker that crashes leaves a command in `RUNNING`. A sweeper moves commands running for over five minutes to `UNKNOWN`.

---

## 11. Merchandising rules, bundles and upsells

### 11.1 Principle

We ship a few generic Functions and change their behaviour through configuration. Shopify allows one cart transform per app per store and 25 active discount Functions, so one Function per promotion would run out.

```mermaid
flowchart LR
  E["Rule editor"] --> V["Validate"] --> S["Simulate"] --> A["Approve"] --> C["Compile"] --> M["Write metafield"] --> R["Read back hash"] --> L["Live"]
  L -. "roll back" .-> C
```

### 11.2 Rule format

```json
{
  "schemaVersion": 1,
  "kind": "DISCOUNT",
  "priority": 100,
  "schedule": { "startsAt": "2027-02-01T00:00:00Z", "endsAt": "2027-02-15T00:00:00Z" },
  "when": {
    "all": [
      { "fact": "cart.quantity", "scope": { "collection": "winter" }, "op": "gte", "value": 3 },
      { "fact": "customer.tag", "op": "notIn", "value": ["wholesale"] }
    ]
  },
  "then": { "type": "PERCENT_OFF", "value": "15", "target": { "collection": "winter" } },
  "combinesWith": { "order": false, "product": false, "shipping": true }
}
```

Only a fixed list of facts, operators and actions is allowed. There are no scripts or free-form expressions, which keeps rules explainable and within the instruction limit.

A rule can target several stores, but it uses portable references such as a collection handle or SKU. The compiler resolves them to each store's IDs and blocks publication if any are missing. Fixed amounts must be given per currency.

### 11.3 Publishing

1. **Validate** the schema, references, dates, currency, conflicts and minimum margin.
2. **Simulate** by running the **actual compiled Function** against saved carts and recent anonymized orders. A separate TypeScript version of the logic would eventually disagree with checkout.
3. **Approve** by a different person.
4. **Compile** to compact configuration. Fail above 9,000 bytes, leaving headroom under Shopify's 10,000-byte limit. Schedules belong on the Shopify discount itself where possible.
5. **Publish** through the command pipeline, one store first and then the rest.
6. **Verify** by reading the metafield back and comparing its hash.
7. **Roll back** by republishing the previous version. Target: under two minutes.

Publication across stores is not atomic. The UI shows each store's status and can retry only the failures.

**Function safety.** Unknown schema version, missing configuration or invalid data must return no operations, so that the buyer pays the normal price. The Function must support configuration schema versions N and N−1, because Function deployment and configuration publication happen at different times.

### 11.4 Bundles

| Type | Example | Implementation |
|---|---|---|
| Fixed | "Starter kit" of set products | `productBundleCreate` (asynchronous; poll the returned operation). Preferred when it fits |
| Customized | "Build your own box" | Our cart transform with `linesMerge` or `lineExpand`; Plus only |
| Volume or mix-and-match price | "Any 3 for 15% off" | Discount Function; no bundle product |

Constraints to test early:

- Shopify rejects these cart transform operations on lines with a selling plan. Subscriptions therefore need a different offer.
- Only the app that assigned a bundle's components can manage them [16]. Check which app owns existing bundles before migrating.
- Test returns, partial refunds and warehouse exports for every bundle type.

### 11.5 Upsell surfaces

| Surface | Technology | Availability | Launch |
|---|---|---|---|
| Product page, cart | Theme app extension | All plans | Phase 5 |
| Checkout, before payment | Checkout UI extension | Plus | Phase 5 |
| Post-purchase page | Post-purchase extension | Beta; access request for live stores [20] | Deferred |
| Thank-you, order status | Checkout and customer account UI extensions | All plans | Phase 5 |
| Customer account loyalty page | Full-page customer account extension | Confirm by plan | Phase 6 |

**Offers use published configuration, not a live call to our API.** The extension reads the offer from an app metafield, checks product availability, and shows nothing if any step fails. An offer never blocks checkout.

Where an extension must call our server, such as to show a points balance, it uses a separate, public-facing endpoint with session token verification, strict rate limits and a one-second timeout. It returns only the requesting customer's data and never accepts a customer ID as a parameter.

To measure offers, record `offer_id` and `rule_version` as line attributes, then attribute revenue from the order. This works without tracking the buyer.

---

## 12. Vendor integrations

### 12.1 Ports and adapters

Domain code depends on small interfaces. Each vendor has an adapter.

```ts
export interface LoyaltyPort {
  readonly capabilities: ReadonlySet<'balance' | 'adjust' | 'history' | 'webhooks'>;
  getBalance(ref: CustomerRef): Promise<{ points: number; asOf: string } | null>;
  adjustPoints(input: {
    ref: CustomerRef;
    delta: number;
    reason: string;
    commandId: string;
  }): Promise<AdjustmentResult>;
}

/** 'unknown' forces a lookup before any retry. */
export type AdjustmentResult =
  | { status: 'applied'; externalId: string }
  | { status: 'rejected'; reason: string }
  | { status: 'unknown' };
```

`EspPort` covers profile lookup, consent update and campaign summaries. `HelpdeskPort` covers ticket search, thread, reply and tag. Do not build a universal vendor abstraction: `capabilities` lets the UI show only what the chosen vendor supports.

### 12.2 Reference vendors

| | ESP: Klaviyo | Loyalty: Smile.io | Helpdesk: Gorgias |
|---|---|---|---|
| Authentication | API key with a dated `revision` header; current is `2026-10-15` [21] | Bearer API key or OAuth token [22] | Basic auth with an API key for private apps; OAuth2 for public apps [23] |
| Rate limits | Per endpoint and account; burst and steady windows [21] | Confirm | Sources conflict: about 2 requests/s; treat as shared per account [23] |
| Plan | Confirm for account | Help center points to Plus or Enterprise plans [22] | Confirm |
| Store mapping | One account per store or shared; configurable | Usually per store; confirm | One account may serve many stores |

### 12.3 Adapter requirements

Every adapter must have:

- Credentials in Secrets Manager, per connection, with rotation that needs no deployment
- Timeouts of 3 seconds for interactive reads and 10 seconds for background work
- A rate limiter shared across API and workers, respecting `Retry-After`
- A circuit breaker that returns cached data with its age
- Verified webhook signatures; if a vendor offers none, use a secret URL and treat the event only as a prompt to fetch
- A daily check that the credential works and the API version is not close to retirement
- Contract tests against recorded, anonymized responses

**Customer matching** uses the vendor's stored Shopify customer ID first, then a normalized email within the same store, then a manual link. If several vendor records match, show the conflict. Never adjust points or consent on an ambiguous match.

### 12.4 Vendor selection checklist

- Does our current contract include API access to the actions we need?
- Can writes be made idempotent, or safely looked up afterwards?
- Are webhooks available and signed?
- Do the limits support our peak volume, together with other tools on the same account?
- Can it delete and export a person's data by API?
- Can one customer be identified by Shopify customer ID?

---

## 13. Internal API

JSON over HTTPS under `/v1`, described by an OpenAPI document generated from `libs/contracts`.

| Method and path | Purpose |
|---|---|
| `GET /v1/me` | User, permissions and visible stores |
| `GET /v1/orders?store=&status=&q=&cursor=` | Cross-store order search |
| `GET /v1/stores/{storeId}/orders/{id}` | Order detail |
| `GET /v1/stores/{storeId}/customers/{id}/timeline` | Combined timeline |
| `GET /v1/changes?since=` | Changed records for polling |
| `POST /v1/stores/{storeId}/commands` | Submit a command |
| `GET /v1/commands/{id}` | Command status |
| `POST /v1/commands/{id}/approve` | Approve or reject |
| `POST /v1/rules/{id}/versions/{v}/simulate` | Run a simulation |
| `POST /v1/rules/{id}/versions/{v}/publish` | Publish to stores |
| `GET /v1/audit` | Search the audit log |

Conventions:

- Cursor pagination, at most 100 items per page
- Errors use `application/problem+json` with a stable `code` and a `traceId`
- Unknown or inaccessible records both return `404`, so that existence is not revealed
- Aggregated responses report each source separately:

```json
{
  "orders":  { "status": "ok", "asOf": "2027-01-14T10:02:11Z", "data": [] },
  "loyalty": { "status": "stale", "asOf": "2027-01-14T09:20:00Z", "data": { "points": 420 } },
  "tickets": { "status": "unavailable", "code": "vendor_timeout" }
}
```

---

## 14. Infrastructure and delivery

### 14.1 AWS resources

| Concern | Service | Notes |
|---|---|---|
| Edge | CloudFront, WAF, Route 53, ACM | Separate behaviours for HTML/API and hashed assets |
| Compute | ECS Fargate, two services | Private subnets; API and workers scale separately |
| Database | RDS PostgreSQL, Multi-AZ | Encrypted, point-in-time recovery, connection pooling |
| Messaging | EventBridge, SQS, DLQs | One queue per work class: ingest, commands, vendor, bulk |
| Cache | ElastiCache for Redis | TLS and authentication |
| Files | S3 | Assets, bulk results, audit archive |
| Secrets | Secrets Manager, KMS | Separate keys per environment |
| Outbound traffic | NAT gateway | Allow only Shopify, vendor and identity provider hosts |

Workers scale on the **age of the oldest message**, not CPU. Shopify and vendor limits, not workers, are usually the bottleneck, so set a maximum.

### 14.2 Environments

| Environment | Shopify | Data |
|---|---|---|
| Local | Developer's own app and development store | Synthetic |
| Staging | Staging app and two or more stores | Synthetic |
| Production | Production app | Real |

Each environment has its own AWS account, Shopify app and vendor credentials. Production data is never copied to staging.

### 14.3 Pipeline

1. Pull request: lint, types, unit and integration tests, GraphQL validation, bundle budgets, dependency and secret scans.
2. Merge: build one image, sign it and deploy to staging.
3. Staging: migrations, end-to-end tests, webhook replay test.
4. Production: manual approval, migrations, gradual deployment, automatic rollback on error rate.

CI uses short-lived AWS credentials through OIDC. No long-lived cloud keys are stored in the pipeline.

**Shopify extensions are released separately** with `shopify app deploy`. They apply to every store at once and cannot be tied to a backend deployment. Every contract between them, including metafield schemas, must therefore be compatible in both directions for one release. Rehearse restoring a previous app version in staging.

**Database changes** use expand, migrate, contract across at least two releases.

### 14.4 Recovery

| | Target |
|---|---|
| Data loss (RPO) | 5 minutes |
| Restoration (RTO) | 1 hour for a zone or database failure; 8 hours for a region |

Mirrored data can be rebuilt from Shopify. Rules, grants, commands and audit records cannot, so they determine the backup requirements. Copy backups to a second region and account, and test a restore each quarter.

---

## 15. Security and privacy

### 15.1 Main threats

| Threat | Control |
|---|---|
| Staff access to another store | Store in token, API guard, row-level security, cross-store test suite |
| Insider refund or points abuse | Limits, second approver, daily totals, anomaly alerts |
| Stolen Shopify token | KMS encryption, server-only use, short lifetime, narrow scopes |
| Forged webhook | EventBridge partner source, or HMAC verification |
| Clickjacking | Per-shop `frame-ancestors`; `'none'` on SSO |
| Script injection through order notes, tickets or product text | Angular escaping, no `bypassSecurityTrust*`, strict CSP, sanitized ticket HTML in a sandboxed iframe |
| Requests to internal addresses through configurable URLs | Fixed vendor hosts, outbound allow-list |
| Personal data in logs | Structured logging with an allow-list of fields |
| Compromised dependency | Lockfiles, scanning, image signing, restricted outbound access |

### 15.2 Personal data

- Request protected customer data access in the Dev Dashboard. For custom apps, Shopify's documentation says that levels 1 and 2 are granted immediately on request [24]. The handling obligations still apply.
- Collect only fields used by a feature. Do not store ticket bodies, payment details or full marketing histories.
- Record access to individual customer profiles.
- Exports require a permission, a reason and an expiring link.

| Data | Proposed retention |
|---|---|
| Mirrored orders | Life of the store connection, subject to legal review |
| Raw webhook payloads | 7 days |
| Vendor cache | 24 hours |
| Audit log | 7 years, with personal data referenced by ID |
| Application logs | 30 days |

### 15.3 Data subject requests

Handle `customers/data_request`, `customers/redact` and `shop/redact` as tracked commands with a due date:

1. Find the customer through `customer_link`.
2. Export or erase data in our database, S3 and caches.
3. Send the request to each vendor and record its confirmation.
4. Escalate any vendor that has not confirmed.

Erasure keeps financial amounts where the law requires them and removes identifying fields. After restoring a backup, replay completed erasures before reopening access. Legal counsel must confirm retention and erasure rules for each country; this document is not legal advice.

---

## 16. Observability and operations

Use OpenTelemetry for traces, metrics and logs. One trace ID connects the Angular request, API, queue, worker and vendor call. Tag telemetry with `store_id`, never with customer details.

| Alert | Threshold | First response |
|---|---|---|
| Oldest ingest message | Over 5 minutes | Check throttling, then worker errors |
| Dead-letter queue | Any message | Inspect, fix, replay |
| No webhooks from a store | Over 3× its usual gap | Check subscription and app status |
| Token renewal failure | Any | Follow the re-authorization runbook |
| Reconciliation repairs | Over 0.1% | Find the topic being missed |
| Commands in `UNKNOWN` | Over 10 minutes | Resolve by looking up the outcome |
| Function errors | Any increase after publication | Roll back the rule |
| Vendor circuit open | Over 10 minutes | Check vendor status |

**Runbooks required before launch:** store re-authorization, webhook gap recovery, dead-letter replay, rule rollback, credential leak, vendor outage, database restore, store onboarding and removal, and personal data request.

**Quarterly:** move to the next Shopify API version in staging, then production; restore a backup; review user access. Version `2026-10` is supported until 16 October 2027 [10], so skipping more than two quarters is unsafe.

---

## 17. Testing

| Level | What it must prove |
|---|---|
| Unit | Rule compiler, limits, permission policies, money calculations |
| Integration (real PostgreSQL) | Row-level security, version guard, idempotency, outbox |
| Contract | Shopify documents match the pinned schema; vendor adapters handle recorded responses |
| Function | Fixture carts, maximum size, 200 lines, instruction count, invalid configuration |
| Component | Angular states: loading, empty, stale, partial and forbidden |
| End to end (Playwright) | SSO journeys; a small embedded suite in a development store |
| Load | 2× expected peak events, with throttled Shopify responses |
| Security | External penetration test before Phase 4 |

**Tests that must pass before any write feature is released**

1. The same webhook delivered 10 times changes data once.
2. An older update arriving last does not overwrite newer data.
3. A refund whose response times out is refunded once after retry.
4. Two simultaneous refunds cannot exceed the daily limit.
5. A user with access to Store A receives `404` for every Store B route. Generate this test from the route list.
6. An embedded token for Store A cannot access Store B, even when the user has access to both on SSO.
7. A user deactivated after submitting a command cannot have it executed.
8. Two workers renewing one store's token leave a valid saved token.
9. With our API stopped, a test checkout completes with discounts applied.

---

## 18. Delivery plan

The estimates assume a team of five: tech lead, two full-stack engineers, one frontend engineer and one platform engineer, with part-time design and QA. They are planning assumptions, not commitments; re-estimate after Phase 0.

| Phase | Weeks | Delivers | Exit condition |
|---|:-:|---|---|
| 0. Prove the risky parts | 2 | Token grant on two stores, embedded Angular page, event through EventBridge, trivial Function | D1–D5 decided; all four proofs work |
| 1. Foundation | 4 | Infrastructure, both sign-in methods, roles, row-level security, audit, pipeline | Security tests 5 and 6 pass |
| 2. Read-only command center | 4 | Backfill, ingestion, reconciliation, orders, catalog, customers, overview | Seven days in production within freshness and drift targets |
| 3. Operator actions | 4 | Commands, approvals, refunds, inventory, tags | Tests 1–8 pass; pilot store live |
| 4. Vendor workspace | 5 | ESP, loyalty and helpdesk adapters, customer timeline | Support team completes daily work in the tool for one week |
| 5. Merchandising | 6 | Rules, simulation, Functions, bundles, offers | Test 9 passes; rollback under two minutes |
| 6. Hardening and rollout | 3 | Load and recovery tests, account extension, all stores | Runbooks exercised; owners trained |

Total: about 28 weeks in sequence. **The first useful release is the end of Phase 2, at about week 10.** With enough staff, Phases 4 and 5 can overlap, since neither depends on the other.

**Rollout.** Start with one low-volume store, then one high-volume store, then the rest in groups. Existing tools stay available until each team has used the replacement for two weeks. Before enabling a new discount or bundle Function, list the existing ones on that store and disable the overlapping rules, because independent Functions can stack discounts.

### 18.1 First backlog

| # | Item | Done when |
|---|---|---|
| 1 | Resolve D1 and create development and staging apps | Plan and organization recorded for every store |
| 2 | Client credentials proof | Two stores queried; expired token renewed |
| 3 | Embedded Angular shell | Loads in Admin with per-shop CSP; token verified |
| 4 | EventBridge proof | An order edit in a development store reaches SQS |
| 5 | Function proof | Metafield value changes a cart discount |
| 6 | Nx workspace and CI | Angular, API and worker build with boundary rules |
| 7 | Terraform base | Staging created entirely from code |
| 8 | Schema and row-level security | Cross-store read returns no rows in a test |
| 9 | OIDC sign-in and session | Disabled user is blocked on the next request |
| 10 | Permission guard | Undeclared route fails at startup |

---

## 19. Risks

| Risk | Likelihood | Impact | Response |
|---|---|---|---|
| Some stores are not on Plus, or are in another organization | Unknown | High | D1 first; capability table; several app registrations supported |
| Shopify changes versions and extension frameworks | High | Medium | Quarterly upgrade slot, generated types, thin extensions |
| A wrong rule discounts too much | Medium | High | Margin check, simulation, second approver, one-store release, fast rollback |
| Vendor plan or API lacks a required action | Medium | Medium | Checklist before contract; capability flags; link to the vendor's UI |
| Existing apps' Functions conflict with ours | Medium | High | Per-store inventory before enabling |
| Embedded behaviour changes with browser or App Bridge updates | Medium | Medium | SSO host is always available as an alternative |
| Scope expands into rebuilding vendor features | High | Medium | Out-of-scope list; the source-of-truth table |
| Small team carries on-call for a critical tool | Medium | Medium | Managed services; checkout independent of our uptime |

**When not to build this.** With one store, no approval requirements and few custom rules, Shopify Admin plus vendor apps is cheaper. This design makes sense when cross-store work, access control or custom rules are a recurring cost.

---

## 20. Confirm before building

These items came from secondary material, conflicted between sources, or reflect general platform knowledge not checked in this research. Assign them in Phase 0.

| # | Item | Why |
|---|---|---|
| 1 | Client credentials with a multi-store custom app | Two Shopify guides describe different flows |
| 2 | App Bridge script URL, meta tag and `idToken()` behaviour | Tag names not confirmed from the official page |
| 3 | Exact retry header value for invalid ID tokens | Header confirmed; value not |
| 4 | Compliance topics for custom apps, and their TOML syntax | Not found in search |
| 5 | EventBridge retry behaviour and event size limit | No Shopify statement found |
| 6 | Scope names in [5.6](#56-access-scopes) and webhook topic names in [9.2](#92-subscriptions) | Written from general knowledge |
| 7 | Function output limit | Sources give both 20 kB and 40 kB |
| 8 | Customized bundle component limit | One guide gives 150 |
| 9 | Fixed bundles through a custom app on non-Plus stores | Not confirmed |
| 10 | Customer account extensions by plan on live stores | Only development stores confirmed |
| 11 | Smile.io limits and webhooks; Gorgias limits; Klaviyo webhook signing | Not found or conflicting |
| 12 | Angular 22 support dates | Secondary sources report support to mid-2028; Angular's page was not read |
| 13 | API version `2027-01` release notes | Due in January 2027; includes breaking changes. Consider starting on it |

---

## 21. Sources

Accessed through search on 27 December 2026.

1. [About Shopify Functions](https://shopify.dev/docs/apps/build/functions)
2. [Select a distribution method](https://shopify.dev/docs/apps/launch/distribution/select-distribution-method)
3. [Checkout UI extensions](https://shopify.dev/docs/api/checkout-ui-extensions), [Apps in checkout](https://shopify.dev/docs/apps/build/checkout)
4. [Expiring offline tokens required for new custom apps](https://shopify.dev/changelog/posts/expiring-offline-access-tokens-required-for-new-custom-apps-as-of-december-1-2026)
5. [Access tokens](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens), [More resilient refreshes](https://shopify.dev/changelog/posts/more-resilient-refreshes-for-expiring-offline-access-tokens)
6. [Client credentials grant](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant)
7. [GraphQL Admin API rate limits](https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits)
8. [Bulk operations](https://shopify.dev/docs/api/usage/bulk-operations/queries)
9. [Mandatory idempotency for inventory and refund mutations](https://shopify.dev/changelog/making-idempotency-mandatory-for-inventory-adjustments-and-refund-mutations), [Implementing idempotency](https://shopify.dev/docs/apps/build/apis/graphql-admin/implementing-idempotency)
10. [2026-10 release notes](https://shopify.dev/changelog/release-notes/2026-10)
11. [API access scopes](https://shopify.dev/docs/api/usage/access-scopes)
12. [Webhook best practices](https://shopify.dev/docs/apps/build/webhooks/best-practices)
13. [Discount Function API](https://shopify.dev/docs/api/functions/latest/discount)
14. [Cart Transform Function API](https://shopify.dev/docs/api/functions/latest/cart-transform)
15. [Function APIs and limits](https://shopify.dev/docs/api/functions/latest), [Network access for Functions](https://shopify.dev/docs/apps/build/functions/network-access)
16. [About product bundles](https://shopify.dev/docs/apps/build/product-merchandising/bundles), [Customized bundle function](https://shopify.dev/docs/apps/build/product-merchandising/bundles/add-customized-bundle-function)
17. [Checkout UI extensions 2025-10](https://shopify.dev/docs/api/checkout-ui-extensions/2025-10)
18. [ID tokens](https://shopify.dev/docs/apps/build/authentication-authorization/id-tokens), [Iframe protection](https://shopify.dev/docs/apps/build/security/app-server/set-up-iframe-protection.md)
19. [Verify webhook deliveries](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries), [HTTPS webhooks](https://shopify.dev/docs/apps/build/webhooks/subscribe/https)
20. [Post-purchase offers](https://shopify.dev/docs/apps/build/checkout/product-offers/build-a-post-purchase-offer)
21. [Klaviyo rate limits](https://developers.klaviyo.com/en/docs/rate_limits_and_error_handling), [Klaviyo API reference](https://developers.klaviyo.com/en/reference/get_profiles)
22. [Smile.io API introduction](https://dev.smile.io/api/introduction), [Smile.io API overview](https://help.smile.io/en/articles/4036313-smile-api-and-sdks)
23. [Gorgias authentication](https://developers.gorgias.com/v1.1/reference/authentication), [Gorgias limitations](https://developers.gorgias.com/v1.1/reference/limitations)
24. [Protected customer data](https://shopify.dev/docs/apps/launch/protected-customer-data)

Package versions and peer requirements were read directly from the npm registry. Node.js support dates come from the [Node.js release schedule](https://github.com/nodejs/Release).
