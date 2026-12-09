# Care Razorpay

[![Release Status](https://img.shields.io/pypi/v/care_razorpay.svg)](https://pypi.python.org/pypi/care_razorpay)
[![Build Status](https://github.com/ohcnetwork/care_razorpay/actions/workflows/build.yaml/badge.svg)](https://github.com/ohcnetwork/care_razorpay/actions/workflows/build.yaml)

Care Razorpay is a plugin for care to integrate Razorpay payment gateway.

## Local Development

To develop the plug in local environment along with care, follow the steps below:

1. Go to the care root directory and clone the plugin repository:

```bash
cd care
git clone git@github.com:ohcnetwork/care_razorpay.git
```

2. Add the plugin config in plug_config.py

```python
...

care_razorpay_plugin = Plug(
    name="care_razorpay", # name of the django app in the plugin
    package_name="/app/care_razorpay", # this has to be /app/ + plugin folder name
    version="", # keep it empty for local development
    configs={}, # plugin configurations if any
)
plugs = [care_razorpay_plugin]

...
```

3. Tweak the code in plugs/manager.py, install the plugin in editable mode

```python
...

subprocess.check_call(
    [sys.executable, "-m", "pip", "install", "-e", *packages] # add -e flag to install in editable mode
)

...
```

4. Rebuild the docker image and run the server

```bash
make re-build
make up
```

> [!IMPORTANT]
> Do not push these changes in a PR. These changes are only for local development.

## Production Setup

To install care razorpay, you can add the plugin config in [care/plug_config.py](https://github.com/ohcnetwork/care/blob/develop/plug_config.py) as follows:

```python
...

care_razorpay_plugin = Plug(
    name="care_razorpay",
    package_name="git+https://github.com/ohcnetwork/care_razorpay.git",
    version="@master",
    configs={},
)
plugs = [care_razorpay_plugin]
...
```

[Extended Docs on Plug Installation](https://care-be-docs.ohc.network/pluggable-apps/configuration.html)

## Configuration

The following configurations variables are available for Care Razorpay:

- `RAZORPAY_KEY_ID`: Razorpay API key
- `RAZORPAY_KEY_SECRET`: Razorpay API secret
- `RAZORPAY_WEBHOOK_SECRET`: Razorpay webhook secret
- `RAZORPAY_POLLING_ENABLED`: Enable the Celery status-polling task (default `False`; set `true` in the environment to turn it on)
- `RAZORPAY_POLLING_INTERVAL`: Polling interval in seconds (default `10`)
- `RAZORPAY_PAYMENT_MAX_AGE`: Seconds a payment link stays payable when the
  request gives no `expires_at` (default `3600`, minimum 15 minutes per Razorpay)
- `RAZORPAY_EXPIRY_GRACE_SECONDS`: Keep polling this long after the link expiry
  for a last-second payment (default `900`)
- `RAZORPAY_EXPIRY_HARD_CAP_SECONDS`: If Razorpay stays unreachable, expire the
  payment (flagged for review) this long after the deadline (default `86400`)
- `RAZORPAY_UNREACHABLE_BACKOFF`: Leave a payment alone this long after Razorpay
  failed to answer about it (default `120`)
- `RAZORPAY_REQUEST_TIMEOUT`: Seconds Razorpay may take to answer one API call,
  after a 3 second connect (default `8`)
- `RAZORPAY_QR_TRANSFER_ENABLED`: Transfer each captured QR code payment to the
  facility's Route account (default `False`; see below)
- `RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS`: Failed tries after which a transfer is
  left for a person to look at (default `5`)
- `RAZORPAY_QR_TRANSFER_RETRY_INTERVAL`: Seconds between sweeps for transfers
  that have not gone through (default `300`)
- `RAZORPAY_QR_TRANSFER_MAX_AGE`: Never make a new transfer for a payment
  captured longer ago than this many seconds (default `86400`)

The plugin will try to find the API key from the config first and then from the environment variable.

### Payment link expiry

Every payment link is created with a Razorpay `expire_by` — either the
`expires_at` passed to `POST /api/care_razorpay/payment_link/` (at least 15
minutes ahead) or now + `RAZORPAY_PAYMENT_MAX_AGE`. The value Razorpay reports
back is stored on the payment as `expires_at`. The polling task checks each open
payment until then, gives it one final check after the expiry and marks it
`expired`. A `payment_link.paid` webhook still settles a locally expired payment.

### QR codes

`POST /api/care_razorpay/qr_code/` gives an invoice one live QR code at a time:

- If the invoice has an active QR code for the same usage and amount, Razorpay
  is asked about it and it is returned with `200` instead of a new one (`201`).
- If that QR code has a payment that was not recorded yet, the payment is
  recorded and the QR code is returned with `200`; it is not replaced. A closed
  QR code whose payments are all recorded already is replaced.
- If Razorpay refuses to show that QR code (one created with other API keys,
  for example), a new one is created. If Razorpay does not answer, nothing is
  created: the QR code may have been paid.
- A QR code for another usage or amount is replaced, and closed at Razorpay
  once the new one is saved. If the close fails the old QR code stays `active`
  and an error is logged.
- A second create for the same invoice while one is in progress gets `423`.
  Razorpay taking too long to answer gets `503`.
- `closes_at` is accepted for single use QR codes only, and must be at least 2
  minutes ahead.

### Route transfers for QR code payments

A payment link carries its Route transfer in the order Razorpay creates for it.
A QR code has no order, so its payments stay in the main Razorpay account
unless `RAZORPAY_QR_TRANSFER_ENABLED` is on. With it on, each captured QR code
payment is transferred in full to the facility's enabled Razorpay account,
after the payment has been recorded. A transfer that fails never undoes the
record of the payment; it is retried by a periodic task. A run of that task
stops early only while Razorpay is not answering; a transfer Razorpay refuses
does not hold up the others.

A transfer Razorpay already has for the payment is taken up instead of making a
second one. No transfer is made, and the QR code is flagged for review, when
the facility has no enabled Razorpay account, the amount is under 1 rupee, the
payment is older than `RAZORPAY_QR_TRANSFER_MAX_AGE`, or
`RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS` tries have failed. Payments recorded while
the setting was off are not transferred when it is turned on.

### Payments that need review

Money that reached Razorpay is always recorded against the invoice, exactly once.
When something about it is off, the payment is still recorded and flagged:
`needs_review` and `review_reason` are set on the payment link or QR code, the
reasons are appended to the payment's note ("Needs review: ...") and logged as
an error. This happens when

- the payment is larger than what was still outstanding on the invoice,
- the invoice is no longer `issued`,
- the link was paid after it had expired, been cancelled or been replaced,
- an ABDM scan-and-pay order was open for the invoice, or its link was paid
  after another payment had already closed the order.

A request that reaches a payment another request is still settling gets `423`
(or, for a webhook, is stored and replayed) instead of waiting.

## Razorpay POS

A cashier can send an invoice's amount to a Razorpay POS terminal (the POS
Bridge, Ezetap `p2padapter` API) and CARE records the payment once the
customer pays on the terminal. CARE calls the vendor's pay, status and cancel
endpoints; it never receives callbacks.

### POS settings

None of these is required. POS is off for a facility until there is a base URL
and either deployment credentials or the facility's own.

- `RAZORPAY_POS_BASE_URL`: the POS Bridge host, for example the vendor's demo
  host while testing (default empty: POS is off)
- `RAZORPAY_POS_USERNAME`, `RAZORPAY_POS_APP_KEY`, `RAZORPAY_POS_ORG_CODE`: the
  deployment's credentials (default empty). The org code is sent with the push
  only, as the vendor documents it.
- `RAZORPAY_POS_CANCEL_PATH`: path of the cancel call (default
  `/api/3.0/p2padapter/cancel`)
- `RAZORPAY_POS_REQUEST_TIMEOUT`: seconds the vendor may take to answer a push,
  a cancel or a background status call, after a 3 second connect (default `8`;
  a status call made for a browser waits 4 seconds)
- `RAZORPAY_POS_POLLING_ENABLED`: run the background poller (default `True`)
- `RAZORPAY_POS_POLL_INTERVAL`: seconds between poller runs (default `10`)
- `RAZORPAY_POS_STATUS_MIN_INTERVAL`: at most one status call per payment this
  often, however many browsers ask (default `5`)
- `RAZORPAY_POS_PAYMENT_TIMEOUT`: a payment still waiting this many seconds
  after the push is cancelled (default `150`)
- `RAZORPAY_POS_NOT_FOUND_GRACE`: seconds the vendor may not know a request it
  just accepted (default `30`)
- `RAZORPAY_POS_HOLD_HARD_CAP`: seconds after the push at which a terminal and
  its invoice are freed even if the vendor never answered; the payment is
  flagged for review (default `600`)
- `RAZORPAY_POS_WATCH_GRACE`, `RAZORPAY_POS_WATCH_HARD_CAP`: how long a closed
  payment is still asked about, so that a late success is recorded (defaults
  `900` and `86400`)

The poller is registered only when polling is enabled and the base URL is set.
Without it, terminals are still freed on time: the time-based changes run
whenever a page asks about the payments.

### Credentials and terminals

- A superuser can give a facility its own username, app key and org code
  (`PUT /api/care_razorpay/pos_config/<facility id>/`); they replace the
  deployment's for that facility. The app key is write-only: it is never
  returned, logged or written to the audit log. Leave it out of a later `PUT`
  to keep it. Credentials cannot be changed or removed while a POS payment in
  the facility is in progress (`409 pos_payments_in_flight`).
- Users who can change the facility register its terminals
  (`/api/care_razorpay/pos_terminal/`): a name, the type (`android` or
  `soundbox`), the serial number, and an optional location. A serial number
  can be registered once per type across the deployment, whatever its case.
  Serial number and type cannot be changed afterwards; remove the terminal and
  register it again. Only a superuser can set the account label, which selects
  the account the vendor settles to, or remove a terminal that has one. A
  terminal in use cannot be removed.
- Users who can record payments see the active terminals, without serial
  numbers, and collect on them (`/api/care_razorpay/pos_payment/`). Users who
  can read or record payments see an invoice's POS payments.

### How a POS payment is recorded

- The amount is checked against the invoice's outstanding balance and saved
  before anything is sent, so every push has a record. A terminal and an
  invoice take one payment at a time.
- The vendor is asked for the status by the open payment sheet and by the
  poller, and the payment is recorded by whichever sees it paid first, exactly
  once. Only an `AUTHORIZED` status counts as paid.
- The payment is recorded on the invoice as a `deposit`, with the vendor's
  transaction id as the reference number, its auth code as the authorization,
  the method from the mode the customer used (credit card `ccca`, debit card
  `debc`, UPI and Bharat QR `ddpo`, cash `cash`, cheque `chck`, anything else
  `debc`), the cashier as its creator and the terminal's location. The card
  and transaction details are under `extensions["care_razorpay__pos"]` of the
  payment reconciliation; they cannot be written through the core API.
- The invoice is not marked balanced by the server.
- A cancel only asks the vendor to withdraw the request: a customer who has
  paid already is still recorded. CARE cancels a request that is still waiting
  after `RAZORPAY_POS_PAYMENT_TIMEOUT`. A payment the vendor reported paid is
  never cancelled, even while CARE cannot record it yet.
- No patient details are sent to the vendor; only the invoice number goes with
  the amount, with any character other than letters, digits, spaces, `_` and
  `-` sent as `-`. Of the vendor's answer only the transaction id, RRN, auth
  code, payment mode, card brand, card type, last four card digits, TID, MID,
  the payment time and the vendor's own summary of the status
  (`abstractPaymentStatus`, which decides nothing) are kept. The summary is not
  written to the payment on the invoice.

### POS payments that need review

A POS payment is never left unrecorded because something about it is odd: it
is recorded and flagged. `needs_review` is set on the POS payment and its
`review_reason` lists one reason per line. The reasons found when the payment
is recorded are also appended, as sentences, to the note of the payment on the
invoice. The first four below, where money may be at risk, are logged as
errors; the others as warnings.

| Reason | Meaning |
|---|---|
| `push_unconfirmed` | It is not known whether the request reached the terminal. Check the terminal before collecting again. |
| `expired_unconfirmed` | The vendor never confirmed the outcome before `RAZORPAY_POS_HOLD_HARD_CAP`; the terminal and invoice were freed. |
| `settlement_failed` | The vendor reported the payment but CARE could not record it yet. It is retried; new POS payments on the invoice are refused until it is recorded. |
| `settlement_conflict` | The vendor's transaction is already recorded for another POS payment. |
| `request_mismatch` | The vendor answered about another request; nothing was recorded from it. |
| `request_not_found` | The vendor stopped knowing the request. |
| `already_recorded` | The transaction was recorded on the invoice before; that record was linked. |
| `paid_after_close` | The payment was reported after CARE had closed the request (cancelled or expired). |
| `reference_mismatch` | The vendor reported another reference for the payment. |
| `vendor_amount_missing` | The vendor did not report the amount paid, so the amount requested was recorded. |
| `vendor_amount_differs` | The vendor reported a different amount; that amount was recorded. |
| `tip_or_cashback` | The vendor reported a tip or cashback. |
| `currency_not_inr` | The vendor reported a currency other than INR. |
| `message_code_unexpected` | The vendor reported the payment without saying the transaction was done. |
| `mode_differs` | The customer paid with another mode than the one requested. |
| `payment_mode_unknown` | The vendor did not report how the customer paid, so the payment was recorded as paid by debit card (`debc`). |
| `txn_id_missing` | The vendor reported no transaction id, so the request id was recorded. |

The writer shared with payment links and QR codes adds its own reasons, as
sentences: more than the outstanding balance, an invoice that is no longer
issued, an open ABDM scan-and-pay order.

## License

This project is licensed under the terms of the [MIT license](LICENSE).

---

This plugin was created with [Cookiecutter](https://github.com/audreyr/cookiecutter) using the [ohcnetwork/care-plugin-cookiecutter](https://github.com/ohcnetwork/care-plugin-cookiecutter).
