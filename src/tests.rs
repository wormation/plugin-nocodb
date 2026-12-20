use super::*;
fn config(op: &str) -> Config {
    serde_json::from_value(json!({"operation":op,"credential":{"url":BASE},"baseId":"baseA","tableId":"tableA","fieldNames":"Title"})).unwrap()
}
fn reply(body: Value) -> Result<HttpResponse, String> {
    Ok(HttpResponse {
        status: 200,
        headers: vec![("X-Fixture".into(), "transport-only".into())],
        body: body.to_string().into_bytes(),
    })
}

#[test]
fn list_keeps_empty_pages_and_combines_records_in_order() {
    let mut c = config("list");
    c.max_pages = Some(3);
    let url = c.endpoint(1).unwrap();
    let first =
        json!({"id":7,"fields":{"body":"note","headers":[],"status":"open","tags":[[1,2],null]}});
    let last = json!({"id":"last"});
    let mut replies = [
        json!({"records":[]}),
        json!({"records":[first, first], "next":"more"}),
        json!({"records":[last], "next":null}),
    ]
    .into_iter();
    let mut read = || {
        c.item(
            &url,
            |_| panic!(),
            |req| {
                assert_eq!(req.method, "GET");
                reply(replies.next().unwrap())
            },
        )
        .unwrap()
    };
    assert_eq!(read(), json!({"records":[], "nextPage":null}));
    let page = read();
    assert_eq!(page["records"][0]["id"], 7);
    assert_eq!(
        page,
        json!({"records":[first, first, last], "nextPage":null})
    );
    assert!(replies.next().is_none());
}

#[test]
fn get_returns_the_record_with_business_keys_intact() {
    let c = config("get");
    let row =
        json!({"id":7,"body":"note","headers":[],"status":"open","fields":{"lines":[[1,2],false]}});
    let mut calls = 0;
    let result = c
        .item(
            &c.endpoint(1).unwrap(),
            |field| {
                assert_eq!(field, "recordId");
                Ok(json!(7))
            },
            |req| {
                calls += 1;
                assert_eq!(req.method, "GET");
                assert!(req.url.ends_with("/records/7"));
                reply(row.clone())
            },
        )
        .unwrap();
    assert_eq!(calls, 1);
    assert_eq!(result["id"], 7);
    assert_eq!(result, row);
}

