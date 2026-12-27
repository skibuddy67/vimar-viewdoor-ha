# Contributing

Thanks for helping improve Vimar VIEW Door! Bug reports, compatibility reports
for other doorbell models and pull requests are all welcome.

## Reporting a problem or compatibility result

Open an issue on [GitHub](https://github.com/skibuddy67/vimar-viewdoor-ha/issues)
and include:

- the exact doorbell **model** (for example Vimar K42955 / IDS9457AW);
- the **firmware version** shown in the Vimar app or diagnostics;
- the **integration version** and **Home Assistant version**;
- which features work and which fail: video stream, relays / lock opening,
  ring automation, two-way audio;
- what you expected and what actually happened (include the relay number,
  wiring such as `LOCK–GND`, and whether the official Vimar app still works
  when relevant);
- the **Download diagnostics** JSON from the integration, attached to the issue
  or pasted into it.

How to download diagnostics:

1. Open **Settings → Devices & services → Vimar VIEW Door**.
2. Open the three-dot menu on the integration entry and choose
   **Download diagnostics**.
3. Copy the full JSON contents and attach it to the issue.

For relay or lock-opening problems, reload the integration, press each relay
button once, then download the diagnostics again so the latest
`set.device.opendoor` responses are included. The report is generated even if
the doorbell is offline or setup failed. It never includes the auth code,
passwords, cloud account files, the stream key or the webhook URL, but it does
include local network/device details and raw doorbell responses — review it if
your device name or network details are sensitive.

Never post any of these in a public issue or pull request:

- the doorbell out-auth-code;
- the 32-byte stream key;
- `cloud-account.json`;
- Vimar account passwords or tokens;
- the webhook ID or URL.

See [Troubleshooting](docs/troubleshooting.md) for more diagnostic steps and
the full list of what the report collects.

## Compatibility table

The [compatibility table](README.md#compatibility) in the README lists tested
models and their feature status:

- ✅ works
- ❌ reported not working
- ❔ not tested / no report yet

When a new model is reported or a previously unknown feature is confirmed,
open a pull request updating the table. Add one row per model/firmware
combination with the tested firmware string, the three status columns and a
**Source** link to the issue or report the result came from (or
“Maintainer test” when tested directly). Keep notes brief and link the issue
for full details.

## Development

The integration targets Home Assistant **2026.11** or newer. Python and test
dependencies are listed in `requirements_test.txt`.

```bash
git clone https://github.com/skibuddy67/vimar-viewdoor-ha.git
cd vimar-viewdoor-ha
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements_test.txt
```

Run the integration tests from the repository root:

```bash
python -m pytest --noconftest -p no:homeassistant -p no:socket -q
python -m compileall -q custom_components/vimar_door tests
```

Offline bridge tests live in `bridge_tests/` and are described in
[Internal docs](docs/internal/README.md).

### AI agents

AI coding agents are encouraged to add support for any doorbell model they can
fully test and verify as fully working. Before opening a pull request, an AI
agent must test **everything** affected by the change end to end — setup,
video stream, both relays / lock opening, doorbell-ring automation, two-way
audio when applicable, reload and diagnostics — on the real doorbell and
confirm there are no regressions. Include the exact model, firmware version and
test results in the pull request. Do not open a pull request for hardware
support that has not been fully tested and verified.

### Pull requests

- Keep changes focused and match the existing code style.
- Add or update tests for behaviour changes; all tests should pass offline
  without a real doorbell.
- Update user documentation and translations (`custom_components/vimar_door/strings.json`
  and `translations/`) when you change UI text or behaviour.
- Never commit real credentials, device keys, cloud account files, diagnostics
  JSON from a live installation or tokens.
- Describe the doorbell model, firmware and Home Assistant version you tested
  with in the pull request. If the change affects hardware behaviour, note
  whether it was tested on a physical device or only with fake responses.

By contributing you agree that your contributions are provided under the same
terms as the rest of the repository and that you will follow basic respectful
collaboration — no harassment, spam or disclosure of other people's device
details.
