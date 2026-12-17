use host::{HttpRequest, HttpResponse};
use serde::Deserialize;
use serde_json::{Value, json};
use url::Url;
use wormation_plugin_sdk::guest_v3::{self as api, *};

const KIND: &str = "nocodb.records";
const BASE: &str = "https://app.nocodb.com";
const DATA: usize = 64 * 1024;
const UNCERTAIN: &str =
    "NocoDB did not confirm one record; check the table before repeating the write";
struct NocoDb;

impl api::exports::wormation::node::node::Guest for NocoDb {
    fn descriptors() -> Vec<Descriptor> {
        vec![Descriptor {
            kind: KIND.into(),
            display_name: "NocoDB".into(),
            category: "Integrations".into(),
            description: "Get, list, create, or update records in a fixed NocoDB table.".into(),
            icon: "table-properties".into(),
            inputs: vec!["main".into()],
            outputs: vec!["main".into()],
            dynamic_outputs: false,
            automatic_retry: false,
            requires: vec![Capability::Batch, Capability::Expressions, Capability::Http],
            config_schema: include_str!("schema.json").into(),
        }]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
        if kind != KIND || ctx.resumed {
            return Err(NodeError::Config(
                "Expected a fresh NocoDB invocation".into(),
            ));
        }
        let config: Config = serde_json::from_str(&ctx.config)
            .map_err(|_| NodeError::Config("invalid NocoDB configuration".into()))?;
        let mut count = 0;
        for port in ctx.inputs.iter().filter(|p| p.port == "main") {
            count += serde_json::from_str::<Vec<serde::de::IgnoredAny>>(&port.items)
                .map_err(|_| NodeError::Config("Invalid items".into()))?
                .len();
        }
        let batch = ctx
            .batch
            .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
        let endpoint = config
            .endpoint(batch.total as usize)
            .map_err(NodeError::Config)?;
        let mut rows = Vec::new();
        for index in 0..count {
            let origin = Source {
                port: "main".into(),
                index: batch.offset + index as u32,
            };
            let result = config.item(
                &endpoint,
                |field| {
                    serde_json::from_str(&host::render(field, &origin)?)
                        .map_err(|_| "Invalid rendered value".into())
                },
                |req| host::http_fetch(&req),
            );
            match result {
                Ok(value) => rows.push(Outcome::Item(OutputItem {
                    port: "main".into(),
                    item: value.to_string(),
                    origin: Some(origin),
                })),
                Err(message) => {
                    rows.push(Outcome::Failure(ItemError { origin, message }));
                    if !ctx.collect_item_errors {
                        break;
                    }
                }
            }
        }
        Ok(NodeResult::Output(rows))
    }
}
api::export_v3!(NocoDb with_types_in api);

#[derive(Default, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase")]
enum Operation {
    #[default]
    List,
    Get,
    Create,
    Update,
}

#[derive(Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
struct Config {
    credential: Value,
    operation: Operation,
    base_url: Option<String>,
    base_id: String,
    table_id: String,
    field_names: String,
    record_fields: Value,
    filter_field: String,
    filter_operator: Option<String>,
    page: Option<usize>,
    page_size: Option<usize>,
    max_pages: Option<usize>,
}

fn filter_text(s: &str) -> bool {
    s.len() <= 2048 && !s.chars().any(|c| c.is_control() || matches!(c, '"' | '\\'))
}

// Keep the native expression engine's size accounting, including scalar overhead.
fn size(value: &Value, depth: usize) -> Result<usize, String> {
    if depth > 64 {
        return Err("value nesting exceeded".into());
    }
    let bytes = match value {
        Value::String(s) => s.len() + 2,
        Value::Array(a) if a.len() <= 10_000 => a
            .iter()
            .try_fold(a.len() + 2, |n, v| size(v, depth + 1).map(|s| n + s))?,
        Value::Object(o) if o.len() <= 10_000 => o.iter().try_fold(o.len() + 2, |n, (k, v)| {
            size(v, depth + 1).map(|s| n + k.len() + 3 + s)
        })?,
        Value::Array(_) | Value::Object(_) => return Err("collection size exceeded".into()),
        _ => 24,
    };
    Ok(bytes)
}