#[test]
fn ten_pages_never_follow_provider_urls() {
    let mut c = config("list");
    c.max_pages = Some(10);
    c.filter_field = "Title".into();
    assert!(c.endpoint(102).is_ok());
    assert!(c.endpoint(103).is_err());
    let mut page = 0;
    let result = c
        .item(
            &c.endpoint(1).unwrap(),
            |_| Ok(json!("Coffee, café (draft)")),
            |req| {
                page += 1;
                let url = Url::parse(&req.url).unwrap();
                assert_eq!(url.origin().ascii_serialization(), BASE);
                assert_eq!(url.path(), "/api/v3/data/baseA/tableA/records");
                let query = url
                    .query_pairs()
                    .collect::<std::collections::BTreeMap<_, _>>();
                assert_eq!(query["page"], page.to_string());
                assert_eq!(query["where"], r#"("Title",eq,"Coffee, café (draft)")"#);
                reply(json!({"records":[{"id":page}],"next":"https://other.invalid/?page=999"}))
            },
        )
        .unwrap();
    assert_eq!(page, 10);
    assert_eq!(result["records"][9]["id"], 10);
    assert_eq!(result["nextPage"], 11);
    c.max_pages = Some(11);
    assert!(c.endpoint(1).is_err());
}

#[test]
fn cap_aggregate_records() {
    let mut c = config("list");
    c.max_pages = Some(8);
    let url = c.endpoint(2).unwrap();
    // Eight 256 KiB records (native size accounting) fit one input exactly.
    let overhead = size(&json!({"id":1,"fields":{"Title":""}}), 0).unwrap();
    for extra in [0, 1] {
        let mut calls = 0;
        let result = c.item(&url, |_| panic!(), |_| {
            calls += 1;
            let len = 256 * 1024 - overhead + if calls == 8 { extra } else { 0 };
            reply(json!({"records":[{"id":calls,"fields":{"Title":"a".repeat(len)}}],"next":"yes"}))
        });
        assert_eq!(calls, 8);
        if extra == 0 {
            let page = result.unwrap();
            assert_eq!(page["records"].as_array().unwrap().len(), 8);
            assert_eq!(page["nextPage"], 9);
        } else {
            assert_eq!(
                result.unwrap_err(),
                "NocoDB records exceeded the output byte limit"
            );
        }
    }
}

#[test]
fn create_sends_only_writable_fields_and_projects_the_receipt() {
    let c = config("create");
    let row = json!({"id":7,"fields":{"Title":"draft","Tags":[["a","b"]]}});
    for (receipt, warnings, ignored) in [
        (json!({"records":[row]}), json!([]), json!([])),
        (
            json!({"records":[row],"warnings":["read only"],"ignored_fields":["Other"]}),
            json!(["read only"]),
            json!(["Other"]),
        ),
    ] {
        let mut calls = 0;
        let result = c
            .item(
                &c.endpoint(1).unwrap(),
                |field| {
                    assert_eq!(field, "recordFields");
                    Ok(json!({"Title":"draft"}))
                },
                |req| {
                    calls += 1;
                    assert_eq!(req.method, "POST");
                    assert_eq!(
                        serde_json::from_slice::<Value>(&req.body.unwrap()).unwrap(),
                        json!({"fields":{"Title":"draft"}})
                    );
                    reply(receipt.clone())
                },
            )
            .unwrap();
        assert_eq!(calls, 1);
        assert_eq!(
            result,
            json!({"record":row,"warnings":warnings,"ignoredFields":ignored})
        );
    }
}

#[test]
fn malformed_write_receipts_fail_without_replay() {
    let c = config("create");
    for (body, expected) in [
        (json!(null), UNCERTAIN),
        (json!({"records":[]}), UNCERTAIN),
        (json!({"records":[{"id":1},{"id":2}]}), UNCERTAIN),
        (
            json!({"records":[{"id":false}]}),
            "NocoDB returned an invalid record",
        ),
        (
            json!({"records":[{"id":1,"fields":[]}]}),
            "NocoDB returned an invalid record",
        ),
    ] {
        let mut calls = 0;
        let err = c
            .item(
                &c.endpoint(1).unwrap(),
                |_| Ok(json!({"Title":"draft"})),
                |_| {
                    calls += 1;
                    reply(body.clone())
                },
            )
            .unwrap_err();
        assert_eq!(calls, 1);
        assert_eq!(err, expected);
    }
}

#[test]
fn update_validates_before_writing_and_never_replays() {
    let c = config("update");
    assert!(c.endpoint(1024).is_ok());
    assert!(c.endpoint(1025).is_err());
    let url = c.endpoint(1).unwrap();
    for (fields, valid) in [
        (json!({"Title":"a".repeat(DATA-13)}), true),
        (json!({"Title":"a".repeat(DATA-12)}), false),
        (json!({"Other":"x"}), false),
    ] {
        let mut writes = 0;
        let err = c
            .item(
                &url,
                |field| {
                    Ok(if field == "recordId" {
                        json!(2)
                    } else {
                        fields.clone()
                    })
                },
                |req| {
                    writes += 1;
                    assert_eq!(req.method, "PATCH");
                    assert_eq!(
                        serde_json::from_slice::<Value>(&req.body.unwrap()).unwrap(),
                        json!({"id":2,"fields":fields})
                    );
                    Err("timeout".into())
                },
            )
            .unwrap_err();
        assert_eq!(writes, usize::from(valid));
        if valid {
            assert_eq!(err, UNCERTAIN)
        }
    }
}
#[test]
fn invalid_identifiers_and_mismatched_origins_never_send() {
    let mut c = config("get");
    for key in ["", "..", "a/b", "a%2fb", "x\\y"] {
        assert!(
            c.item(&c.endpoint(1).unwrap(), |_| Ok(json!(key)), |_| panic!())
                .is_err()
        );
    }
    c.base_url = Some("https://other.invalid".into());
    assert!(c.endpoint(1).is_err());
}
