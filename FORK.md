# FORK.md: how this fork differs from upstream

## 1. Purpose

This is a personal fork of [Michele0303/tiktok-live-recorder](https://github.com/Michele0303/tiktok-live-recorder), run as a Docker container on a home server. Nothing here is meant to go upstream. This file records every difference from upstream, why it exists, which tests prove it, and how to pull upstream changes without losing it.

## 2. Differences from upstream

### Group A: Docker image changes made before the resilience work

Measured against upstream's 7.8.4 release commit (`f812b8b`).

| File | What | Why |
|---|---|---|
| `Dockerfile` | Removes any `/app/recordings` folder from the build, creates `/recordings` (mode 777), symlinks `/app/recordings` to it, and declares `VOLUME /recordings`. | Recordings land on a host volume, not inside the container. |
| `Dockerfile` | Environment defaults `TIKTOK_USER=""`, `TIKTOK_COOKIE=""`, `TIKTOK_DC=""`, `INTERVAL=""`, `MODE="automatic"`. | The container is configured entirely by environment variables. |
| `src/entrypoint.sh` | Writes `TIKTOK_COOKIE` into `sessionid_ss` and `TIKTOK_DC` into `tt-target-idc` of `/app/cookies.json` with `sed` when they are set. | The session cookie comes from the environment, not a hand-edited file. With `CONFIG_DIR` set this does not apply (group B, rules 2 and 8). |
| `src/entrypoint.sh` | Passes `-automatic_interval "$INTERVAL"` only when `INTERVAL` is set, and always passes `-mode "$MODE" -user "$TIKTOK_USER" -output /recordings`. | An unset `INTERVAL` keeps main.py's own default; the mode, users and output folder come from the environment. |

### Group B: resilient recording

1. **A full disk never ends a user's automatic loop.** A write that fails with "no space left" (errno 28) or a quota error ends that recording only: the raw file is kept, nothing is converted at once, and the user is checked again after `INTERVAL` minutes. A disk that fills mid-stream logs two error lines: upstream's own "Unexpected error during recording" (with a traceback), which the fork cannot remove without editing upstream, then the fork's "Disk full while recording" line. Other write errors (I/O error, read-only disk, permission) still end the process as upstream does; under the supervisor it is then restarted (rule 6). Why: upstream's `start_recording` writes its buffer a second time in a `finally`, the second `OSError` leaves the loop, and that user was never checked again.
2. **A config folder (`CONFIG_DIR`) holds everything that is not a finished video.** `tiktok_sessionid_ss.txt`, `cookies.json`, `telegram.json`, the log `tiktok-recorder.log`, `users.txt`, the WAF pause state, and a `recordings/` work folder. Missing `cookies.json` and `telegram.json` are copied from the bundled defaults on every start, each on its own and never over an existing file. With `CONFIG_DIR` set, the content of `CONFIG_DIR/tiktok_sessionid_ss.txt` (surrounding whitespace removed) and `TIKTOK_DC` are written into `CONFIG_DIR/cookies.json` as `sessionid_ss` and `tt-target-idc` on every start when they are not empty, keeping every other key; the cookie value is never logged. `TIKTOK_COOKIE` is ignored. A missing or empty `tiktok_sessionid_ss.txt` logs a warning and keeps the `sessionid_ss` already in `cookies.json`. A `CONFIG_DIR/cookies.json` that is not valid JSON, or a `CONFIG_DIR` that cannot be created or written, stops the program at start with the error and no fallback. The work folder is used in automatic mode only: manual and followers modes still record and convert in the output folder, with no sweep and no `users.txt`; for them `CONFIG_DIR` only moves the cookie files, `telegram.json` and the log. With `CONFIG_DIR` unset nothing moves: the bundled files beside the code, the log in the working folder, recordings in the output folder. Why: the config folder sits on a fast disk separate from the recordings disk, so a full recordings disk cannot stop a recording, and settings survive image rebuilds.
3. **Only a finished `.mp4` reaches the output folder, whole or not at all.** With `CONFIG_DIR` set, automatic mode records and converts raw files in `CONFIG_DIR/recordings` (manual and followers modes keep the output folder, rule 2). With `-telegram`, only upstream's conversion right after a recording uploads, sending the `.mp4` from the work folder before it is moved (a `.mp4` the sweep converts later is not sent); the Telethon session (`tiktok_live_recorder_session`) is not moved to `CONFIG_DIR` and stays in the working folder. A finished `.mp4` is copied to `<output>/<name>.partial`, its size is compared, the copy is flushed to disk and renamed to `<name>`, and only once the output folder is flushed too is the work copy deleted (a mount that cannot flush a folder at all skips that flush). A failed copy or rename removes the `.partial` file and keeps the work copy for the next check. An existing destination is replaced; a work folder that is the output folder moves nothing. Why: a half-copied `.mp4` in the output folder looks like a recording but does not play.
4. **Each user's process sweeps its own leftover files on every check.** It scans the work folder and the output folder (top level only, never `failed/`), and touches only files whose name parses as that exact user's recording, plus that user's failure counts whose raw file is gone (rule 5). In order: an `.mp4` beside its own raw file is a broken conversion and is deleted; a raw file idle for 1 hour is converted in place (raw leftovers in the output folder are converted there, not copied first); a finished `.mp4` in the work folder is moved to the output folder, retried on every check while the move fails. A raw file is not converted, and a failed conversion is not counted, while its folder has less free space than the raw file's size. The sweep runs only between checks, so a user's waiting files wait while that user records. Why: anything a crash, a full disk or a failed conversion leaves behind is repaired by the next check instead of stranded.
5. **Three failed conversions send a raw file to `<output>/failed/`.** Only the sweep's conversions are counted (upstream's conversion right after a recording is not), so a file gets at most four tries. The count is kept in `CONFIG_DIR/recordings/<raw name>.attempts`, so it survives a restart; with `CONFIG_DIR` unset it is kept in memory. The move renames when both folders are on one disk and uses the safe move otherwise. If the move itself fails, the raw file stays, is not converted again, and only the move is retried. A count whose raw file is no longer in the work folder or the output folder (removed by hand) is deleted by the sweep, but only on a check where both folders could be listed. Why: a file that cannot be converted must not be retried for ever, nor deleted.
6. **`users.txt` is reread every minute.** In automatic mode with `CONFIG_DIR` set (and no `-url` or `-room_id`), `CONFIG_DIR/users.txt` is the only source of users. On first start it is created from `TIKTOK_USER` with a comment header (empty, with a warning, when `TIKTOK_USER` is empty). A user added to the file gets a process within a minute. A removed user's process is only told to stop, through a flag it reads between recordings: a recording in progress finishes, is converted and delivered, and only then does the process end. A removed user's files left in the work folder or the output folder stay where they are: no other process handles them, the stopping process logs a warning with the count of its files still in the work folder, and they are handled again only when the user is added back. A user added back while the old process is still finishing gets a new process once the old one has ended. A listed user's process that exits on its own is restarted after `INTERVAL` minutes. A process that cannot be started is tried again a minute later, and never holds up the other users. An unreadable or missing file keeps the current users running and is logged once per outage. Why: users change without restarting the container, and no recording is cut to apply a change.
7. **Automatic mode may start without `-user` when `CONFIG_DIR` is set**, because `users.txt` is then the source of users. Manual mode still needs a target, and automatic mode without `CONFIG_DIR` is still rejected.
8. **The entrypoint's `sed` cookie edits run only when `CONFIG_DIR` is empty.** With it set, Python writes the cookie into the config folder (rule 2), where a cookie value cannot break a `sed` expression. Why: the bundled `/app/cookies.json` stays untouched and the cookie lives in one place.
9. **Upstream's code is hooked, not rewritten.** The fork's automatic loop is a subclass of upstream's recorder; upstream files get small hooks only (section 3).
10. **A WAF block pauses every user.** This is the owner's ruling: TikTok's WAF blocks an IP, not a user, so once any user's room lookup gets "Your IP is blocked by TikTok WAF", every user stops making new checks for `WAF_BACKOFF_FIRST` hours (default 24; the owner saw the block still on after 6 hours). Then whichever user's check comes due first makes one probe lookup: released ends the pause for all (the prober carries on with that check and records if live); still blocked waits `WAF_BACKOFF_RETRY` hours (default 24) before the next probe; a probe that ends in a network error or TikRec being down sets the next probe 30 minutes ahead. Recordings in progress continue to their end. A paused process still wakes each `INTERVAL` to sweep its files and see a stop request, without calling TikTok and without a log line per wake. Start-up lookups wait for the pause too, and a start-up lookup that hits the block keeps the process alive. The pause survives a container restart. Only that WAF error starts a pause: status 4003110 does not. Without `CONFIG_DIR` there is no pause and nothing changes from upstream: a block is rechecked each interval, and a block during start-up ends the process. This pause does not claim to shorten a block; it stops every user hammering TikTok while blocked.

