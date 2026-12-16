import asyncio
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientPayloadError, ClientSession, web

from app.server import GENERATION_QUEUE_KEY, create_app


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        self.pcm = b'\x00\x00\x01\x00' * 40
        self.upstream_type = 'audio/pcm'
        self.abort_upstream = False
        self.abort_upstream_at = None
        self.stagger = 0
        self.first_release = asyncio.Event()
        self.first_release.set()
        self.second_release = asyncio.Event()
        self.second_release.set()
        self.busy_during_first = False
        self.busy_rejected = asyncio.Event()
        self.upstream_error_code = None
        self.headers_sent = asyncio.Event()
        self.body_release = asyncio.Event()
        self.body_release.set()
        upstream = web.Application()
        upstream.router.add_post('/v1/audio/speech', self.fake_speech)
        for path in ('/health', '/v1/models', '/v1/audio/voices'):
            upstream.router.add_get(path, self.fake_meta)
        self.upstream_runner = web.AppRunner(upstream)
        await self.upstream_runner.setup()
        self.upstream_site = web.TCPSite(self.upstream_runner, '127.0.0.1', 0)
        await self.upstream_site.start()
        upstream_port = self.upstream_site._server.sockets[0].getsockname()[1]
        self.proxy_runner = web.AppRunner(create_app(f'http://127.0.0.1:{upstream_port}'))
        await self.proxy_runner.setup()
        self.proxy_site = web.TCPSite(self.proxy_runner, '127.0.0.1', 0)
        await self.proxy_site.start()
        proxy_port = self.proxy_site._server.sockets[0].getsockname()[1]
        self.base = f'http://127.0.0.1:{proxy_port}'
        self.client = ClientSession()

    async def asyncTearDown(self):
        await self.client.close()
        await self.proxy_runner.cleanup()
        await self.upstream_runner.cleanup()

    async def fake_meta(self, request):
        return web.json_response({'path': request.path})

    async def fake_speech(self, request):
        data = await request.json()
        self.seen.append(data)
        if len(self.seen) == 1:
            await self.first_release.wait()
        if len(self.seen) == 2:
            await self.second_release.wait()
        if self.busy_during_first and not self.first_release.is_set():
            self.busy_rejected.set()
            return web.json_response({'error': {'code': 'server_busy'}}, status=429)
        if self.upstream_error_code:
            return web.json_response({'error': {'code': self.upstream_error_code}}, status=429)
        if self.abort_upstream or len(self.seen) == self.abort_upstream_at:
            request.transport.abort()
            return web.Response()
        if self.stagger:
            await asyncio.sleep(self.stagger)
        if self.body_release.is_set():
            return web.Response(body=self.pcm, content_type=self.upstream_type)
        response = web.StreamResponse(headers={'Content-Type': self.upstream_type})
        await response.prepare(request)
        self.headers_sent.set()
        await self.body_release.wait()
        if request.transport is not None and not request.transport.is_closing():
            await response.write(self.pcm)
        return response

    async def test_malformed_json_returns_400_not_500(self):
        async with self.client.post(self.base + '/v1/audio/speech', data='{bad',
                                    headers={'Content-Type': 'application/json'}) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())['error']['code'], 'invalid_json')

    async def test_json_integer_over_parser_limit_returns_400(self):
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)
        body = '{"input":"Hello.","response_format":"pcm","extra":' + '9' * 5000 + '}'
        async with self.client.post(self.base + '/v1/audio/speech', data=body,
                                    headers={'Content-Type': 'application/json'}) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())['error']['code'], 'invalid_json')
        self.assertEqual(self.seen, [])

    async def test_rejects_non_json_media_type_before_synthesis(self):
        async with self.client.post(self.base + '/v1/audio/speech',
                                    data='{"input":"Hello.","response_format":"pcm"}',
                                    headers={'Content-Type': 'text/plain'}) as response:
            self.assertEqual(response.status, 415)
        self.assertEqual(self.seen, [])

    async def test_rejects_cross_origin_json_before_synthesis(self):
        for origin in ('https://example.invalid', 'null', self.base + '/not-an-origin'):
            with self.subTest(origin=origin):
                async with self.client.post(self.base + '/v1/audio/speech',
                                            json={'input': 'Hello.', 'response_format': 'pcm'},
                                            headers={'Origin': origin}) as response:
                    self.assertEqual(response.status, 403)
        self.assertEqual(self.seen, [])
        async with self.client.post(self.base + '/v1/audio/speech',
                                    json={'input': 'Hello.', 'response_format': 'pcm'},
                                    headers={'Origin': self.base}) as response:
            self.assertEqual(response.status, 200)

    async def test_rejects_non_allowlisted_host_before_synthesis(self):
        for host in ('service.invalid', 'localhost.invalid', 'localhost:65536', 'localhost:'):
            with self.subTest(host=host):
                async with self.client.post(self.base + '/v1/audio/speech',
                                            json={'input': 'Hello.', 'response_format': 'pcm'},
                                            headers={'Host': host, 'Origin': f'http://{host}'}) as response:
                    self.assertEqual(response.status, 403)
                    self.assertEqual((await response.json())['error']['code'], 'invalid_host')
        self.assertEqual(self.seen, [])

    async def test_metadata_also_requires_an_allowlisted_host(self):
        async with self.client.get(self.base + '/health', headers={'Host': 'service.invalid'}) as response:
            self.assertEqual(response.status, 403)

    async def test_accepts_loopback_hostnames_with_optional_ports(self):
        for host in ('localhost', 'LOCALHOST:8881', '127.0.0.1:49114', '[::1]', '[::1]:49114'):
            with self.subTest(host=host):
                async with self.client.post(self.base + '/v1/audio/speech',
                                            json={'input': 'Hello.', 'response_format': 'pcm'},
                                            headers={'Host': host, 'Origin': f'http://{host.lower()}'}) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.read(), self.pcm)

    async def test_unknown_charset_returns_400_before_synthesis(self):
        async with self.client.post(self.base + '/v1/audio/speech', data='{"input":"Hello."}',
                                    headers={'Content-Type': 'application/json; charset=not-a-codec'}) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())['error']['code'], 'invalid_json')
        self.assertEqual(self.seen, [])

    async def test_parallel_calls_queue_instead_of_overloading_one_model(self):
        self.first_release.clear()
        async def speak(text):
            async with self.client.post(self.base + '/v1/audio/speech', json={
                'input': text, 'response_format': 'pcm',
            }) as response:
                self.assertEqual(response.status, 200)
                return await response.read()
        first = asyncio.create_task(speak('First.'))
        second = None
        try:
            for _ in range(50):
                if self.seen:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(self.seen), 1)
            second = asyncio.create_task(speak('Second.'))
            await asyncio.sleep(0.1)
            self.assertEqual(len(self.seen), 1)
            self.first_release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 3)
            self.assertEqual([x['input'] for x in self.seen], ['First.', 'Second.'])
        finally:
            self.first_release.set()
            if second and not second.done():
                second.cancel()
            if not first.done():
                first.cancel()

    async def speak(self, text):
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': text, 'response_format': 'pcm',
        }) as response:
            return response.status, await response.read()

    async def wait_for_first_generation(self):
        for _ in range(100):
            if self.seen:
                return
            await asyncio.sleep(0.01)
        self.fail('The first request never reached the model')

    async def test_generation_queue_rejects_overflow(self):
        self.first_release.clear()
        first = asyncio.create_task(self.speak('Active.'))
        waiting = None
        try:
            await self.wait_for_first_generation()
            with patch('app.server.MAX_QUEUED_REQUESTS', 1):
                waiting = asyncio.create_task(self.speak('Waiting.'))
                await asyncio.sleep(0.05)
                overflow = asyncio.create_task(self.speak('Overflow.'))
                try:
                    done, _ = await asyncio.wait({overflow}, timeout=0.3)
                    self.assertIn(overflow, done, 'Overflow waited behind the full queue')
                    self.assertEqual(overflow.result()[0], 429)
                finally:
                    self.first_release.set()
                    await overflow
        finally:
            self.first_release.set()
            await asyncio.gather(first, *(task for task in (waiting,) if task))
        self.assertEqual([x['input'] for x in self.seen], ['Active.', 'Waiting.'])

    async def test_generation_queue_wait_expires(self):
        self.first_release.clear()
        first = asyncio.create_task(self.speak('Active.'))
        try:
            await self.wait_for_first_generation()
            with patch('app.server.QUEUE_WAIT_SECONDS', 0.05):
                waiting = asyncio.create_task(self.speak('Waiting.'))
                try:
                    done, _ = await asyncio.wait({waiting}, timeout=0.3)
                    self.assertIn(waiting, done, 'Queue wait did not expire')
                    self.assertEqual(waiting.result()[0], 429)
                    self.assertEqual(len(self.seen), 1)
                finally:
                    self.first_release.set()
                    await waiting
        finally:
            self.first_release.set()
            await first

    async def test_disconnected_waiter_never_reaches_model(self):
        self.first_release.clear()
        first = asyncio.create_task(self.speak('Active.'))
        last = None
        try:
            await self.wait_for_first_generation()
            with patch('app.server.MAX_QUEUED_REQUESTS', 1):
                dropped = asyncio.create_task(self.speak('Dropped.'))
                await asyncio.sleep(0.05)
                dropped.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await dropped
                await asyncio.sleep(0.05)
                last = asyncio.create_task(self.speak('Last.'))
                done, _ = await asyncio.wait({last}, timeout=0.15)
                self.assertNotIn(last, done, 'Disconnected client still occupies the waiting slot')
                self.first_release.set()
                self.assertEqual((await last)[0], 200)
                self.assertEqual([x['input'] for x in self.seen], ['Active.', 'Last.'])
        finally:
            self.first_release.set()
            await first
            if last is not None:
                await last

    async def test_queued_successor_retries_busy_worker_after_active_cancellation(self):
        self.first_release.clear()
        self.busy_during_first = True
        active = asyncio.create_task(self.speak('Active.'))
        queued = None
        try:
            await self.wait_for_first_generation()
            queued = asyncio.create_task(self.speak('Queued.'))
            queue = self.proxy_runner.app[GENERATION_QUEUE_KEY]
            async with asyncio.timeout(2):
                while queue.admitted != 2:
                    await asyncio.sleep(0.01)
            self.assertEqual([item['input'] for item in self.seen], ['Active.'])
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await active
            # The proxy has handed over the lock, but Phonon has not freed its worker.
            await asyncio.wait_for(self.busy_rejected.wait(), 2)
            self.first_release.set()
            self.assertEqual(await asyncio.wait_for(queued, 2), (200, self.pcm))
            self.assertEqual([item['input'] for item in self.seen], ['Active.', 'Queued.', 'Queued.'])
        finally:
            self.first_release.set()
            await asyncio.gather(active, *(task for task in (queued,) if task), return_exceptions=True)

    async def test_persistently_busy_worker_cannot_outlast_generation_deadline(self):
        self.upstream_error_code = 'server_busy'
        with patch('app.server.GENERATION_DEADLINE_SECONDS', 0.45):
            status, _ = await asyncio.wait_for(self.speak('Hello.'), 2)
        self.assertEqual(status, 504)
        self.assertGreater(len(self.seen), 1)

    async def test_non_busy_upstream_429_is_forwarded_without_retry(self):
        self.upstream_error_code = 'rate_limit_exceeded'
        status, body = await asyncio.wait_for(self.speak('Hello.'), 2)
        self.assertEqual(status, 429)
        self.assertIn(b'rate_limit_exceeded', body)
        self.assertEqual(len(self.seen), 1)

    async def test_pcm_headers_wait_for_first_sample(self):
        self.body_release.clear()
        request = asyncio.create_task(self.client.post(self.base + '/v1/audio/speech', json={
            'input': 'Hello.', 'response_format': 'pcm',
        }))
        try:
            await asyncio.wait_for(self.headers_sent.wait(), 1)
            done, _ = await asyncio.wait({request}, timeout=0.1)
            self.assertNotIn(request, done, 'The proxy sent HTTP 200 before receiving audio')
        finally:
            self.body_release.set()
            async with await request as response:
                self.assertEqual(await response.read(), self.pcm)

    async def test_unexpected_upstream_content_type_returns_bad_gateway(self):
        self.upstream_type = 'application/json'
        self.pcm = b'{"not":"audio"}'
        for audio_format in ('pcm', 'mp3', 'opus', 'wav'):
            with self.subTest(audio_format=audio_format):
                async with self.client.post(self.base + '/v1/audio/speech', json={
                    'input': 'Hello.', 'response_format': audio_format,
                }) as response:
                    self.assertEqual(response.status, 502)

    async def test_missing_first_pcm_sample_returns_bad_gateway(self):
        for self.pcm in (b'', b'\x01', b'\x00\x00\x01'):
            with self.subTest(samples=self.pcm):
                self.assertEqual((await self.speak('Hello.'))[0], 502)

    async def test_upstream_connection_loss_before_audio_returns_bad_gateway(self):
        self.abort_upstream = True
        self.assertEqual((await self.speak('Hello.'))[0], 502)

    async def test_stalled_upstream_after_headers_returns_gateway_timeout(self):
        self.body_release.clear()
        try:
            with patch('app.server.GENERATION_DEADLINE_SECONDS', 0.1):
                status, _ = await asyncio.wait_for(self.speak('Hello.'), 1)
                self.assertEqual(status, 504)
                self.assertTrue(self.headers_sent.is_set())
        finally:
            self.body_release.set()

    async def test_generation_deadline_is_not_reset_between_parts(self):
        self.stagger = 0.12
        with patch('app.server.GENERATION_DEADLINE_SECONDS', 0.2):
            async with self.client.post(self.base + '/v1/audio/speech', json={
                'input': 'A full sentence. ' * 240, 'response_format': 'wav',
            }) as response:
                self.assertEqual(response.status, 504)
        self.assertEqual(len(self.seen), 2)

    async def test_generation_deadline_aborts_existing_audio_stream(self):
        self.second_release.clear()
        try:
            with patch('app.server.GENERATION_DEADLINE_SECONDS', 0.15):
                async with self.client.post(self.base + '/v1/audio/speech', json={
                    'input': 'A full sentence. ' * 240, 'response_format': 'pcm',
                }) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.content.readexactly(len(self.pcm)), self.pcm)
                    with self.assertRaises(ClientPayloadError):
                        await asyncio.wait_for(response.read(), 1)
        finally:
            self.second_release.set()

    async def test_encoder_exit_without_audio_returns_bad_gateway(self):
        with patch.dict('os.environ', {'FFMPEG_BIN': '/usr/bin/false'}):
            for audio_format in ('mp3', 'opus'):
                with self.subTest(audio_format=audio_format):
                    async with self.client.post(self.base + '/v1/audio/speech', json={
                        'input': 'Hello.', 'response_format': audio_format,
                    }) as response:
                        self.assertEqual(response.status, 502)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    async def test_encoder_flush_after_upstream_failure_does_not_commit_audio(self):
        self.pcm = b'\x01\x00'  # One PCM sample can produce encoded frames only on flush.
        for audio_format in ('mp3', 'opus'):
            with self.subTest(audio_format=audio_format):
                self.seen.clear()
                self.abort_upstream_at = 2
                async with asyncio.timeout(5), self.client.post(self.base + '/v1/audio/speech', json={
                    'input': 'A full sentence. ' * 240, 'response_format': audio_format,
                }) as response:
                    self.assertEqual(response.status, 502)
                    self.assertEqual((await response.json())['error']['code'], 'bad_gateway')
                self.assertEqual(len(self.seen), 2)

    async def test_encoder_output_must_start_with_expected_audio_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            encoder = Path(directory, 'encoder')
            encoder.write_text('#!/bin/sh\ncat >/dev/null\nprintf "This is not audio. This is not audio."\n')
            encoder.chmod(0o700)
            with patch.dict('os.environ', {'FFMPEG_BIN': str(encoder)}):
                for audio_format in ('mp3', 'opus'):
                    with self.subTest(audio_format=audio_format):
                        async with self.client.post(self.base + '/v1/audio/speech', json={
                            'input': 'Hello.', 'response_format': audio_format,
                        }) as response:
                            await response.read()
                            self.assertEqual(response.status, 502)

    async def test_mp3_header_without_frame_payload_returns_bad_gateway(self):
        with tempfile.TemporaryDirectory() as directory:
            encoder = Path(directory, 'encoder')
            encoder.write_text("#!/bin/sh\ncat >/dev/null\nprintf '\\377\\363\\204\\304'\n")
            encoder.chmod(0o700)
            with patch.dict('os.environ', {'FFMPEG_BIN': str(encoder)}):
                async with self.client.post(self.base + '/v1/audio/speech', json={
                    'input': 'Hello.', 'response_format': 'mp3',
                }) as response:
                    self.assertEqual(response.status, 502)

    async def test_metadata_and_health_endpoints_pass_through(self):
        for path in ('/health', '/v1/models', '/v1/audio/voices'):
            async with self.client.get(self.base + path) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.json(), {'path': path})

    async def test_unsupported_format_is_rejected_without_upstream_call(self):
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': 'Hello.', 'response_format': 'flac',
        }) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())['error']['param'], 'response_format')
        self.assertEqual(self.seen, [])

    async def test_oversized_raw_input_is_rejected_before_upstream(self):
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': 'x' * 32001, 'response_format': 'pcm',
        }) as response:
            self.assertEqual(response.status, 413)
            self.assertEqual((await response.json())['error']['code'], 'input_too_long')
        self.assertEqual(self.seen, [])

    async def test_oversized_cleaned_input_is_rejected_before_upstream(self):
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': 'A.\n```\n```\n' * 1000, 'response_format': 'pcm',
        }) as response:
            self.assertEqual(response.status, 413)
            self.assertEqual((await response.json())['error']['code'], 'cleaned_input_too_long')
        self.assertEqual(self.seen, [])

    async def test_too_many_speech_parts_are_rejected_before_upstream(self):
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': ('A. ' + 'x' * 3500 + ' ') * 8, 'response_format': 'pcm',
        }) as response:
            self.assertEqual(response.status, 413)
            self.assertEqual((await response.json())['error']['code'], 'too_many_parts')
        self.assertEqual(self.seen, [])

    async def test_missing_input_returns_openai_error_without_upstream_call(self):
        async with self.client.post(self.base + '/v1/audio/speech', json={'voice': 'default'}) as response:
            self.assertEqual(response.status, 400)
            error = (await response.json())['error']
            self.assertEqual(error['param'], 'input')
        self.assertEqual(self.seen, [])

    async def test_wav_has_a_correct_length_header_for_long_reply(self):
        self.pcm = b'\x00\x00' * 24000
        text = 'A full sentence. ' * 240
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': text, 'voice': 'default', 'response_format': 'wav',
        }) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Content-Type'], 'audio/wav')
            audio = await response.read()
        with wave.open(io.BytesIO(audio), 'rb') as wav:
            self.assertEqual(wav.getframerate(), 24000)
            self.assertEqual(wav.getnframes(), 48000)
            self.assertEqual(wav.readframes(48000), self.pcm * 2)
        self.assertEqual([x['response_format'] for x in self.seen], ['pcm', 'pcm'])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    async def test_opus_is_one_decodable_stream_over_two_chunks(self):
        self.pcm = b'\x00\x00' * 24000
        text = 'A full sentence. ' * 240
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'input': text, 'voice': 'default', 'response_format': 'opus',
        }) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Content-Type'], 'audio/opus')
            audio = await response.read()
        decoded = subprocess.run(
            ['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-f', 's16le', '-ar', '24000', '-ac', '1', 'pipe:1'],
            input=audio, capture_output=True, check=True,
        ).stdout
        self.assertGreater(len(decoded), 85000)
        self.assertEqual([x['response_format'] for x in self.seen], ['pcm', 'pcm'])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required')
    async def test_long_mp3_starts_before_second_chunk_finishes(self):
        self.pcm = b'\x00\x00' * 24000  # one second per upstream response
        self.second_release.clear()
        text = 'A complete sentence. ' * 240
        try:
            async with self.client.post(self.base + '/v1/audio/speech', json={
                'input': text, 'voice': 'default', 'response_format': 'mp3',
            }) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers['Content-Type'], 'audio/mpeg')
                first = await asyncio.wait_for(response.content.read(128), 5)
                self.assertTrue(first)
                for _ in range(50):
                    if len(self.seen) >= 2:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(len(self.seen), 2)
                self.assertFalse(self.second_release.is_set())
                self.second_release.set()
                audio = first + await asyncio.wait_for(response.read(), 5)
            self.assertEqual([x['response_format'] for x in self.seen], ['pcm', 'pcm'])
            decoded = subprocess.run(
                ['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-f', 's16le', '-ar', '24000', '-ac', '1', 'pipe:1'],
                input=audio, capture_output=True, check=True,
            ).stdout
            self.assertGreater(len(decoded), 85000)  # both seconds are present
        finally:
            self.second_release.set()

    async def test_long_pcm_starts_before_second_chunk_finishes(self):
        self.second_release.clear()
        text = 'First sentence. ' * 300  # larger than upstream's 4096-character limit
        try:
            async with self.client.post(self.base + '/v1/audio/speech', json={
                'input': text, 'voice': 'default', 'response_format': 'pcm',
            }) as response:
                first = await asyncio.wait_for(response.content.readexactly(160), 2)
                self.assertEqual(first, b'\x00\x00\x01\x00' * 40)
                for _ in range(20):
                    if len(self.seen) >= 2:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(len(self.seen), 2)
                self.assertFalse(self.second_release.is_set())
                self.second_release.set()
                rest = await asyncio.wait_for(response.read(), 2)
                self.assertEqual(first + rest, (b'\x00\x00\x01\x00' * 40) * 2)
            self.assertTrue(all(len(item['input']) <= 4096 for item in self.seen))
            self.assertEqual(' '.join(item['input'] for item in self.seen), ' '.join(text.split()))
        finally:
            self.second_release.set()

    async def test_cleans_and_forwards_one_pcm_response(self):
        async with self.client.post(self.base + '/v1/audio/speech', json={
            'model': 'tts-1', 'voice': 'default', 'response_format': 'pcm',
            'input': '# Update\nThe **API** returned 404.\n[terminal] junk',
        }) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Content-Type'], 'audio/pcm')
            self.assertEqual(await response.read(), b'\x00\x00\x01\x00' * 40)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(self.seen[0]['input'], 'Update The API returned 404.')
        self.assertEqual(self.seen[0]['response_format'], 'pcm')
