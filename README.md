# Star Cineplex Telegram release tracker

Python 3.10+; standard library only. Read-only cinema API calls; no reservations, seat holds, purchases, or account logins. Telegram sends notifications to the configured chat/channel. It runs independently of the local PC **only when deployed to an external runner**; this directory alone is not a deployment.

## Run

```bash
python -m unittest -v
python tracker.py --once
python tracker.py --dry-run --duration 100
# Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID securely in the environment first:
python -u tracker.py --duration 20400
```

`--once` always implies dry-run: one live API check, no Telegram and no `state.json` changes. `--dry-run` can run multiple checks. Both update `status.json`. `--state-dir PATH` selects a persistent state directory (default: directory containing `tracker.py`). No package installation is needed.

For a Telegram channel, add the bot as an administrator with permission to post. Supply its numeric chat ID (or channel username) through `TELEGRAM_CHAT_ID`. Store the token as a hosting secret, never in code, logs, command arguments, or committed files.

## Exact release rules

- Only **Avengers: Doomsday** is monitored. The movie must belong to Star Cineplex organization `0ab00001-0000-0000-0000-000000000001` and have an English title containing `Avengers Doomsday` after case, punctuation, and spacing normalization. There is no separate all-movie schedule alert.
- Movies, venues, and shows must each have Star ownership. No foreign-owner show/venue can trigger alerts.
- A release requires at least one show whose status is `Selling`, `Published`, or `Scheduled`, effective sales channel is `Online` or `Both`, available seats are positive and finite, and the show is still before its effective online cutoff. Dates/times use fixed UTC+06:00 (Dhaka).
- Coming-soon, `isUpcoming`, or `isNowShowing` metadata never proves ticket availability. A separate `NOW SHOWING` notification explicitly says this. This follows the API flag, not an independent claim about theatrical release dates.
- Invalid/incomplete individual show timing/capacity is conservatively excluded; missing collection schema, network errors, and invalid JSON are failures with availability **unknown**, not evidence that tickets are unavailable.
- Ticket alerts include venue names, show dates/times, seat counts, and the Star Cineplex site URL. The URL is a site entry point, not an invented deep booking link. Messages are capped safely below Telegram's length limit; unusually large show lists may be truncated.

## Monitoring and state

Successful cycles use monotonic 45-second start-to-start polling (slow requests may stretch that interval). Requests have a 20-second socket timeout. Failures back off 45, 90, 180, 360, 720, then 900 seconds, respecting longer `Retry-After` values and Telegram JSON `parameters.retry_after`. There are no immediate HTTP retries. A bounded run stops starting work at its duration deadline; in-flight requests/delivery can take additional time.

No startup or periodic status messages are sent. Optional free Telegram calls use CALLMEBOT_USER and VOICE_ENABLED=true. A remote tag reserves each attempt. Only an explicit FLOOD skip permits two retries (after 90 then 180 seconds) while tickets remain available. Submission does not prove ringing or pickup. An initial first observation of `isNowShowing=true` also triggers its separate notification. Release and now-showing alerts are each sent at most once per movie ID after a confirmed successful delivery is saved. Availability disappearing/reappearing or seats changing does not repeat the same release alert.

- `state.json`: delivery history and call attempts. Atomic same-directory write, flush/fsync, then replace; message dedupe updated after Telegram confirms a message ID. Failed delivery leaves that alert pending.
- `status.json`: atomic cycle timestamp, success flag and movie snapshot, or `availability: unknown` plus sanitized error class/backoff. A delivery failure marks the cycle failed too. It contains no Telegram credentials.
- Preserve `state.json` across hosted runs. A corrupt state is an error, never silently reset.
- Run exactly one process per state directory. Atomic writes are crash protection, **not** a multi-process lock.
- Telegram cannot offer exactly-once delivery across a crash after send but before local persistence, or a timeout after Telegram accepted a message. Such an ambiguous failure can produce a duplicate retry; confirmed persisted alerts do not repeat.

## External runner / GitHub Actions integration

The parent deployment can run `python -u tracker.py --duration 20400` (5h40m), with secrets injected as environment variables and a job timeout allowing request/cleanup time. Configure workflow concurrency to prevent overlapping runs. Persist/reload the state file between jobs. If committing state, stage only these explicit nonsecret targets:

```bash
git add -- state.json status.json
```

Do not use `git add .`; do not commit logs, credentials, unrelated setup files, or environment files. Commit state in cleanup even when the tracker is interrupted, and arrange subsequent runs externally. Hosted scheduler delays, quota limits, and handoff gaps mean a GitHub Actions schedule alone is not a guaranteed continuously available 45-second service. A persistent small server is preferable for strict uninterrupted monitoring. Workflow/repository/Telegram setup is intentionally outside this implementation.

## Public read-only endpoints

- `https://api.kichole.com/catalog/api/movies`
- `https://api.kichole.com/inventory/api/shows`
- `https://api.kichole.com/catalog/api/venues`

These public endpoint schemas may change. Tests use synthetic fixtures and injected HTTP/clock/delivery dependencies; `--once` exercises actual live public API reads without sending Telegram messages.
