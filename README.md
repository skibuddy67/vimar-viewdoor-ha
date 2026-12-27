<p align="center">
  <img src="assets/icon.svg" width="104" alt="Vimar VIEW Door">
</p>

<h1 align="center">Vimar VIEW Door</h1>

<p align="center">Your doorbell, in Home Assistant.</p>

A one-step Home Assistant integration for Vimar VIEW Door / Qualvision QVII
doorbells: live video, gate relays, optional two-way audio and doorbell-ring
automations. The integration signs in with your Vimar account, creates the
local credentials and runs its bridge inside the Home Assistant container —
no separate bridge container or manual auth-code setup.

## Features

- **Live camera** — the doorbell video in Home Assistant, dashboards and the
  companion app.
- **Gate relays** — both physical outputs as buttons.
- **Two-way audio** — the native Home Assistant _Start talking_ control, when
  the bridge and browser support it.
- **Doorbell rings** — start any automation when someone presses the button:
  notifications, lights, TTS, snapshots, routines.

## Compatibility

Status key: ✅ works · ❌ reported not working · ❔ not tested / no report yet.

| Model                      | Tested firmware                | Video stream | Relays / open | Ring automation | Source                                                         |
| -------------------------- | ------------------------------ | ------------ | ------------- | --------------- | -------------------------------------------------------------- |
| Elvox IDS9457W             | `V401R001B002`                 | ✅           | ✅            | ✅              | Maintainer test                                                |
| Vimar K40960 (Elvox 40960) | —                              | ✅           | ❔            | ✅              | [#1](https://github.com/skibuddy67/vimar-viewdoor-ha/issues/1) |
| Vimar K42955 (IDS9457AW)   | `V100.R001.A333.00.G0078.B002` | ✅           | ❌            | ❔              | [#2](https://github.com/skibuddy67/vimar-viewdoor-ha/issues/2) |

`❔` means there is no linked report yet, not that the feature is broken.
Other Qualvision QVII doorbells are untested unless listed here. To add your
model, open an issue with the diagnostics report and the details requested in
[Contributing](CONTRIBUTING.md#reporting-a-problem-or-compatibility-result).

## Get started

1. Install the custom integration from this repository or HACS — see
   [Installation](docs/installation.md).
2. Add **Vimar VIEW Door** and enter your Vimar email, password and the
   doorbell IP. (**Tip**: use nmap to find the IP and reserve it on your router's DHCP settings to persist through restarts) The integration sets up everything automatically.
3. Open the camera, test the relays and optionally enable
   [two-way audio](docs/usage.md#two-way-audio).
4. Set up [doorbell-ring automations](docs/ring.md) if you want Home Assistant
   to react when someone rings.

## Documentation

- [Installation](docs/installation.md) — one-step integration setup
- [Using the integration](docs/usage.md) — camera, relays, audio and updates
- [RTSP bridge](docs/bridge.md) — how the managed bridge works; advanced external setup
- [Doorbell rings](docs/ring.md) — `vimar_door_ring` event and automation examples
- [Troubleshooting](docs/troubleshooting.md) — common problems and diagnostics
- [Contributing](CONTRIBUTING.md) — bug reports, compatibility reports and development
- [Internal docs](docs/internal/README.md) — protocol, architecture and developer notes

## Contributing

Bug reports, compatibility reports and pull requests are welcome. Please read
[Contributing](CONTRIBUTING.md) before opening an issue or a PR — it explains
what to include, how to share diagnostics safely and how to run the tests. For
a new doorbell model, include the model, firmware, which features work and the
integration diagnostics JSON.

This is an independent project, not affiliated with Vimar, Elvox or Qualvision.
