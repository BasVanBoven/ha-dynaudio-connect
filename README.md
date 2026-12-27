# Dynaudio Connect for Home Assistant

Controls Dynaudio wireless speakers through a [Dynaudio Connect](https://dynaudio.com/home-audio/connect), the box that sends sound to Xeo and Focus XD speakers.

- Set up from the Home Assistant interface, with automatic discovery
- One media player per zone (red, green, blue): power, input, volume and mute
- Follows changes made with the remote control, without polling
- Actions wait until the speakers confirm the change
- Survives dropped connections and rapid commands

> **Alpha.** Tested against a simulated hub and recorded traffic. Testing on real hardware is in progress.

## What you can use it for

- Switch the speakers on and select the right input when the TV or the music starts.
- Set a comfortable volume at a fixed time or when you start a game.
- Switch everything off when you leave the house.
- Control the speakers from a dashboard or with a voice assistant.

It controls the speakers, but does not play media. To play music, use the hub's own DLNA entity or a player connected to one of the inputs.

## Supported devices

| Device | Status |
|---|---|
| Dynaudio Connect with Xeo speakers | Supported |
| Dynaudio Connect with Focus XD speakers | Should work, not tested |
| Other Dynaudio products, such as the older Xeo Hub | Not supported |

## Before you start

- You need Home Assistant 2026.12 or newer.
- The hub accepts **one connection at a time**, and this integration keeps it open. The Dynaudio app will probably not work while Home Assistant is running.
- Upgrading from version 1? First remove the `platform: dynaudio` block from your YAML, delete its folder in `custom_components` and restart Home Assistant.

## Installation

### With the Marketplace (recommended)

The Marketplace is the successor of HACS and is part of Home Assistant. You need to be an administrator, and you need a GitHub account because this repository is not in the catalog.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=BasVanBoven&repository=ha-dynaudio-connect&category=integration)

Use the button, or add the repository yourself:

1. Go to **Settings > Marketplace** and select **Add from link** in the upper-right corner.
2. Enter `BasVanBoven/ha-dynaudio-connect` and select **Add**. Connect GitHub if you are asked to.
3. Open the repository and select **Install**.

Then continue with [Setup](#setup). Restart first if Home Assistant asks you to.

Updates appear under **Settings > Updates** and need a restart. To get alpha and beta versions too, go to **Settings > Devices & services > Marketplace**, open the device of this repository, enable the **Pre-release** entity and switch it on.

### By hand

1. Copy the folder `custom_components/dynaudio` from this repository to the `custom_components` folder of your Home Assistant configuration. The result must be `custom_components/dynaudio/manifest.json`, without any folder in between.
2. Restart Home Assistant.

## Setup

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=dynaudio)

Go to **Settings > Devices & services**. Select the discovered hub, or choose **Add integration > Dynaudio Connect**.

| Setting | Meaning |
|---|---|
| Host | Hostname or IP address of the hub. Change it later with **Reconfigure**. |
| Zones | Each selected zone gets a media player. Zones with active speakers are already selected. |
| Maximum volume | The volume step (1 to 17) that equals 100% in Home Assistant. If you used `max_volume` before, enter the same number so your automations keep the same loudness. |

Change the zones and the maximum volume later with **Configure**.

With a single zone the entity is normally called `media_player.dynaudio`, the same as in the old integration.

## Actions

The media players support these standard actions:

| Action | Waits for confirmation |
|---|---|
| `media_player.turn_on` | Yes |
| `media_player.turn_off` | No |
| `media_player.select_source` | Yes |
| `media_player.volume_set`, `volume_up`, `volume_down` | No |
| `media_player.volume_mute` | Yes |

Waiting normally takes 1 to 2 seconds. If the speakers do not confirm the change after three attempts, about 18 seconds, the action fails with an error. A script then stops, unless the step has `continue_on_error: true`. Waiting only pauses the script or automation itself, not the rest of Home Assistant.

The speakers take 4 to 5 seconds to report a new volume, so volume actions do not wait. They are still checked and repeated in the background. If that fails, a warning is logged.

The other actions also do not wait, and do not fail, if:

- a newer action or the remote control changes the same thing in the meantime;
- you mute or unmute while the zone is off. Nothing is sent, because the speakers unmute when they are turned on;
- you change the input or the volume while the zone is off. The change is remembered for 30 seconds, and applied if the zone is switched on in that time.

