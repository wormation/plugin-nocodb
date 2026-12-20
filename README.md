# NocoDB for Wormation

Use `nocodb.records` with Wormation v0.29.0 or later and activated protocol
0.3. Upgrade all workers before installing the package. Check the release
asset's SHA-256 against the GitHub release digest before enabling it.

Approve `app.nocodb.com` or the exact authority of your HTTPS installation,
including any non-default port. Private addresses also need a tenant network
allowlist. Approve the NocoDB credential type, create a connection with the
API base URL and token, then select that connection and the same base URL
in the node. The host injects `xc-token`; never put the token in the workflow.

Set the fixed base and table IDs for the v3 data API. Each successful input
produces **one item** on `main`, linked to that input. Use these expressions
in the next node:

| Operation | Output | Example |
|---|---|---|
| List | `records` in page order and `nextPage` (a page number or `null`) | `{{ $json.records[0].id }}` when the list is nonempty |
| Get | The record, including its `fields` | `{{ $json.id }}` |
| Create, Update | `record`, `warnings` and `ignoredFields` | `{{ $json.record.id }}`, `{{ $json.warnings }}` |

List combines up to ten pages of 100 records each (2 MiB total per input).
Even an empty result sends `{"records":[],"nextPage":null}` downstream.
Use Split Out on `records` to process each record separately. Nested arrays
and user fields such as `fields.body` stay intact. The node adds no HTTP
envelope.

Get and Update take a record ID (default `{{ $json.id }}`). Create and Update
accept a nonempty object from `{{ $json.fields }}` or a JSON mapping, limited
to 64 KiB. Any unlisted field rejects the write before dispatch. `warnings`
and `ignoredFields` report what NocoDB returned. Automatic retries are
disabled. Check the table before repeating a write after a lost or malformed
reply.

Keep HTTP endpoints and workloads exceeding 1,024 inputs or 1,024 worst-case
requests native. For list, multiply the item count by the maximum pages per
item. Import `smoke.json`, bind a test credential, replace `baseA` and
`tableA`, and run with one item to read at most one record.

## Upgrade from 0.1.0 to 0.1.1

The rebuild uses SDK 0.3.0 with the same `guest-v3` protocol, operations,
permissions, output shapes and item counts. Existing expressions carry over.
Keep 0.1.0, its credentials and grants enabled for pinned flows and queued
runs. Approve and enable 0.1.1 separately. In a draft, review the upgrade,
select a compatible connection or approve credential reuse, then save and
reopen. Check a read, an empty list and how often downstream writes would
run before publishing. To roll back, restore the previous revision and
verify it with a read before republishing. Avoid replaying writes.

## Verification

Run `cargo test --locked`, `sh build.sh` and `python3 -B parity.py` with the
core server and disposable mock worker built from a compatible checkout.
Build that worker with `python3 crates/plugin-host/fixtures/mock_worker.py`
from the core root. The fixture compares native and installed calls using
loopback, without accessing a live table. It also executes the read smoke
flow and checks downstream expressions and input links across batch windows.

Pass `--bundle PATH` to check a packed candidate against `smoke.json`.
To refresh the example for a different build, add `--export-smoke smoke.json`
and rerun without that flag. Use the actual release component when preparing
release pins: local and CI digests can differ. Add `--previous PATH_TO_0.1.0`
to verify a reviewed draft upgrade and rollback using the published 0.1.0
bundle. The native replacement catalog still targets 0.1.0; test that path
separately with `--bundle PATH_TO_0.1.0 --migration`. Add `--marketplace` only
for a published bundle.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
