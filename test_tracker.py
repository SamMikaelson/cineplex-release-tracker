from contextlib import redirect_stderr
import datetime as dt
import unittest
import tempfile
import json
from pathlib import Path
from unittest.mock import patch
import io
import urllib.error
import tracker

ORG = '0ab00001-0000-0000-0000-000000000001'
NOW = dt.datetime(2026, 12, 8, 10, tzinfo=dt.timezone(dt.timedelta(hours=6)))

def fixtures():
    return ([{'id': 'm', 'title': {'en': 'Avengers: Doomsday'}, 'slug': 'avengers-doomsday', 'organizerOrgId': ORG, 'isUpcoming': True, 'isNowShowing': False}],
            [{'id': 's', 'movieId': 'm', 'venueId': 'v', 'ownerOrgId': ORG, 'date': '2026-12-09', 'time': '19:00', 'status': 'Selling', 'availableSeats': 12, 'effectiveSalesChannel': 'Both', 'effectiveOnlineSalesCutoffMinutes': 30}],
            [{'id': 'v', 'ownerOrgId': ORG, 'name': {'en': 'Bashundhara'}}])

class EvaluationTests(unittest.TestCase):
    def test_future_online_show_is_ticket_release(self):
        result = tracker.evaluate(*fixtures(), NOW)
        self.assertTrue(result['m']['tickets_available'])
        self.assertIn('Bashundhara', result['m']['details'])
        self.assertIn('2026-12-09 19:00', result['m']['details'])
        self.assertIn('https://', result['m']['details'])

    def test_rejects_coming_soon_counter_sold_out_cutoff_and_other_owners(self):
        for field, value in [('ownerOrgId', 'other'), ('status', 'Draft'), ('availableSeats', 0), ('effectiveSalesChannel', 'Counter'), ('date', '2026-12-07'), ('time', 'bad')]:
            with self.subTest(field=field):
                movies, shows, venues = fixtures()
                shows[0][field] = value
                self.assertFalse(tracker.evaluate(movies, shows, venues, NOW)['m']['tickets_available'])
        movies, shows, venues = fixtures()
        self.assertFalse(tracker.evaluate(movies, [], venues, NOW)['m']['tickets_available'])
        shows[0].update(date='2026-12-08', time='10:30')
        self.assertFalse(tracker.evaluate(movies, shows, venues, NOW)['m']['tickets_available'])
        venues[0]['ownerOrgId'] = 'other'
        self.assertFalse(tracker.evaluate(movies, shows, venues, NOW)['m']['tickets_available'])
        movies[0]['organizerOrgId'] = 'other'
        self.assertEqual({}, tracker.evaluate(movies, shows, venues, NOW))

    def test_all_allowed_states_and_title_matching(self):
        for status in ('Selling', 'Published', 'Scheduled'):
            movies, shows, venues = fixtures()
            movies[0]['title']['en'] = 'Avengers – Doomsday'
            shows[0]['status'] = status
            self.assertTrue(tracker.evaluate(movies, shows, venues, NOW)['m']['tickets_available'])
        movies[0]['title']['en'] = 'Other Movie'
        self.assertEqual({}, tracker.evaluate(movies, shows, venues, NOW))

    def test_nonfinite_seats_rejected(self):
        movies, shows, venues = fixtures()
        shows[0]['availableSeats'] = 'inf'
        self.assertFalse(tracker.evaluate(movies, shows, venues, NOW)['m']['tickets_available'])

