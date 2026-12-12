<p align="center">
  <img alt="logo" src="docs/main_banner.webp">
</p>

[![HitCount](https://hits.dwyl.com/marcelschreiner/hue-to-loxone.svg?style=flat)](http://hits.dwyl.com/marcelschreiner/hue-to-loxone)
![Pylint](https://github.com/marcelschreiner/hue-to-loxone/actions/workflows/pylint.yml/badge.svg)

# Philips Hue to Loxone Bridge
This python script allows you to integrate your Philips Hue smart lighting system with your Loxone system, in both directions:
- **Hue → Loxone:** Events in the Hue system (buttons, motion, light level, ...) are forwarded to the Loxone Miniserver as UDP packets.
- **Loxone → Hue:** The Miniserver controls Hue lights and groups with simple HTTP commands (virtual outputs). The script translates them to the Hue API v2.

```mermaid
graph LR
    A[Hue Accessory] --> B[Hue Bridge]
    B -- events --> C[✨Philips Hue to Loxone Bridge✨]
    C -- UDP --> D[Loxone Miniserver]
    D -- HTTP --> C
    C -- light commands --> B
```

> [!NOTE]
> The control part replaces the [PicoC script](https://github.com/marcelschreiner/loxone-hue-picoc). It has no limit on the number of lights (PicoC: 13 inputs per block, max. 8 blocks), uses the Hue API v2 and keeps the lights in sync with Loxone. The value formats are the same, so the Loxone outputs need no changes.

<br/>

## Features
- **Event forwarding:** Button presses, motion, light level, temperature, battery level and (optionally) light and group states are sent to the Miniserver as soon as they happen.
- **Motion polling:** All motion sensors are additionally polled every minute. If an event ever gets lost, the state in Loxone is corrected within a minute.
- **Auto reconnect:** If the Hue bridge is unreachable (e.g. after a reboot or a network outage), the script keeps retrying instead of crashing.
- **Less traffic:** Light and group states can be turned off, so the Miniserver only receives sensor data and button presses.
- **Light control from Loxone:** RGB, tunable white (Lumitech), dimming and on/off for any number of lights and groups (rooms, zones, "All lights").
- **Adapts to the light:** RGB on a white ambiance light becomes the matching color temperature, on a white light only the brightness is used.
- **Bridge friendly:** Commands are rate limited (Hue guideline: ~10 light commands/s, ~1 group command/s) and coalesced (only the newest value per light is sent). Nothing is sent if the light already is in the wanted state, so repeated Loxone commands cause no load.
- **Stays in sync:** The last value Loxone wanted is kept in memory. A light that becomes reachable again (e.g. after a power cut) gets its value right away, and every minute all lights are compared with the wanted values (see `RESYNC_INTERVAL`).
- **Docker ready:** `Dockerfile` and `docker-compose.yml` included, all settings can be given as environment variables.
<br/>

## Supported Event Types
The bridge is designed to parse the following events. (If you are missing an event type, hit me up and we'll see if i can add it 😎)

| Event Type | Description |
| --- | --- |
| `BUTTON` | This event is triggered when a button on a Hue Dimmer Switch, Hue Button or an other similar device is pressed. The button_state is `1` as long as the button is pressed and `0` when released. <br/><br/>Note that for BUTTON events, the `{item_state}` has a format of `{button_number}/{button_state}`. This is because a single hue accessory can have multiple buttons. <br/><br/> Example: `hue_event/sensors/29/1/1`|
| `MOTION` | This event is triggered when motion is detected by a Hue motion sensor. The state is `1` when motion is detected and `0` when no motion is detected. The state of all motion sensors is additionally sent every minute (see `MOTION_POLL_INTERVAL`). <br/><br/> Example: `hue_event/sensors/34/1`|
| `LIGHT_LEVEL` | This event is triggered when the light level measured by a Hue motion sensor changes. The state represents the current light level in Lux. <br/><br/> Example: `hue_event/sensors/35/230` = 230 Lux |
| `TEMPERATURE` | This event is triggered when the temperature changes on a Hue motion sensor. The state represents the current temperature as a float value. <br/><br/> Example: `hue_event/sensors/36/25.36` = 25.36°C|
| `LIGHT` | This event is triggered when the state of a light changes. The state is `1` when the light is on and `0` when the light is off. Only sent if `SENSORS_AND_BUTTONS_ONLY = False`. <br/><br/> Example: `hue_event/lights/4/1`|
| `GROUPED_LIGHT` | This event is triggered when the state of a light group changes. The state is `1` when the group is on and `0` when the group is off. Only sent if `SENSORS_AND_BUTTONS_ONLY = False`. <br/><br/> Example: `hue_event/groups/3/0`|
| `DEVICE_POWER` | This event is triggered when the battery level of a Hue device changes. The state represents the current battery level in %. <br/><br/>The battery has the same v1 id as the motion sensor or switch of the device, so the `{item_state}` has a format of `battery/{battery_level}` (otherwise a battery level would look like motion). <br/><br/> Example: `hue_event/sensors/34/battery/86` = 86 %|

Each event is sent to the Loxone Miniserver as a UDP packet in the format `{EVENT_PREFIX}/{item_type}/{item_id}/{item_state}` (default prefix: `hue_event`). Every Hue item has a unique id. If an item can have multiple different event types, then a unique id for every event type is generated.

To make it easier for you to assign the id to a specific item, the python script prints all names and id's during startup (and refreshes them every hour). Lights and groups also show what they can do (`rgb+tunable`, `rgb`, `tunable`, `dim`, `onoff`):
```
groups/3: Wohnzimmer  [rgb+tunable]
lights/14: Wohnzimmer Decke  [rgb+tunable]
lights/15: Wohnzimmer Stehlampe  [tunable]
sensors/34: Flur Sensor (motion)
```
In the log, events are marked with `EVENT:`, polled values with `POLL:`, new commands from Loxone with `CMD:` and commands sent to the bridge with `SEND:`.
<br/><br/>

## Getting Started with Docker (recommended)
A ready-made image is published at `ghcr.io/marcelschreiner/hue-to-loxone` (for `amd64` and `arm64`, e.g. Synology/QNAP NAS or Raspberry Pi). You don't need to clone or build anything.

1. Generate a Philips Hue API key (see step 3 of [Getting Started without Docker](#getting-started-without-docker), you can skip this if you already have one).

2. Create a folder (e.g. `/volume1/docker/hue2lox` on a Synology NAS) with this `docker-compose.yml` and enter your settings (same names as in the [Configuration](#configuration) section):
   ```yaml
   services:
     hue2lox:
       image: ghcr.io/marcelschreiner/hue-to-loxone:latest
       container_name: hue2lox
       restart: unless-stopped
       network_mode: host   # UDP to the Miniserver + HTTP port for Loxone
       environment:
         HUE_IP: "192.168.1.123"
         HUE_API_KEY: "abcdefghijklmnopqrstuvwxyz"
         LOXONE_IP: "192.168.1.234"
         LOXONE_UDP_PORT: "1234"
         HTTP_PORT: "8080"
   ```

3. Start the container, either in the Synology Container Manager (`Project → Create`, select the folder) or on the command line:
   ```shell
   docker compose up -d
   docker compose logs -f
   ```

The log shows all lights, groups and sensors with their id, followed by `HTTP: listening on port 8080, …`. Test the light control in a browser with `http://<host>:8080/lights/<id>/50` (dims the light to 50 %).

### Updates
New images are only published for releases (tags like `v2.0.0`) and only if pylint and the unit tests passed, plain commits never change the image. `latest` is always the newest release. To stay on a major version use e.g. `:2` instead of `:latest`.

To update, pull the new image and recreate the container:
```shell
docker compose pull && docker compose up -d
```
To do this automatically, e.g. every night, create a scheduled task (Synology: `Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script`, user `root`):
```shell
cd /volume1/docker/hue2lox && docker compose pull && docker compose up -d
```
The container is only restarted if there is a new image.

### Building the image yourself
To run your own changes, clone the repository, replace `image: ...` with `build: .` in `docker-compose.yml` and start it with `docker compose up -d --build`.

## Getting Started without Docker
This guide assumes that you have git and python 3.10 (or newer) installed on your system. If true, continue with these steps:

1. Clone this repository.
   ```shell
   git clone https://github.com/marcelschreiner/hue-to-loxone.git
   ```

2. Install the required dependencies (python libraries) with pip. `pip3` is traditionally used on Raspberry Pis to install libraries for Python 3, other systems may use `pip`.
   ```shell
   pip3 install aiohue
   ```

3. Generate a Philips Hue API key to access your Hue bridge. To do this, configure the IP of your Hue bridge in `get_api_key.py`. Then execute the script, it will guide you through the process.
   ```shell
   python3 get_api_key.py
   ```

4. Modify the configuration variables in the `hue2lox.py` script as described in the [Configuration](#configuration) section.

5. Run the Philips Hue to Loxone bridge using the following command:
   ```shell
   python3 hue2lox.py
   ```

6. OPTIONAL: *(Example for Raspberry Pi)* If you want the python script to automatically start if your system starts, open `rc.local`
   ```shell
   sudo nano /etc/rc.local
   ```
   Then add the path to the `hue2lox.py` script:
   ```
   ...
   python3 /home/pi/hue2lox.py &
   exit 0
   ```

## Configuration
Open the script and modify the following variables to match your setup. Every variable can also be set as environment variable with the same name (e.g. in `docker-compose.yml`), which takes precedence:

| Variable | Default | Description |
| --- | --- | --- |
| `HUE_IP` | | IP address of your Philips Hue bridge. |
| `HUE_API_KEY` | | API key of your Hue bridge (see step 3 above). |
| `LOXONE_IP` | | IP address of your Loxone Miniserver. |
| `LOXONE_UDP_PORT` | | UDP port your Loxone Miniserver is listening on. |
| `EVENT_PREFIX` | `hue_event` | Prefix of the UDP messages. |
| `SENSORS_AND_BUTTONS_ONLY` | `True` | If `True`, only sensor data and button presses are sent. Set to `False` to also send light and group states. |
| `RETRY_DELAY` | `30` | Seconds to wait before reconnecting if the Hue bridge is unreachable. |
| `MOTION_POLL_INTERVAL` | `60` | Seconds between polling all motion sensors. |
| `HTTP_PORT` | `8080` | Port of the HTTP server for commands from Loxone. `0` turns light control off. |
| `TRANSITION_MS` | `1000` | Transition time of light commands in milliseconds (same as `transitiontime 10` of the PicoC script). |
| `ZIGBEE_MSG_MS` | `67` | Estimated airtime of one Zigbee message in ms (67 = 15 messages per second). Every changed attribute of a light command (on, brightness, color) is one message, the next command is sent when the messages before it are through. Raise it (e.g. `100`) if lights miss commands. |
| `GROUP_INTERVAL_MS` | `1000` | Milliseconds between two group commands (Hue guideline: max. ~1 per second). |
| `RESYNC_INTERVAL` | `60` | Seconds between comparing all lights with the values wanted by Loxone and correcting differences (e.g. a light switched in the Hue app or a lost command). `0` turns it off, then changes in the Hue app stay until Loxone sends a new value. |

> [!TIP]
> Leave `SENSORS_AND_BUTTONS_ONLY` on `True` unless you need light states in Loxone. Every brightness or color change of a light triggers an event for the light, each of its groups and "All lights", which can result in a lot of UDP packets.

<br/>

## Configuring a Virtual UDP Input in Loxone Config
To integrate the Philips Hue events with your Loxone Miniserver, you need to configure a virtual UDP input in the Loxone Config. Follow the steps below:

1. Open the Loxone Config and connect to your Miniserver.

2. Navigate to the `Periphery` tree in the structure view.

3. Right-click on the `Virtual Inputs` and select `Add Virtual UDP Input`.

4. In the properties of the newly created Virtual UDP Input, set the `UDP Command` to for example `hue_event/sensors/42/\v`.

> **Fast way for many sensors:** open `http://<host>:8080/loxone-sensors.xml` in a browser on the computer running Loxone Config (needs `HTTP_PORT`, like the [template for the lights](#setting-up-loxone-config) at `/loxone-lights.xml`). It downloads `VIU_Hue2Lox.xml`, a virtual UDP input template with one command for every button, motion, light level, temperature and battery value (UDP port and command recognition already set, motion as digital input, buttons as analog input with range 0-1). Import it in Loxone Config (`Periphery → Virtual Inputs`, then `Import Template`). Please check the settings of one command after the first import. For the buttons, enable `Validation` in Loxone Config with a receive timeout of `0.1` s, `Default value` for timeout and out of range, and default value `0` (select all button commands to set this at once). A press then is a short pulse; without it a lighting controller may switch through several scenes.
<br/><br/>

## Controlling Hue Lights from Loxone
### HTTP commands
The script listens on `HTTP_PORT` (default `8080`) for GET requests:

| Command | Description |
| --- | --- |
| `/lights/{id}/{value}` | Set a light. `{id}` is the id from the startup list (same as in the UDP events). |
| `/groups/{id}/{value}` | Set a room, zone or `0` = all lights. |
| `/lights/{id}/{type}/{value}` | Same with explicit value type `rgb`, `tunable`, `dim` or `onoff` (also for groups). |

The value is the value of the Loxone "Lichtsteuerung" output:

| Value | Meaning |
| --- | --- |
| `0` | Off |
| `1` - `100` | Dim to 1-100 % |
| `BBBGGGRRR` | RGB, every channel 0-100. Example: `100050000` = blue 100 %, green 50 %. Brightness = largest channel. |
| `2BBBKKKK` (≥ `200000000`) | Tunable white (Lumitech): brightness 0-100 and color temperature 2700-6500 K. Example: `200802700` = 80 %, 2700 K. |

> [!IMPORTANT]
> Values 1-100 can mean "dim" or "pure red" (`000000050` = red 50 %). Without a type in the URL they are treated as dimming. For RGB outputs use `/lights/{id}/rgb/<v>`, then the value is always a color (tunable values are accepted there too).

> [!IMPORTANT]
> **Use the output type `Lumitech` for every light with color or color temperature, not `RGB`.** A Lumitech output sends colors as RGB (`BBBGGGRRR`) and white as color temperature in Kelvin (`2BBBKKKK`), the light then shows a real white. An `RGB` output also sends white as an RGB mix, which the light can only show as a tinted white (cold white looks pinkish, warm white orange). Use `/lights/{id}/rgb/<v>` for Lumitech outputs, it accepts both formats (`/tunable/<v>` would reject the colors). For lights that only dim use the dimmer output type and `/lights/{id}/<v>`.

The answer is `200 OK` right away, the commands are sent to the bridge in the background. Invalid values return `400`, unknown ids `404` (and a `WARN:` line in the log).

### Setting up Loxone Config
> [!TIP]
> **Fast way for many lights:** open `http://<host>:8080/loxone-lights.xml` in a browser on the computer running Loxone Config. It downloads `VO_Hue2Lox.xml`, a virtual output template with one command for every light and group of your bridge (address, URLs, GET, analog and repetition already set). Import it in Loxone Config (`Periphery → Virtual Outputs`, then `Import Template` in the ribbon) and connect the commands to your lighting controllers. Lights with color or color temperature get `/rgb/<v>` (for Lumitech outputs, see above), others `/<v>`. If a color light is connected to a **dimmer** output, remove `rgb/` from its command. Please check the settings of one command after the first import.

Manual setup:
1. In the `Periphery` tree, right-click `Virtual Outputs` and select `Add Virtual Output`.
2. Set the `Address` to `http://<host>:8080` (`<host>` = IP of the computer running this script).
3. Add a `Virtual Output Command` for every light or group:
   - `Command for ON`: `/lights/14/<v>` (for Lumitech and RGB outputs `/lights/14/rgb/<v>`)
   - `Command for OFF`: `/lights/14/0`
   - `HTTP method`: `GET`
   - Uncheck `Use as digital output`, so the value `<v>` is sent.
   - Set `Repetition` (e.g. `60` seconds). Loxone only repeats the `Command for ON`, not the value 0. This is fine: the script remembers the last value (also "off") and keeps the light in sync.
4. Connect the virtual output command to the output (`AQ1`, `AQ2`, ...) of your lighting controller. For lights with color or color temperature set the output type to `Lumitech`.

> [!TIP]
> - For scenes with many lights use groups (rooms/zones): one group command switches all lights at once, while single light commands are paced by `ZIGBEE_MSG_MS` per Zigbee message.
> - How commands are sent: only the newest value per light waits in the queue (moving a slider does not fill it up), only what differs from the current state is sent (e.g. no "on" for a light that already is on, only "off" to switch off: 1 Zigbee message instead of up to 3), and the same light gets at most one command every 0.3 s (a new command during a transition is fine, the light fades from where it is). The log shows every command with its number of Zigbee messages and the time it waited: `SEND: /lights/14 {...}  (1 Zigbee msg, 0.4s in queue)`.
> - Set the power-on behavior of the lights in the Hue app to "last state" (`Settings → Lights → Power-on behavior`). After a power cut the light then comes back as before instead of bright white. The script also re-sends the wanted value as soon as the light is reachable again.
> - The wanted values are only kept in memory. After restarting the script they are known again with the next repetition of the Loxone commands, except "off" (Loxone does not repeat 0): those lights are only corrected with the next change in Loxone.
<br/><br/>

## Publishing a Release (maintainer)
1. Merge everything into `main`.
2. Create a tag, e.g. `git tag v2.0.0 && git push origin v2.0.0` (or a release on GitHub).
3. The workflow `Docker image` runs the checks and publishes `2.0.0`, `2.0`, `2` and `latest`.

> [!NOTE]
> The package inherits the public visibility of this repository. If `docker compose pull` ever asks for a login, check the visibility under `Packages → hue-to-loxone → Package settings`.
>
> Every push to a branch other than `main` also publishes a test image tagged with the branch name (e.g. `:feature-bidirectional-control`), never `latest`.
<br/><br/>

## License
Released under the [MIT License](LICENSE.md), this code is yours to command! 🚀 Modify it, tweak it, use it to your heart's content. Let's create something amazing together! 💻🌟
