"""Small OpenAI speech proxy: fixed agent cleanup before the official Phonon server."""

import asyncio
from contextlib import aclosing, suppress
import json
import os
import re
import tempfile
import wave

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from app.chunking import split_for_phonon
from app.cleanup import clean_agent_text


UPSTREAM_KEY = web.AppKey('upstream', str)
SPEECH_RESPONSE_KEY = web.RequestKey('speech_response', web.StreamResponse)
MAX_INPUT_CHARS = 32000
MAX_SPEECH_PARTS = 12
MAX_QUEUED_REQUESTS = 4
QUEUE_WAIT_SECONDS = 30
GENERATION_DEADLINE_SECONDS = 180
_LOOPBACK_AUTHORITY = re.compile(r'(?:localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?', re.I | re.ASCII)


class _GenerationQueue:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.admitted = 0  # includes the request currently using the model


GENERATION_QUEUE_KEY = web.AppKey('generation_queue', _GenerationQueue)


class _InvalidAudio(Exception):
    pass


class _UpstreamStatus(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body


def _is_server_busy(body):
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    error = payload.get('error') if isinstance(payload, dict) else None
    return isinstance(error, dict) and error.get('code') == 'server_busy'


async def _pcm_blocks(session, upstream_url, parts, data):
    for part in parts:
        payload = {**data, 'input': part, 'response_format': 'pcm'}
        retry_delay = 0.1
        while True:
            async with session.post(upstream_url, json=payload) as upstream:
                if upstream.status == 200:
                    if upstream.content_type != 'audio/pcm':
                        raise _InvalidAudio('Expected audio/pcm from Phonon')
                    size = upstream.content_length
                    if size is not None and (size < 2 or size % 2):
                        raise _InvalidAudio('Invalid PCM content length')
                    # Raw s16le has no signature. Require at least one complete sample.
                    yield await upstream.content.readexactly(2)
                    pending = b''
                    async for block in upstream.content.iter_chunked(8192):
                        block = pending + block
                        aligned = len(block) & ~1
                        if aligned:
                            yield block[:aligned]
                        pending = block[aligned:]
                    if pending:
                        raise _InvalidAudio('Incomplete PCM sample')
                    break
                body = await upstream.read()
                if upstream.status != 429 or not _is_server_busy(body):
                    raise _UpstreamStatus(upstream.status, body)
            # Phonon can still be releasing its worker after a canceled request.
            # Retry only this unstarted part, under the request's original deadline.
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 1.0)


async def _begin_audio(request, content_type, *, length=None):
    response = web.StreamResponse(headers={'Content-Type': content_type})
    response.content_length = length
    await response.prepare(request)
    request[SPEECH_RESPONSE_KEY] = response
    return response


async def _ogg_page(stdout):
    header = await stdout.readexactly(27)
    if header[:5] != b'OggS\x00':
        raise _InvalidAudio('Invalid Ogg page header')
    segments = await stdout.readexactly(header[26])
    payload = await stdout.readexactly(sum(segments))
    return header + segments, payload


async def _encoded_prefix(stdout, audio_format):
    if audio_format == 'mp3':
        header = await stdout.readexactly(4)
        # FFmpeg is configured for 24-kHz, 64-kbps MPEG-2 Layer III, without ID3.
        if header[0] != 0xff or header[1] & 0xfe != 0xf2 or header[2] & 0xfc != 0x84:
            raise _InvalidAudio('Invalid MP3 frame header')
        frame_size = (72000 * 64) // 24000 + ((header[2] >> 1) & 1)
        return header + await stdout.readexactly(frame_size - len(header))
    pages = []
    # The two Ogg Opus header pages alone aren't playable audio.
    for expected in (b'OpusHead', b'OpusTags', b''):
        header, payload = await _ogg_page(stdout)
        if not payload or not payload.startswith(expected):
            raise _InvalidAudio('Missing Ogg Opus header or audio page')
        pages.extend((header, payload))
    return b''.join(pages)


