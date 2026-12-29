# Changelog

Timelog is versioned by release date (`YYYY.MM.DD`, with `.2`, `.3`… for further releases on the same day). Every production deploy with `./deploy.sh` is a release: it adds a section here listing the commits since the previous release, and tags it `v<version>`.

## 2026.12.30.2 (2026-12-30)

- Reports: no amounts on description rows under a project or customer
- Settings: rounding per description on a project is a choice again

## 2026.12.30 (2026-12-30)

- Reports: rounding per project rounds the project once, not each of its descriptions

## 2026.12.28.4 (2026-12-28)

- README: GitHub project boards and rate changes
- Timer page: the GitHub board status as a pill beside the project

## 2026.12.28.3 (2026-12-28)

- Customers: rate changes from a date, so a raise never reprices time logged before it

## 2026.12.28.2 (2026-12-28)

- GNOME extension: supports GNOME 51
- GitHub project boards: a customer's projects can follow a board's issues, with a status filter and status pills in Manage

## 2026.12.28 (2026-12-28)

- Timer: the tab title and top bar catch up within 30 seconds when a pause or stop elsewhere was missed

## 2026.11.30 (2026-11-30)

- Android app: a swiped-away notification comes back, and a stopped timer's notification goes away
- Projects: make all logged time billable or non-billable from the Edit project dialog, after a warning

## 2026.11.27.2 (2026-11-27)

- Timer page: an entry's times one per line, with the pauses between them

## 2026.11.27 (2026-11-27)

- Timer page: times, Edit and Delete behind each row's entry count, labels aligned with the description

## 2026.11.26 (2026-11-26)

- Android app: the web page's stopwatch icon, and the running time on its own line in the notification
- Android app: a settings button for hiding the notification when no timer runs
- Android app: build a bundle for Google Play internal testing
- Colors for customers and projects, shown as labels on the Timer page

## 2026.11.24 (2026-11-24)

- README: how to enable the GNOME extension after installing it
- Start recent tasks again through the API and from the GNOME extension
- Android companion app showing the timer in the status bar
- Recent tasks show their time today and this month

## 2026.11.21 (2026-11-21)

- GNOME Shell extension showing the timer in the top bar; click to pause or resume
- GNOME extension: choose its place in the top bar; version and source link in its settings
- GNOME extension: support GNOME 50, and make click to pause or resume work on newer GNOME versions

## 2026.11.20 (2026-11-20)

- Pause, resume and stop the timer through the API

## 2026.11.14 (2026-11-14)

- Narrower page column and a summary card beside the Timer page on wide screens
- Running timer in the top bar on other pages; STAGING label hidden on phones
- Date-based versions: releases, changelog and version history in Settings

## 2026.11.05 (2026-11-05)

- Timer API with API keys, Settings sections menu, staging environment
- Mark non-production copies with TIMELOG_ENVIRONMENT (red label in staging)
- Live timer updates over server-sent events
- Deploy script: tests, database backup and rebuild for production; recreate staging
- Describe the timer stream in Settings → API

## 2026.11.02 (2026-11-02)

- Optional open sign-up: anyone with GitHub gets their own account

## 2026.11.01 (2026-11-01)

- first commit
- Timelog: single-user time tracker
- Add per-project billing rounding and a currency setting
- Report periods, four grouping levels, per-row rounding, calendar pickers
- Multiple users with separate data, signing in with GitHub
- License under GPL-3.0-or-later; About section in Settings
- Download your own data as a SQLite database
- Import time entries from Clockify
- Stopwatch logo, Show archived in reports, clearer delete dialog