## 3. Upstream files touched

| Upstream file | Function | Hook | Why |
|---|---|---|---|
| `src/main.py` | `record_user` | Takes a second parameter `stop_event=None` and runs `build_recorder(config, stop_event).run()` instead of `TikTokRecorder(config).run()`. | Automatic mode gets the fork's loop; the supervisor's stop flag reaches it. |
| `src/main.py` | `run_recordings` | First statement: in users-file mode, hand over to `run_supervisor(args, mode, cookies, _build_config, record_user)` and return. | `users.txt` replaces the fixed list of user processes. |
| `src/main.py` | `main` | Calls `prepare_config_dir(<folder of main.py>)` just before `read_cookies()`. | The config folder is seeded and the cookie written before it is read. |
| `src/utils/utils.py` | `read_cookies`, `read_telegram_config` | The default path is wrapped in `config_file("cookies.json", ...)` and `config_file("telegram.json", ...)`. | `CONFIG_DIR` relocates both files. |
| `src/utils/logger_manager.py` | `LoggerManager.setup_logger` | `RotatingFileHandler(log_file_path(), ...)` replaces the literal file name. | The log lives in `CONFIG_DIR` when set. |
| `src/utils/args_handler.py` | `validate_and_parse_args` | The "Missing URL, username, or room ID" error is not raised in automatic mode when `CONFIG_DIR` is set. | `users.txt` is the source of users. |
| `src/entrypoint.sh` | cookie block | Each `sed` and the "Cookies configuration updated" line run only when `CONFIG_DIR` is empty. | Rule 8. |
| `Dockerfile` | env defaults | `ENV CONFIG_DIR=""`, `ENV WAF_BACKOFF_FIRST=""`, `ENV WAF_BACKOFF_RETRY=""`. | The feature is off until compose sets `CONFIG_DIR`. |
| `.gitignore` | | Ignores `docker-compose.yml`. | A local compose file holding a real cookie cannot be committed. |
| `pyproject.toml` | `[project.optional-dependencies]` `dev` | Adds `"pytest-cov>=7.1.0"`. After an upstream pull, re-add that line if it is gone. | Coverage for the fork's test runs. |
| `uv.lock` | | Locks `pytest-cov` and `coverage`. After an upstream pull, never hand-merge it: take upstream's file, then run `uv lock` once `pyproject.toml` has the `pytest-cov` line again. | Follows `pyproject.toml`. |

