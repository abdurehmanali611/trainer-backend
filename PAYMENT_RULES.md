# Payment rules (clients and trainers)

One rule set decides who is asked to pay, when, and who is blocked. The code for
**clients** lives in `apps/fitness/payment_engine.py` and is copied byte-for-byte to
`trainer-client/BackEnd/apps/core/payment_engine.py`. Change both together; each repo
has the same tests.

```bash
# trainer backend
python -m unittest discover -s apps/fitness/tests -p "test_payment_engine.py"
DB_NAME= DATABASE_URL=sqlite:///:memory: python manage.py test apps.fitness.tests
# client backend
python -m unittest discover -s apps/core/tests -p "test_payment_engine.py"
```

## What a client is (`status_kind`)

| Kind | When |
|---|---|
| `illustration` | `mode == "illustrative"` — never pays, never asked, never blocked |
| `trial` | a free-trial period (`is_trial`) covers today |
| `discount` | a non-trial period with amount > 0 covers today |
| `paid` | none of the above — pays through the payment instruction's cycle |

A non-trial period with amount 0 is legacy and ignored. A deactivated client keeps its
kind, is never asked and never blocked.

## The model: segments on a calendar

A client's life is a sequence of **segments**: a free trial, a discount, or one billing
cycle of the payment instruction (monthly / quarterly / half-yearly / yearly / custom
range). The rules below hold for **every** cycle length, not only monthly.

Every payment has a **deadline day — the day "0 days remain"**:

* **Post-paid**: the last day of the segment being paid for.
* **Prepaid**: the last day of the segment *before* the one being paid for (the day the
  new one is about to begin).

`start_ask_days` — the request (warning + payment portal) opens that many days before the
deadline ("5 days remaining" = 5). It never opens before the segment it belongs to exists.
`grace_days` — the app stays open that many extra days. An unpaid client is **blocked from
`deadline + grace_days`** until a payment is approved (grace 0 = on the deadline day itself).

## What counts as already paid

| | Prepaid | Post-paid |
|---|---|---|
| New client's first cycle | **assumed paid** (that's what prepaid means) | asked near its end |
| Free trial | nothing was paid → the **first paid cycle is asked near the end of the trial** (deadline = the trial's last day) | nothing asked; the cycle after it is asked at its end |
| Discount | the discounted price **counts as already paid**; the **next full-price cycle is asked near the end of the discount** | the discounted price is asked once, near its end |

After a trial or discount ends, the cycles **restart from scratch** the next day. Nothing is
asked at a boundary where another period continues straight on.

A payment is covered once an invoice for it is `paid` or `forgiven`. A submitted payment that
is still pending does **not** unblock the client — the trainer's approval does. The invoice for
a payment is created (once) when the client first needs to pay it; prepaid discounts create no
invoice.

Example — monthly, ask 5, grace 0, prepaid:

* New client created 1 Jan: January is assumed paid. Asked from 26 Jan (5 days remaining) for
  February; blocked 31 Jan (0 days remaining) unless approved.
* Free trial 1–14 Mar: asked from 9 Mar (5 days remaining of the trial) for the first paid month
  (15 Mar–14 Apr); blocked 14 Mar unless approved.
* Discount 1–30 Apr: counts as paid; asked from 25 Apr for the next full-price month; blocked
  30 Apr unless approved.

## Client list filters (`GET /api/clients/?bucket=…`)

`all`, `active`, `deactivated`, `paid`, `trial`, `illustration`, `blocked` (`discount` also works).
They overlap on purpose. `paid`/`trial`/`illustration`/`blocked` only include active clients.

## Trainer platform (Apex) payments — `apps/platform_billing/services.py`

* Free trial: warning **10 days** before it ends (`TRIAL_NOTICE_DAYS`).
* Quarterly (90 days): payment window and warning open **7 days** before the quarter ends
  (`PAYMENT_WINDOW_DAYS`); after the last day the trainer is blocked until a payment is approved.
* The warning messages carry the actual dates.

## Operations

```bash
python manage.py payment_cycles_report            # read-only: who is asked / blocked today
python manage.py backfill_illustration            # dry run: clients with no instruction
python manage.py backfill_illustration --apply    # make them illustration clients
```

Run the report **before deploying** so trainers can be warned about clients who will be
asked to pay or blocked under these rules.
