"""Read-only Star Cineplex release monitor."""

import datetime as dt
import math
import json
import os
from pathlib import Path
import tempfile
import urllib.request
import urllib.error
import time
import argparse

import re
import subprocess
import urllib.parse

ORG = '0ab00001-0000-0000-0000-000000000001'
BD = dt.timezone(dt.timedelta(hours=6))
SITE = 'https://starcineplex.com/showtimes'


WATCH_DATE = '2026-12-16'
PUBLIC = ('Selling', 'Published', 'Scheduled')


def evaluate(movies, shows, venues, now):
    result = {}
    own_venues = {v['id']: v for v in venues if v.get('ownerOrgId') == ORG}
    titles = {m['id']: m['title'].get('en') or m['title'].get('bn') or 'Movie'
              for m in movies if m.get('organizerOrgId') == ORG}
    listings = set()
    for show in shows:
        if (show.get('date') != WATCH_DATE or show.get('status') not in PUBLIC
                or show.get('ownerOrgId') != ORG or show.get('movieId') not in titles
                or show.get('venueId') not in own_venues):
            continue
        try:
            start = dt.datetime.fromisoformat(WATCH_DATE + 'T' + show['time']).replace(tzinfo=BD)
        except (KeyError, TypeError, ValueError):
            continue
        if start > now:
            venue = own_venues[show['venueId']]['name'].get('en', show['venueId'])
            listings.add(f"{start:%H:%M} | {titles[show['movieId']]} | {venue}")
    if listings:
        result['_schedule'] = sorted(listings)
    for movie in movies:
        title = movie.get('title', {}).get('en', '')
        if movie.get('organizerOrgId') != ORG:
            continue
        normalized = ''.join(c for c in title.casefold() if c.isalnum())
        if not (title.casefold().startswith('dune') or 'avengersdoomsday' in normalized):
            continue
        valid = []
        for show in shows:
            if show.get('ownerOrgId') != ORG or show.get('movieId') != movie['id'] or show.get('venueId') not in own_venues:
                continue
            try:
                start = dt.datetime.fromisoformat(show['date'] + 'T' + show['time']).replace(tzinfo=BD)
                cutoff = float(show['effectiveOnlineSalesCutoffMinutes'])
                seats = float(show['availableSeats'])
            except (KeyError, ValueError, TypeError):
                continue
            if (show.get('status') in PUBLIC
                    and show.get('effectiveSalesChannel') in ('Online', 'Both')
                    and math.isfinite(seats) and math.isfinite(cutoff)
                    and seats > 0 and 0 <= cutoff <= 525600
                    and now < start - dt.timedelta(minutes=cutoff)):
                venue = own_venues[show['venueId']].get('name', {}).get('en', show['venueId'])
                valid.append(f"{venue}: {show['date']} {show['time']} (Dhaka), {int(seats)} seats")
        result[movie['id']] = {'title': title, 'now_showing': movie.get('isNowShowing') is True,
                               'tickets_available': bool(valid),
                               'details': '\n'.join(sorted(set(valid)) + [SITE])}
    return result


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
            name = handle.name
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def voice_alert(title, retry=0):
    slug = {'Avengers: Doomsday': 'doomsday', 'Dune: Part Three': 'dune-three'}[title]
    target = os.environ['CALLMEBOT_USER']
    if not re.fullmatch(r'@[A-Za-z0-9_]{5,32}', target):
        raise ValueError('Invalid Telegram username')
    text = f'Star Cineplex tickets for {title} are available now. Check Telegram for showtimes.'
    args = urllib.parse.urlencode(dict(user=target, text=text, lang='en-US-Standard-C', rpt=2, timeout=25))
    request = urllib.request.Request('https://api.callmebot.com/start.php?' + args)
    # Require a newly created remote tag, even if a runner died before saving state.
    ref = 'refs/tags/voice-once-' + slug + (f'-retry-{retry}' if retry else '')
    result = subprocess.run(['git', 'push', '--porcelain', '--force-with-lease=' + ref + ':',
                             'origin', 'HEAD:' + ref], capture_output=True, text=True, timeout=12)
    if result.returncode or not any(line.startswith('*\t') for line in result.stdout.splitlines()):
        return 'not-reserved'
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=20) as response:
        body = response.read(65536).lower()
        if response.status == 200 and b'flood' in body and b'this call was skipped' in body:
            return 'skipped-overload'
        if (response.status != 200 or b'starting telegram audio call' not in body
                or b'error:' in body or b'skipped' in body or b'end.-' not in body):
            raise RuntimeError('Voice submission not confirmed')
    return 'submitted'