`src/core/tiktok_recorder.py` and `src/utils/video_management.py` are not edited.

## 4. Fork-only files

- `src/resilience/__init__.py`: package marker.
- `src/resilience/paths.py`: `CONFIG_DIR` and every path derived from it; standard library only, so the logger can import it.
- `src/resilience/config_setup.py`: `prepare_config_dir`, the start-up seeding and cookie write.
- `src/resilience/storage.py`: recording name parsing and ownership, the safe move, the move to `failed/`, the attempt counter.
- `src/resilience/sweep.py`: `Sweeper`, the per-user sweep.
- `src/resilience/recorder.py`: `ResilientRecorder`, `build_recorder`, `is_disk_full`.
- `src/resilience/users_file.py`: the `users.txt` format and first-start creation.
- `src/resilience/supervisor.py`: `UserSupervisor`, `users_file_mode`, `run_supervisor`.
- `src/resilience/waf_backoff.py`: `WafBackoff`, `backoff_from_environment`, `is_waf_block`.
- Tests: `tests/test_resilience_paths.py`, `tests/test_resilience_config_setup.py`, `tests/test_resilience_storage.py`, `tests/test_resilience_sweep.py`, `tests/test_resilience_recorder.py`, `tests/test_resilience_users_file.py`, `tests/test_resilience_supervisor.py`, `tests/test_resilience_waf_backoff.py`, `tests/test_resilience_wiring.py`, `tests/cli/test_validate_args_config_dir.py`.
- `FORK.md`: this file.

