# Lifecycle reminders (off by default)

These are optional, consent-based Telegram reminders, not transactional order
or payment messages. Existing users are **not** subscribed, and no campaign is
enabled after migration. The optional scheduler sends nothing unless all
three gates are open:

1. The operator explicitly sets `MARKETING_DISPATCH_ALLOWED=true`.
2. A configured administrator explicitly enables selected scenarios, e.g.
   `/marketing enable balance,trial_offer,clean_trial,inactivity` in their own
   private bot chat. `/marketing preview` reports aggregate eligible counts
   without sending any messages. `/marketing disable` stops new claims.
3. Each user explicitly opts in in private bot chat. The optional **Reminders and offers** button appears on the welcome and support screens; choose Yes, then explicitly enable your UTC offset. Alternatively, enter `/promo on +03:00`
   with their actual timezone offset. `/promo` shows consent status and
   usage; `/promo off` or the unsubscribe button immediately withdraws it.

The scheduler checks periodically, sends at most ten per batch by default
(config range 1–20), with one second between recipients, only 10:00–20:00 in
the recipient's chosen local time. It limits all attempts (including unknown
delivery) to one per 72 hours and two per rolling seven days. A trigger is
claimed transactionally before the Telegram network call and never retried,
even on an unknown outcome. An explicit forbidden response revokes marketing
consent; transactional messages are unchanged. Stale lifecycle triggers expire
after 30 days and delivery attempt metadata is pruned after 90 days, even
while dispatch is disabled.

Scenarios use actual service data:

- `balance`: sufficient token balance and at least 48 hours since activity.
- `trial_offer`: existing, retained, completed video, no positive payment,
  first paid package genuinely available, at least 12 hours inactive. The
  existing paid entitlement unlocks clean export; no free grant is promised.
- `clean_trial`: retained completed result predating a positive payment, at
  least 24 hours inactive. Not a claim that the user never downloaded it.
- `inactivity`: at least seven days since activity.

**Discount is deliberately unavailable.** No existing redeemable discount
was identified. A genuine offer requires authoritative pricing/offer IDs,
expiry, eligibility, checkout amount and payment verification before it can
be advertised. Preview exposes it as disabled; the sender rejects any
unknown scenario. No discount or free token is invented.

Tests use synthetic records and a fake Telegram client. Do not enable
marketing on production without approval and verification of the actual
consent experience, eligible aggregate counts and delivery settings.