class DeliveryTests(unittest.TestCase):
    def test_december_23_online_alert_is_separate_and_only_sent_once(self):
        movies, shows, venues = fixtures()
        shows[0].update(date='2026-12-22')
        shows.append(dict(shows[0], id='wed', date='2026-12-23', time='18:30', availableSeats=0))
        sent = []
        with tempfile.TemporaryDirectory() as directory, patch.dict(tracker.os.environ, {'VOICE_ENABLED': 'true'}), \
                patch.object(tracker, 'voice_alert') as call:
            tracker.atomic_json(Path(directory) / 'state.json', {
                'ticket_alerted': ['m'], 'voice_attempts': {'Avengers: Doomsday': 'submitted'}})
            tracker.cycle(directory, tracker.evaluate(movies, shows, venues, NOW), sent.append, NOW)
            self.assertEqual([], sent)
            shows[1]['availableSeats'] = 12
            shows[1]['effectiveSalesChannel'] = 'Counter'
            tracker.cycle(directory, tracker.evaluate(movies, shows, venues, NOW), sent.append, NOW)
            self.assertEqual([], sent)
            shows[1]['effectiveSalesChannel'] = 'Both'
            snapshot = tracker.evaluate(movies, shows, venues, NOW)
            def fail_send(_):
                raise RuntimeError('delivery failed')
            with self.assertRaisesRegex(RuntimeError, 'delivery failed'):
                tracker.cycle(directory, snapshot, fail_send, NOW)
            tracker.cycle(directory, snapshot, sent.append, NOW)
            state = tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(seconds=45))
            self.assertEqual(1, len(sent))
            self.assertIn('Wednesday, 23 Dec 2026', sent[0])
            self.assertIn('2026-12-23 18:30', sent[0])
            self.assertNotIn('2026-12-22', sent[0])
            self.assertIn(tracker.SITE, sent[0])
            self.assertEqual(['2026-12-23'], state['date_ticket_alerted'])
            self.assertEqual(['m'], state['ticket_alerted'])
            call.assert_not_called()

    def test_explicit_flood_skip_bounded_backoff(self):
        env = dict(VOICE_ENABLED='true', CALLMEBOT_USER='@fixture_user')
        snapshot = tracker.evaluate(*fixtures(), NOW)
        sent = []
        with tempfile.TemporaryDirectory() as directory, patch.dict(tracker.os.environ, env), \
                patch('subprocess.run') as reserve, patch('urllib.request.build_opener') as opener:
            reserve.return_value.returncode = 0
            reserve.return_value.stdout = '*\tHEAD:refs/tags/example'
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = (b'Starting Telegram Audio Call.Checking if line is busy...'
                + b' ' * 8000 + b'<b>Error:<b> FLOOD - Too many users making calls at this time. This call was skipped. End.-')
            for seconds, expected in [(0,1),(45,1),(90,2),(180,2),(270,3),(900,3)]:
                state = tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(seconds=seconds))
                self.assertEqual(expected, opener.return_value.open.call_count)
                self.assertNotEqual('submitted', state['voice_attempts']['Avengers: Doomsday'])
            self.assertEqual(3, len({c.args[0][-1] for c in reserve.call_args_list}))
            self.assertEqual(1, len(sent))

    def test_voice_request_reserved_before_call_and_no_repeat_on_timeout(self):
        import urllib.parse
        env = dict(VOICE_ENABLED='true', CALLMEBOT_USER='@fixture_user')
        snap = tracker.evaluate(*fixtures(), NOW)
        sent = []
        with tempfile.TemporaryDirectory() as directory, patch.dict(tracker.os.environ, env, clear=True), \
                patch('subprocess.run') as reserve, patch('urllib.request.build_opener') as opener:
            reserve.return_value.returncode = 0
            reserve.return_value.stdout = '*\tHEAD:refs/tags/voice-once-doomsday\t[new tag]'
            post = opener.return_value.open
            post.side_effect = TimeoutError()
            for _ in range(2):
                tracker.cycle(directory, snap, sent.append, NOW)
            self.assertEqual(1, reserve.call_count)
            self.assertEqual(1, post.call_count)
            req = post.call_args.args[0]
            url = urllib.parse.urlsplit(req.full_url)
            self.assertEqual(('https','api.callmebot.com','/start.php'), (url.scheme,url.netloc,url.path))
            data = urllib.parse.parse_qs(url.query)
            self.assertEqual(['@fixture_user'], data['user'])
            self.assertIn('Avengers: Doomsday', data['text'][0])
            self.assertTrue(sent[0].startswith('TICKETS RELEASED'))

    def test_voice_only_for_real_tickets_once_even_if_telegram_fails(self):
        calls = []
        with tempfile.TemporaryDirectory() as directory, patch.dict(tracker.os.environ, {'VOICE_ENABLED':'true'}), patch.object(tracker, 'voice_alert', calls.append, create=True):
            snap = tracker.evaluate(*fixtures(), NOW)
            snap['m'].update(tickets_available=False, now_showing=True)

            tracker.cycle(directory, snap, lambda text: None, NOW, startup=True)
            self.assertEqual([], calls)
            snap['m']['tickets_available'] = True
            def snapshot_error():
                raise OSError()
            with self.assertRaises(OSError):
                tracker.cycle(directory, snap, lambda text: snapshot_error(), NOW)
            sent = []
            tracker.cycle(directory, snap, sent.append, NOW)
            self.assertEqual(['Avengers: Doomsday'], calls)
            self.assertTrue(sent[0].startswith('TICKETS RELEASED'))

    def test_only_doomsday_can_trigger_alerts_even_on_old_schedule_date(self):
        movies, shows, venues = fixtures()

        for movie_id, title in [('dune', 'Dune: Part Three'), ('other', 'Other Movie')]:
            movies.append(dict(movies[0], id=movie_id, title={'en': title}, isNowShowing=True))
            shows.append(dict(shows[0], id=movie_id, movieId=movie_id, date='2026-12-16'))
        sent = []
        with tempfile.TemporaryDirectory() as directory, patch.dict(tracker.os.environ, {'VOICE_ENABLED': 'true'}), \
                patch.object(tracker, 'voice_alert', return_value='submitted') as call:
            snapshot = tracker.evaluate(movies, shows, venues, NOW)
            tracker.cycle(directory, snapshot, sent.append, NOW)
            state = tracker.cycle(directory, snapshot, sent.append, NOW)
            self.assertEqual(['m'], list(snapshot))
            self.assertEqual(['m'], state['ticket_alerted'])
            self.assertEqual(['TICKETS RELEASED: Avengers: Doomsday'], [text.splitlines()[0] for text in sent])
            call.assert_called_once_with('Avengers: Doomsday')

    def test_delivery_persist_dedupe_and_status_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            sent = []
            snapshot = tracker.evaluate(*fixtures(), NOW)
            tracker.cycle(directory, snapshot, sent.append, NOW, startup=True)
            self.assertTrue(any('TICKETS RELEASED' in text for text in sent))
            self.assertFalse(any('STARTED' in text for text in sent))
            state = json.loads((Path(directory) / 'state.json').read_text())
            self.assertIn('m', state['ticket_alerted'])
            tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(seconds=45))
            self.assertEqual(1, sum('TICKETS RELEASED' in text for text in sent))
            status = json.loads((Path(directory) / 'status.json').read_text())
            self.assertTrue(status['ok'])

    def test_failed_send_not_persisted_and_transition_is_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = tracker.evaluate(*fixtures(), NOW)
            def fail(text):
                raise RuntimeError('delivery failed')
            with self.assertRaises(RuntimeError):
                tracker.cycle(directory, snapshot, fail, NOW)
            self.assertFalse((Path(directory) / 'state.json').exists())
            sent = []
            tracker.cycle(directory, snapshot, sent.append, NOW)
            snapshot['m']['now_showing'] = True
            tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(seconds=45))
            self.assertEqual(1, sum('NOW SHOWING' in text for text in sent))
            tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(hours=6))
            self.assertEqual(1, sum('NOW SHOWING' in text for text in sent))
            self.assertEqual(0, sum('HEARTBEAT' in text for text in sent))