def cycle(directory, snapshot, send, now, startup=False):
    directory = Path(directory)
    state_path = directory / 'state.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
    state.setdefault('ticket_alerted', [])
    state.setdefault('now_showing_alerted', [])
    snapshot = snapshot.copy()
    listings = snapshot.pop('_schedule', [])
    atomic_json(directory / 'status.json', {'ok': True, 'checked_at': now.isoformat(), 'movies': snapshot,
                                             'schedule_date': WATCH_DATE, 'schedule_count': len(listings)})
    if os.getenv('VOICE_ENABLED') == 'true':
        attempts = state.setdefault('voice_attempts', {})
        for movie in snapshot.values():
            title = movie['title']
            if (movie['tickets_available'] and title in ('Avengers: Doomsday', 'Dune: Part Three')
                    and (title not in attempts or isinstance(attempts[title], dict))):
                pending = attempts.get(title, {})
                if pending and now < dt.datetime.fromisoformat(pending['retry_at']):
                    continue
                retry = pending.get('retry', 0)
                attempts[title] = 'reserved'
                atomic_json(state_path, state)
                try:
                    outcome = voice_alert(title, retry) if retry else voice_alert(title)
                    attempts[title] = outcome
                    if outcome == 'skipped-overload' and retry < 2:
                        due = now + dt.timedelta(seconds=(90, 180)[retry])
                        attempts[title] = {'retry': retry + 1, 'retry_at': due.isoformat()}
                    if outcome == 'skipped-overload':
                        print(f'CallMeBot explicitly skipped call due to overload (attempt {retry + 1}/3).')
                except Exception:
                    attempts[title] = 'unconfirmed'
                    print('Telegram call unconfirmed; no automatic redial.')
                atomic_json(state_path, state)
    for movie_id, movie in snapshot.items():
        if movie['now_showing'] and movie_id not in state['now_showing_alerted']:
            send(f"NOW SHOWING: {movie['title']}\nThis catalogue status alone does NOT confirm tickets released.\n{movie['details']}")
            state['now_showing_alerted'].append(movie_id)
            atomic_json(state_path, state)
        if movie['tickets_available'] and movie_id not in state['ticket_alerted']:
            send(f"TICKETS RELEASED: {movie['title']}\n{movie['details']}")
            state['ticket_alerted'].append(movie_id)
            atomic_json(state_path, state)
    if listings and state.get('schedule_alerted') != WATCH_DATE:
        send(f'STAR CINEPLEX SCHEDULE: {WATCH_DATE} (Dhaka)\n'
             'Showtimes posted. This does not confirm online ticket availability.\n'
             + '\n'.join(listings) + '\n' + SITE)
        state['schedule_alerted'] = WATCH_DATE
        atomic_json(state_path, state)
    if startup or not state_path.exists():
        state.pop('heartbeat_at', None)
        state.pop('started_at', None)
        atomic_json(state_path, state)
    return state


from email.utils import parsedate_to_datetime


class MonitorError(RuntimeError):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


