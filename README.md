# docker-phonon-tts

Local, CPU-only OpenAI-compatible Phonon speech endpoint. Compose runs Gradium's **official** `ptts-openai-server:0.9.0` privately behind a small Python proxy that always cleans agent-output formatting and splits long replies. The proxy owns the loopback-only port; the official model server is not published to the host. Runs beside `docker-pocket-tts`.

## Start and test

For the default checkpoint, accept its Hugging Face access prompt and make sure the configured token file already exists (see **Pick a checkpoint** below).

```sh
cd ~/Workspace/docker-phonon-tts
# Optional, only if you need overrides and .env does not exist: cp .env.example .env
docker compose up -d --build --wait --wait-timeout 240 &&
curl -fsS http://127.0.0.1:49114/health &&
curl -fsS http://127.0.0.1:49114/v1/audio/voices &&
curl -fsS http://127.0.0.1:49114/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"model":"tts-1","voice":"default","input":"Hello from Phonon.","response_format":"mp3"}' \
  -o hello.mp3
# macOS: afplay hello.mp3
```

Compose waits for the proxy health check, which queries Phonon. If the wait fails, check `docker compose logs phonon agent-tts` for download, token, or startup errors before retrying the HTTP commands.

OpenAI SDK base URL: `http://127.0.0.1:49114/v1`; API key: any placeholder (neither service checks it). Full endpoint: `POST /v1/audio/speech`. Supported `response_format`: `mp3` (default), `opus`, `wav`, `pcm`. `GET /v1/models`, `GET /v1/audio/voices`, and `GET /health` pass through to Phonon. The request's `model` string is accepted but **ignored**; `PTTS_MODEL` in Compose selects the actual checkpoint. Phonon limits each request to 4096 input characters. The proxy accepts up to **32,000 characters** both before and after cleanup, with at most **12** sequential requests of up to 3500 characters each. It runs one generation at a time and allows four waiting requests for up to 30 seconds each; a full queue or expired wait returns HTTP 429. Generation and streaming share a three-minute deadline, including time in the queue. The server does not accept arbitrary OpenAI voice names or variable speaking speeds by default.

## Long replies and audio streaming

The proxy always removes agent transcript scaffolding before Phonon's own pronunciation rewrites: source-link tails, tool markers, Markdown syntax, images and citations; it replaces fenced code and Markdown tables with brief spoken notices. This is a single fixed behavior—there are no cleanup/briefing switches. Because code and tables are deliberately omitted, do not use this endpoint when their literal contents must be spoken.

For long replies, it collects speech from consecutive Phonon chunks in order. **MP3 (the default), Opus, and raw PCM stream as audio is generated**, so playback can begin before the last chunk finishes. MP3/Opus use one FFmpeg encoder for the entire reply; the proxy does **not** concatenate complete compressed files. A standard WAV needs its final byte count in the header, so WAV waits until all chunks finish, then returns a correctly sized file. The proxy retries Phonon's `429 server_busy` for the affected chunk only, within the original request deadline. Before streaming, it passes through other Phonon HTTP errors and returns 502 for connection failures or invalid audio and 504 for timeouts. If streaming has already started, a failure terminates the stream early instead.

Run the local tests with `uv run --no-project --with aiohttp==3.14.5 python -m unittest discover -s tests -v`.

## Pick a checkpoint

`13.3m` is the **working default**, verified on this Mac with a real speech request. The three new English small models were released December 15, 2026; **each is gated on Hugging Face**. Accept the access prompt on the model page while signed into the account associated with `~/.secrets/hf_token`. Compose mounts that existing file read-only and the server reads it through `HF_TOKEN_PATH`; do not copy the token into `.env` or commit it. The fallback `31m` model is ungated, but this Compose configuration still expects an existing readable file at the `HF_TOKEN_FILE` bind source (default: `~/.secrets/hf_token`). Selecting `31m` does not remove that bind. Change `PTTS_MODEL` in an ignored `.env` file to choose another checkpoint:

| Model ID in `PTTS_MODEL` | Approx. q8 download | Voice options | Weight license |
| --- | ---: | --- | --- |
| `hf://gradium/phonon-4.5m-en-9voices` | 11.5 MB | Nine built-in names, including Tilly (default), Harper, Reuben | CC BY-NC 4.0 |
| `hf://gradium/phonon-6.8m-en` | 14.6 MB | Checkpoint default or Gradium Studio-exported voices | CC BY-NC 4.0 |
| `hf://gradium/phonon-13.3m-en` | 22.1 MB | Checkpoint default, named voices from the official catalog, or Studio-exported voices (default here) | CC BY-NC 4.0 |
| `hf://gradium/phonon-31m-en` | 64.5 MB | Checkpoint default | Apache-2.0 |

