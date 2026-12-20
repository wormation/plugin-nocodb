"""Use the same isolated HTTP fixture for native and installed NocoDB nodes."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit


ORIGIN = "https://app.nocodb.com"
CUSTOM = ORIGIN + ":9443/team"
PRIVATE = "https://10.23.42.7:9443"
TOKEN = "fixture-nocodb-sentinel"
PATH = "/api/v3/data/baseA/tableA/records"
PREVIOUS_SHA = "e02ad781e87d12d2fe91e89134b835be3b141104d9e4d7dfc1c0eec0cc17ce7e"
RECEIPT = {"record": {"id": 2}, "warnings": ["fixture"], "ignoredFields": ["Other"]}


def smoke(kind, recipe):
    return {"format": 1, "variables": {}, "flows": [{
        "key": "4c95dd98-27ce-437d-a516-349410462e45", "name": "NocoDB · list records",
        "credentials": [{"type": recipe, "name": "NocoDB smoke account"}],
        "settings": {"tags": ["node-smoke-test"]},
        "definition": {
            "edges": [{"from": "start", "to": "list"}],
            "nodes": [
                {"id": "start", "type": "trigger.start", "position": {"x": 0, "y": 0}, "config": {}},
                {"id": "list", "type": kind, "position": {"x": 270, "y": 0},
                 "config": {"operation": "list", "baseUrl": ORIGIN, "pageSize": 1,
                            "credential": "rustmation:credential:0", "baseId": "baseA", "tableId": "tableA"}},
            ],
        },
    }]}


def save_and_reopen(call, flow):
    saved = call("FlowService/SaveFlow", flow=flow, expectedDraftVersion=flow["draftVersion"])["flow"]
    reopened = call("FlowService/GetFlow", id=flow["id"])["flow"]
    assert reopened["draftVersion"] == saved["draftVersion"]
    return reopened


def execute(call, flow, inputs, node):
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson=json.dumps(inputs))["runId"]
    call("RunService/WatchRun", runId=run)
    state = call("RunService/GetRun", runId=run)["state"]["run"]
    assert state["status"] == "succeeded", state.get("error")
    data = call("RunService/GetNodeData", runId=run, nodeId=node, side="DATA_SIDE_OUTPUT")
    assert TOKEN not in json.dumps(data)
    return json.loads(data["itemsJson"])


def check_smoke(call, flow_id, credential, calls):
    flow = call("FlowService/GetFlow", id=flow_id)["flow"]
    step = next(n for n in flow["nodes"] if n["id"] == "list")
    step["configJson"] = json.dumps(dict(json.loads(step["configJson"]), credential=credential))
    flow = save_and_reopen(call, flow)
    calls.clear()
    assert execute(call, flow, [{}], "list") == [
        {"records": [{"id": 1, "fields": {"Title": "Page 1"}}], "nextPage": 2}]
    assert calls == [("GET", PATH + "?pageSize=1&page=1", None)]
    print("Imported read smoke: one GET, one page object")


def downstream(call, kind, config, calls):
    flow = call("FlowService/CreateFlow", name="NocoDB item links")["flow"]
    start, = flow["nodes"]
    inputs = [dict(id=2, source=i, fields={"Title": str(i)}) for i in range(16)]
    for op, extra, expression, value, count in [
        ("list", dict(maxPages=2), "$json.records[0].id", 1, 32),
        ("list", dict(page=10000), "$json.records", [], 16),
        ("get", {}, "$json.id", 2, 16),
        ("create", {}, "$json.warnings[0]", "fixture", 16),
        ("update", {}, "$json.record.id", 2, 16),
    ]:
        settings = dict(config, operation=op, **extra)
        output = dict(keepOnlySet=True, assignments=[
            dict(name="result", value="{{ " + expression + " }}"),
            dict(name="source", value="{{ $('" + start["id"] + "').linked().source }}")])
        flow.update(nodes=[start, dict(id="step", type=kind, configJson=json.dumps(settings)),
                           dict(id="out", type="core.set", configJson=json.dumps(output))],
                    edges=[{"from": start["id"], "to": "step"}, {"from": "step", "to": "out"}])
        flow = save_and_reopen(call, flow)
        calls.clear()
        rows = execute(call, flow, inputs, "out")
        assert len(calls) == count and rows == [dict(result=value, source=i) for i in range(16)], rows
        print(expression, count, "requests, 16 linked items")


def upgrade(api, call, previous, kind, credential, activation, calls):
    assert hashlib.sha256(previous.read_bytes()).hexdigest() == PREVIOUS_SHA
    old = api.install(call, previous)
    old_kind, = old["kinds"]
    recipe = old["credentialRequests"][0]["id"]
    call("PluginService/SetPluginActivation", **dict(activation, version=old["version"],
         installation=old["installation"], approvedTypes=[recipe]))
    account = call("CredentialService/CreateCredential", name="Previous fixture", type=recipe,
                   fields={"origin": ORIGIN, "token": TOKEN})["credential"]
    flow = call("FlowService/CreateFlow", name="Pinned NocoDB read")["flow"]
    start, = flow["nodes"]
    config = dict(baseId="baseA", tableId="tableA", operation="get", credential=account["id"])
    flow.update(nodes=[start, dict(id="read", type=old_kind, configJson=json.dumps(config))],
                edges=[{"from": start["id"], "to": "read"}])
    original = save_and_reopen(call, flow)
    version = original["draftVersion"]
    call("VersionService/PublishFlow", flowId=flow["id"], expectedDraftVersion=version,
         expectedPublishedVersion=original.get("publishedVersion", "0"))
    flow = call("FlowService/GetFlow", id=flow["id"])["flow"]
    calls.clear()
    expected = [{"id": 2, "fields": {"Title": "Second"}}]
    assert execute(call, flow, [{"id": 2}], "read") == expected
    selection = dict(nodeId="read", source=old_kind, target=kind,
                     configJson=json.dumps(dict(config, credential=credential)))
    review = call("FlowService/ReviewPluginUpgrade", flow=flow, selection=[selection])
    assert review["diagnostics"][0]["status"] == "Ready", review["diagnostics"]
    patch, = review["patch"]
    step = next(n for n in flow["nodes"] if n["id"] == "read")
    step.update(type=patch["target"], configJson=patch["configJson"])
    updated = save_and_reopen(call, flow)
    assert updated["publishedVersion"] == version
    step = next(n for n in updated["nodes"] if n["id"] == "read")
    assert step["type"] == kind and json.loads(step["configJson"]) == dict(config, credential=credential)
    assert execute(call, updated, [{"id": 2}], "read") == expected
    restored = call("VersionService/RestoreVersion", flowId=flow["id"], version=version,
                    expectedDraftVersion=updated["draftVersion"])["flow"]
    assert restored["nodes"] == original["nodes"]
    assert execute(call, restored, [{"id": 2}], "read") == expected
    assert calls == [("GET", PATH + "/2", None)] * 3
    print("Reviewed draft upgrade and rollback: three identical reads")


def compare(api, bundle, args):
    data = json.loads(bundle.read_bytes())
    digest = hashlib.sha256(base64.b64decode(data["component"])).hexdigest()
    legacy = data["manifest"]["version"] == "0.1.0"
    if legacy:
        assert hashlib.sha256(bundle.read_bytes()).hexdigest() == PREVIOUS_SHA
        assert not args.previous and not args.export_smoke
    elif args.migration:
        raise ValueError("--migration requires the catalog's published 0.1.0 --bundle")
    if not args.bundle:
        assert digest == hashlib.sha256(Path("plugin.wasm").read_bytes()).hexdigest()
    calls = []
    mode = "empty"

    def respond(method, path, headers, raw):
        expected = ORIGIN + ":9443" if mode == "custom" else ORIGIN
        assert headers["x-fixture-origin"] == expected and headers["xc-token"] == TOKEN
        url = urlsplit(path)
        params = parse_qs(url.query)
        body = json.loads(raw) if raw else None
        calls.append((method, path, body))
        if mode == "custom":
            assert method == "GET" and url.path == "/team" + PATH + "/2"
            return 200, {"id": 2, "fields": {"Title": "Custom"}}
        if url.path != PATH:
            assert method == "GET" and url.path == PATH + "/2"
            return 200, {"id": 2, "fields": {"Title": "Second"}}
        if method == "GET":
            page = int(params["page"][0])
            if mode == "empty" or page == 10000:
                return 200, {"records": []}
            if mode == "filtered":
                assert params["where"] == ['("Title",eq,"Coffee, café (draft)")']
            value = "a" * 490000 if mode == "large" else f"Page {page}"
            return 200, {"records": [{"id": page, "fields": {"Title": value}}],
                         "next": "https://other.invalid/private?page=999"}
        assert method in ("PATCH", "POST")
        if mode == "lost":
            return None, None
        if mode == "malformed":
            return 200, {"records": []}
        if mode == "collect" and body["fields"]["Title"] == "15":
            return 403, {"error": TOKEN}
        return 200, {"records": [{"id": 2}], "warnings": ["fixture"], "ignored_fields": ["Other"]}

    config = dict(baseId="baseA", tableId="tableA", fieldNames="Title")
    if args.migration:
        with api.tenant(respond) as call:
            old = call("CredentialService/CreateCredential", name="Native", type="httpHeader",
                       fields={"origin": ORIGIN, "header": "xc-token", "value": TOKEN})["credential"]
            rows = api.native_resume(call, "integration.nocoDb", dict(config, credential=old["id"]), [{}])
            assert rows == [{"records": [], "nextPage": None}] and len(calls) == 1
            calls.clear()
    with api.tenant(respond) as call:
        plugin = api.install(call, bundle, "wormation/plugin-nocodb" if args.marketplace else None)
        kind, = plugin["kinds"]
        assert kind == f"tenantpkg.nocodb.nocodb.records@{plugin['version']}:{digest}"
        request, = plugin["credentialRequests"]
        recipe = request["id"]
        activation = dict(package="nocodb", version=plugin["version"], enabled=True,
                          hosts=[urlsplit(url).netloc for url in (ORIGIN, CUSTOM, PRIVATE)], approvedTypes=[recipe],
                          installation=plugin["installation"], acknowledgeUnsigned=True)
        call("PluginService/SetPluginActivation", **activation)
        draft = smoke(kind, recipe)
        if not legacy and not args.export_smoke:
            fixture = json.loads(Path("smoke.json").read_text())
            if not args.bundle:
                # Local builds may have different component and credential pins.
                flow, = fixture["flows"]
                flow["credentials"][0]["type"] = recipe
                flow["definition"]["nodes"][1]["type"] = kind
            assert fixture == draft, "refresh smoke.json with --export-smoke"
            draft = fixture
        flow_id, = call("VersionService/ImportBundle", bundleJson=json.dumps(draft))["flowIds"]
        accounts = []
        for node, credential, fields in [
            ("integration.nocoDb", "httpHeader", {"origin": ORIGIN, "header": "xc-token", "value": TOKEN}),
            (kind, recipe, {"origin": ORIGIN, "token": TOKEN}),
        ]:
            saved = call("CredentialService/CreateCredential", name="Fixture " + node[:10],
                         type=credential, fields=fields)["credential"]
            assert TOKEN not in json.dumps(saved)
            accounts.append((node, saved["id"]))
        if args.migration:
            api.migration(call, accounts, dict(config, operation="update", recordId="{{ $json.id }}",
                          recordFields='{"Title":"{{ $json.value }}"}'), activation)
            assert not calls
        mode = "smoke"
        check_smoke(call, flow_id, accounts[1][1], calls)
        if args.previous:
            upgrade(api, call, args.previous, kind, accounts[1][1], activation, calls)
        settings = dict(config, credential=accounts[1][1])
        downstream(call, kind, settings, calls)
        mode = "collect"
        inputs = [dict(fields={"Title": str(i)}) for i in range(17)]
        for collect in [False, True]:
            calls.clear()
            result = api.run(call, kind, dict(settings, operation="create"), inputs, collect=collect)
            assert TOKEN not in json.dumps(result)
            assert [body["fields"]["Title"] for _, _, body in calls] == [
                str(i) for i in range(17 if collect else 16)]
            if collect:
                assert json.loads(result["itemsJson"]) == [RECEIPT] * 16
                failure, = result["failures"]
                assert failure["error"].startswith("item 15:") and "403" in failure["error"]
            else:
                assert result["status"] == "failed" and "403" in result["error"]
        print("HTTP 403 at index 15: stop after 16 requests, collect all 17")
        item = {"id": 2, "value": "Coffee, café (draft)", "fields": {"Title": "café"}}
        for mode, op, extra, row, count, status in [
            ("get", "get", {}, item, 1, "succeeded"),
            ("empty", "list", {}, item, 1, "succeeded"),
            ("filtered", "list", {"maxPages": 10, "filterField": "Title"}, item, 10, "succeeded"),
            ("large", "list", {"maxPages": 10}, item, 5, "failed"),
            ("create", "create", {}, item, 1, "succeeded"),
            ("mapped", "update", {"recordFields": {"Title": "{{ $json.value }}"}}, item, 1, "succeeded"),
            ("code", "update", {"recordFields": '{"Title":"{{ $json.value }}"}'}, item, 1, "succeeded"),
            ("pages", "list", {"maxPages": 10}, [item] * 2, 20, "succeeded"),
            ("windows", "create", {}, [{"fields": {"Title": str(i)}} for i in range(31)], 31, "succeeded"),
            ("boundary", "create", {}, {"fields": {"Title": "a" * 65523}}, 1, "succeeded"),
            ("over", "create", {}, {"fields": {"Title": "a" * 65524}}, 0, "failed"),
            ("missing", "update", {}, {"fields": {"Title": "missing"}}, 0, "failed"),
            ("unlisted", "create", {}, {"fields": {"Title": "a", "Other": "b"}}, 0, "failed"),
            ("malformed", "update", {}, item, 1, "failed"),
            ("lost", "update", {}, item, 1, "failed"),
        ]:
            observations = []
            for node, account in accounts:
                calls.clear()
                settings = dict(config | extra, operation=op, credential=account)
                result = api.run(call, node, settings, row if isinstance(row, list) else [row])
                assert TOKEN not in json.dumps(result)
                assert len(calls) == count and result["status"] == status, (mode, node, len(calls), result.get("error"))
                if mode in ("lost", "malformed") and node == kind:
                    assert "check the table before repeating" in result["error"]
                observations.append((list(calls), json.loads(result.get("itemsJson") or "[]")))
            assert observations[0] == observations[1], mode
            if status == "succeeded":
                if op == "get":
                    expected = {"id": 2, "fields": {"Title": "Second"}}
                elif op == "list":
                    records = [] if mode == "empty" else [
                        {"id": i, "fields": {"Title": f"Page {i}"}} for i in range(1, 11)]
                    expected = {"records": records, "nextPage": 11 if records else None}
                else:
                    expected = RECEIPT
                assert observations[1][1] == [expected] * (len(row) if isinstance(row, list) else 1)
            print(mode, count, "requests per implementation")
        mode = "custom"
        custom = []
        observed = []
        for node, credential, fields in [
            (accounts[0][0], "httpHeader", {"origin": ORIGIN + ":9443", "header": "xc-token", "value": TOKEN}),
            (kind, recipe, {"origin": CUSTOM, "token": TOKEN}),
        ]:
            saved = call("CredentialService/CreateCredential", name="Custom " + node[:10],
                         type=credential, fields=fields)["credential"]
            custom.append((node, saved["id"]))
            calls.clear()
            result = api.run(call, node, dict(config, baseUrl=CUSTOM, credential=saved["id"], operation="get"), [item])
            assert result["status"] == "succeeded" and len(calls) == 1 and TOKEN not in json.dumps(result)
            observed.append((list(calls), json.loads(result["itemsJson"])))
        assert observed[0] == observed[1]
        calls.clear()
        if args.migration:
            api.migration(call, custom, dict(config, baseUrl=CUSTOM, operation="list", maxPages=10,
                          filterField="Title", filterValue="{{ $json.value }}"), activation)
            assert not calls
        private = call("CredentialService/CreateCredential", name="No network grant", type=recipe,
                       fields={"origin": PRIVATE, "token": TOKEN})["credential"]
        result = api.run(call, kind, dict(config, baseUrl=PRIVATE, credential=private["id"]), [item])
        assert result["status"] == "failed" and not calls and TOKEN not in json.dumps(result)
        wrong = call("CredentialService/CreateCredential", name="Wrong header", type="httpHeader",
                     fields={"origin": ORIGIN, "header": "X-Api-Key", "value": TOKEN})["credential"]
        result = api.run(call, accounts[0][0], dict(config, credential=wrong["id"]), [item])
        assert result["status"] == "failed" and "xc-token" in result["error"] and not calls
        try:
            result = api.run(call, kind, dict(config, credential=wrong["id"]), [item])
        except RuntimeError as error:
            assert "credential" in str(error).lower() and TOKEN not in str(error)
        else:
            assert result["status"] == "failed" and TOKEN not in json.dumps(result)
        assert not calls
        for op, items, extra in [
            ("list", 103, {"maxPages": 10}), ("create", 1025, {}),
            ("update", 1, {"baseUrl": "https://other.invalid"}),
        ]:
            result = api.run(call, kind, dict(config | extra, credential=accounts[1][1], operation=op), [item] * items)
            assert not calls and result["status"] == "failed" and TOKEN not in json.dumps(result)
        def withdraw():
            call("PluginService/SetPluginActivation", **dict(activation, approvedTypes=[]))
        result = api.resume_snapshot(call, kind, dict(config, operation="update", credential=accounts[1][1]),
                                     [item], before_resume=withdraw)
        assert result["status"] == "failed" and not calls and TOKEN not in json.dumps(result)
        call("PluginService/SetPluginActivation", **activation)
        api.check_second_version(call, bundle, activation, flow_id)
        other = call("TeamService/CreateTenant", name="Second", slug="second")["tenantId"]
        call("TeamService/SwitchTenant", tenantId=other)
        assert not call("PluginService/ListPlugins").get("plugins")
        try:
            api.run(call, kind, dict(config, credential=accounts[1][1]), [item])
        except RuntimeError as error:
            assert TOKEN not in str(error)
        else:
            raise AssertionError("foreign plugin admitted without installation")
        assert not calls
        if args.export_smoke:
            args.export_smoke.write_text(json.dumps(draft, indent=2, ensure_ascii=False) + "\n")
        print(kind, recipe, "sha256:", hashlib.sha256(bundle.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wormation", type=Path, default=Path("../../wormation"))
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--previous", type=Path, help="published 0.1.0 bundle for draft upgrade and rollback")
    parser.add_argument("--export-smoke", type=Path)
    parser.add_argument("--migration", action="store_true")
    parser.add_argument("--marketplace", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration
    with tempfile.TemporaryDirectory() as tmp:
        bundle = args.bundle or Path(tmp) / "nocodb.wormation-plugin"
        if not args.bundle:
            subprocess.run([integration.SERVER, "plugin", "pack", "--manifest", "manifest.toml",
                            "--component", "plugin.wasm", "--output", bundle], check=True)
        compare(integration, bundle, args)
