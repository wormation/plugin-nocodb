"""Use the same isolated HTTP fixture for native and installed NocoDB nodes."""
import argparse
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


def compare(api, bundle, args):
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
            if mode == "empty":
                return 200, {"records": []}
            if mode == "filtered":
                assert params["where"] == ['("Title",eq,"Coffee, café (draft)")']
            value = "a" * 490000 if mode == "large" else f"Page {page}"
            return 200, {"records": [{"id": page, "fields": {"Title": value}}],
                         "next": "https://other.invalid/private?page=999"}
        assert method in ("PATCH", "POST")
        if mode == "lost":
            return None, None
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
        request, = plugin["credentialRequests"]
        recipe = request["id"]
        activation = dict(package="nocodb", version=plugin["version"], enabled=True,
                          hosts=[urlsplit(url).netloc for url in (ORIGIN, CUSTOM, PRIVATE)], approvedTypes=[recipe],
                          installation=plugin["installation"], acknowledgeUnsigned=True)
        call("PluginService/SetPluginActivation", **activation)
        draft = smoke(kind, recipe)
        if args.marketplace:
            assert json.loads(Path("smoke.json").read_text()) == draft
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
            ("lost", "update", {}, item, 1, "failed"),
        ]:
            observations = []
            for node, account in accounts:
                calls.clear()
                settings = dict(config | extra, operation=op, credential=account)
                result = api.run(call, node, settings, row if isinstance(row, list) else [row])
                assert TOKEN not in json.dumps(result)
                assert len(calls) == count and result["status"] == status, (mode, node, len(calls), result.get("error"))
                observations.append((list(calls), json.loads(result.get("itemsJson") or "[]")))
            assert observations[0] == observations[1], mode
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
        if args.migration:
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
