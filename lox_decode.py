"""Decode Loxone light values into Hue target states (no I/O, fully testable).

The value formats are the ones used by the Loxone "Lichtsteuerung" outputs and
match the former PicoC script (loxone-hue-picoc/hue_script.c):

    0                   off
    1 ... 100           dim (brightness in %)
    BBBGGGRRR           RGB, every channel 0-100 (e.g. 100050000 = blue 100, green 50)
    >= 200000000        tunable white (Lumitech): 2BBBKKKK, brightness 0-100 + Kelvin
"""

from dataclasses import dataclass, replace
import math

TUNABLE_OFFSET = 200_000_000
KELVIN_MIN = 1000
KELVIN_MAX = 10000

# Tolerances used to decide if a light already is in the wanted state
BRIGHTNESS_TOLERANCE = 2.0  # percent
MIREK_TOLERANCE = 5
XY_TOLERANCE = 0.01

VALUE_TYPES = ("rgb", "tunable", "dim", "onoff")


@dataclass(frozen=True)
class Target:
    """Wanted (or current) state of a light or group. None = leave unchanged."""

    on: bool
    brightness: float | None = None  # 0-100 %
    mirek: int | None = None
    xy: tuple[float, float] | None = None


@dataclass(frozen=True)
class Capabilities:
    """What a light (or the union of a group's lights) can do."""

    dimming: bool = True
    color_temperature: bool = True
    color: bool = True
    mirek_min: int = 153
    mirek_max: int = 500
    min_dim_level: float = 0.0
    gamut: tuple[tuple[float, float], ...] | None = None  # red, green, blue points

    def describe(self) -> str:
        """Short human readable description, e.g. for the startup list."""
        if self.color and self.color_temperature:
            return "rgb+tunable"
        if self.color:
            return "rgb"
        if self.color_temperature:
            return "tunable"
        if self.dimming:
            return "dim"
        return "onoff"


OFF = Target(on=False)


def decode(value: int, value_type: str | None = None) -> Target:
    """Turn a Loxone value into a Target. Raises ValueError for invalid input.

    Without value_type, 1-100 is treated as dimming (not as pure red), > 100 as
    RGB and >= 200000000 as tunable white. With value_type, the type wins.
    """
    if value_type is not None and value_type not in VALUE_TYPES:
        raise ValueError(f"unknown type '{value_type}'")
    if value < 0:
        raise ValueError(f"negative value {value}")
    if value == 0:
        return OFF

    if value_type == "onoff":
        return Target(on=True)
    if value_type is None:
        if value >= TUNABLE_OFFSET:
            value_type = "tunable"
        elif value > 100:
            value_type = "rgb"
        else:
            value_type = "dim"

    if value_type == "dim":
        if value > 100:
            raise ValueError(f"dim value {value} is not within 0-100")
        return Target(on=True, brightness=float(value))
    if value_type == "tunable" or value >= TUNABLE_OFFSET:
        # An "rgb" output may also send tunable values (like the PicoC script)
        if value < TUNABLE_OFFSET:
            raise ValueError(f"tunable value {value} is below {TUNABLE_OFFSET}")
        return decode_tunable(value)
    return decode_rgb(value)


def decode_tunable(value: int) -> Target:
    """Decode a Lumitech value: 200000000 + brightness * 10000 + kelvin."""
    brightness, kelvin = divmod(value - TUNABLE_OFFSET, 10000)
    if brightness > 100:
        raise ValueError(f"tunable brightness {brightness} is not within 0-100")
    if brightness == 0:
        return OFF
    if not KELVIN_MIN <= kelvin <= KELVIN_MAX:
        raise ValueError(f"tunable color temperature {kelvin} K is out of range")
    return Target(on=True, brightness=float(brightness), mirek=round(1_000_000 / kelvin))


def decode_rgb(value: int) -> Target:
    """Decode BBBGGGRRR (each 0-100) into xy color + brightness."""
    blue, rest = divmod(value, 1_000_000)
    green, red = divmod(rest, 1000)
    if max(red, green, blue) > 100:
        raise ValueError(f"rgb value {value}: every channel must be within 0-100")
    if max(red, green, blue) == 0:
        return OFF
    return Target(on=True, brightness=float(max(red, green, blue)),
                  xy=rgb_to_xy(red, green, blue))