fn record(value: &Value) -> Result<(), String> {
    if !matches!(value["id"], Value::String(_) | Value::Number(_))
        || value.get("fields").is_some_and(|v| !v.is_object())
    {
        return Err("NocoDB returned an invalid record".into());
    }
    Ok(())
}

fn id(value: Value) -> Result<Value, String> {
    match &value {
        Value::Number(_) => Ok(value),
        Value::String(s)
            if !s.trim().is_empty()
                && s.len() <= 512
                && !matches!(s.as_str(), "." | "..")
                && !s
                    .chars()
                    .any(|c| c.is_control() || matches!(c, '/' | '\\' | '%')) =>
        {
            Ok(value)
        }
        _ => Err("enter a single NocoDB record ID".into()),
    }
}

impl Config {
    fn endpoint(&self, count: usize) -> Result<Url, String> {
        let base = self
            .base_url
            .as_deref()
            .unwrap_or(BASE)
            .trim_end_matches('/');
        if self.credential["url"]
            .as_str()
            .map(|s| s.trim_end_matches('/'))
            != Some(base)
        {
            return Err("Select a NocoDB credential matching the API base URL".into());
        }
        let mut url = Url::parse(base).map_err(|_| "Invalid service URL")?;
        if url.scheme() != "https"
            || url.query().is_some()
            || url.fragment().is_some()
            || !url.username().is_empty()
            || url.password().is_some()
        {
            return Err("Use a fixed HTTPS service URL".into());
        }
        let ids = [self.base_id.trim(), self.table_id.trim()];
        if ids.iter().any(|s| {
            s.is_empty()
                || s.len() > 128
                || !s
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
        }) {
            return Err("enter the fixed NocoDB base and table IDs".into());
        }
        url.path_segments_mut()
            .map_err(|_| "Invalid API base")?
            .pop_if_empty()
            .extend(["api", "v3", "data", ids[0], ids[1], "records"]);
        let mut requests = 1;
        match self.operation {
            Operation::List => {
                let page = self.page.unwrap_or(1);
                let pages = self.max_pages.unwrap_or(1);
                if !(1..=10000).contains(&page)
                    || !(1..=10).contains(&pages)
                    || !(1..=100).contains(&self.page_size.unwrap_or(25))
                {
                    return Err("use page 1–10000, 1–100 records per page, and 1–10 pages".into());
                }
                requests = pages.min(10001 - page);
                if self.filter_field.len() > 128
                    || !filter_text(&self.filter_field)
                    || self.filter_field.contains("{{")
                {
                    return Err("enter a fixed filter field without double quotes, backslashes, or control characters".into());
                }
                if !matches!(
                    self.filter_operator.as_deref().unwrap_or("eq"),
                    "eq" | "neq" | "gt" | "ge" | "lt" | "le"
                ) {
                    return Err("select a supported NocoDB filter comparison".into());
                }
            }
            Operation::Create | Operation::Update => {
                if self.field_names.len() > 4096
                    || self.field_names.split(',').count() > 32
                    || self
                        .field_names
                        .split(',')
                        .any(|s| s.trim().is_empty() || s.contains("{{"))
                {
                    return Err("list 1–32 fixed writable field names separated by commas".into());
                }
            }
            Operation::Get => {}
        }
        if count > 1024 / requests {
            return Err("This input could exceed 1024 requests; keep the native node or split the input before execution".into());
        }
        Ok(url)
    }

