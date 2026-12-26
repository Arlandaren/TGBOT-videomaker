# Administrative account erasure (draft)

Disabled by default: `ADMIN_ERASURE_ENABLED=false`. Enable only after the
**single bot/Mini App process and every render worker** run this code; multiple
independent bot replicas or unrestored worker mirrors require coordinated
erasure before activation. No production data are used by the tests.

The private admin account selects one exact user (by ID or via the existing
search), receives a summary and an expiring confirmation. The confirmation is
bound to that actor, target, creation timestamp, balance, job/account state
digest and a random nonce. It cannot be used on a new account with the same
Telegram ID. Self-deletion, other admins and bulk deletion are unavailable.

Eligible accounts have no payments, WATA or historical PayHot orders, known
checkout records, partner/referral obligations, active jobs, undelivered
results or pending outbound messages. All such cases fail closed. This
deliberately preserves payment idempotency and referral/accounting evidence
rather than destroying it with the user FK cascade. Handle those cases through
a separately reviewed accounting/minimization procedure, not by removing the
checks. A confirmed late new payment must be credited, not discarded.

The database deletion cascades User -> Job -> LLMCall and marketing consent /
attempt records. It removes target-owned non-FK ActivityEvent and AdminAction
rows. If the separate channel rewards migration is merged later, its FK must
cascade and the combined branch must test reward deletion explicitly. No
persistent target-identifying tombstone is kept. A fresh legitimate user
request may register again, using the then-current trial policy. Existing paid
orders never become eligible for deletion/replay.

The storage phase deletes only validated owned job UUID/date paths in
sources/results, their known variants, standalone edit-media under the exact
user ID, referenced independently uploaded music, owned work-area staging
folders identified by metadata and job-specific previews/cache. Foreign roots,
foreign key references, suspicious paths and unsupported versioned/remote
storage fail closed. Redis cleanup targets exact owned job progress/heartbeat/
result keys; unreferenced queue metadata retains its existing TTL. Global
broll/assets and shared catalog audio are untouched. Missing files on retry are
safe. If storage deletion fails, metadata remains for a retry; some files may
already be absent. Final success is logged only after the DB transaction
commits, under a random receipt with no target identification.

**Limits:** downloaded or sent copies outside ClipLy (Telegram messages and
Telegram Bot API cache, provider files), historical backups, technical logs,
anonymous orphan staging files without owner metadata, old versioned S3
objects/multipart uploads and remote worker mirror caches are not guaranteed
erased by this action. Their existing retention/deletion procedures remain
applicable. Do not describe this as erasing copies held by external services.
The in-app action affects the primary live store only and never changes another
user's payments, refunds or tokens. Confirm actual topology/storage type and
release gate before enabling.