The announcement and release notes call the largest new model “13M” and show the older `phonon-13m-en` ID; the model page redirects to **`phonon-13.3m-en`**. Use the canonical ID above. The official server's pinned voice catalog is enabled by default; it downloads a separate set of voice profiles on first startup and lists them through `/v1/audio/voices`. With the 13.3M checkpoint, named conversational female voices include `Harper`, `Zoey`, `Juniper`, `Everly`, `Brooklyn`, `Delia`, `Hadley`, `Marlowe`, `Tilly`, `Maeve`, `Freya`, `Pippa`, `Bryony`, `Elodie-Rose`, `Imogen`, and `Lottie`. Pass a name as `voice`; the checkpoint default remains `default`. For the 4.5M model, list its built-in names after starting it; it does **not** take custom voice files. For the 6.8M and 13.3M models, mounting Studio-exported voices is a separate optional integration, not configured here.

```sh
# Optional .env to switch models (token is read from ~/.secrets/hf_token):
PTTS_IMAGE=ghcr.io/gradium-ai/ptts-openai-server:0.9.0
PTTS_PORT=49114
PTTS_MODEL=hf://gradium/phonon-4.5m-en-9voices

# Recreate after editing .env:
docker compose up -d --force-recreate --wait --wait-timeout 240
# Watch first-start downloads / errors:
docker compose logs -f
```

The image is pinned to `0.9.0`, the release that added small model support and built-in voice-name selection. A named volume caches downloads across container recreation. `docker compose down` preserves it; `docker compose down -v` deletes it.

## Licenses and model access

The original proxy code, Docker configuration, and documentation in **this repository** are licensed under the [MIT License](LICENSE). That license does **not** cover Gradium's server image, its voice profiles, or Phonon model weights; none of those are redistributed in this repository. Consult their upstream terms before using or redistributing them. In particular, the default `gradium/phonon-13.3m-en` model weights are [CC BY-NC 4.0](https://huggingface.co/gradium/phonon-13.3m-en), with a noncommercial restriction. The other checkpoint licenses are listed in the table above.

The Hugging Face access prompt for a gated model asks to share your account email and username with the model authors so they can grant access. Accepting it is **not** a license for this proxy and does not replace the model's license. Keep the access token in the local file mounted by Compose, never in the repository.

## Local/remote safety

The API **has no authentication**, and an `Authorization` header is ignored. Every endpoint requires a `Host` of `127.0.0.1`, `localhost`, or `[::1]`, with an optional port. Speech POSTs require `Content-Type: application/json`; if an `Origin` header is present, it must match the request's scheme and allowed `Host`. Clients such as curl and SDKs can omit `Origin`. Compose binds only to `127.0.0.1:49114` on this Mac and does not publish Phonon's port.

For remote access, prefer an authenticated tunnel that gives clients a local loopback URL, such as SSH local port forwarding. An authenticated HTTP reverse proxy must send a loopback `Host` to this service. If it serves browser clients, it must validate the browser's origin against its own public URL before rewriting the upstream `Origin` to match the loopback URL. Do not widen the host binding or expose this service directly; the Host check is not authentication.

Docker limits the official model container to 1 CPU / 768 MiB and the proxy to 0.5 CPU / 256 MiB (within this Mac's restricted Docker Desktop budget). The Hugging Face token stays in the existing host file: Compose mounts it read-only into the model container, not the proxy. Anyone with sufficient Docker access can still inspect mounts and read the file; do not treat a Docker host as a secret boundary.

The model is English-only and returns mono 24-kHz audio. Other non-English checkpoints and the optional Graphon transcription API exist, but are not configured in this TTS project. To stop: `docker compose down`.

Sources: [Gradium small-model announcement](https://huggingface.co/blog/phonon-small), [server guide](https://github.com/gradium-ai/xn-ptts/blob/main/ptts-openai-server/README.md), [v0.9.0 release](https://github.com/gradium-ai/xn-ptts/releases/tag/v0.9.0), [4.5M model card](https://huggingface.co/gradium/phonon-4.5m-en-9voices).
