# NocoDB for Wormation

Use `nocodb.records` with Wormation v0.29.0 or later and activated protocol
0.3. Upgrade all workers before installing the package. Check the release
asset's SHA-256 against the GitHub release digest before enabling it.

Approve `app.nocodb.com` or the exact authority of your HTTPS installation,
including any non-default port. Private addresses also need a tenant network
allowlist. Approve the NocoDB credential type, create a connection with the
API base URL and token, then select that connection and the same base URL
in the node. The host injects `xc-token`; never put the token in the workflow.

Set the fixed base and table IDs for the v3 data API. List returns `records`
and `nextPage` and reads up to ten pages of 100 records each (2 MiB total
per input). Get returns the record for `{{ $json.id }}`. Create and update
accept a nonempty object from `{{ $json.fields }}` or a JSON mapping, limited
to 64 KiB and the listed writable fields. Update also needs the record ID.
Writes return `record`, `warnings` and `ignoredFields`. Automatic retries are
disabled. Check the table before repeating a write after a lost response.

Keep HTTP endpoints and workloads exceeding 1,024 inputs or 1,024 worst-case
requests native. For list, multiply the item count by the maximum pages per
item. Import `smoke.json`, bind a test credential, replace `baseA` and
`tableA`, and run with one item to read a single record.

## Verification

Run `cargo test --locked`, `sh build.sh` and `python3 -B parity.py` with the
core server and disposable mock worker built from a compatible checkout.
Build that worker with `python3 crates/plugin-host/fixtures/mock_worker.py`
from the core root. The fixture compares native and installed calls using
loopback, without accessing a live table. For a published release add
`--bundle PATH --marketplace --migration` with the corresponding core catalog.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