async def _stream_encoded(request, first_pcm, pcm, audio_format):
    flags, content_type = {
        'mp3': (['-c:a', 'libmp3lame', '-b:a', '64k', '-write_xing', '0', '-id3v2_version', '0', '-f', 'mp3'], 'audio/mpeg'),
        'opus': (['-c:a', 'libopus', '-b:a', '64k', '-page_duration', '100000', '-f', 'opus'], 'audio/opus'),
    }[audio_format]
    ffmpeg = await asyncio.create_subprocess_exec(
        os.environ.get('FFMPEG_BIN', 'ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-f', 's16le', '-ar', '24000', '-ac', '1', '-i', 'pipe:0',
        *flags, 'pipe:1', stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def feed():
        try:
            ffmpeg.stdin.write(first_pcm)
            await ffmpeg.stdin.drain()
            async for block in pcm:
                ffmpeg.stdin.write(block)
                await ffmpeg.stdin.drain()
        finally:
            ffmpeg.stdin.close()

    feeder = asyncio.create_task(feed())
    try:
        try:
            prefix = await _encoded_prefix(ffmpeg.stdout, audio_format)
        except (asyncio.IncompleteReadError, _InvalidAudio):
            if feeder.done():
                feeder.result()  # Keep an upstream timeout/error if it caused encoder EOF.
            raise
        # Closing the input pipe after a failure can flush a valid-looking prefix.
        if feeder.done():
            feeder.result()
        response = await _begin_audio(request, content_type)
        await response.write(prefix)
        while block := await ffmpeg.stdout.read(8192):
            await response.write(block)
        if await ffmpeg.wait() != 0:
            if feeder.done():
                feeder.result()
            raise _InvalidAudio('Audio encoder failed')
        await feeder
        await response.write_eof()
        return response
    finally:
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)
        if ffmpeg.returncode is None:
            with suppress(ProcessLookupError):
                ffmpeg.kill()
        # Drain on abort so a paused pipe cannot delay process cleanup.
        await ffmpeg.stdout.read()
        await ffmpeg.wait()


async def _full_wav(request, first_pcm, pcm):
    # A standard RIFF header needs the final length: WAV waits, unlike MP3/Opus/PCM.
    with tempfile.TemporaryFile() as output:
        with wave.open(output, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(24000)
            wav.writeframesraw(first_pcm)
            async for block in pcm:
                wav.writeframesraw(block)
        size = output.tell()
        output.seek(0)
        response = await _begin_audio(request, 'audio/wav', length=size)
        while block := output.read(8192):
            await response.write(block)
        await response.write_eof()
        return response


def _speech_error(status, code, message, *, kind='invalid_request_error'):
    return web.json_response({'error': {
        'message': message, 'type': kind, 'param': None, 'code': code,
    }}, status=status)


@web.middleware
async def _require_loopback_host(request, handler):
    hosts = request.headers.getall('Host', [])
    authority = _LOOPBACK_AUTHORITY.fullmatch(hosts[0]) if len(hosts) == 1 else None
    if not authority or (authority[1] is not None and not 1 <= int(authority[1]) <= 65535):
        return _speech_error(403, 'invalid_host', 'Host must be a loopback address or localhost')
    return await handler(request)


async def _speech(request: web.Request) -> web.StreamResponse:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + GENERATION_DEADLINE_SECONDS
    origins = request.headers.getall('Origin', [])
    # Use the Host validated by middleware, not an authority from the request target.
    if origins and origins != [f'{request.scheme}://{request.headers["Host"].lower()}']:
        return _speech_error(403, 'invalid_origin', 'Cross-origin speech requests are not allowed')
    if request.content_type != 'application/json':
        return _speech_error(415, 'invalid_content_type', 'Content-Type must be application/json')
    try:
        data = await request.json()
    except (ValueError, LookupError):
        return _speech_error(400, 'invalid_json', 'Invalid JSON body or charset')
    if not isinstance(data, dict) or not isinstance(data.get('input'), str) or not data['input'].strip():
        return web.json_response({'error': {
            'message': 'input must be a nonempty string', 'type': 'invalid_request_error',
            'param': 'input', 'code': 'invalid_input',
        }}, status=400)
    if len(data['input']) > MAX_INPUT_CHARS:
        return web.json_response({'error': {
            'message': f'input exceeds {MAX_INPUT_CHARS} characters', 'type': 'invalid_request_error',
            'param': 'input', 'code': 'input_too_long',
        }}, status=413)
    audio_format = data.get('response_format', 'mp3')
    if audio_format not in ('mp3', 'opus', 'wav', 'pcm'):
        return web.json_response({'error': {
            'message': 'response_format must be mp3, opus, wav or pcm',
            'type': 'invalid_request_error', 'param': 'response_format', 'code': 'invalid_format',
        }}, status=400)
    cleaned = clean_agent_text(data['input'])
    if len(cleaned) > MAX_INPUT_CHARS:
        return _speech_error(413, 'cleaned_input_too_long', f'Cleaned input exceeds {MAX_INPUT_CHARS} characters')
    parts = split_for_phonon(cleaned)
    if len(parts) > MAX_SPEECH_PARTS:
        return _speech_error(413, 'too_many_parts', f'Input splits into more than {MAX_SPEECH_PARTS} speech parts')
    if not parts:
        return web.json_response({'error': {'message': 'No speakable text', 'type': 'invalid_request_error', 'param': 'input', 'code': 'empty_input'}}, status=400)

    queue = request.app[GENERATION_QUEUE_KEY]
    if queue.admitted >= MAX_QUEUED_REQUESTS + 1:
        return _speech_error(429, 'queue_full', 'Speech generation queue is full')
    queue.admitted += 1
    try:
        async with asyncio.timeout_at(deadline):
            try:
                async with asyncio.timeout(QUEUE_WAIT_SECONDS):
                    await queue.lock.acquire()
            except TimeoutError:
                return _speech_error(429, 'queue_timeout', 'Timed out waiting for the speech model')
            try:
                # Also check here in case disconnect and lock release race.
                if request.transport is None or request.transport.is_closing():
                    raise asyncio.CancelledError
                if loop.time() >= deadline:
                    raise TimeoutError
                return await _run_speech(request, data, parts, audio_format)
            finally:
                queue.lock.release()
    except TimeoutError:
        return _finish_failure(request, _speech_error(504, 'upstream_timeout', 'Speech generation timed out', kind='server_error'))
    except _UpstreamStatus as exc:
        return _finish_failure(request, web.Response(body=exc.body, status=exc.status, content_type='application/json'))
    except (ClientError, OSError, asyncio.IncompleteReadError, _InvalidAudio):
        return _finish_failure(request, _speech_error(502, 'bad_gateway', 'Failed to receive valid speech audio', kind='server_error'))
    finally:
        queue.admitted -= 1


def _finish_failure(request, error):
    response = request.get(SPEECH_RESPONSE_KEY)
    if response is None:
        return error
    # A committed response cannot change status. Close without the final HTTP chunk.
    if request.transport is not None:
        request.transport.abort()
    return response


async def _run_speech(request, data, parts, audio_format):
    upstream_url = request.app[UPSTREAM_KEY] + '/v1/audio/speech'
    async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=10, sock_read=120)) as session:
        async with aclosing(_pcm_blocks(session, upstream_url, parts, data)) as pcm:
            first_pcm = await anext(pcm)
            if audio_format == 'wav':
                return await _full_wav(request, first_pcm, pcm)
            if audio_format in ('mp3', 'opus'):
                return await _stream_encoded(request, first_pcm, pcm, audio_format)
            response = await _begin_audio(request, 'audio/pcm')
            await response.write(first_pcm)
            async for block in pcm:
                await response.write(block)
            await response.write_eof()
            return response


async def _metadata(request: web.Request) -> web.Response:
    async with ClientSession(timeout=ClientTimeout(total=10)) as session:
        async with session.get(request.app[UPSTREAM_KEY] + request.path) as upstream:
            return web.Response(body=await upstream.read(), status=upstream.status,
                                headers={'Content-Type': upstream.headers.get('Content-Type', 'application/json')})


def create_app(upstream_url: str) -> web.Application:
    app = web.Application(middlewares=[_require_loopback_host], handler_args={'handler_cancellation': True})
    app[UPSTREAM_KEY] = upstream_url.rstrip('/')
    app[GENERATION_QUEUE_KEY] = _GenerationQueue()
    app.router.add_post('/v1/audio/speech', _speech)
    for path in ('/health', '/v1/models', '/v1/audio/voices'):
        app.router.add_get(path, _metadata)
    return app


if __name__ == '__main__':
    web.run_app(create_app(os.environ.get('PHONON_UPSTREAM', 'http://phonon:8880')),
                host='0.0.0.0', port=8881)