class FiveMinuteHeartbeatTests(unittest.TestCase):
    def test_no_periodic_status_after_five_minutes(self):
        with tempfile.TemporaryDirectory() as directory:
            sent = []
            snapshot = tracker.evaluate(*fixtures(), NOW)
            tracker.cycle(directory, snapshot, sent.append, NOW, startup=True)
            sent.clear()
            tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(seconds=299))
            self.assertEqual([], sent)
            tracker.cycle(directory, snapshot, sent.append, NOW + dt.timedelta(seconds=300))
            self.assertEqual([], sent)

class HttpTests(unittest.TestCase):
    def test_get_timeout_post_json_and_fetch_all(self):
        calls = []
        def opener(request, timeout):
            calls.append((request, timeout))
            return io.BytesIO(b'{"ok":true,"result":{"message_id":1}}')
        self.assertTrue(tracker.request_json('https://example.test', opener=opener)['ok'])
        tracker.request_json('https://example.test', {'chat_id': '123', 'text': 'hello'}, opener=opener)
        self.assertEqual('POST', calls[1][0].get_method())
        self.assertEqual(20, calls[1][1])
        self.assertEqual('hello', json.loads(calls[1][0].data)['text'])
        fixture = iter(fixtures())
        urls = []
        def fetch(url):
            urls.append(url)
            return next(fixture)
        self.assertTrue(tracker.fetch_snapshot(NOW, fetch)['m']['tickets_available'])
        self.assertEqual(3, len(urls))
        self.assertTrue(all(url.startswith('https://api.kichole.com/') for url in urls))

    def test_telegram_confirms_message_and_rejects_failure(self):
        calls = []
        env = {'TELEGRAM_BOT_TOKEN': 'test-secret', 'TELEGRAM_CHAT_ID': '-100123'}
        def fetch(url, payload):
            calls.append((url, payload))
            return {'ok': True, 'result': {'message_id': 1}}
        tracker.telegram_send('hello', fetch, env)
        self.assertEqual(1, len(calls))
        self.assertEqual('-100123', calls[0][1]['chat_id'])
        self.assertFalse(calls[0][1]['disable_notification'])
        with self.assertRaises(RuntimeError):
            tracker.telegram_send('hello', lambda *args: {'ok': False}, env)

    def test_http_429_is_sanitized_and_exposes_retry_after(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError('https://example.test/test-secret', 429, 'test-secret', {'Retry-After': '120'}, io.BytesIO(b'{}'))
        try:
            tracker.request_json('https://example.test/test-secret', opener=opener)
        except Exception as exc:
            self.assertNotIn('test-secret', str(exc))
            self.assertEqual(120, exc.retry_after)
        else:
            self.fail('429 must fail, not mean no availability')

    def test_fetch_rejects_invalid_payload(self):
        with self.assertRaises(RuntimeError):
            tracker.fetch_snapshot(NOW, lambda url: {'error': 'unavailable'})

class RunnerTests(unittest.TestCase):
    def test_monotonic_45_second_bounded_dry_runner_no_telegram_or_state(self):
        elapsed = [0.0]
        starts, sends, logs = [], [], []
        def clock():
            return elapsed[0]
        def sleep(seconds):
            elapsed[0] += seconds
        def fetcher(now):
            starts.append(clock())
            elapsed[0] += 3
            return tracker.evaluate(*fixtures(), now)
        with tempfile.TemporaryDirectory() as directory:
            result = tracker.run(directory, duration=100, dry_run=True, fetcher=fetcher,
                                 sender=sends.append, clock=clock, sleep=sleep, wall=lambda: NOW,
                                 output=logs.append)
            self.assertEqual(0, result)
            self.assertEqual([0, 45, 90], starts)
            self.assertEqual([], sends)
            self.assertFalse((Path(directory) / 'state.json').exists())
            self.assertTrue(json.loads((Path(directory) / 'status.json').read_text())['ok'])

    def test_failure_backoff_retry_after_unknown_status_and_recovery(self):
        elapsed = [0.0]
        starts, logs, sent = [], [], []
        def fetcher(now):
            starts.append(elapsed[0])
            if len(starts) == 1:
                raise tracker.MonitorError('HTTP 429', 120)
            return tracker.evaluate(*fixtures(), now)
        with tempfile.TemporaryDirectory() as directory:
            tracker.run(directory, duration=170, fetcher=fetcher, sender=sent.append,
                        clock=lambda: elapsed[0], sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
                        wall=lambda: NOW, output=logs.append)
            self.assertEqual([0, 120, 165], starts)
            self.assertTrue(any('UNKNOWN' in text for text in logs))
            self.assertFalse(any('STARTED' in text for text in sent))
            self.assertEqual(1, sum('TICKETS RELEASED' in text for text in sent))
        with tempfile.TemporaryDirectory() as directory:
            result = tracker.run(directory, once=True, dry_run=True,
                                 fetcher=lambda now: (_ for _ in ()).throw(tracker.MonitorError('HTTP 500')),
                                 wall=lambda: NOW, output=logs.append)
            self.assertEqual(1, result)
            status = json.loads((Path(directory) / 'status.json').read_text())
            self.assertFalse(status['ok'])
            self.assertEqual('unknown', status['availability'])

    def test_cli_once_is_live_dry_run_and_duration_validated(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tracker, 'run', return_value=0) as runner:
            self.assertEqual(0, tracker.main(['--once', '--state-dir', directory]))
            self.assertTrue(runner.call_args.kwargs['once'])
            self.assertTrue(runner.call_args.kwargs['dry_run'])
            self.assertEqual(directory, str(runner.call_args.args[0]))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            tracker.main(['--duration', '-1'])
        self.assertEqual(2, caught.exception.code)

    def test_telegram_rate_limit_body_honored(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError('https://example.test', 429, 'Too many', {}, io.BytesIO(b'{"parameters":{"retry_after":87}}'))
        try:
            tracker.request_json('https://example.test', opener=opener)
        except tracker.MonitorError as exc:
            self.assertEqual(87, exc.retry_after)
        else:
            self.fail('expected rate limit')

    def test_missing_show_schema_is_unknown_not_silent_unavailable(self):
        movies, shows, venues = fixtures()
        del shows[0]['effectiveSalesChannel']
        collection = iter((movies, shows, venues))
        with self.assertRaises(RuntimeError):
            tracker.fetch_snapshot(NOW, lambda url: next(collection))

    def test_long_telegram_alert_preserves_site_link(self):
        payloads = []
        def fetch(url, payload):
            payloads.append(payload)
            return {'ok': True, 'result': {'message_id': 1}}
        tracker.telegram_send('TICKETS RELEASED\n' + 'hall 12:00\n' * 1000 + tracker.SITE,
                              fetch, {'TELEGRAM_BOT_TOKEN': 'test', 'TELEGRAM_CHAT_ID': '1'})
        self.assertIn(tracker.SITE, payloads[0]['text'])
        self.assertLess(len(payloads[0]['text'].encode('utf-16-le')), 8192)

class WorkflowHandoffTests(unittest.TestCase):
    def test_completed_worker_dispatches_successor_without_cron(self):
        workflow = (Path(__file__).parent / '.github/workflows/watch.yml').read_text()
        handoff = workflow.split('- name: Start successor worker')[-1]
        self.assertIn('actions: write', workflow)
        self.assertIn('if: ${{ !cancelled() }}', handoff)
        self.assertIn('GH_TOKEN: ${{ github.token }}', handoff)
        self.assertIn('gh workflow run watch.yml --ref main', handoff)

if __name__ == '__main__':
    unittest.main()