def request_json(url, payload=None, opener=None):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    request = urllib.request.Request(url, data=data, headers={'User-Agent': 'CineplexReleaseMonitor/1.0', 'Content-Type': 'application/json'})
    try:
        with (opener or urllib.request.urlopen)(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        retry = 0
        try:
            raw = exc.headers.get('Retry-After', '0')
            try:
                retry = max(0, float(raw))
            except ValueError:
                retry = max(0, (parsedate_to_datetime(raw) - dt.datetime.now(dt.timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
        code = exc.code
        if code == 429:
            try:
                retry = max(retry, float(json.load(exc).get('parameters', {}).get('retry_after', 0)))
            except (ValueError, TypeError, AttributeError, OSError):
                pass
        exc.close()
        raise MonitorError(f'HTTP {code}', retry) from None
    except (OSError, ValueError):
        raise MonitorError('Network timeout/connection or invalid JSON') from None


def fetch_snapshot(now, fetch=request_json):
    movies = fetch('https://api.kichole.com/catalog/api/movies')
    shows = fetch('https://api.kichole.com/inventory/api/shows')
    venues = fetch('https://api.kichole.com/catalog/api/venues')
    schemas = (
        (movies, {'id', 'organizerOrgId', 'title', 'isNowShowing'}),
        (shows, {'id', 'ownerOrgId', 'movieId', 'venueId', 'date', 'time', 'status',
                 'availableSeats', 'effectiveSalesChannel', 'effectiveOnlineSalesCutoffMinutes'}),
        (venues, {'id', 'ownerOrgId', 'name'}))
    for collection, required in schemas:
        if not isinstance(collection, list) or any(not isinstance(row, dict) or not required.issubset(row) for row in collection):
            raise MonitorError('Unexpected API schema; availability unknown')
    return evaluate(movies, shows, venues, now)


def telegram_send(text, fetch=request_json, environ=None):
    environ = os.environ if environ is None else environ
    token, chat = environ.get('TELEGRAM_BOT_TOKEN'), environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat:
        raise RuntimeError('Telegram environment credentials missing')
    # Keep messages below Telegram's 4096 UTF-16-unit limit.
    encoded = text.encode('utf-16-le')
    if len(encoded) > 7400:
        text = encoded[:7000].decode('utf-16-le', errors='ignore') + '\n[show list truncated]\n' + SITE
    response = fetch(f'https://api.telegram.org/bot{token}/sendMessage', {
        'chat_id': chat, 'text': text, 'disable_notification': False,
        'link_preview_options': {'is_disabled': True}})
    if not isinstance(response, dict) or response.get('ok') is not True or not response.get('result', {}).get('message_id'):
        raise RuntimeError('Telegram delivery not confirmed')
    return response['result']['message_id']


def run(directory, duration=None, once=False, dry_run=False, fetcher=fetch_snapshot,
        sender=telegram_send, clock=None, sleep=None, wall=None, output=print):
    clock, sleep = clock or time.monotonic, sleep or time.sleep
    wall = wall or (lambda: dt.datetime.now(BD))
    start = clock()
    deadline = start + duration if duration is not None else float('inf')
    startup, failures = True, 0
    while clock() < deadline:
        tick = clock()
        now = wall()
        try:
            snapshot = fetcher(now)
            if dry_run:
                atomic_json(Path(directory) / 'status.json', {'ok': True, 'checked_at': now.isoformat(), 'dry_run': True, 'movies': snapshot})
                output(json.dumps({'ok': True, 'checked_at': now.isoformat(), 'movies': snapshot}, ensure_ascii=False))
            else:
                cycle(directory, snapshot, sender, now, startup=startup)
                output(f'{now.isoformat()} check OK; {len(snapshot.keys() - {"_schedule"})} target movie(s)')
            startup, failures = False, 0
            if once:
                return 0
            next_tick = tick + 45
        except Exception as exc:
            # Never render arbitrary exceptions: HTTP errors can contain bot tokens.
            failures += 1
            retry = getattr(exc, 'retry_after', 0)
            retry = retry if isinstance(retry, (int, float)) and math.isfinite(retry) else 0
            delay = max(min(45 * (2 ** min(failures - 1, 5)), 900), retry)
            atomic_json(Path(directory) / 'status.json', {
                'ok': False, 'checked_at': now.isoformat(), 'availability': 'unknown',
                'error': type(exc).__name__, 'retry_in_seconds': delay})
            output(f'{now.isoformat()} check FAILED; availability UNKNOWN ({type(exc).__name__}); retry in {delay}s')
            if once:
                return 1
            next_tick = clock() + delay
        sleep(max(0, min(deadline, next_tick) - clock()))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only Star Cineplex ticket release tracker (45-second polling).')
    parser.add_argument('--state-dir', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--once', action='store_true', help='One live read-only check; implies --dry-run, no Telegram/state changes.')
    parser.add_argument('--dry-run', action='store_true', help='Read APIs and update status.json only; no Telegram or state.json writes.')
    parser.add_argument('--duration', type=float, help='Stop after this many seconds, e.g. 20400 for 5h40m.')
    args = parser.parse_args(argv)
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
        parser.error('--duration must be finite and positive')
    dry = args.dry_run or args.once
    if not dry and (not os.environ.get('TELEGRAM_BOT_TOKEN') or not os.environ.get('TELEGRAM_CHAT_ID')):
        parser.error('Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, or use --once/--dry-run')
    try:
        return run(args.state_dir, duration=args.duration, once=args.once, dry_run=dry)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f'Fatal tracker error: {type(exc).__name__}', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
