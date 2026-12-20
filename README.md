# CrossVault

CrossVault is a proposed feature inside Demo Bank. This local simulation uses fictional cards and balances. Never enter real payment details or a CVV.

## Start here

For an existing Windows installation, open three PowerShell terminals in the project root and run one line in each. Keep the terminals open. For a new installation, follow [Run locally](#run-locally) first.

```powershell
.\scripts\start_mailpit.ps1
.\.venv\Scripts\python.exe -m uvicorn crossvault.main:app --app-dir src --host 127.0.0.1 --port 8004
.\.venv\Scripts\python.exe -m uvicorn globecart.main:app --app-dir src --host 127.0.0.1 --port 8005
```

1. [Register at Demo Bank](http://127.0.0.1:8004/register) with a fictional address such as owner@example.test. Issue a card in **My cards** and copy the number while it is visible. Keep protection on.
2. [Register separately at GlobeCart](http://127.0.0.1:8005/register). Buy the HomePod mini from the US merchant with your demo card. The seeded total is ₹10,050 including shipping. The item ships from India, but the acquiring country is the US.
3. Open the alert in [Mailpit](http://127.0.0.1:8025/). Sign in to the bank if prompted, approve one retry, then resubmit the same GlobeCart order within ten minutes. The first attempt stays declined. Only the successful retry moves money.
4. Check the [balance and ledger](http://127.0.0.1:8004/customer), [payment history](http://127.0.0.1:8004/customer/transactions) and [email alerts](http://127.0.0.1:8004/customer/security). Filter history by merchant, status or payment type. A used approval links to the retry result. Email status records whether the mail server accepted the message.

The seed provides products, merchants, issuer mappings and account setup. Create your own logins so there is no shared demo password. All prices and funds are simulated.

## Two local websites

- [Demo Bank and CrossVault](http://127.0.0.1:8004/) handles bank sign-in, cards, protection settings, account balances, activity and administration.
- [GlobeCart](http://127.0.0.1:8005/) has its own registration, catalog, cart and order history. Create a shopping login even if you already have a bank account.

Both FastAPI processes use the same local PostgreSQL database. They use separate identity tables, cookie names and signing keys. Browsers send cookies to both ports on the same host, so run only trusted local services. This is a simulation on one machine.

GlobeCart sends requests through a simulated card network to Demo Bank. Demo Bank now makes a decision on each new request. Eligible payments move fictional funds. Domestic and merchant-requested OTP payments work through a local test inbox. Protected international attempts without merchant OTP are declined and queued for review. The cardholder receives an email alert and can approve one retry or reject the request and freeze the card. The old combined checkout runs only in regression tests. Existing bank activity and legacy carts remain in the database. Shopping accounts start with empty carts, even when the email matches a bank account.

## Demo Bank accounts and ledger

The customer dashboard reads the stored INR balance and shows the ten most recent ledger entries.
Each customer starts with ₹1,00,000 in simulated funds. Merchant accounts start at zero.
The opening balance is initial demo funding. Older purchases are preserved in activity and are never charged retroactively.

New registrations, new merchants and the demo seed create their accounts automatically.
For an existing installation, run these commands once from the project root to link existing cards.
Repeating setup preserves balances.

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe scripts\setup_accounts.py
```

The internal settlement service locks the payment, order and accounts, then records equal debit and credit entries.
The caller owns the database transaction so verification and settlement can commit together.
GlobeCart does not post directly to this ledger.
Run `python -m pytest tests/test_ledger.py -q` to exercise transfers using isolated PostgreSQL test data.

## Demo Bank cards

Open **My cards**, choose an optional nickname and select **Issue demo card**.
Demo Bank creates a fictional India-issued debit card linked to your existing INR balance.
Issuing more cards does not add funds. The full number appears on the issuance receipt only.
Copy the fictional number for the GlobeCart payment form. If you missed it, issue another demo card.
For an existing installation, the account setup command above also prepares the fictional issuer.

- **Freeze card** blocks saved and manually entered payments, closes pending verification requests and revokes unused approvals.
- **Unfreeze card** allows new attempts. Previously cancelled requests stay closed.
- **Deactivate** removes a card from checkout. Reactivating a frozen card preserves its freeze.
- **CrossVault protection** starts on for each issued card. Changes are saved independently and recorded in **Security**.
  Turning protection off allows eligible international payments without merchant-requested OTP to settle immediately. Changing protection revokes outstanding reviews for that card.
- **Register a fictional test card manually** remains available for testing other simulated issuing countries.

## Stack

- Python 3.11 or newer
- FastAPI and Uvicorn
- SQLAlchemy 2
- PostgreSQL with Psycopg 3
- Jinja templates and plain CSS/JavaScript

All software in this project can be run locally without a paid service.

## Run locally

1. Install Python and PostgreSQL locally. If you use the existing PostgreSQL service on Windows, confirm it is running.
2. From the project root, run the local database setup helper. It prompts for the PostgreSQL administrator password without echoing it, creates the `crossvault` role and database, generates a separate application password, and writes the ignored `.env` file. The administrator password is not saved.

   ```powershell
   .\scripts\setup_database.ps1
   ```

   If your PostgreSQL administrator uses a different username, pass it with `-AdminUser`.

3. Create and activate a virtual environment from the project root:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

4. Install the packages:

   ```powershell
   python -m pip install -r requirements.txt
   ```

5. Create or update the database tables from the versioned migrations:

   ```powershell
   .\.venv\Scripts\alembic.exe upgrade head
   ```

6. Seed or refresh the fictional banks, BIN/IIN mappings, merchants, and products. Repeating the seed refreshes fictional bank references and fills missing demo listings. It preserves existing merchant OTP preferences and edited product prices.

   ```powershell
   .\.venv\Scripts\python.exe scripts\seed_demo.py
   ```

7. Start the local test inbox in its own PowerShell window. On Windows x64 the setup script downloads [Mailpit](https://mailpit.axllent.org/docs/install/) v1.34.1, verifies the published SHA-256 digest and extracts it under the ignored `instance` directory. Run setup once, then start the inbox each time you run the demo.

   ```powershell
   .\scripts\setup_mailpit.ps1
   .\scripts\start_mailpit.ps1
   ```

   On other systems install Mailpit from its official distribution and run `mailpit --listen 127.0.0.1:8025 --smtp 127.0.0.1:1025`. Keep both ports on loopback.

8. In one PowerShell window at the project root, start Demo Bank.

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn crossvault.main:app --app-dir src --host 127.0.0.1 --port 8004
   ```

9. In another PowerShell window at the same root, start GlobeCart.

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn globecart.main:app --app-dir src --host 127.0.0.1 --port 8005
   ```

Both sites expose `/health`. Demo Bank also exposes `/health/database`. If changing ports, set `BANK_URL` and `SHOP_URL` in the local `.env` to match. Restart both processes after configuration changes.

## Try the split sites

1. Sign in to [Demo Bank](http://127.0.0.1:8004/customer/cards), issue a fictional card and copy its number from the one-time receipt.
2. Register separately at [GlobeCart](http://127.0.0.1:8005/register). Choose a product and add it to the cart.
3. Review the total including shipping. Select **Save order and continue**, enter the fictional number and submit the payment.
4. For a domestic purchase, open the [local inbox](http://127.0.0.1:8025/). Find the message addressed to the **registered cardholder**. Check the merchant, total, last four digits and payment reference. Sign in to [Demo Bank → Verify](http://127.0.0.1:8004/customer/verification), enter the code and press **Verify and pay**. Opening an email link alone cannot authorize a payment. Refresh the GlobeCart order to see the result.
5. Compare the result in [GlobeCart orders](http://127.0.0.1:8005/orders) with [Demo Bank activity](http://127.0.0.1:8004/customer/transactions). The bank dashboard shows the balance and ledger.
6. Orders submitted before automatic decisions were enabled remain unpaid. Withdraw those older pending requests and submit a new one to use the current rules.

## Email delivery

The default `BANK_MAIL_MODE=mailpit` sends only to the local SMTP listener on port 1025. Even an address ending in gmail.com goes into Mailpit. Anyone with access to the local inbox can read all demo messages. Use fictional identities and keep the inbox private. The application stores a keyed code digest and delivery metadata. The email itself contains the code. If delivery fails, the attempt closes without a debit. Start the inbox and submit a fresh request.

To deliberately send real email instead, set these values in your private `.env` and restart both websites. Use a dedicated Gmail sender with two-step verification and an app password. Never put a regular Gmail password in this file or share the file. Only use recipient addresses you control or have permission to contact.

```dotenv
BANK_MAIL_MODE=smtp
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=your-sender@gmail.com
SMTP_PASSWORD=your-app-password
SMTP_FROM_EMAIL=your-sender@gmail.com
```

Port 587 uses STARTTLS. Port 465 uses implicit TLS. Set `BANK_MAIL_MODE=mailpit` and restart both sites to return to local testing.

## Try each bank decision

Use an India-issued card. The examples assume the default merchant settings.

| Purchase | Bank decision |
|---|---|
| India hand blender, either protection setting | Requires bank OTP before the balance check. |
| UK iPad mini, merchant requests OTP | Requires bank OTP even with protection off. |
| US HomePod mini, protection on | Declines with **Approval required**, emails the owner and waits for review. |
| US HomePod mini, protection off | Checks funds and transfers ₹10,050 if available. |
| Any otherwise eligible payment exceeding the available balance | Declines for insufficient funds. Neither balance changes. |

For a visible transfer, use a dedicated fictional test card, turn its protection off in **My cards**, and submit the US order. Turn protection back on afterwards. Changing the setting does not resubmit a declined payment. Only a fresh payment request can move money.

The bank service checks hashed six-digit codes, five-minute expiry and a three-attempt limit. An expired code or three failed attempts closes that payment request. Retry the order to get a fresh code. The approval service consumes an existing grant only on a matching retry for the same order, card, merchant, amount and currency within ten minutes. A retry uses the grant even if funds are insufficient. Automated tests capture outgoing messages and exercise signed-in decisions inside isolated test databases.

Run `python -m pytest tests/test_decisions.py -q` to check these rules, rollback and concurrent retries.

## Demonstrate CrossVault approval and rejection

1. Use a fictional India-issued card with protection on. Order the HomePod mini from the US merchant with **Merchant requests OTP** set to **No**. The first attempt is declined even though the item ships from India.
2. Open [Mailpit](http://127.0.0.1:8025/) and follow the alert addressed to the bank cardholder. Sign in to Demo Bank if prompted. You can also open [Approvals](http://127.0.0.1:8004/customer/approvals) directly. Reading the message and opening its link never authorize payment.
3. Confirm the merchant, total and last four digits. Select **Approve one retry**. The original attempt stays declined and both balances remain unchanged.
4. Follow **Return to GlobeCart order**. Use the shopping account that owns the order, enter the same fictional card and retry within ten minutes of approval. Check the new payment result and bank ledger. An expired approval requires a new review.
5. For the stolen-card scenario, start a second order, open the new review and choose **Reject and freeze card**. Later attempts are blocked. Unfreeze in **My cards** when ready. Old approvals and cancelled codes remain invalid.

The bank sends one alert per open review. If delivery fails, the review remains accessible in Demo Bank and a fresh matching checkout can retry delivery. Concurrent decisions are serialized. Only the first valid decision takes effect.

Run `python -m pytest tests/test_reviews.py -q` for the email link, access controls, retry, expiry, rejection, freeze and concurrent decision tests.

## Simulated network

The two websites share an in-process Python network module and PostgreSQL. The network needs no external gateway. Mailpit runs separately to receive test messages. The network forwards a keyed card fingerprint to the bank intake service. The shop never calls CrossVault protection logic. A shopping identity owns the order, while the registered card determines the bank account. Their email addresses may differ.

- `POST /orders/{reference}/payment` accepts a fictional card number, a CSRF token and a signed checkout form. The form expires after 15 minutes. This lifetime applies only to submitting a request.
- The bank locks the order, checks the saved items plus shipping, and records the merchant, currency, countries and OTP preference. A frozen or inactive card is declined. An unknown number cannot be routed to a cardholder.
- Repeated submissions of one form reuse the same request. Competing forms cannot create two pending requests. Refresh the order to review changed details.
- `POST /orders/{reference}/payment/{attempt}/withdraw` closes only a pending request and invalidates any outstanding code. It cannot reverse a completed payment.
- `POST /customer/payments/{public_id}/verify` on Demo Bank checks the signed-in cardholder, CSRF token, code, deadline and attempts before settlement.
- The shop receives a reference, status and limited decision reason. The full card number is never persisted. The bank's legacy OTP handler excludes network transactions.

Run `python -m pytest tests/test_network.py -q` for routing, ownership, replay and concurrency checks in isolated PostgreSQL schemas.

## International catalog

GlobeCart includes 12 example listings across phones, audio, laptops, tablets and appliances. Product images are bundled locally. See the [image sources](src/globecart/static/products/SOURCES.md). Prices, availability and shipping routes are fictional. The **Outside India** filter selects foreign shipping origins and makes no claim about real Indian retail availability.

Use **Category**, **Ships from** and **Merchant country** together to find examples. Shipping is charged per unit. Each merchant has a separate order total. Changing a listing after an order is saved leaves its item and shipping amounts intact.

| Example | Ships from | Acquiring country | Merchant requests OTP | Delivered demo total |
|---|---|---|---|---|
| Hand blender | India | India | Yes | ₹2,298 |
| AirPods Max | United States | United States | No | ₹41,700 |
| iPad mini | United Kingdom | United Kingdom | Yes | ₹38,850 |
| HomePod mini | India | United States | No | ₹10,050 |

The HomePod example illustrates why shipping location is separate from payment classification. For an India-issued card, the US acquiring country makes this an international payment even though delivery starts in India.

In Demo Bank administration, use **Catalog → Edit** to set the seller, origin and per-item shipping cost. A listing needs an active merchant, matching currency and shipping origin to appear. Use **Merchants → Edit** to change **Merchant requests OTP**. New demo data sets the US merchant to No and the others to Yes. Existing preferences survive reseeding, so check this setting when upgrading. The preference is visible on product pages. Demo Bank enforces this preference on new international requests.

## Regression checks

Install the development test dependencies and run the suite from the project root. The database must be migrated and seeded first; the tests create uniquely named temporary accounts and clean them up.

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

### Repeat the complete checkout

The normal suite captures mail in memory. To exercise real loopback HTTP and SMTP, start Mailpit, leave the bank in Mailpit mode and run the following from the activated environment.

```powershell
$env:CROSSVAULT_LIVE_TEST = '1'
try { python -m pytest -q tests/test_walkthrough.py }
finally { Remove-Item Env:CROSSVAULT_LIVE_TEST }
```

The walkthrough starts two temporary servers on available loopback ports, creates an isolated PostgreSQL schema, seeds it twice and registers separate users. It reads only messages for a unique fictional recipient and removes the messages it read. It checks three transfers totalling ₹51,198, the remaining ₹48,802 balance, matching ledger entries, insufficient funds and rejection followed by a frozen-card retry. Existing demo balances are untouched. Use the full suite for expiry, changing payment details, ownership, replay and concurrent submissions.

| Scenario | How to reproduce with the default seed | Expected result |
|---|---|---|
| Domestic | Buy one hand blender and enter the bank code | ₹2,298 settles once |
| International with OTP | Buy the UK iPad mini and enter the bank code | ₹38,850 settles once |
| Protected international | Follow the HomePod example above | Decline, review, retry and one debit |
| Unrecognized purchase | Start another US order and reject it in Approvals | Card freezes. Later attempts fail until you unfreeze it |
| Invalid permission | Wait ten minutes before retrying, change the total in a new order or try to reuse a permission | No payment can use that permission. The automated tests also change individual fields in isolation |
| Insufficient funds | Use an unfrozen card with the starting balance or less, order 50 hand blenders and verify the OTP | ₹114,900 exceeds the balance. Neither account changes |

For troubleshooting, check the database health endpoint, confirm Mailpit is running and check **Security & alerts** for failed delivery. A failed OTP delivery needs a new checkout attempt. A failed approval email still leaves a review in **Approvals**. The shared inbox, in-process network and fictional balances are for a single trusted local demo.

## Accounts and fictional cards

- Customers can create an account at `http://127.0.0.1:8004/register`. Customer registration cannot assign the administrator role. Their dashboard is at `/customer`, profile settings at `/customer/profile`, and security activity at `/customer/security`.
- Create an administrator from the project root with `python scripts\create_admin.py` after activating `.venv`. It asks for the name, email, and a 12+ character password through hidden prompts.

### Bank administration and cards

- Sign in at `http://127.0.0.1:8004/login`, then open **My cards**.
- Administrators can review system counts, customer accounts, masked cards, transactions, OTP request status, and the security log at `http://127.0.0.1:8004/admin`. Customer activation changes are recorded in the audit log; the portal does not reveal OTP codes or allow manual payment approval.
- Administrators can add, edit, and deactivate fictional catalog products at `http://127.0.0.1:8004/admin/products`. Deactivated products leave existing carts; historical transaction item snapshots stay intact.
- Administrators can add banks and BIN/IIN prefixes at `http://127.0.0.1:8004/admin/reference-data`. Deactivated banks or mappings block new card registration and checkout. Issuer identity fields on a mapping lock after cards have been registered against it; historical transaction country snapshots remain unchanged.
- Administrators can add and manage demo merchants at `http://127.0.0.1:8004/admin/merchants`. Merchant currency stays INR to match the current catalog. Country changes apply to new checkouts; existing transaction snapshots keep their original country and amount.
- Administrators can review date-filtered transaction counts, approval rate, approved value, merchant activity, and cross-border country pairs at `http://127.0.0.1:8004/admin/reports`, or download a CSV with the same date filter. The export omits customer and card details. These are simulated activity summaries, not settlement reports.
- Fictional card examples for registration are `9900011234567890` (India debit), `9900021234567890` (India credit), `9901011234567890` (US credit), `9902011234567890` (UK debit), and `9903011234567890` (Japan debit). These are simulation inputs only; the form never asks for a CVV.
- Card records persist only the last four digits and a keyed fingerprint. Keep the local `.env` private because its `SECRET_KEY` is used to derive those fingerprints.

## Safety boundaries

- Use fictional demo identities and card data only.
- Never enter real card numbers, CVVs, bank credentials, or personal payment details.
- No real transaction is authorized or sent.
- `.env` contains local credentials and is excluded from version control. Do not share or commit it.
- The database health endpoint runs a simple `SELECT 1` check and does not expose connection details.