## 5. Rules and the tests that prove them

| Rule | Tests (file, class) |
|---|---|
| 1. Disk full keeps the loop | `tests/test_resilience_recorder.py` `TestDiskFull`, `TestDiskFullDetection`, `TestCheckLoop`; `tests/test_resilience_wiring.py` `TestRootCause` |
| 2. Config folder paths, log, seeding, cookie write | `tests/test_resilience_paths.py` `TestConfigDir`, `TestConfigFileLocations`, `TestLogFile`; `tests/test_resilience_config_setup.py` `TestSeeding`, `TestCookieSources`; `tests/test_resilience_wiring.py` `TestMainStartup` |
| 2. Recording into the work folder, automatic mode only | `tests/test_resilience_recorder.py` `TestRecordingFolder`, `TestBuildRecorder` |
| 3. Safe move | `tests/test_resilience_storage.py` `TestSafeMove`, `TestDurableMove`; `tests/test_resilience_sweep.py` `TestMoveFinished` |
| 3. Telegram uploads from the work folder | `tests/test_resilience_recorder.py` `TestRecordingFolder` |
| 4. Sweep and file ownership | `tests/test_resilience_sweep.py` `TestBrokenOutput`, `TestRawConversion`, `TestOwnership`, `TestSweepNeverRaises`; `tests/test_resilience_storage.py` `TestRecordingNames` |
| 5. Three failures to `failed/` | `tests/test_resilience_sweep.py` `TestFailedConversion`, `TestQuarantine`; `tests/test_resilience_storage.py` `TestMoveToFailed`, `TestAttemptStore` |
| 6. `users.txt` and the supervisor | `tests/test_resilience_users_file.py` `TestParseUsers`, `TestReadUsers`, `TestEnsureUsersFile`; `tests/test_resilience_supervisor.py` `TestUsersFileMode`, `TestStartup`, `TestAddAndRemove`, `TestDraining`, `TestProcessExit`, `TestUnreadableFile`, `TestFailedTick`, `TestInterrupt`, `TestSpawn`; `tests/test_resilience_wiring.py` `TestRunRecordings` |
| 6. The stop flag never cuts a recording | `tests/test_resilience_recorder.py` `TestStopRequest`, `TestBuildRecorder`; `tests/test_resilience_wiring.py` `TestRecordUser` |
| 7. Automatic mode without `-user` | `tests/cli/test_validate_args_config_dir.py` `TestAutomaticWithoutUser`, `TestStillRejected` |
| 9. Upstream names the fork depends on | `tests/test_resilience_recorder.py` `TestUpstreamContracts`, `TestUpstreamStartUp` |
| 10. WAF backoff | `tests/test_resilience_waf_backoff.py` `TestBlockDetection`, `TestPauseStart`, `TestPausedChecks`, `TestProbe`, `TestClaimRaces`, `TestFilesystemWithoutHardLinks`, `TestRestart`, `TestSettings`; `tests/test_resilience_recorder.py` `TestWafPause`; `tests/test_resilience_supervisor.py` `TestWafPauseAtStart`; `tests/test_resilience_wiring.py` `TestWafRootCause` |
| Unchanged without `CONFIG_DIR` | `tests/test_resilience_wiring.py` `TestUnsetIsUnchanged` |

Rule 8 (`entrypoint.sh`) and the Docker defaults have no automated test; they are checked by the QA rows run on the server.

## 6. Design decisions