def _gamma(channel: float) -> float:
    """sRGB gamma correction of one channel (0-1)."""
    if channel > 0.04045:
        return ((channel + 0.055) / 1.055) ** 2.4
    return channel / 12.92


def rgb_to_xy(red: float, green: float, blue: float) -> tuple[float, float]:
    """RGB (0-100 each) to CIE xy, same formula as SetColorXYB (wide gamut D65)."""
    red, green, blue = (_gamma(c / 100) for c in (red, green, blue))
    x_val = red * 0.664511 + green * 0.154324 + blue * 0.162028
    y_val = red * 0.283881 + green * 0.668433 + blue * 0.047685
    z_val = red * 0.000088 + green * 0.072310 + blue * 0.986039
    total = x_val + y_val + z_val
    if total == 0:
        return (0.0, 0.0)
    return (round(x_val / total, 4), round(y_val / total, 4))


def xy_to_mirek(x_val: float, y_val: float) -> int:
    """Approximate the correlated color temperature of xy (McCamy) in mirek."""
    denominator = 0.1858 - y_val
    if denominator == 0:
        return 153
    n = (x_val - 0.3320) / denominator
    kelvin = 449 * n ** 3 + 3525 * n ** 2 + 6823.3 * n + 5520.33
    kelvin = min(max(kelvin, KELVIN_MIN), KELVIN_MAX)
    return round(1_000_000 / kelvin)


def mirek_to_xy(mirek: int) -> tuple[float, float]:
    """Point on the Planckian locus (Kim et al. approximation) for a mirek value."""
    kelvin = min(max(1_000_000 / mirek, 1667), 25000)
    if kelvin <= 4000:
        x_val = (-0.2661239e9 / kelvin ** 3 - 0.2343589e6 / kelvin ** 2
                 + 0.8776956e3 / kelvin + 0.179910)
    else:
        x_val = (-3.0258469e9 / kelvin ** 3 + 2.1070379e6 / kelvin ** 2
                 + 0.2226347e3 / kelvin + 0.240390)
    if kelvin <= 2222:
        y_val = -1.1063814 * x_val ** 3 - 1.34811020 * x_val ** 2 + 2.18555832 * x_val - 0.20219683
    elif kelvin <= 4000:
        y_val = -0.9549476 * x_val ** 3 - 1.37418593 * x_val ** 2 + 2.09137015 * x_val - 0.16748867
    else:
        y_val = 3.0817580 * x_val ** 3 - 5.87338670 * x_val ** 2 + 3.75112997 * x_val - 0.37001483
    return (round(x_val, 4), round(y_val, 4))


def _closest_on_segment(point, start, end):
    """Closest point to `point` on the line segment start-end."""
    seg_x, seg_y = end[0] - start[0], end[1] - start[1]
    length = seg_x * seg_x + seg_y * seg_y
    if length == 0:
        return start
    t_val = ((point[0] - start[0]) * seg_x + (point[1] - start[1]) * seg_y) / length
    t_val = min(max(t_val, 0.0), 1.0)
    return (start[0] + t_val * seg_x, start[1] + t_val * seg_y)


def clip_to_gamut(xy: tuple[float, float], gamut) -> tuple[float, float]:
    """Move xy into the color triangle of the light (as the bridge would do)."""
    if not gamut:
        return xy

    def cross(origin, point_a, point_b):
        return ((point_a[0] - origin[0]) * (point_b[1] - origin[1])
                - (point_a[1] - origin[1]) * (point_b[0] - origin[0]))

    red, green, blue = gamut
    signs = (cross(red, green, xy), cross(green, blue, xy), cross(blue, red, xy))
    if all(s >= 0 for s in signs) or all(s <= 0 for s in signs):
        return xy
    candidates = [_closest_on_segment(xy, a, b)
                  for a, b in ((red, green), (green, blue), (blue, red))]
    best = min(candidates, key=lambda c: math.dist(c, xy))
    return (round(best[0], 4), round(best[1], 4))


