# Parseable + Claude Code: finding a bad release

I wanted to know one thing. Can Claude Code find the cause of a failure when it can read only logs and traces?

So I ran a small test on my laptop.

- A small Python shop sends logs and traces to Parseable v3.2.9.
- After 90 seconds, a new version of the payment service starts to fail.
- Claude Code gets three read-only Parseable tools and one question from a customer.

Claude Code found the cause in less than 30 seconds each time. I ran the test three times, and all three runs gave the same cause.

## What is in this repo

| File | What it is |
| --- | --- |
| `shop.py` | The shop app. It sends OpenTelemetry logs and traces to Parseable. |
| `queries.sh` | The SQL queries I ran to check the data by hand. |
| `claude-code-mcp.json` | The MCP config for the Claude Code session. Put your API key in place of `__KEY__`. |
| `runs/run1.md` | The first Claude Code run: every tool call, every query, and the full answer. |
| `runs/run2.md` | The second Claude Code run, on the same data. |
| `runs/run3.md` | A third run, on a fresh run of the shop. 12 tool calls, same cause. |

## How to run it

You need Docker, `uv`, Node.js 18 or later, Claude Code and `jq`. `uv` downloads Python 3.12 for you if your machine does not have it.

**1. Start Parseable**

```bash
docker run -d --rm --name parseable \
  -v "$PWD/data/parseable:/data" \
  -e P_FS_DIR=/data/store -e P_STAGING_DIR=/data/staging \
  -e P_USERNAME=admin -e P_PASSWORD=admin \
  -p 8000:8000 \
  quay.io/parseablehq/parseable:v3.2.9 parseable local-store
```

**2. Run the shop for three minutes**

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python \
  opentelemetry-sdk==1.46.1 \
  opentelemetry-exporter-otlp-proto-http==1.46.1

.venv/bin/python -W error::DeprecationWarning shop.py
```

**3. Create a read-only role and an API key**

```bash
curl -s -w '\nHTTP %{http_code}\n' -u admin:admin -X PUT http://localhost:8000/api/v1/role/shop-reader \
  -H 'Content-Type: application/json' \
  -d '[{"privilege":"reader","resource":{"stream":"shop-logs"}},{"privilege":"reader","resource":{"stream":"shop-traces"}}]'

curl -s -u admin:admin -X POST http://localhost:8000/api/prism/v1/apikeys \
  -H 'Content-Type: application/json' \
  -d '{"keyName":"claude-code-demo","roles":["shop-reader"]}'
```

The first command prints only `HTTP 200`. The second command prints the API key. Put the key in `claude-code-mcp.json`.

**4. Ask the question**

Run this from an empty folder, so Claude Code cannot read `shop.py`. Ask soon after the shop run, because the question says "a few minutes ago".

```bash
claude -p "Customers say the Buy button started to fail a few minutes ago. Use the Parseable tools to find the root cause. Show the evidence for your answer." \
  --output-format stream-json --verbose \
  --mcp-config /path/to/claude-code-mcp.json --strict-mcp-config \
  --tools "" --allowedTools "mcp__Parseable" --permission-prompts none \
  --disallowedTools "Bash" "Read" "Write" "Edit" "Glob" "Grep" "WebFetch" "WebSearch" "Agent" \
  < /dev/null > run1.json 2> run1.err

tail -n 1 run1.json | jq -r '.result'
```

## What I used

| Tool | Version |
| --- | --- |
| Parseable | v3.2.9 |
| Parseable MCP server | 0.3.3 |
| Claude Code | 2.1.346, with the model `claude-sonnet-5-5` |
| OpenTelemetry Python SDK | 1.46.1 |
| Python | 3.12.14 |
| Docker | 29.8.0 |

## What I got

| | Run 1 | Run 2 | Run 3 (fresh data) |
| --- | --- | --- | --- |
| Tool calls | 7 | 7 | 12 |
| Time | 19.7 s | 18.0 s | 25.6 s |
| Output tokens | 2,496 | 2,349 | 3,801 |
| Cost that Claude Code reported | $0.058 | $0.066 | $0.088 |

All three runs said the same thing: payment 1.4.2 waits only 300 ms for the bank gateway, and many bank calls take longer than 300 ms. The number of tool calls changes from run to run.

I also checked the numbers in the first answer with my own SQL. The answer said 515 orders succeeded before the release. My SQL shows that 515 is the count for the whole test. 355 orders succeeded before the release, and the other 160 succeeded after it.

This does not change the root cause. But it shows why you should check the numbers yourself before you make changes to production.

## Clean up

```bash
# Delete the API key. The key ID comes from the create response.
curl -s -u admin:admin -X DELETE http://localhost:8000/api/prism/v1/apikeys/<keyId>

# Remove the MCP server from Claude Code, if you added it with `claude mcp add`.
claude mcp remove Parseable -s local

docker stop parseable
```

The data stays in the folder `data/parseable`. Delete the folder if you do not need the data.
