# <img src="static/logo.svg" alt="" width="40" align="top"> Timelog

A time tracker for a few people, each with their own separate data: Customer → Project, with each entry described in free text. Start/pause/stop, continue earlier work, manual entries, editing, and reports with grouping, filters and CSV export.

Python (FastAPI), SQLite and plain JavaScript. All data is in one database file.

## Signing in

Users sign in with GitHub. By default access is by invitation: `python app.py add-user someone@example.com` lets in a GitHub account that has that address **verified**. With `TIMELOG_OPEN_SIGNUP=1` in `.env`, anyone with a GitHub account can sign in, and a new user is created under their first verified email address; `disable-user` still keeps someone out. The first sign-in links the GitHub account to the user, so later email changes on GitHub do not matter. Users share nothing; each has their own customers, projects, entries and settings.

Set up a GitHub OAuth app (GitHub → Settings → Developer settings → OAuth Apps) with the callback URL `https://<your-host>/auth/github/callback`, and put its client ID and secret in `.env` (copy `.env.example`).

```sh
python app.py add-user <email>          # invite
python app.py list-users
python app.py set-email <email> <new>   # change a user's email
python app.py disable-user <email>      # block and log out; enable-user undoes it
python app.py logout-user <email>       # end the user's sessions everywhere
python app.py unlink-github <email>     # allow a different GitHub account
```

A database from before users existed is migrated on start: all its data goes to the user `owner@localhost`. Give that user your real email with `set-email`.

## Deploy on a VPS

```sh
cp .env.example .env   # fill in the GitHub client ID and secret, and TIMELOG_BASE_URL
docker compose up -d --build
docker compose exec timelog python app.py add-user you@example.com
```

The app listens on `127.0.0.1:8000`. Session cookies are HTTPS-only, so it needs an HTTPS reverse proxy. With Caddy:

```
time.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

To update a running server later, `./deploy.sh` checks that everything is committed, runs the tests (when `.venv` exists), builds the new image, backs up the database into the data volume (keeping the last 10 of these backups), replaces the container and waits until the app answers.

Every deploy of new commits is also a release. Versions are release dates, like `2026.11.14` (then `2026.11.14.2` for a second release that day). The script lists the commits since the previous release in `CHANGELOG.md`, and once the new version is up it commits that as "Release <version>", tags it `v<version>`, pushes, and creates a GitHub release when the [GitHub CLI](https://cli.github.com/) is signed in. If the deploy fails, nothing is recorded. The running version and the history are shown under **Settings → About**.

### Staging

`compose.staging.yml` runs a second copy on `127.0.0.1:8001` for trying changes first. It uses the code in your checkout directly (mounted read-only, reloading when `app.py` changes), so there is nothing to rebuild while you work; production keeps running its image until you rebuild it. Staging has its own database and its own settings file, `.env.staging`, which needs its own GitHub OAuth app with the staging host's callback URL.

```sh
cp .env.example .env.staging   # the staging OAuth app, and TIMELOG_BASE_URL=https://staging.example.com
docker compose -p timelog-staging -f compose.staging.yml up -d --build
docker compose -p timelog-staging -f compose.staging.yml exec timelog python app.py add-user you@example.com
```

## Backups

```sh
docker compose exec timelog python app.py backup /data/backup.db
docker compose cp timelog:/data/backup.db ./timelog-$(date +%F).db
```

This is safe while the app is running. To restore, stop the app and replace `timelog.db` in the `timelog-data` volume, deleting any `timelog.db-wal` and `timelog.db-shm` files beside it.

## Move your data to your own server

Any user can download their own data under **Settings → Your data → Download my data (SQLite)**. The file is a complete Timelog database holding only that user: their customers, projects, entries (a running timer keeps running) and settings, and nothing from other users. It has its own new session secret.

To run Timelog with it:

1. Set up Timelog on your server as described under [Deploy on a VPS](#deploy-on-a-vps), with your own GitHub OAuth app in `.env`.
2. Before the first start, copy the downloaded file into place as the database. With Docker, copy it from inside a one-off container so it belongs to the app's user:

   ```sh
   docker compose run --rm -v "$PWD/timelog-2026-11-01.db:/import.db:ro" timelog cp /import.db /data/timelog.db
   docker compose up -d
   ```

   If the app has already run, stop it first and delete any `timelog.db-wal` and `timelog.db-shm` files in the volume. Without Docker, point `TIMELOG_DB` at the file.
3. Sign in with the same GitHub account as before; your user is already in the file, so `add-user` is not needed. To use a different GitHub account, run `python app.py unlink-github <email>` first.

The download is a snapshot: later changes on the old server are not included.

## Import from Clockify

Under **Settings → Import from Clockify**, a user can copy all their Clockify time entries into Timelog. It uses Clockify's API, so the free plan's one-month limit on report exports does not apply.

1. In Clockify, create an API key: Preferences → Advanced → Manage API keys → Generate new.
2. Paste it in Timelog, choose your workspace's region if it has one, and click **Preview**. Nothing is saved yet; the preview shows how many entries, customers and projects would be added.
3. Click **Import**. The key is used for this request only and is never stored; you can delete it in Clockify afterwards.

It imports the entries of the key's user in their active Clockify workspace. Client → customer, project → project, and the task and description become the description ("Task: description"); entries without a client or project go under "(no client)" and "(no project)". Existing customers and projects with the same names are reused. A running Clockify timer and entries without valid times are skipped. Each imported entry remembers its Clockify id, so importing again only adds new entries. Hourly rates are not imported; set them under Manage.

Clockify's free plan allows 30 API requests an hour; one import uses about five.

## GitHub project boards

A customer can follow a GitHub project board (Projects, the newer kind), also a private board in an organization: each open issue on the board becomes a project under that customer, named like `#123 Fix login redirect`. Timelog only reads from GitHub; it never changes or adds anything there.

