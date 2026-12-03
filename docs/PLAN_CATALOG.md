# Persistent plan catalog and vehicle capacity

`utils.plans` exposes the existing catalog display helpers and the approved editing seam:

```python
from utils import plans, store
store.init_db()
plans.save_plan(
    'plus-three-day', tier='plus', density='shared', seat_count=3,
    duration_days=1, amount_minor=300, currency='CNY', listed=True,
)
```

Run this only against the intended local fleet database. `plan_id` is an opaque identifier; no new ID grammar is required. `save_plan` accepts `duration_days` (not `days`). Returned detail uses `days` and includes `seat_count`, integer `amount_minor`, `currency`, `version` and `listed`. Human display fields remain available. Fractional display prices are exact two-decimal strings so the result can safely round-trip through JSON; financial computations use integer minor units.

Supported durations are 1, 7, 30, 90 and 365 rolling days. `solo` requires one seat; new `shared` offers require at least two. Amounts are positive integers in CNY. For listed offers with the same tier, density and N, a longer term must have a strictly lower daily rate. Validation and version increment occur in one SQLite transaction; a failed edit leaves the prior offer intact. IDs that resemble a legacy ID still resolve to stored terms, not an independent parser's interpretation.

At first catalog access, the existing twelve Plus/Pro × shared/solo × day/week/month offers are imported without changing their established prices or IDs. The then-configured legacy shared capacity is frozen and persisted, including an old zero/unconfigured value. Changing the global capacity later does not resize these offers. An administrator can explicitly edit offers using `save_plan`; creating quarter/year and other N offers uses the same seam. They are not automatically invented or assigned unapproved sales prices. Existing legacy shared-one configurations remain interpretable, while new edits enforce shared N ≥ 2. Tables and the migration marker are durable; restarting does not recreate defaults or relist hidden offers.

The one-time initialization also fills missing legacy order term snapshots from the original catalog before any edits. It preserves stored amounts, paid states, receipt facts and time boundaries. Initial setup is performed before seat/order writer transactions, so cold legacy routing does not recursively acquire a second SQLite writer. Once initialized, ordinary catalog reads do not initialize again.

A new checkout's atomic Hold freezes the server-selected price, currency, tier, density, duration, N and catalog version on the order. Browser fields are not authority. Existing non-checkout legacy order creation keeps its supplied financial amount, retaining old migration/test paths. Existing order resumes and both receipt-backed and legacy settlement read frozen terms; editing or unlisting the offer cannot change an already-created order's promise. `all_plans()` hides unlisted offers, but `plan_detail()` remains available for historical display. New orders for unlisted offers are rejected.

The first live Hold chooses the vehicle's N. Its `vehicle_sizes` row is keyed by stable account ID and survives credential rotation. Three-person and five-person offers cannot share an occupied account, but the same N can combine any approved durations. Allocation checks and writes use the same SQLite transaction, including competing first Holds. Formal active and retained seats plus pending/paid Holds count toward capacity; trial bindings do not. A cancelled/expired final Hold or released final seat makes the vehicle eligible for a new N without waiting for a cleanup worker. The account remains in the common tier pool; it is not permanently assigned to an SKU.

A same-tier renewal retains its entitlement, account and seat generation, and does not reserve a second place. Pending purchases and paid retained terms also prevent a same-tier buyer from silently changing N or shared/solo mode while that promise remains live, even if another account is empty. A replacement vehicle requires a separate explicit product/admin flow. Memory and account-health checks remain unchanged.

The storefront selects persisted opaque IDs across tier, N and all five supported durations. Its capacity query and checkout cycles use the selected N. Unlisted offers cannot create new checkouts, but existing pending orders resume using frozen terms. `plans.order_detail(order)` supplies snapshots to checkout, Dashboard, wallet, order detail and payment result. New checkout intents bind product version, N, days, price and currency; any edit requires a fresh preview. A concurrent edit between intent verification and order creation expires the changed order before initiating payment.

`GET /admin/catalog` and `POST /admin/catalog/save` provide a real operator path. The form accepts `plan_id`, `tier`, `density`, `seat_count`, `duration_days`, `amount_minor`, `currency=CNY`, `listed=true|false`, `confirm=1`, and the standard `csrf_token`. It requires administrator authentication, CSRF and explicit confirmation. Validation or storage failures return errors without claiming a successful save. Existing IDs are edited in place; hiding or relisting increments the version. The interface follows approved direction A with responsive user selects and an administrator list/editor.

Integration requirement: `app.py` must import `gateway.admin_catalog` beside the existing admin modules before the catch-all. That single registration change is owned by the integration Leader, outside this UI job. Explicitly importing the module verifies its routes, but does not replace the required application registration. No namespace-package side effects were introduced.

Local verification (synthetic accounts, temporary SQLite and no real payment/network calls):

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_005_catalog.py \
  tests/test_plan_catalog.py tests/test_vehicle_capacity.py \
  tests/test_order_capacity_reservations.py tests/test_checkout_capacity.py \
  tests/test_seat_activation.py tests/test_seat_health_capacity.py \
  tests/test_capacity_account_identity.py tests/test_entitlement_store.py \
  tests/test_seat_release_and_denial_metrics.py tests/test_trial_capacity_policy.py \
  tests/test_billing_cycles.py tests/test_payment_http.py tests/test_payment_time.py
```

The independent suite includes concurrent conflicting first Holds, cold-process catalog reload, tampered checkout fields, mixed-term N-person vehicles, price/size/term edits before payment, and renewals on a full car. It does not claim real-provider payment proof or browser/UI acceptance.


UI verification: `tests/acceptance/chatshare/test_tc_005_catalog_pages.py`, `tests/test_catalog_pages.py`, `tests/test_checkout_intent.py` and `tests/test_checkout_capacity.py`. Local browser evidence is kept outside Git in `work/catalog-ui-evidence/`: desktop/mobile store, checkout and admin screenshots. The QA host uses synthetic accounts, local mock payment and explicit catalog-route mounting; it does not prove external payment or production deployment.
