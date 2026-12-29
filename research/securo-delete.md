# Research: does Securo MCP support deleting a transaction?

Issue: #49 (wayfinder map #48). Fetched 2026-12-29. The real Securo endpoint was not contacted.

## Answer

No delete tool found. Securo's MCP contract as mirrored in this repo has 10 tools, none deletes a transaction. Upstream supports unlinking a transfer pair, but the exact tool name and arguments are not verified.

## Evidence

- `tests/stubs/stub_mcp.py` mirrors `securo backend/mcp_server/tools`: `propose_create_transaction`, `propose_update_transaction`, `propose_create_payee`, `propose_create_category`, `propose_link_transfer`, `list_transfer_candidates`, `list_transactions`, `list_payees`, `list_accounts`, `list_categories`.
- `app/securo/mcp.py` is a generic JSON-RPC client with no delete handling; `app/securo/ledger.py` links transfer pairs but never unlinks them.
- Securo release v0.16.6 lists "Transfer-pair tools in the built-in MCP server: list counterpart candidates, propose a link and propose an unlink" (https://github.com/securo-finance/securo/releases/tag/v0.16.6) — no delete-transaction tool listed.

## Not verified

- The unlink tool name (reported as `propose_unlink_transfer`) and its arguments — from a search summary only, not source or PR diff.
- A fork-only `propose_delete_transaction` (delarosa1312/securo-custom) is not upstream.
- Whether the live endpoint exposes tools beyond the mirror.

## Implication

The delete confirm cannot offer a Securo checkbox on current evidence: local delete only, with a warning that Securo rows stay. Unlink-then-delete is blocked until a delete tool is confirmed.