def adapt(target: Target, caps: Capabilities, convert: bool = True) -> Target:
    """Fit a target to what a light can do.

    convert=True: RGB on a white ambiance light becomes a color temperature,
    a color temperature on a color-only light becomes xy, brightness and color
    are clamped to the light's ranges.
    convert=False: unsupported fields are only dropped (used to check members
    of a group, where the bridge itself distributes the command).
    """
    if not target.on:
        return target
    brightness, mirek, xy = target.brightness, target.mirek, target.xy

    if xy is not None and not caps.color:
        if convert and caps.color_temperature and mirek is None:
            mirek = xy_to_mirek(*xy)
        xy = None
    if mirek is not None and not caps.color_temperature:
        if convert and caps.color and xy is None:
            xy = mirek_to_xy(mirek)
        mirek = None

    if brightness is not None:
        brightness = max(brightness, caps.min_dim_level) if caps.dimming else None
    if mirek is not None:
        mirek = min(max(mirek, caps.mirek_min), caps.mirek_max)
    if xy is not None:
        xy = clip_to_gamut(xy, caps.gamut)
    return replace(target, brightness=brightness, mirek=mirek, xy=xy)


def matches(target: Target, state: Target) -> bool:
    """True if `state` (reported by the bridge) already fulfills `target`."""
    if not target.on:
        return not state.on
    if not state.on:
        return False
    if target.brightness is not None:
        if (state.brightness is None
                or abs(state.brightness - target.brightness) > BRIGHTNESS_TOLERANCE):
            return False
    if target.mirek is not None:
        if state.mirek is None or abs(state.mirek - target.mirek) > MIREK_TOLERANCE:
            return False
    if target.xy is not None:
        if state.xy is None or math.dist(state.xy, target.xy) > XY_TOLERANCE:
            return False
    return True


def to_payload(target: Target, transition_ms: int) -> dict:
    """Build the JSON body for a Hue API v2 PUT on light / grouped_light."""
    payload = {"on": {"on": target.on}}
    if target.on:
        if target.brightness is not None:
            payload["dimming"] = {"brightness": round(target.brightness, 2)}
        if target.xy is not None:
            payload["color"] = {"xy": {"x": target.xy[0], "y": target.xy[1]}}
        elif target.mirek is not None:
            payload["color_temperature"] = {"mirek": target.mirek}
    if transition_ms > 0:
        payload["dynamics"] = {"duration": transition_ms}
    return payload


ZIGBEE_KEYS = ("on", "dimming", "color", "color_temperature")


def minimal_payload(target: Target, state: Target, transition_ms: int,
                    full: bool = False, exact: bool = False) -> dict | None:
    """Like to_payload, but only with the attributes that differ from `state`.

    The bridge sends one Zigbee message per attribute (on, brightness, color),
    so leaving out what already is right makes the Zigbee network faster and
    more reliable. Example: "on" is not needed for a light that already is on.
    Returns None if nothing has to be sent. full=True sends everything.
    exact=True compares without tolerances (state is what was sent last, not
    the rounded state reported by the bridge).
    """
    tolerance = 0.0 if exact else 1.0
    if not target.on:
        if not full and not state.on:
            return None
        payload = {"on": {"on": False}}
    else:
        payload = {}
        if full or not state.on:
            payload["on"] = {"on": True}
        if target.brightness is not None and (
                full or state.brightness is None
                or abs(state.brightness - target.brightness) > BRIGHTNESS_TOLERANCE * tolerance):
            payload["dimming"] = {"brightness": round(target.brightness, 2)}
        if target.xy is not None:
            if (full or state.xy is None
                    or math.dist(state.xy, target.xy) > XY_TOLERANCE * tolerance):
                payload["color"] = {"xy": {"x": target.xy[0], "y": target.xy[1]}}
        elif target.mirek is not None:
            if (full or state.mirek is None
                    or abs(state.mirek - target.mirek) > MIREK_TOLERANCE * tolerance):
                payload["color_temperature"] = {"mirek": target.mirek}
        if not payload:
            return None
    if transition_ms > 0:
        payload["dynamics"] = {"duration": transition_ms}
    return payload


def merge(target: Target, state: Target) -> Target:
    """State of a light after sending `target`: fields left out of the target
    (None) keep their value, e.g. a light switched off keeps its brightness."""
    brightness = state.brightness if target.brightness is None else target.brightness
    mirek, xy = target.mirek, target.xy
    if mirek is None and xy is None:  # color unchanged
        mirek, xy = state.mirek, state.xy
    return Target(on=target.on, brightness=brightness, mirek=mirek, xy=xy)


def zigbee_messages(payload: dict) -> int:
    """Number of Zigbee messages the bridge sends for a payload."""
    return max(1, sum(key in payload for key in ZIGBEE_KEYS))
