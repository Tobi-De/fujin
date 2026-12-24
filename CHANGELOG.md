# Changelog

All notable changes to this project will be documented in this file.

This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.29.0] - 2026-12-24

### 🐛 Bug Fixes

- *(sudoers)* Support sudo-rs with scoped guard wrappers
- *(build)* Exclude distfile and fail closed on unstable builds
- *(build)* Harden source digest edge cases and concurrent edits
- *(build)* Harden source digest exclusions and cache verification
- *(build)* Include project source digest in build cache key
- *(bitwarden)* Recover cached session on locked vault lookups

## [0.28.0b12] - 2026-11-11

### 🐛 Bug Fixes

- *(cli)* Keep Ctrl+C graceful and hang up on a double press

## [0.28.0b11] - 2026-11-11

### 🐛 Bug Fixes

- *(cli)* Stop a running remote command quietly on Ctrl+C

## [0.28.0b10] - 2026-11-11

### 🐛 Bug Fixes

- *(packaging)* Expose the secret adapters as installable extras

## [0.28.0b9] - 2026-11-11

### 🚀 Features

- *(secrets)* Cache the Bitwarden session for later deploys

### 🐛 Bug Fixes

- *(app)* Export the deployed env for exec and shell

## [0.28.0b8] - 2026-11-04

### 🐛 Bug Fixes

- *(deploy)* Keep credential prompts out of the build's terminal

## [0.28.0b7] - 2026-10-29

### 🚀 Features

- *(deploy)* Restore the pre-deploy confirmation

### 🐛 Bug Fixes

- *(secrets)* Require prompt-capable adapter plugins

## [0.28.0b6] - 2026-10-29

### 🚀 Features

- *(secrets)* Prompt for the Bitwarden master password when no credential env is set
- *(cli)* Ignore the fujin build cache from init and migrate

### 🐛 Bug Fixes

- *(deploy)* Source the hook env only when it exists

## [0.28.0b5] - 2026-10-29

### 🚜 Refactor

- Delete dead fallbacks and fuse the remaining SSH probes

## [0.28.0b4] - 2026-10-29

### 🚀 Features

- *(secrets)* Bitwarden 2FA trusted devices and pre-resolve sync

### 🐛 Bug Fixes

- *(deploy)* Verify no-op state against current; content-check the Caddyfile

### 🚜 Refactor

- *(deploy)* Require flock and drop the noclobber lock fallback

### ⚡ Performance

- *(deploy)* Resolve secrets concurrently with the local build

## [0.28.0b3] - 2026-10-29

### 🚀 Features

- *(secrets)* Add bitwarden-protocol adapter and adapter extras

## [0.28.0b2] - 2026-10-28

### 🐛 Bug Fixes

- *(deploy)* Upgrade legacy unit content and verify rollback readiness
- *(cli)* Generate release-tree content in init and migrate

## [0.28.0-beta.1] - 2026-10-28

### 🚀 Features

