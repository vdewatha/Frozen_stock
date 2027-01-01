# Moving to a new Alpaca paper account

Alpaca cannot empty a paper account and keep its number. Starting again means a new account with new keys, and the
app refuses to mix two accounts: with new keys it stops with "Broker account identifier changed".

1. While the market is open and the old keys are still in place: press **Cancel and flatten**. It also sells
   the slow book. Press it again after ten minutes if something is still held.
2. Put the new account's key, secret and number in the secrets `PAPER_ALPACA_API_KEY`, `PAPER_ALPACA_API_SECRET` and
   `PAPER_BROKER_ACCOUNT_ID`, and publish.
3. As admin, send `POST /api/stock-paper/account-transition` with `{"reason": "..."}`. There is no button for it.
   The old account's orders, fills and holdings stay on record; figures, the slow book and its three good months
   start again from zero.
4. About fifteen minutes after the next open, press **Resume**. Before that the monitor has too few readings and
   refuses.

**The old account is already deleted, and the app still thinks it holds shares.** Step 1 is impossible then. Send step 3
with `{"reason": "...", "abandon_holdings": true}`. It works only when the keys belong to a different account.