### Examples

Use the TV input when the TV starts. No delays or loops needed:

```yaml
triggers:
  - trigger: state
    entity_id: media_player.tv
    to: "on"
actions:
  - action: media_player.turn_on
    target:
      entity_id: media_player.dynaudio
  - action: media_player.select_source
    target:
      entity_id: media_player.dynaudio
    data:
      source: Optical
  - action: media_player.volume_set
    target:
      entity_id: media_player.dynaudio
    data:
      volume_level: 0.5
```

Switch off when nobody is home, and carry on if that fails:

```yaml
triggers:
  - trigger: state
    entity_id: zone.home
    to: "0"
actions:
  - action: media_player.turn_off
    target:
      entity_id: media_player.dynaudio
    continue_on_error: true
```

The inputs are called `Minijack`, `Line`, `Optical`, `Coax`, `USB`, `Bluetooth` and `Stream`.

## How it works

The hub does not acknowledge commands. The speakers only report their state every few seconds. For each zone, the integration therefore remembers the *requested* value of each attribute until the speakers report it:

- A newer request replaces an older one. Dragging the volume slider sends a few commands, not dozens.
- Home Assistant shows the requested value immediately.
- An unconfirmed command is repeated, at most three times. After that the action fails, or a warning is logged, and the real value is shown again.
- If the connection is lost, commands that cannot be sent within 10 seconds are dropped.
- Changes made with the remote control overrule pending requests.
- The hub loses messages that arrive together, so there is always a short pause between them.
- The hub can only toggle mute. The command is therefore sent only when the speakers are known to be in the wrong state.

Speakers stop reporting when they are off, but they also miss a few reports now and then while they are on. The hub reports a speaker as off in both cases. A zone is therefore only shown as off after 18 to 24 seconds of silence. Switching off from Home Assistant or with the remote control shows immediately. An interruption of the connection is hidden for 30 seconds, then the entities become unavailable.

All these durations are in `Timing`, in [`zone.py`](custom_components/dynaudio/connect/zone.py).

## Known limitations

- The hub reports Minijack as Line.
- The hub can change the input when a zone is turned off. Select the input after turning on.
- A zone without power and a zone that is switched off look the same.
- The input and the volume cannot be changed while a zone is off. A change is applied when the zone is switched on within 30 seconds.

## Troubleshooting

**Failed to connect:** close the Dynaudio app and make sure the old integration is removed.

**An action fails with "The speakers did not confirm the change":** check that the speakers have power and are set to the right zone.

**Anything else:** download the diagnostics from the integration page. They contain the last 200 messages. Attach them to an issue.

## Removal

1. Go to **Settings > Devices & services > Dynaudio Connect**.
2. Open the three-dots menu of the hub and select **Delete**.
3. Uninstall the files:
   - **Marketplace:** go to **Settings > Marketplace**, open the repository, and select **Uninstall** in the three-dots menu.
   - **By hand:** delete the folder `custom_components/dynaudio`.
4. Restart Home Assistant.

The Dynaudio app can connect again as soon as the integration is deleted.

## Development

| File | Purpose |
|---|---|
| `connect/protocol.py` | Converts between bytes and messages |
| `connect/zone.py` | Decides what to send and what to show |
| `connect/client.py` | Connection, reconnecting, sending |
| `media_player.py`, `config_flow.py` | Home Assistant side |

The `connect` package does not depend on Home Assistant. Its tests use a simulated hub and need only `pytest`:

```
pip install pytest
pytest
```

The other tests need Python 3.14 and Home Assistant itself. The second command installs the dependency versions that Home Assistant expects:

```
pip install -r requirements_test.txt
pip install -r requirements_test.txt -c "$(python -c 'import homeassistant as h; print(h.__path__[0])')/package_constraints.txt"
pytest tests/integration
```

To release a version, create a GitHub release with a tag that equals `version` in `manifest.json`, such as `2.0.0a7`. Mark alpha and beta versions as pre-release.

`tools/probe.py` measures how a real hub behaves.

## Credits

Successor of [ha-dynaudio-connect](https://github.com/JvSomeren/ha-dynaudio-connect) by Joost van Someren and Bas van Boven. Based on the [Dynaudio Connect API](https://github.com/BasVanBoven/dynaudio-connect-api) documentation by therealmuffin.

This project is not affiliated with Dynaudio.
