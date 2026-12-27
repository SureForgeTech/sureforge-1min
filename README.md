# one-min-ai-gateway

OpenAI-compatible gateway for [1min.ai](https://1min.ai/).

1min.ai exposes a feature-oriented API. This gateway provides a small
OpenAI-compatible surface for clients that expect `/v1/models`,
`/v1/chat/completions`, and `/v1/images/generations`.

The repository is called `sureforge-1min`. The program, the Python package and
the container keep the name the project started with, `one-min-ai-gateway`.

## Run

You need a 1min.ai API key to get answers, but not to start the gateway. There
is no public container image yet, so build it from a clone:

```sh
git clone https://github.com/SureForgeTech/sureforge-1min.git
cd sureforge-1min
docker build -t one-min-ai-gateway:local .
docker run --rm -p 127.0.0.1:5001:5001 one-min-ai-gateway:local
```

Or run it with Python 3.11 or later, from the same directory:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install .
sureforge-1min
```

The command is installed as `sureforge-1min`. The name the project started
with, `one-min-ai-gateway`, is installed as well and still works.

Then, in another terminal:

```sh
curl http://localhost:5001/healthz
```

```json
{"ok":true,"version":"0.1.1"}
```

Put your 1min.ai key in place of `YOUR_1MIN_API_KEY` and ask a question (this
uses credits of your account):

```sh
curl http://localhost:5001/v1/chat/completions \
  -H "Authorization: Bearer YOUR_1MIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Say hello."}]}'
```

The answer has the OpenAI shape, on one line; the text, the id and the counts
differ:

```json
{"choices":[{"finish_reason":"stop","index":0,"message":{"content":"Hello!","role":"assistant"}}],"created":1798070400,"id":"chatcmpl-...","model":"gpt-4o-mini","object":"chat.completion","usage":{"completion_tokens":2,"prompt_tokens":5,"total_tokens":7}}
```

`curl http://localhost:5001/v1/models` lists the model names. OpenAI clients
use the base URL `http://localhost:5001/v1` and the 1min.ai key as the API key.
The gateway does not store API keys.

### Who can reach it

By default the gateway listens on this computer only (`HOST=127.0.0.1`),
has no login of its own and allows browser requests from any site
(`CORS_ALLOW_ORIGIN=*`). A caller needs a 1min.ai key to get an answer, but
`/healthz` and `/v1/models` need none. The traffic is plain HTTP, so on a
network the keys can be read on the way.

Set `HOST` to another address to serve other machines; put a proxy with TLS in
front of it. In a container the image sets `HOST=0.0.0.0` for itself, so
limit the published port, as `-p 127.0.0.1:5001:5001` does.

Docker Compose publishes the port on all interfaces and starts the container
again after a reboot. To limit it to your own computer:

```sh
ONE_MIN_GATEWAY_PORT=127.0.0.1:5001 docker compose up -d --build
```

## Settings

The gateway reads its settings from environment variables:

- `PORT`: listen port inside the container, default `5001`
- `HOST`: listen host, default `127.0.0.1` (this computer only)
- `CATALOG_TTL_SECONDS`: model catalog cache TTL in seconds, default `300`
- `MAX_UPSTREAM_RETRIES`: how many times a request the upstream declined with 429 or 503 is sent again, default `2`, at most `10`
- `UPSTREAM_RETRY_BACKOFF_SECONDS`: the wait before the first retry, which doubles with every attempt unless the upstream asks for a longer one, default `0.25`, at most `60`
- `UPSTREAM_RETRY_MAX_SECONDS`: the longest wait any attempt may take, default `5`, at most `60`. A `Retry-After` header of the upstream never shortens the wait and never makes it longer than this
- `CATALOG_RETRY_SECONDS`: how long a failed model catalog fetch is remembered before the upstream is asked again, default `10`; a value of zero or less means one second
- When the model catalog cannot be fetched and no earlier copy was kept, `/v1/models`, `/v1/images/generations` and the image path of `/v1/chat/completions` answer `503` with the code `catalog_unavailable`. A catalogue the gateway cannot read -- one whose entries are not objects, or of which not one entry carries an identifier -- is a failure too, so the last catalogue that was read is served instead. The identifier of an entry is read from `id`, `modelId` or `model`, in that order; a name the upstream gave a model for display is not one of them
- `MAX_IMAGE_BYTES`: maximum image upload/fetch payload in bytes, default `10485760` (10 MB)
- `MAX_REQUEST_BYTES`: the budget for a whole request in bytes, default `33554432` (32 MB); a larger body is refused with `413`. The budget holds the inline images of a request together: two images of the image limit need about 27 MB and fit, three need about 40 MB and are refused. A body of one megabyte more than the budget is refused by the server in front of the gateway, with a plain-text `413`, because it cannot answer with the error shape of the gateway. A body at the budget is held about four times over while it is read, parsed and forwarded, so with the default eight workers a busy gateway can hold around a gigabyte of bodies
- `CORS_ALLOW_ORIGIN`: CORS origin value, default `*`
- `DEFAULT_CHAT_MODEL`: default fallback chat model, default `gpt-4o`
- `DEFAULT_IMAGE_MODEL`: default fallback image generator model, default `black-forest-labs/flux-schnell`
- `ONE_MIN_API_BASE_URL`: upstream 1min.ai API base endpoint, default `https://api.1min.ai`
- `GATEWAY_VERIFY_SSL`: enforce SSL/TLS verification on upstream HTTP calls, default `true` (set to `false` only in local test environments)
- `WAITRESS_THREADS`: internal Waitress server worker thread concurrency, default `8`
- `LOG_LEVEL`: console log severity filter (`DEBUG`, `INFO`, `WARNING`, `ERROR`), default `INFO`
- `GATEWAY_POOL_SIZE`: maximum connection pool size inside HTTP persistent adapters, default `20`
- `GATEWAY_POOL_CONNECTIONS`: persistent pool connections count inside HTTP persistent adapters, default `20`
- `PROPAGATE_HEADERS`: comma-separated list of HTTP request headers to forward from incoming clients to upstream 1min.ai (e.g. `X-Gateway-Trace,X-Client-Id`), default `""`

