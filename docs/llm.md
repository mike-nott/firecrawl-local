# Language models: extraction, summaries, questions and classification

Firecrawl's AI features need a language model. Point firecrawl-local at models you run yourself (Ollama, llama.cpp,
vLLM, LM Studio...) or a hosted OpenAI-compatible API, and these work:

| Feature | How to ask | Reply field |
|---|---|---|
| JSON extraction from a page | scrape `formats: [{"type": "json", "schema": {...}, "prompt": "..."}]` | `data.json` |
| Summary | scrape `formats: ["summary"]` | `data.summary` |
| Question about a page | scrape `formats: [{"type": "question", "question": "..."}]` (or the older `query`) | `data.answer` |
| Relevant passages, word for word | scrape `formats: [{"type": "highlights", "query": "..."}]` | `data.highlights` |
| A short answer to one question, with checked quotes | `POST /v2/ask`, or the MCP tool `firecrawl_ask` | `data.answer` |
| JSON from up to 10 pages at once | `POST /v2/extract` (Firecrawl's API), or the MCP tool `firecrawl_extract` | `data` |
| Classification with probabilities | `POST /v2/classify`, or the MCP tool `firecrawl_classify` | `data.answers` |
| Which models are up | `GET /v2/models`, or the MCP tool `firecrawl_models` | `data` |

Without `config/models.json`, these are switched off, and requests for them get a clear warning.

## Setting up `config/models.json`

Start from `config/models.json.example`, save it as `config/models.json` in your checkout, and run `sudo ./install.sh`.
Later, after editing `/opt/firecrawl/config/models.json` on the server, run `sudo fcl models`.

```json
{
  "auto": ["fast", "large"],
  "models": {
    "fast":  {"url": "http://192.0.2.20:11434/v1", "kind": "chat", "serves": "qwen", "fallback": "large",
              "good_for": "quick extraction, summaries and questions on single pages"},
    "large": {"url": "http://192.0.2.21:8000/v1", "kind": "chat", "serves": ".*", "fallback": "fast",
              "good_for": "harder reasoning, many pages at once, very long pages; slower"},
    "classifier": {"url": "http://192.0.2.22:8080/v1", "kind": "systemone", "serves": "clef",
              "good_for": "classification with probabilities"}
  }
}
```

| Field | Meaning |
|---|---|
| `url` | The OpenAI-compatible base URL, ending in `/v1`. **Use an IP address** for machines on your LAN or tailnet: the containers can't resolve local names. |
| `kind` | `chat` (any OpenAI-compatible chat model), or `systemone` (a classification model with the SystemOne API, such as Cloudflare's [clef](https://huggingface.co/Cloudflare/clef)). |
| `serves` | A regex matched against the model ids the server lists at `/v1/models`; the first match is used. `.*` means "whatever it's serving". Use a narrower pattern when one server serves several models. |
| `fallback` | The model to try when this one is down or fails. |
| `good_for` | One line, shown to agents in the MCP tool descriptions and `/v2/models`, so they can choose. Make it useful: speed, strengths and context size. |
| `api_key_env` | Optional. The name of a variable in `/opt/firecrawl/secrets/llm_keys.env` that holds the model's API key. |
| `auto` | The order tried when a request names no model. A model left out of it is used only when a request names it. |

**Examples of `url`:**

| Server | Typical `url` |
|---|---|
| Ollama | `http://<ip>:11434/v1` |
| llama.cpp `llama-server` | `http://<ip>:8080/v1` |
| vLLM, SGLang | `http://<ip>:8000/v1` |
| LM Studio | `http://<ip>:1234/v1` |
| A hosted OpenAI-compatible API | `https://api.example.com/v1`, with `api_key_env` |

## How a model is chosen

- **Every minute,** the front door reads each server's `/v1/models`. A model counts as **up** when its server answers
  and lists an id matching `serves`.
  - This copes with machines that are switched off, busy with something else, or serving a different model today.
  - `/status` and `/v2/models` show the live state.
- **Each request can name a model** with `model` (`"auto"` is the default). On a scrape, it goes next to `formats`. On
  extract and classify, it goes in the body.
  - **Named:** that model, or its `fallback` if it's down or fails.
  - **`auto`:** the first model in `auto` that is up, then the next if it fails.
- **A failed call** (connection refused, timeout, server error) marks the model down at once, so other requests skip
  it until the next check finds it back.
- **Every reply says which model answered.** On a scrape this is in `frontdoor.llm[]`, one entry per AI format; on
  extract and classify, in `frontdoor.llm`. Each entry gives:
  - `model` and `served`;
  - `seconds`, `input_tokens` and `output_tokens`;
  - `fallback_from`, if a fallback answered;
  - `truncated`, if the page was cut to fit the model's context.

## Thinking

`think: true` lets a model that supports it reason before answering. Use it for questions that need working out:
comparisons, totals, judgements. It is slower and produces more output, and it is off by default.

When thinking is on, the schema is given in the prompt rather than enforced, because some servers can't combine the two.

## What the model sees

- **The page as markdown.** For AI formats and extract, this is the **whole page** unless you set `onlyMainContent`
  yourself. Contact details, prices and addresses often live in headers, footers and sidebars, which main-content
  extraction drops.
- **For classify,** the main content only.
- **Pages too long for the model's context** are cut (`truncated: true`). Input is also capped at 400,000 characters.
- **The instructions** tell the model to use only the page, and to answer in its language. **Extraction** gives `null`
  for anything the page doesn't state, rather than a guess.
- **A JSON reply that doesn't parse** is retried once, with the error shown to the model. Then the next model is tried.

## Ask (`/v2/ask`)

For one fact or a yes/no about a page, such as a phone number, a price, opening hours or "do they offer X". The agent
gets a short answer instead of the whole page: a few hundred characters instead of thousands of tokens.

```sh
curl -s https://<server>/v2/ask -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "url": "https://example.com/contact",
  "question": "What is their phone number?"
}'
```

```json
{"success": true,
 "data": {"answer": "01234 567890", "found": true, "verified": true,
          "quotes": [{"text": "Call us on 01234 567890", "url": "https://example.com/contact"}]},
 "frontdoor": {"llm": {"model": "fast", "seconds": 0.4}, "sources": [{"url": "...", "ok": true}]}}
```

- **`found`:** whether the pages answer the question at all. If they don't, the answer says so, and there are no
  quotes.
- **`quotes`:** up to 3 passages the model copied from the pages. **The server checks each one against the page
  text** (ignoring markdown, spacing, case and dash styles). A quote that isn't really there is removed, with a
  warning.
- **`verified`:** true only when the answer is found and at least one quote checked out. An answer that is found but
  not verified hasn't been backed by the page: treat it with care.
- **Options:** up to 10 pages (`urls`), plus `model`, `think` and `scrapeOptions`, as for extract. Pages that can't be
  read are listed in `frontdoor.sources`. If none can be read, the request fails with that page's `failureReason`.

## Extract (`/v2/extract`)

Firecrawl's extract API, answered locally:

```sh
curl -s https://<server>/v2/extract -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "urls": ["https://example.com/about", "https://example.com/contact"],
  "prompt": "The company name, phone number and postal address.",
  "schema": {"type": "object", "properties": {"name": {"type": "string"}, "phone": {"type": "string"},
             "address": {"type": "string"}}},
  "model": "auto"
}'
# -> {"success": true, "id": "..."}; then GET /v2/extract/<id> until status is "completed"
```

- **The request:** up to 10 URLs, each scraped through the normal path (cache, retries, identities, `scrapeOptions`).
  The pages go to the model together, in one call.
- **The reply:** `frontdoor.sources` gives each page's outcome. A page that can't be read is left out, and listed.
- **Not supported:** wildcards (`/*`) and `enableWebSearch`. To find the pages first, use map, crawl or search.
- **Jobs are kept in memory for 24 hours** (not across a restart of the front door).
- **The MCP tool `firecrawl_extract`** does the same in one call and returns the result directly.

## Classify (`/v2/classify`)

This needs a `systemone` model. It answers several questions about a page or a text in one call, in well under a
second, with a probability for every answer:

```sh
curl -s https://<server>/v2/classify -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "url": "https://example.com/",
  "questions": {
    "kind":    {"type": "choice", "options": ["shop", "news", "blog", "company site"]},
    "local":   {"type": "yes_no", "instructions": "Is this a local business?"},
    "quality": {"type": "score", "options": ["poor", "fair", "good"]}
  }
}'
```

**Question types:**
- **`choice`:** `options` is a list, or an object of `option: description` (descriptions help the model).
- **`yes_no`:** answered with the probability of yes, plus `answer` true or false.
- **`score`:** `options` are levels, lowest first. Answered with the expected `score`, the likeliest `level`, and the
  probability of each level.

Use `text` instead of `url` to classify text you already have.

## Security

Containers can't reach any private or tailnet address ([security.md](security.md)). The models are the one
exception:
- **Rules:** for each private `host:port` in `models.json`, the firewall lets **the front door alone** (its fixed
  address, `FC_FRONTDOOR_IP`) connect to that port.
- **What stays blocked:** the browsers, the API, and every other port on those machines.
- **Checks:** the smoke test confirms each of these.
- **Hosted APIs** on public addresses need no exception.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| A model shows `DOWN` on `/status` | Its server didn't answer `/v1/models`, or doesn't list an id matching `serves`. The error column says which. |
| `failureReason: llm_unavailable` | No model that could answer is up. The scrape's markdown is still returned. |
| `failureReason: llm_failed` | The models answered but failed: invalid JSON twice, a server error or a timeout. The warning says which model and why. |
| A model is up but can't be reached | Run `sudo fcl models` after editing `models.json`: it re-applies the firewall exception and restarts the front door. |
| Answers miss details that are on the page | Check `truncated` in `frontdoor.llm`, and that `onlyMainContent` isn't set to true. |
| `model 'x' is a systemone model` | Classification models only answer `/v2/classify`. |
