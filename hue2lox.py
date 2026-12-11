"""A python script to send Philips Hue accessory events
   (Dimmer switch, motion sensor, ...) to a Loxone Miniserver
   and to control Hue lights and groups from the Loxone Miniserver."""

import asyncio
import os
import socket
import traceback
from aiohue import HueBridgeV2  # pylint: disable=import-error

from lox_control import LoxControl, describe_resources, sort_key

# Every setting can also be given as environment variable (e.g. in Docker)

# Insert the ip address and API key of you Philips Hue bridge
HUE_IP = "192.168.1.123"
HUE_API_KEY = "abcdefghijklmnopqrstuvwxyz"

# Insert the ip address and upd port of your Loxone Miniserver
LOXONE_IP = "192.168.1.234"
LOXONE_UDP_PORT = 1234

# Prefix of the UDP messages sent to the Loxone Miniserver
EVENT_PREFIX = "hue_event"

# If True, only sensor data and button presses are sent, no light/group states
SENSORS_AND_BUTTONS_ONLY = True

# Seconds to wait before reconnecting if the bridge is unreachable
RETRY_DELAY = 30

# Seconds between polling all motion sensors (in case an event got lost)
MOTION_POLL_INTERVAL = 60

# Port of the HTTP server receiving light commands from Loxone (0 = disabled)
HTTP_PORT = 8080

# Transition time of light commands in milliseconds
TRANSITION_MS = 1000

# Estimated airtime of one Zigbee message in milliseconds. Every attribute of
# a light command (on, brightness, color) is one message, the next command is
# sent when the messages before it are through. Raise it if lights miss commands.
ZIGBEE_MSG_MS = 67
# Milliseconds between two group commands (Hue guideline: max. ~1 per second)
GROUP_INTERVAL_MS = 1000

# Seconds between comparing all lights with the values wanted by Loxone and
# correcting differences (e.g. changed in the Hue app, lost command). 0 = off
RESYNC_INTERVAL = 60


def _from_env():
    """Override the settings above with environment variables of the same name."""
    for key, default in list(globals().items()):
        if not key.isupper() or key not in os.environ:
            continue
        raw = os.environ[key]
        if isinstance(default, bool):
            value = raw.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(default, (int, float)):
            value = type(default)(raw)
        else:
            value = raw
        globals()[key] = value


_from_env()

# Global variable to store the names of the lights and sensors
# DO NOT CHANGE THIS VARIABLE
names = {}
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


# pylint: disable=unused-argument,too-many-branches
def parse_event(event_type, item):
    """Parse Philips hue events"""
    try:
        item_type = item.type.name
        if SENSORS_AND_BUTTONS_ONLY and item_type in ["LIGHT", "GROUPED_LIGHT"]:
            return

        if item_type == "BUTTON":
            button_event = item.button.value.value
            if button_event in ["initial_press", "repeat"]:
                item_state = f"{item.metadata.control_id}/1"
            elif button_event in ["short_release", "long_release"]:
                item_state = f"{item.metadata.control_id}/0"
            else:
                return
        elif item_type == "MOTION":
            item_state = int(item.motion.motion)
        elif item_type == "LIGHT_LEVEL":
            item_state = max(int(10 ** ((item.light.light_level - 1) / 10000)), 0)
        elif item_type == "TEMPERATURE":
            item_state = item.temperature.temperature
        elif item_type == "GROUPED_LIGHT":
            item_state = int(item.on.on)
        elif item_type == "LIGHT":
            item_state = int(item.is_on)
        elif item_type == "DEVICE_POWER":
            # Own level: the battery shares the v1 id of the motion sensor/switch
            item_state = f"battery/{item.power_state.battery_level}"
        else:
            return

        send_to_loxone(item.id_v1, item_state)
    except Exception:  # pylint: disable=broad-exception-caught
        traceback.print_exc()


def send_to_loxone(item_id, item_state, source="EVENT"):
    """Send a UDP packet to the Loxone Miniserver"""
    event = f"{EVENT_PREFIX}{item_id}/{item_state}"
    print(f"{source}: {event}     # {names.get(item_id, '')}")
    sock.sendto(bytes(event, "utf-8"), (LOXONE_IP, LOXONE_UDP_PORT))


async def poll_motion(bridge):
    """Read the current state of all motion sensors directly from the bridge"""
    for sensor in await bridge.request("get", "clip/v2/resource/motion"):
        if sensor.get("id_v1"):
            send_to_loxone(sensor["id_v1"], int(sensor["motion"]["motion"]), "POLL")


def get_names(bridge):
    """Get and print the names of the lights, groups and sensors (Hue API v2).
    Lights and groups also show what they can do (rgb, tunable, dim, onoff)."""
    found = dict(describe_resources(bridge))
    # Several sensor types can share one v1 id (e.g. motion + battery)
    sensors = {}
    for sensor in bridge.sensors:
        path = getattr(sensor, "id_v1", None)
        if not path or path in found:
            continue
        device = bridge.sensors.get_device(sensor.id)
        name, types = sensors.setdefault(
            path, (device.metadata.name if device else sensor.id, []))
        types.append(sensor.type.value)
    for path, (name, types) in sensors.items():
        found[path] = (f"{name} ({', '.join(sorted(types))})", "")

    names.clear()
    for path in sorted(found, key=sort_key):
        name, caps = found[path]
        names[path] = name
        print(f"{path.lstrip('/')}: {name}" + (f"  [{caps}]" if caps else ""))


def refresh_names(bridge):
    """Run get_names without crashing the script"""
    try:
        get_names(bridge)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"WARN: could not load item names: {exc!r}")


async def main():
    """Main application, reconnects if the bridge is unreachable"""
    control = LoxControl(TRANSITION_MS, 1000 / max(ZIGBEE_MSG_MS, 1),
                         1000 / max(GROUP_INTERVAL_MS, 1), RESYNC_INTERVAL)
    control.udp_prefix, control.udp_port = EVENT_PREFIX, LOXONE_UDP_PORT
    if HTTP_PORT:
        await control.start_http(HTTP_PORT)
    while True:
        # No "async with": it would not close the session if connecting fails
        bridge = HueBridgeV2(HUE_IP, HUE_API_KEY)
        try:
            await bridge.initialize()
            print("Connected to bridge: ", bridge.bridge_id)
            print("Getting item names...")
            refresh_names(bridge)
            print("Subscribing to events...")
            bridge.subscribe(parse_event)
            control.attach(bridge)
            seconds = 0
            while True:
                await asyncio.sleep(MOTION_POLL_INTERVAL)
                await poll_motion(bridge)
                seconds += MOTION_POLL_INTERVAL
                if seconds >= 3600:
                    seconds = 0
                    refresh_names(bridge)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            print(f"ERROR: bridge connection failed ({exc!r}), retrying in {RETRY_DELAY}s")
        finally:
            control.detach()
            await bridge.close()
        await asyncio.sleep(RETRY_DELAY)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