The gateway writes no settings, no data and no log files. The settings are
the environment variables above, the copy of the model catalog stays in
memory, and the logs go to the standard error output of the process: the
terminal, or the log of the service that runs it. Nothing is written into
the folder the program is installed in.

## OpenCode

Example provider config:

```jsonc
{
  "provider": {
    "1min-ai": {
      "name": "1min.ai Gateway",
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://localhost:5001/v1"
      },
      "models": {
        "gpt-4o-mini": {
          "name": "GPT-4o mini"
        }
      }
    }
  }
}
```

Store the credential with OpenCode or pass it as the client API key.

## Endpoints

- `GET /healthz`
- `GET /v1/models`
- `POST /v1/chat/completions`
- `POST /v1/images/generations`

## Limits

From a chat request the gateway reads only `model`, `messages`, `tools`,
`stream` and `stream_options.include_usage`. Of an image request it sends only
`model`, `prompt`, `n` and `size` to 1min.ai.

**Every other chat field is ignored without an error.** That includes
`temperature`, `top_p`, `max_tokens`, `max_completion_tokens`, `stop`, `seed`,
`tool_choice` and `response_format`. Many clients send some of them with every
request, so refusing them would stop those clients from working. If you depend
on one, for example `max_tokens` to limit cost or `response_format` to get
JSON, this gateway does not give you that.

- A chat request always returns one choice; `n` is ignored.
- The messages of a conversation are joined into one text prompt with a role
  name before each. The system message is part of that text, not a separate
  instruction.
- Chat images need a model that 1min.ai lists for images. An image address must
  be public.
- Generated images never come back as data: `b64_json` is not supported.
- Tool calls are recognised in the text of the answer; see Tool Calling below.
- A chat answer that is not streamed must be ready within about 90 seconds.
  After that 1min.ai returns an unfinished record, keeps writing the answer and
  charges it as usual. The gateway does not fetch the answer later, so you do
  not get it. Do not send the request again: it can be charged twice. 1min.ai
  documents this limit only for chats that are not streamed, so use
  `"stream": true` for long answers.
- The gateway itself gives up when 1min.ai sends nothing for three minutes. The
  request may be charged all the same.
- There are no other endpoints: no embeddings, audio, files, Responses API or
  legacy completions.

## Token counts

The token counts the gateway reports in `usage` are an estimate, not the count
of a model provider's tokeniser. The estimate needs no model file and no
network, so it is the same in every deployment: a word is a token, a run of
digits is counted in groups of up to three, a mark of punctuation is a token,
and a character of the Chinese, Japanese or Korean writing is counted on its
own.

The estimate was measured on 2026-11-18 against the `cl100k_base` tokeniser,
built offline from the vocabulary of the `tiktoken-offline` wheel, over the
samples below. The table gives the count of the tokeniser, the count of the
gateway before the change and the count of the gateway now. The last four
rows are the files of the repository as they were before the change.

