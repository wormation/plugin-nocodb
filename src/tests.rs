use super::*;
fn config(op: &str) -> Config {
    serde_json::from_value(json!({"operation":op,"credential":{"url":BASE},"baseId":"baseA","tableId":"tableA","fieldNames":"Title"})).unwrap()
}
fn reply(body: Value) -> Result<HttpResponse, String> {
    Ok(HttpResponse {
        status: 200,
        headers: vec![],
        body: body.to_string().into_bytes(),
    })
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
}
#[test]
fn cap_aggregate_records() {
    let mut c = config("list");
    c.max_pages = Some(10);
    let mut calls = 0;
    let error=c.item(&c.endpoint(1).unwrap(),|_|panic!(),|_|{
        calls+=1;
        reply(json!({"records":[{"id":1,"fields":{"Title":"a".repeat(490000)}}],"next":"yes"}))
    }).unwrap_err();
    assert!(error.contains("output byte limit"));
    assert_eq!(calls, 5);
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