**Subclass instead of hooks in upstream's loop.**
Context: upstream changes `automatic_mode` and `start_recording` often. Decision: `ResilientRecorder` subclasses `TikTokRecorder`, replaces `automatic_mode` and wraps `_setup`; `start_recording`, `manual_mode` and `_build_output_path` run unchanged, and recording into the work folder only needs `self.output` pointed at it. Alternatives: catch disk full inside `start_recording`, or add hooks inside upstream's loop. Trade-off: no merge conflicts in upstream's most-changed file, but if upstream changes its `automatic_mode` body the fork does not inherit it. That is the first item on the re-check list (section 9), and `TestUpstreamContracts` fails when a name the fork depends on changes.

**Python instead of `sed` for the config folder.**
Context: the entrypoint already wrote the cookie with `sed` into the bundled file. Decision: with `CONFIG_DIR` set, `prepare_config_dir` seeds the folder and writes the cookie from `tiktok_sessionid_ss.txt` and `TIKTOK_DC` into `CONFIG_DIR/cookies.json` as JSON. Alternatives: extend the `sed` lines to the config folder. Trade-off: the write is tested and a cookie containing `/` or `&` cannot break it; the old `sed` path stays for containers without `CONFIG_DIR`.

**Where the attempt counter lives.**
Context: three failed conversions must survive a restart, and nothing extra may appear in the output folder. Decision: a small `<raw name>.attempts` file in `CONFIG_DIR/recordings`, even for raw files in the output folder; in memory when `CONFIG_DIR` is unset. Alternatives: a counter file beside the raw file, or one shared state file. Trade-off: the count restarts after a container restart only when `CONFIG_DIR` is unset.

**Converting output-folder leftovers in place.**
Context: raw leftovers from before this change sit in `/recordings`. Decision: they are converted where they are. Alternatives: copy them into the work folder first. Trade-off: no second copy of a large file on a full disk, but the `.mp4` is visible in the output folder while ffmpeg writes it (and is deleted by the next sweep if the conversion fails).

**A state file with an exclusive probe claim for the WAF pause.**
Context: every user runs in its own process, and the pause must be shared and survive restarts. Decision: `CONFIG_DIR/waf-backoff.json` holds the pause; it is created complete under a temporary name and put in place only if none exists, so one process starts a pause and no reader sees half a file; later changes replace it atomically. On a config folder without hard links the first write is instead an exclusive create and a single write; a reader that catches it half-written removes it as unreadable, and the pause then starts again on the next block hit. The right to probe is an exclusive-create claim file `CONFIG_DIR/waf-backoff.probe`, taken over after 10 minutes and cleared at container start. A takeover only counts if the claim it moved aside is still the abandoned one; otherwise it puts that claim back and waits. A process that wins the claim rereads the pause first, so it does not probe a pause another prober has just ended or rescheduled. Alternatives: a fixed prober (the first user), or the supervisor probing. Trade-off: a fixed user could be mid-recording or removed from `users.txt`; whichever user's check comes due first probes instead, so exactly one lookup is made per probe time. If the state file cannot be written, only the process that hit the block pauses, in memory.

## 7. Running in Docker

Environment variables:

