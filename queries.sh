#!/bin/bash
# SQL checks for the test run.
# Each query goes to the Parseable query API with the user admin:admin.
# START and END are the time window. By default the queries read the last hour,
# so run this script within one hour of the shop run.
# For an older run, pass the window yourself. This is the window of my run:
#   START="2026-12-14T18:58:50Z" END="2026-12-14T19:02:00Z" ./queries.sh
START="${START:-1h}"
END="${END:-now}"
URL="http://localhost:8000/api/v1/query"

q() {  # q <title> <sql>
  local title="$1" sql="$2"
  echo
  echo "---- $title ----"
  echo "SQL: $sql"
  echo "window: startTime=$START endTime=$END"
  local body
  body=$(python3 -I -c 'import json,sys; print(json.dumps({"query":sys.argv[1],"startTime":sys.argv[2],"endTime":sys.argv[3]}))' "$sql" "$START" "$END")
  local out code
  out=$(curl -s -w '\n%{http_code}' -u admin:admin -H 'Content-Type: application/json' -X POST "$URL" -d "$body")
  code=${out##*$'\n'}; out=${out%$'\n'*}
  echo "HTTP $code"
  printf '%s' "$out" | python3 -I -c '
import json,sys
raw=sys.stdin.read()
try:
    d=json.loads(raw)
    if isinstance(d,list):
        print(f"rows: {len(d)}")
        for r in d: print(json.dumps(r))
    else: print(json.dumps(d))
except Exception:
    print(raw)'
  LAST_OUT="$out"
}

q "1a. row count, shop-logs" 'SELECT count(*) AS rows FROM "shop-logs"'
q "1b. row count, shop-traces" 'SELECT count(*) AS rows FROM "shop-traces"'

q "2. log count by service name and severity" \
  'SELECT "service.name", severity_text, count(*) AS n FROM "shop-logs" GROUP BY "service.name", severity_text ORDER BY "service.name", severity_text'

q "3. ERROR logs per minute by service name and version (minute = event time, time_unix_nano)" \
  'SELECT date_trunc('"'"'minute'"'"', time_unix_nano) AS minute, "service.name", "service.version", count(*) AS errors FROM "shop-logs" WHERE severity_text = '"'"'ERROR'"'"' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3'

q "4. top 5 ERROR log messages" \
  'SELECT body, count(*) AS n FROM "shop-logs" WHERE severity_text = '"'"'ERROR'"'"' GROUP BY body ORDER BY n DESC LIMIT 5'

q "5. the 'payment service started' lines" \
  'SELECT time_unix_nano AS event_time, "service.name", "service.version", "config.gateway_timeout_ms", body FROM "shop-logs" WHERE body = '"'"'payment service started'"'"' ORDER BY time_unix_nano'

q "6a. span count and error span count by service name and version" \
  'SELECT "service.name", "service.version", count(*) AS spans, sum(CASE WHEN span_status_code = 2 THEN 1 ELSE 0 END) AS error_spans FROM "shop-traces" GROUP BY 1, 2 ORDER BY 1, 2'

q "6b. check what span_status_code values mean on this server" \
  'SELECT span_status_code, span_status_description, count(*) AS n FROM "shop-traces" GROUP BY 1, 2 ORDER BY 1'

q "7a. pick one failed order: the earliest frontend span with status ERROR" \
  'SELECT span_trace_id, span_start_time_unix_nano, span_name, span_status_message FROM "shop-traces" WHERE "service.name" = '"'"'frontend'"'"' AND span_status_code = 2 ORDER BY span_start_time_unix_nano LIMIT 1'
TRACE=$(printf '%s' "$LAST_OUT" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(d[0]["span_trace_id"] if d else "")')
echo "chosen trace id: $TRACE"

q "7b. every span of that trace in time order" \
  "SELECT span_start_time_unix_nano AS start_time, \"service.name\", \"service.version\", span_name, span_duration_ns / 1000000.0 AS duration_ms, span_status_code, span_status_description, span_status_message, \"http.response.status_code\", \"error.type\", span_span_id, span_parent_span_id FROM \"shop-traces\" WHERE span_trace_id = '$TRACE' ORDER BY span_start_time_unix_nano"

q "7c. the log lines of the same trace (joined by trace_id)" \
  "SELECT time_unix_nano AS event_time, \"service.name\", \"service.version\", severity_text, body, \"order.id\", \"gateway.timeout_ms\", \"payment.status_code\" FROM \"shop-logs\" WHERE trace_id = '$TRACE' ORDER BY time_unix_nano"

q "8. p50 and p95 duration of 'POST bank-gateway /authorize' by payment version" \
  'SELECT "service.version", count(*) AS n, approx_percentile_cont(span_duration_ns, 0.5) / 1000000.0 AS p50_ms, approx_percentile_cont(span_duration_ns, 0.95) / 1000000.0 AS p95_ms, max(span_duration_ns) / 1000000.0 AS max_ms FROM "shop-traces" WHERE span_name = '"'"'POST bank-gateway /authorize'"'"' GROUP BY 1 ORDER BY 1'
