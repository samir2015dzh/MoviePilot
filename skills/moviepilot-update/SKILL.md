---
name: moviepilot-update
version: 9
description: Use this skill to check MoviePilot versions, inspect site resource package update state, download a site resource package in the background, confirm its installation, or restart MoviePilot. MoviePilot itself has no in-app program update; upgrade the program by pulling a new image or source release. Prefer the built-in system APIs instead of container commands or manual file replacement.
allowed-tools: moviepilot_api_read moviepilot_api_write moviepilot_api_dangerous
allowed-api-operations: >-
  system.versions system.update.status system.update.check system.update.download
  system.restart system.update.install
---

# MoviePilot Update

Use this skill for MoviePilot restart and site resource package update operations.

Use the tiered `moviepilot_api_*` gateways only. The host selects fixed API routes, authenticates with the caller's MCP identity, and applies administrator and confirmation policy. Never request or pass an API token, URL, HTTP method, shell command, or legacy helper script.

MoviePilot does not update its own program in place. When the user asks to upgrade MoviePilot itself, explain that the program is upgraded by pulling a newer Docker image or source release outside MoviePilot; only site resources can be updated here.

## Operations

### Check versions

```json
{"operation_id":"system.versions","path_params":{},"query":{},"body":{}}
```

This read-only operation lists published MoviePilot releases for reference.

### Restart MoviePilot

```json
{"operation_id":"system.restart","path_params":{},"query":{},"body":{}}
```

Restart requires explicit confirmation and interrupts the current Agent session.

### Site resource update

Check for the latest site resource package and inspect current progress. A manual check may replace an older downloaded package with a newer version; failed checks preserve downloaded packages:

```json
{"operation_id":"system.update.check","path_params":{},"query":{},"body":{}}
{"operation_id":"system.update.status","path_params":{},"query":{},"body":{}}
```

The response holds `auto_update_resource` and an `updates` list whose only item has `type=resources`. When that item reports `can_update=true`, download and verify the package in the background. This does not restart MoviePilot:

```json
{"operation_id":"system.update.download","path_params":{},"query":{},"body":{"target":"resources"}}
```

After the item reports `state=ready` and `can_install=true`, installation requires a separate explicit confirmation:

```json
{"operation_id":"system.update.install","path_params":{},"query":{},"body":{"target":"resources"}}
```

`install` writes one verified install intent and restarts MoviePilot once. Do not call it until the user explicitly confirms the restart. `target` may be omitted; any value other than `resources` is rejected.

## Notes

- All operations require a MoviePilot administrator or a verified notification-channel administrator. The host performs authorization; the model must never invent an administrator flag.
- Only restart and site resource installation interrupt the current agent session. Checking and downloading remain online.
- Scheduled checks preserve downloaded packages; explicit checks refresh an older downloaded package only when a higher version exists. Active downloads and installations remain protected.
- Prefer the API flow above. Only fall back to manual container commands when the API is unavailable.