    fn item(
        &self,
        endpoint: &Url,
        render: impl Fn(&str) -> Result<Value, String>,
        mut send: impl FnMut(HttpRequest) -> Result<HttpResponse, String>,
    ) -> Result<Value, String> {
        let mut request = |method: &str, url: Url, body: Option<Value>| -> Result<Value, String> {
            let writing = body.is_some();
            let uncertain = if writing {
                UNCERTAIN
            } else {
                "NocoDB request failed"
            };
            let reply = send(HttpRequest {
                method: method.into(),
                url: url.into(),
                headers: if writing {
                    vec![("Content-Type".into(), "application/json".into())]
                } else {
                    vec![]
                },
                body: body.map(|v| v.to_string().into_bytes()),
                timeout_ms: 30000,
                max_response_bytes: 524288,
            })
            .map_err(|_| uncertain)?;
            match reply.status {
                200..=299 => serde_json::from_slice(&reply.body).map_err(|_| uncertain.into()),
                404 => Err("the NocoDB record or table was not found (HTTP 404)".into()),
                s @ (401 | 403) => Err(format!(
                    "NocoDB denied the request (HTTP {s}); check the token and base permissions"
                )),
                s @ (400 | 422) if self.operation == Operation::List => Err(format!(
                    "NocoDB rejected the list query (HTTP {s}); check the filter field, comparison, value, and page"
                )),
                s => Err(format!("NocoDB returned HTTP {s}")),
            }
        };
        match self.operation {
            Operation::Get => {
                let mut url = endpoint.clone();
                let key = id(render("recordId")?)?;
                let segment = key
                    .as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| key.to_string());
                url.path_segments_mut()
                    .map_err(|_| "Invalid endpoint")?
                    .push(&segment);
                let result = request("GET", url, None)?;
                record(&result)?;
                Ok(result)
            }
            Operation::List => {
                let mut base = endpoint.clone();
                let limit = self.page_size.unwrap_or(25);
                base.query_pairs_mut()
                    .append_pair("pageSize", &limit.to_string());
                let field = self.filter_field.trim();
                if !field.is_empty() {
                    let value = render("filterValue")?;
                    if !(value.is_number()
                        || value.is_boolean()
                        || value.as_str().is_some_and(filter_text))
                    {
                        return Err("use a scalar filter value without double quotes, backslashes, or control characters".into());
                    }
                    let op = self.filter_operator.as_deref().unwrap_or("eq");
                    base.query_pairs_mut()
                        .append_pair("where", &format!("(\"{field}\",{op},{value})"));
                }
                let mut records = Vec::new();
                let mut next = None;
                let mut budget = 2usize * 1024 * 1024;
                for number in (self.page.unwrap_or(1)..=10000).take(self.max_pages.unwrap_or(1)) {
                    let mut url = base.clone();
                    url.query_pairs_mut()
                        .append_pair("page", &number.to_string());
                    let body = request("GET", url, None)?;
                    let page = body["records"]
                        .as_array()
                        .ok_or("invalid NocoDB record page")?;
                    if page.len() > limit {
                        return Err("NocoDB exceeded the requested page size".into());
                    }
                    for row in page {
                        record(row)?;
                        let bytes = size(row, 0)?;
                        if bytes > 1024 * 1024 {
                            return Err("NocoDB record is too large".into());
                        }
                        budget = budget
                            .checked_sub(bytes)
                            .ok_or("NocoDB records exceeded the output byte limit")?;
                        records.push(row.clone());
                    }
                    next = match &body["next"] {
                        Value::Null => None,
                        Value::String(s) => (!s.is_empty() && number < 10000).then_some(number + 1),
                        _ => return Err("invalid NocoDB record page".into()),
                    };
                    if next.is_none() {
                        break;
                    }
                }
                Ok(json!({"records":records,"nextPage":next}))
            }
            Operation::Create | Operation::Update => {
                let too_large = "NocoDB record fields may contain at most 64 KiB";
                if size(&self.record_fields, 0)? > DATA {
                    return Err(too_large.into());
                }
                let fields = render("recordFields")?;
                let object = fields
                    .as_object()
                    .filter(|v| !v.is_empty())
                    .ok_or("NocoDB record fields must be a non-empty object")?;
                if object
                    .keys()
                    .any(|k| !self.field_names.split(',').any(|s| s.trim() == k))
                {
                    return Err(
                        "NocoDB write includes a field that is not listed as writable".into(),
                    );
                }
                if size(&fields, 0)? > DATA {
                    return Err(too_large.into());
                }
                let mut payload = json!({"fields":fields});
                let method = if self.operation == Operation::Update {
                    payload["id"] = id(render("recordId")?)?;
                    "PATCH"
                } else {
                    "POST"
                };
                let body = request(method, endpoint.clone(), Some(payload))?;
                let Some([result]) = body["records"].as_array().map(Vec::as_slice) else {
                    return Err(UNCERTAIN.into());
                };
                record(result)?;
                Ok(
                    json!({"record":result,"warnings":body.get("warnings").cloned().unwrap_or_else(||json!([])),
                    "ignoredFields":body.get("ignored_fields").cloned().unwrap_or_else(||json!([]))}),
                )
            }
        }
    }
}

#[cfg(test)]
mod tests;