| Variable | Meaning |
|---|---|
| `TIKTOK_USER` | Comma-separated usernames. In automatic mode with `CONFIG_DIR` set, used only to create `users.txt` on first start. |
| `TIKTOK_COOKIE` | The `sessionid_ss` cookie value, used only when `CONFIG_DIR` is empty. With `CONFIG_DIR` set, put the value in `CONFIG_DIR/tiktok_sessionid_ss.txt` instead. |
| `TIKTOK_DC` | The `tt-target-idc` data center (for example `alisg`). Global for all users. |
| `INTERVAL` | Minutes between checks (main.py's default 5 when empty). |
| `MODE` | `automatic` (default), `manual` or `followers`. |
| `CONFIG_DIR` | The config folder inside the container. Empty (the image default) keeps only the disk-full survival and the sweep of the output folder (with `failed/` after 3 attempts); the config folder, the work folder, `users.txt` and the WAF pause are off. |
| `WAF_BACKOFF_FIRST` | Hours of the first WAF pause, decimals allowed. Empty means 24. |
| `WAF_BACKOFF_RETRY` | Hours between probes while still blocked, decimals allowed. Empty means 24. |

A value of `WAF_BACKOFF_FIRST` or `WAF_BACKOFF_RETRY` that is not a positive number falls back to the default with a warning. Only automatic mode reads these settings; with `CONFIG_DIR` unset they are still read (a bad value still warns) but have no effect, since there is no pause. In users-file mode the supervisor warns once and its user processes stay quiet; in automatic mode without users-file mode, each user's process warns for itself.

Volumes: the config folder (`/app/config` in the example) and the finished recordings (`/recordings`).

Compose example (`docker-compose.yml`, gitignored):

```yaml
services:
  tiktok-live-recorder:
    build: .
    container_name: tiktok-live-recorder
    restart: unless-stopped
    environment:
      MODE: automatic
      INTERVAL: "5"
      CONFIG_DIR: /app/config
      TIKTOK_USER: ${TIKTOK_USER}
      TIKTOK_DC: alisg
      WAF_BACKOFF_FIRST: "24"
      WAF_BACKOFF_RETRY: "24"
    volumes:
      - /DATA/AppData/tiktok-live-recorder/config:/app/config
      - ${RECORDINGS_DIR}:/recordings
```

```
# .env (never committed)
TIKTOK_USER=<comma-separated names, used only to create users.txt on first start>
RECORDINGS_DIR=<host folder for finished recordings>
```

`tiktok_sessionid_ss.txt` holds only the `sessionid_ss` cookie value, on one line.

`users.txt` format: one username per line; surrounding spaces and one leading `@` are removed; blank lines and lines starting with `#` are ignored (a `#` elsewhere is part of the name); a name listed twice counts once; names are used exactly as typed. An empty file means no users.

What each folder holds:

- Config folder: `tiktok_sessionid_ss.txt` (created by hand), `cookies.json`, `telegram.json`, `users.txt`, `tiktok-recorder.log` (rotated at 5 MB), `waf-backoff.json` while a WAF pause is on, `waf-backoff.probe` while a probe is running, and `recordings/`.
- `recordings/` (work folder): raw recordings (`TK_<user>_<timestamp>_flv.mp4` or `_hls.ts`), conversions in progress, finished `.mp4` files waiting to be moved, and `<raw name>.attempts` counters.
- `/recordings` (output folder): finished `.mp4` files only, plus `failed/` for raw files that could not be converted after 3 attempts. A `<name>.partial` file appears only during a copy.

`waf-backoff.json` fields: `paused_at` (when the pause started), `next_probe` (when the next probe may be made), both ISO 8601 wall-clock times with a UTC offset, and `probes` (probes made so far). Deleting the file ends the pause.

Cookies are read once at start: a cookie change needs a container restart.

## 8. Pulling upstream

```
git remote add upstream https://github.com/Michele0303/tiktok-live-recorder.git   # once
git fetch upstream
git checkout main
git merge upstream/main
```

Resolve conflicts keeping the hooks in section 3 (for `pyproject.toml` and `uv.lock`, as their rows there say), run `uv run pytest`, then work through the re-check list below.

## 9. What to re-check after a pull, even with no conflict

- Upstream's `TikTokRecorder.automatic_mode` body against `ResilientRecorder.automatic_mode`: carry over any new behaviour.
- `_RETRYABLE_ERRORS` and `_NETWORK_ERRORS` in `core/tiktok_recorder.py` still exist with the same meaning.
- `_build_output_path` still names files `TK_<user>_<timestamp>_flv.mp4` and `TK_<user>_<timestamp>_hls.ts`.
- `VideoManagement.convert_to_mp4` still takes `(file, bitrate, ffmpeg_path)`, returns the `.mp4` path or nothing, and deletes the raw file only on success.
- The signatures of `record_user`, `run_recordings` and `_build_config` in `main.py`.
- `read_cookies` and `read_telegram_config` in `utils/utils.py`.
- The logger's file handler in `utils/logger_manager.py`.
- The automatic-mode argument check in `utils/args_handler.py`.
- `TikTokAPI.get_room_id_from_user` still raises `UserLiveError` with the `TikTokError.WAF_BLOCKED` text, and is still the only place that does.
- `TikTokRecorder._setup` still takes no arguments and still makes the start-up lookups.
- Whether upstream fixed the double write in `start_recording`'s `finally` (`TestDiskFull` has a test that fails when it does).

---

**Last Updated**: 2026-12-17
