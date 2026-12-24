# one-min-ai-gateway

OpenAI-compatible gateway for [1min.ai](https://1min.ai/).

1min.ai exposes a feature-oriented API. This gateway provides a small
OpenAI-compatible surface for clients that expect `/v1/models`,
`/v1/chat/completions`, and `/v1/images/generations`.

## Run

Use the published container image:

```sh
docker run --rm -p 5001:5001 ghcr.io/abd-enterprises/one-min-ai-gateway:latest
```

Or build locally with Docker Compose:

```sh
docker compose up -d --build
```

The gateway listens at:

```text
http://localhost:5001/v1
```

Clients pass the 1min.ai API key as an OpenAI-style bearer token. The
gateway does not store API keys.

Useful environment variables:

- `PORT`: listen port inside the container, default `5001`
- `HOST`: listen host, default `0.0.0.0`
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

## Plain Python

```sh
python -m venv .venv
. .venv/bin/activate
pip install -e .
python server.py
```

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
        "gemini-2.5-flash": {
          "name": "Gemini 2.5 Flash"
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

## Images

`POST /v1/images/generations` returns the download address of each image in
`url`. 1min.ai lists the images of an answer by storage key and gives the
address separately, in `temporaryUrl`; the gateway returns the address that
belongs to each key. This is based on the documentation of 1min.ai and has not
yet been tested with a real answer.

- The address is signed and valid for a limited time, so save the image soon.
  1min.ai does not document how long.
- 1min.ai can make several images and give the address of one. Its
  documentation shows this for some models, and no way to get the others. Only
  images with an address are returned, so there can be fewer than `n`. The
  header `x-1min-record-id` then names the record, which lists the storage key
  of every image.
- If the answer brings no image with an `http` or `https` address, because it is
  not ready or has none, the gateway asks 1min.ai once more for the record. That
  lookup starts no new image. If it does not help, the answer is a `504` when
  the image is still being made and otherwise a `502`. The image may have been
  charged, so do not send the request again: the message names the record id and
  the storage key, if there is one. With your key you can read the record later,
  at `GET https://api.1min.ai/api/results/<record id>`
  ([documentation](https://docs.1min.ai/docs/api/get-result)). A request that
  times out or loses its connection has no record id, and the message says so.
- `response_format` can only be `url`. `b64_json` is refused with a `400` before
  anything is sent to 1min.ai.

## Security

- API keys are read from request `Authorization: Bearer ...` headers.
- API keys are not written to disk.
- Prompts and keys are not logged by default.

## Image Publishing

Pushes to `main` publish `ghcr.io/abd-enterprises/one-min-ai-gateway:latest`
and a `sha-<commit>` tag; pushing a `v*` tag also publishes `X.Y.Z` and `X.Y`
tags. Images are built for `linux/amd64` and `linux/arm64`.

The image verifies build and runtime dependency hashes from
`requirements-container.txt`, then builds the local package offline.
To refresh the lock after a dependency change, run from the repository root:

```sh
python3.12 -c 'import tomllib; print(*tomllib.load(open("pyproject.toml", "rb"))["build-system"]["requires"], sep="\n")' | \
  uv pip compile pyproject.toml - --generate-hashes --python-version 3.12 --only-binary :all: \
    --no-header --default-index https://pypi.org/simple -o requirements-container.txt
```