- *(server)* Scoped sudoers rule instead of NOPASSWD:ALL (#93)
- *(cli)* Deploy --dry-run and fujin doctor (#90 #92)
- *(config)* Per-host config fingerprint and cross-host deploy guard (#86)
- *(secrets)* Folder-scoped bitwarden resolution with batch lookup (#95)
- *(cli)* Documented exit-code taxonomy 0-6 (#91)
- *(deploy)* Readiness tiers with health_check probe and auto-rollback (#88)
- *(deploy)* Converge replica instances in both directions (#89)
- *(config)* Project env template with host-scoped overlays (#84)
- *(secrets)* $$ escape for literal $ in env values (#85)
- *(deploy)* Content-addressed release tree with manifest store and build cache (#94)
- Rollback --to <version>; generated-requirements cache repair
- *(secrets)* Per-host secret adapter config (75)
- *(config,secrets)* Per-host overrides (83) + secret redaction invariant (87)
- *(deploy)* Content-addressed release tree with manifest store and build cache

### 🐛 Bug Fixes

- Close the remaining review findings in staging, units and caddy
- Address review findings in transport, verification and locking
- *(ssh)* Spool large admin scripts instead of sending them inline
- *(deploy)* Keep venv setgid and enablement symlinks intact
- *(deploy)* Bound and retry short read-only probes
- *(deploy)* Resolve {shared_dir} in templates; dropin dir creation; doctor instance scan
- Anchor-free gitignore patterns for nested .fujin dirs (examples project)
- Adversarial review round 2 - 8 behavior fixes
- *(ssh)* File downloads via ssh exec subprocess (remote scp binary/sftp missing on targets); drop leftover instrumentation
- *(ssh)* Idle deadline on remote commands, system-scp downloads, kill holder process group (#82)
- *(transfer)* Replace --link-dest with explicit server-side hardlink dedup (rsync #715 CVE-hardening breaks basis files, exit 23) (#82)
- *(release-tree)* Real-deploy quirks — staged-dist install, relocatable venv, group normalize, soft enable, manifest via scp (#76 #77 #79)
- *(serverops)* Include remote pip output in staging-install failure error
- *(ops)* Release-tree paths and SSH channel detach across runtime commands

### 📚 Documentation

- *(agents)* Record the remaining deploy speedups
- *(agents)* Record implemented deploy speedups and the trimmed integration suite
- *(agents)* Deployment rework handoff (state, pipeline, invariants, perf notes)
- *(server)* Drop Sphinx role from harden help text
- Add fujin cache page to commands reference

### ⚡ Performance

- *(ssh)* Multiplex external ssh for rsync and downloads
- *(deploy)* Build before opening SSH and taking the remote lock
- *(deploy)* Skip unit and Caddy installs when nothing changed
- *(deploy)* Clone the live venv when requirements are unchanged
- *(deploy)* Hash server-built files once per deploy
- *(deploy)* Cut pre/post-deploy SSH round-trips

### 🎨 Styling

- *(tests)* Lint autofixes in integration tests

### 🧪 Testing

- *(ci)* Fail fast on hung integration tests

### 📦 Build

- Allow pre-release versions in bumpversion config

### ⚙️ Miscellaneous Tasks

- Run integration tests serially
- Raise integration job timeout to 40m
- Apply pre-commit
- Apply changelog hook
- Apply pre-commit (fmt, changelog)
- Drop debug watchdog, keep SIGTERM lock-release handler
- Revert uv.lock format churn from local uv runs

### Release

- 0.28.0-beta.1

## [0.27.1] - 2026-06-25

### 🐛 Bug Fixes

- Remove falco profile from test parametrization

### ⚡ Performance

- Simplify installer
- Improve ssh connection handling

## [0.27.0] - 2026-06-13

### ⚙️ Miscellaneous Tasks

- Release v0.27.0
- Remove falco preset from init command

## [0.26.1] - 2026-06-09

### 🐛 Bug Fixes

- *(deploy)* Skip reload-or-restart for Type=oneshot services

## [0.26.0] - 2026-06-05

### 🚀 Features

- Hooks system
- Improve reliability

### ⚡ Performance

- Ssh and deploy units cache

## [0.25.2] - 2026-03-31

### 🚀 Features

- Bash function to edit source

## [0.25.1] - 2026-03-21

### 🐛 Bug Fixes

- Restart on env change failing for first deployment

## [0.25.0] - 2026-03-21

### 🚀 Features

- Added restart-on-env-change deploy flag

## [0.24.0] - 2026-03-21

### 🚀 Features

- Add env secrets adapter and refactor adapter config

### ⚙️ Miscellaneous Tasks

- Add fujin-secrets-env to publish workflow

## [0.23.0] - 2026-03-21

### 🚀 Features

- Stream .env directly to server instead of bundling
- Add --bundle-dir option to preserve deployment bundle

## [0.22.2] - 2026-03-21

### 🐛 Bug Fixes

- Handle pre-existing group when creating app user

## [0.22.1] - 2026-03-21

### 🐛 Bug Fixes

- Use native ssh auth first when needed

## [0.22.0] - 2026-03-20

### 🚀 Features

- Ssh keys management
- Try system ssh interactive auth if using agent fails

### 🐛 Bug Fixes

- Falco templates bad config

## [0.21.4] - 2026-02-14

### 🚀 Features

- Add caddy to www-data group for convenience
- Improve falco templates

### 🚜 Refactor

- Simplify  command with positional kind argument
- Removing caddy group add

## [0.21.3] - 2026-02-12

### 🐛 Bug Fixes

- Rsync upload was triggering on >30k instead of 30MB

## [0.21.2] - 2026-02-08

### 🚀 Features

- Use verbose parameter during rollback

### 🐛 Bug Fixes

- Requirements hash debug logging

## [0.21.1] - 2026-02-08

### 🚀 Features

- Add --strict flag to rollback and combine version queries into single SSH call
- Log requirements hash in verbose mode

### 🐛 Bug Fixes

- Fail deploy with rollback
- Use is-failed instead of is-active for post-deploy service checks

## [0.21.0] - 2026-02-06

### 🚀 Features

- Ignore service file starting with _
- Better logging infrastructure
- *(deploy)* Add --no-rollback flag to disable automatic rollback
- *(deploy)* Add --full-restart flag for forced service restarts
- *(app)* Allow multiple service names for start/stop/restart/logs/status
- App command can now receive multiple names
- Added short name for verbose option

### 🐛 Bug Fixes

- *(deploy)* Always remove failed bundle even on Ctrl+C during rollback
- Improve SCP upload error message with actionable hints

### ⚡ Performance

- Improve installation speed

## [0.20.9] - 2026-02-03

### 🚀 Features

- *(deploy)* Add service unit names to template context
- *(deploy)* Add service unit names to template context
- *(app)* Add --force flag to restart command

## [0.20.7] - 2026-02-03

### 🚀 Features

- App command run reload-or-restart

## [0.20.6] - 2026-02-02

### 🚀 Features

- Improve installer to work with services supporting reload

## [0.20.5] - 2026-02-01

### 🐛 Bug Fixes

- Fallback from rsync to scp even in case of upoad error

## [0.20.4] - 2026-02-01

### 🐛 Bug Fixes

- Fallback on put when rsync unavailable

## [0.20.3] - 2026-02-01

### 🐛 Bug Fixes

- Previous bundle corruption due to hardlink

## [0.20.2] - 2026-02-01

### 🚀 Features

- Improve upload speed for larger file using rsync

### 🐛 Bug Fixes

- Reload caddy on timenout to avoid cli hanging

### Deps

- Upgrade dependencies

## [0.20.1] - 2026-01-31

### 🚀 Features

- Delete broken bundle after rollback

## [0.20.0] - 2026-01-31

### 🚀 Features

- Improve installer debug output
- Improve rollback prompt
- Append git hash to deployed version
- Auto rollback on app restart failure
- Added git based versionning as the default

### 🚜 Refactor

- Rely more on python tools in _installer
- Rename installer script

## [0.19.5] - 2026-01-25

### 🚀 Features

- Installer helpers act on all instances of replicas

## [0.19.4] - 2026-01-24

### 🚀 Features

- Added back showenv command
- Added app helpers function in .appenv
- Improve installer script to use uv full path

## [0.19.3] - 2026-01-22

### 🚀 Features

- Improve falco templates
- Added server upgrade command

### 📚 Documentation

- Update with server upgrade

## [0.19.2] - 2026-01-22

### 🐛 Bug Fixes

- Pass host correctly to all commands

## [0.19.1] - 2026-01-21

### 🐛 Bug Fixes

- Server exec

## [0.19.0] - 2026-01-20

### 🚀 Features

- Scale now run apply to the server
- Add caddy to user group during deployment

### 🚜 Refactor

- Rename fj alt cli to fa (fujin app)
- Split back exec to app exec and server exec

## [0.18.0] - 2026-01-18

### 🚀 Features

- Add fj entry point as shortcut to fujin app
- Show warning on unresolved variables and remove useless cmds
- Fetch logs on services failing to start

### 🚜 Refactor

- Rename info command to status
- Remove bundle upload retry
- Unify systemd units discovery
- Rewrite to use systemd units and Caddyfile directly

### 🧪 Testing

- Fix integration tests

## [0.17.2] - 2026-01-11

### 🐛 Bug Fixes

- Broken generated config with / instead /*

## [0.17.1] - 2026-01-10

### 🐛 Bug Fixes

- Creating backup without --backup option

## [0.17.0] - 2026-01-09

### 🚀 Features

- Added migrate command
- Rewrite config for better webserver flexibility

## [0.16.0] - 2025-12-28

### 🚀 Features

- Rework timer config with more options
- Added operation logging and deployment history
- Added multi server support
- Added show command in favor or printenv
- Improved error messages
- Added ssh-setup helper
- Logs filtering options
- Migrate to zipapp

### 🐛 Bug Fixes

- Failed auth when key not in agent

### 🚜 Refactor

- Move third party plugins into separate packages
- Move templates eject into it own command
- Move custom context from process to host
- Merge app exec and server exec into exec command
- Consistent styling and help messages improvements

### 📚 Documentation

- Update documentation de reflect latest changes

### 🎨 Styling

- Deployment summary

### 🧪 Testing

- Rewrote from scratch

## [0.14.1] - 2025-12-08

### 🚀 Features

- Added special case to print caddy config

## [0.13.2] - 2025-11-29

### 🐛 Bug Fixes

- Hanging interactive shell on 3.14

## [0.13.1] - 2025-11-28

### 🐛 Bug Fixes

- Broken cli because of missing gevent

## [0.13.0] - 2025-11-27

### 🚀 Features

- [**breaking**] Refactor to ejectable defaults, enhanced config, and new docs

## [0.12.2] - 2025-11-16

### 🐛 Bug Fixes

- Dummy proxy

### 🚜 Refactor

- Use custom caddy server name
- Less files

## [0.12.1] - 2025-03-12

### 🚀 Features

- Add process name to systemd service
- Add fujin version info
- Set system as the default secrets adapter
- Add system secret reader

### 🐛 Bug Fixes

- Force .venv removal on deploy
- Env content parse logic

### 🚜 Refactor

- Rename env_content to env

### 📚 Documentation

- Document integration with ci ci platforms
- Apply a more consistent writing style

### ⚙️ Miscellaneous Tasks

- Specify source package to avoid failing build backend

## [0.10.0] - 2024-11-24

### 🚀 Features

- Add doppler support to secrets

## [0.9.1] - 2024-11-23

### 🚜 Refactor

- Drop configurable proxy manager

### 📚 Documentation

- Add links to template systemd service files

### ⚡ Performance

- Run systemd commands concurrently using gevent

## [0.9.0] - 2024-11-23

### 🚀 Features

- Env content can be define directly in toml

### 🚜 Refactor

- Avoid running secret adapter if no secret placeholder is found

## [0.8.0] - 2024-11-23

### 🚀 Features

- Rewrite hooks (#30)

## [0.7.1] - 2024-11-23

### 🐛 Bug Fixes

- Broken .venv folder can fail deploy

## [0.7.0] - 2024-11-22

### 🚀 Features

- Inject secrets via bitwarden and 1password (#29)
- Add certbot_email configuration for nginx

### 🚜 Refactor

- Move requirements copy to transfer_files

## [0.6.0] - 2024-11-19

<!-- generated by git-cliff -->