| sample | `cl100k_base` | before | now |
|---|---|---|---|
| `你好世界，今天天气很好，我们一起去公园散步吧。这是一个测试。` | 33 | 8 | 30 |
| `こんにちは世界、今日はいい天気ですね。一起去公園に行きましょう。` | 31 | 6 | 32 |
| `안녕하세요 세계, 오늘 날씨가 좋네요. 같이 공원에 가요.` | 34 | 11 | 25 |
| `README.md` | 1301 | 1264 | 1297 |
| `CHANGELOG.md` | 1397 | 1357 | 1375 |
| `server.py` | 18674 | 17368 | 17488 |
| `tests/test_server.py` | 23235 | 22865 | 23126 |

A word that no tokeniser holds in one piece is counted as one token, while a
real tokeniser splits it into several. No rule of that kind can be had without
the vocabulary of the model, so the count stays an estimate.

## Errors

Every failure has the error body of the OpenAI API. 1min.ai can report a
failure inside an HTTP 200 answer; the gateway gives it an error status:

| What happened | Status | `code` |
|---|---|---|
| `model` is not a non-empty string | 400 | `invalid_model` |
| `messages` or `tools` is malformed | 400 | `invalid_request_error` |
| 1min.ai refused the key | 401 | `invalid_api_key` |
| The account has no credits left | 429 | `insufficient_quota` |
| 1min.ai limited the rate | 429 | `rate_limit_exceeded` |
| 1min.ai failed, or its answer holds no result | 502 | `upstream_error` |
| The connection to 1min.ai failed | 502 | `upstream_unreachable` |
| 1min.ai did not answer in time, or was still working on the answer | 504 | `upstream_timeout` |

Any other error status of 1min.ai is passed on.

**Sending a request again can charge you twice.** For a chat that is not
streamed, 1min.ai stops waiting after about 90 seconds and returns an unfinished
record. It still writes the answer and charges it, but the gateway does not
fetch it later: you get the `504`. A connection that breaks or times out may
have carried the request too.

Many clients send a request again on their own after a 429 or a 5xx, the
official OpenAI clients twice by default. The gateway therefore adds the header
`x-should-retry: false` to every error after which the request may have been
charged, and the official clients obey it. The header is left out only when the
request was not handled: 1min.ai declined it with a 429 or 503, no connection
to 1min.ai was made, or the gateway refused it. **A client that ignores the
header sends the request again, and each time can be charged.** The Vercel AI
SDK, which the OpenCode example uses, goes by the status alone (read in its
source on 2026-12-23). Switch retries off in such a client (`maxRetries: 0` in
the AI SDK). A client that gives up waiting before the gateway answers, because
its own timeout is short, may send the request again as well.

A stream that fails before its first chunk gets the same status and body. A
stream that fails later ends with a `data:` line that holds the error body,
without a `finish_reason` and without `[DONE]`: treat its text as incomplete.
That includes a stream that ends without the `done` event of 1min.ai while its
record says the answer is still being written.

One case cannot be told apart: 1min.ai does not promise a `done` event, so a
stream that closes in good order after some text, without `done` and without
such a record, is passed on as a finished answer. Its text could be cut off.

1min.ai does not document how this API reports missing credits, so the gateway
recognises them by the words of the error message.

## Tool Calling

1min.ai models do not consistently return native OpenAI `tool_calls`.
The gateway includes a best-effort compatibility shim for common
tool-call-shaped text patterns and converts those into OpenAI-compatible
`tool_calls`.

This is intentionally conservative. It should not be treated as a
guarantee of native tool calling support from every model.

## Security

- API keys are read from request `Authorization: Bearer ...` headers.
- API keys are not written to disk.
- Prompts and keys are not logged by default.

## Image Publishing

Pushes to `main` build `ghcr.io/sureforgetech/sureforge-1min:latest` and a
`sha-<commit>` tag; pushing a `v*` tag also builds `X.Y.Z` and `X.Y` tags, for
`linux/amd64` and `linux/arm64`. The package is not public, so
`docker pull` without access answers `unauthorized` (checked 2026-12-23); build
the image from a clone instead.

The image verifies build and runtime dependency hashes from
`requirements-container.txt`, then builds the local package offline.
To refresh the lock after a dependency change, run from the repository root:

```sh
python3.12 -c 'import tomllib; print(*tomllib.load(open("pyproject.toml", "rb"))["build-system"]["requires"], sep="\n")' | \
  uv pip compile pyproject.toml - --generate-hashes --python-version 3.12 --only-binary :all: \
    --no-header --default-index https://pypi.org/simple -o requirements-container.txt
```