1. Under **Settings → GitHub**, save a GitHub token. For a private board in an organization, use either a [classic token](https://github.com/settings/tokens) with the `read:project` and `repo` scopes (authorize it for the organization if it uses SAML sign-in), or a [fine-grained token](https://github.com/settings/personal-access-tokens/new) owned by the organization with read access to Projects and to the repositories' Issues. Timelog checks the token with GitHub before saving it.
2. Under **Manage → Edit** on the customer, paste the board's address, for example `https://github.com/orgs/your-org/projects/3`, and save. The board is read at once.
3. Optionally, open **Edit** again and untick the board statuses whose items you don't want as projects (for example "Done"). The statuses appear after the first sync.

After that the board is re-read when you open a page, at most every five minutes, or at once with **Sync with GitHub** in Manage.

- Draft issues become projects under their title; pull requests are left out. An issue renamed on GitHub is renamed in Timelog.
- When an issue is closed, moves to an unticked status or leaves the board, its project is marked **closed**: it is no longer offered for new timers, but it is not archived, so its time stays in reports. It is offered again if the issue comes back. Archiving is still yours to do, for example after invoicing.
- Manage shows each project's board status as a pill in the board's color; closed projects are listed with **Show archived and closed**.
- Projects you made yourself under the same customer are left alone. Clearing the board's address unlinks the customer and keeps its projects as ordinary ones.

The token is stored on the server as plain text, because the server reads the boards on its own. It is never shown again and is not part of the data download, so save it again after moving to another server. A read-only token limited to the organization keeps the risk small.

## Run locally

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest httpx2
set -a; . ./.env; set +a                # GitHub client ID and secret
export TIMELOG_INSECURE_COOKIES=1 TIMELOG_BASE_URL=http://localhost:8000
.venv/bin/python app.py add-user you@example.com
.venv/bin/uvicorn app:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers
```

The GitHub OAuth app needs `http://localhost:8000/auth/github/callback` as a second callback URL for this. Run the tests with `.venv/bin/pytest`.

## Settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `TIMELOG_DB` | `data/timelog.db` | Database file |
| `TIMELOG_GITHUB_CLIENT_ID` | none | GitHub OAuth app's client ID |
| `TIMELOG_GITHUB_CLIENT_SECRET` | none | GitHub OAuth app's client secret |
| `TIMELOG_BASE_URL` | `http://localhost:8000` | Where users reach Timelog; the GitHub callback is built from it |
| `TIMELOG_ENVIRONMENT` | unset | A label such as `Staging`, shown in red on every page so a test copy is not mistaken for production |
| `TIMELOG_INSECURE_COOKIES` | off | Allow sessions over plain HTTP, for local use only |

## API docs

Interactive docs are at `/docs` once you are logged in, and the schema is at `/openapi.json`. The `/docs` page loads Swagger UI from the jsDelivr CDN; the rest of the app loads nothing from third parties.

## Timer API

Scripts, status bars and widgets can read your running timer. Make an API key under **Settings → API** (it is shown once; only a hash is stored, and making a new one replaces it), then:

```sh
curl -H "Authorization: Bearer tl_..." https://<your-host>/api/v1/timer
```

```json
{
  "running": true,
  "entry": {
    "state": "running",
    "description": "Fix login bug",
    "project": "Website",
    "customer": "Acme",
    "billable": true,
    "started_at": "2026-11-05T08:00:00Z",
    "running_since": "2026-11-05T09:30:00Z",
    "elapsed_seconds": 4500,
    "elapsed": "1:15:00"
  },
  "now": "2026-11-05T09:45:00Z"
}
```

`entry` is `null` when no timer is on. A paused timer has `"running": false`, `"state": "paused"` and `"running_since": null`. Times are UTC; `elapsed_seconds` counts only the time the timer has run. A missing or wrong key gets 401.

To hear about changes as they happen instead of asking again and again, read the stream: it sends the same JSON as a `timer` server-sent event at once and then whenever the timer is started, paused, resumed, stopped or edited (a comment line every 25 seconds keeps the connection open; elapsed time is not re-sent, so count it from `running_since`). The stream ends if the key is removed.

```sh
curl -N -H "Authorization: Bearer tl_..." https://<your-host>/api/v1/timer/stream
```

Scripts can also control the timer: `POST` to `/api/v1/timer/pause`, `/api/v1/timer/resume` or `/api/v1/timer/stop` with the same header. Each returns the timer as `/api/v1/timer` does after the change (after a stop, `entry` is `null`), or 409 with an `error` message when the timer is not in a state that allows it (nothing running to pause, nothing paused to resume, nothing on to stop). The app and any open streams update at once.

```sh
curl -X POST -H "Authorization: Bearer tl_..." https://<your-host>/api/v1/timer/pause
```

The app itself uses the same kind of stream, so a timer started on your phone shows up on your laptop within a second.

## GNOME top bar

`gnome-extension/` is a GNOME Shell extension (GNOME 45–50) that shows the running or paused timer in the top bar: the elapsed time and the description, green while running and amber while paused. Click it to pause or resume the timer; right-click it for the menu, which shows the project and customer and can also stop the timer or open Timelog (with no timer on, a left click opens the menu too). It follows the timer stream, so changes made in the app show up within a second, and it reconnects by itself after network changes or suspend.

On the desktop, from a clone of this repository:

```sh
gnome-extension/install.sh
```

On Wayland, log out and back in after the first install, then enable it:

```sh
gnome-extensions enable timelog@subsite.fi
```

(or switch it on in the Extensions app). After an update, log out and back in to load the new version.

Then choose **Settings** in the extension's menu (or open it in the Extensions app) and enter the Timelog address and an API key from **Settings → API**. The key is kept in your GNOME settings (dconf) as plain text. The settings also choose where the timer sits in the top bar (left, in the middle right of the clock, or right), the longest description to show (0 shows only the time), and whether the icon stays when no timer is on.

## Settings in the app

Under **Settings**: theme (system, day, night), date format (ISO text with a calendar button, or the browser's locale), billing rounding, currency (EUR by default) and a default hourly rate. A customer's own rate is set under **Manage → Edit**, and so are rate changes (see below). The currency is only a display label: amounts are plain numbers, and CSV exports have no currency.

Billing rounding rounds billable time up to the next started step (for example 30 minutes), per entry, per day's work on one project and description, per description on a project, or per project (the last two over the whole of the report's date range). Rounding is done within each period of a report: grouped by month, a project is rounded once per month, and the total is the sum of the rows. Per project, listing a project's descriptions does not round each of them: the project is still rounded once, and the rounding is added to its first description. It changes billable hours and amounts in reports and CSV exports, never the tracked time.

### Rate changes

To raise a customer's rate from a date, add it under **Manage → Edit → Rate changes**: the date it starts and the new rate. It can be entered ahead of time. Reports price each period by the rate of the day it was logged, so a report of an earlier period shows the old rate whenever it is made, and a report across the change uses both. The customer's hourly rate (or the default rate, if that is empty) applies before the first change. A period that runs past midnight is priced by its start day, and with billing rounding, time is rounded separately on each side of a change.

## How time is counted

- An entry has one or more time periods. Pausing closes a period and resuming opens a new one.
- Reports count each period on the day it starts, in the browser's time zone. A paused entry resumed the next day appears on both days.
- A period that runs past midnight counts entirely on its start day.
- Starting a new timer stops the current one.
- Overlaps are rejected within an entry, but not between entries.
- Grouping a report by description adds up all entries with the same text, so continuing earlier work keeps its time together.
- Customers and projects with logged time can't be deleted, only archived. Reports leave out archived customers and projects unless **Show archived** is ticked.

## License

Made by [SubSite](https://subsite.fi). Copyright © 2026 Fredrik Welander.

Timelog is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.
