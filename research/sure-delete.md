# Research: does Sure REST support deleting a transaction?

Issue: #50 (wayfinder map #48). Source: Sure `main` branch, fetched 2026-12-29. Not verified against a live Sure instance.

## Answer

Yes. Sure exposes `DELETE /api/v1/transactions/:id`.

## Evidence

- Route: `resources :transactions, only: [ :index, :show, :create, :update, :destroy ]` under `api/v1` — `config/routes.rb` (https://raw.githubusercontent.com/we-promise/sure/main/config/routes.rb)
- `destroy` is gated by `ensure_write_scope` and `ensure_write_permission` — `app/controllers/api/v1/transactions_controller.rb` (https://raw.githubusercontent.com/we-promise/sure/main/app/controllers/api/v1/transactions_controller.rb)
- Success: 200 `{"message": "Transaction deleted successfully"}`
- Split child rows cannot be deleted alone: 422 `validation_failed`.
- A split part linked as a transfer blocks deletion: 422 `validation_failed`, "Remove that transfer before you delete the transaction".

## Uncertain

- Whether `read_write` scope authorises delete: inferred from the shared `ensure_write_scope` check; `authorize_scope!` was not read.
- Effect on the paired leg of a confirmed transfer: the controller only blocks split parts linked as transfers. `Entry#destroy_unless_split_part_transferred!` and the `Transfer` model were not read.
- 404 behaviour for a missing/unreadable transaction was not verified (`load_accessible_transaction` not read).

## This repo

- `app/sure/client.py` has no delete call; `tests/stubs/stub_sure.py` has no transaction delete route.
