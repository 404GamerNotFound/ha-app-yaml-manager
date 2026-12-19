# HA Maintenance Hub

[Deutsch](README.md) · [English](README.en.md)

HA Maintenance Hub is a community app for Home Assistant OS that combines YAML editing, maintenance and configuration health checks. It is not an official Home Assistant app.

## Installation

1. Open Settings → Apps → Install app → Repositories.
2. Add `https://github.com/404GamerNotFound/ha-app-yaml-manager`.
3. Install HA Maintenance Hub, start it, and select Open Web UI.

[![Add app repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2F404GamerNotFound%2Fha-app-yaml-manager)

The app supports AMD64 and ARM64. It builds locally with the Supervisor. Use a recent Home Assistant OS installation. Access the UI through ingress; no separate public HTTP port is required.

## Features

- Browse, create, edit, validate and organize YAML packages and configuration resources.
- Inspect automation and script references, entities, blueprints, traces and configuration conflicts.
- Review changes before applying them; restore file versions from backups or Git history.
- Analyze recorder database health, statistics and noisy entities; inspect read-only queries.
- Check for plaintext secrets, audit references and manage masked secret values.
- Use optional Git synchronization with a private repository; review changes before pushing.
- Run preflight and maintenance checks and view Home Assistant updates.

## Language

The web interface chooses German or English from the browser's preferred languages. The language selector overrides this for the current browser URL. English is a preview: static navigation and common messages are translated, while some dynamic results and technical messages are still in German. YAML content, entity IDs and user-defined names are never translated.

## Important security notes

This app has writable access to the Home Assistant configuration directory and Home Assistant API access to implement its maintenance features. Only trusted administrators should use it. Make a backup before editing configuration, performing a restore, installing updates or changing Git history. Do not send sensitive YAML or secrets to public repositories.

For comprehensive feature documentation, see the [German guide](yaml_manager/DOCS.md). Report bugs in the [issue tracker](https://github.com/404GamerNotFound/ha-app-yaml-manager/issues).
