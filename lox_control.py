"""Control Hue lights from Loxone: HTTP endpoint, wanted-state memory and a
rate limited, coalescing send queue towards the Hue bridge (API v2).

Loxone sends e.g. GET /lights/14/50 or GET /groups/3/rgb/100050000.
"""

import asyncio
import time
from xml.sax.saxutils import quoteattr
from dataclasses import dataclass

from aiohttp import web  # pylint: disable=import-error
from aiohue.v2.controllers.events import EventType  # pylint: disable=import-error
from aiohue.v2.models.resource import ResourceTypes  # pylint: disable=import-error
from aiohue.v2.models.zigbee_connectivity import (  # pylint: disable=import-error
    ConnectivityServiceStatus)

from lox_decode import (Capabilities, Target, adapt, decode, merge, minimal_payload,
                        to_payload, zigbee_messages)

# Seconds (after the transition) until the bridge reports the new state of a light
SETTLE_SECONDS = 3

# Min. seconds between two commands to the same light or group (a slider then
# makes ~3 commands per second instead of flooding the Zigbee network)
SAME_LIGHT_GAP = 0.3


def light_caps(light) -> Capabilities:
    """Read the capabilities of an aiohue Light."""
    gamut = None
    if light.color is not None and light.color.gamut is not None:
        points = (light.color.gamut.red, light.color.gamut.green, light.color.gamut.blue)
        gamut = tuple((p.x, p.y) for p in points)
    schema = light.color_temperature.mirek_schema if light.color_temperature else None
    return Capabilities(
        dimming=light.dimming is not None,
        color_temperature=light.color_temperature is not None,
        color=light.color is not None,
        mirek_min=schema.mirek_minimum if schema else 153,
        mirek_max=schema.mirek_maximum if schema else 500,
        min_dim_level=(light.dimming.min_dim_level or 0.0) if light.dimming else 0.0,
        gamut=gamut,
    )


def group_caps(lights) -> Capabilities:
    """Union of the capabilities of all lights of a group."""
    caps = [light_caps(light) for light in lights]
    if not caps:
        return Capabilities()
    ct_caps = [c for c in caps if c.color_temperature] or caps
    return Capabilities(
        dimming=any(c.dimming for c in caps),
        color_temperature=any(c.color_temperature for c in caps),
        color=any(c.color for c in caps),
        mirek_min=min(c.mirek_min for c in ct_caps),
        mirek_max=max(c.mirek_max for c in ct_caps),
    )


def light_state(light) -> Target:
    """Current state of an aiohue Light as Target."""
    mirek = None
    if light.color_temperature is not None and light.color_temperature.mirek_valid:
        mirek = light.color_temperature.mirek
    xy = None
    if light.color is not None:
        xy = (light.color.xy.x, light.color.xy.y)
    brightness = light.dimming.brightness if light.dimming else None
    return Target(on=light.is_on, brightness=brightness, mirek=mirek, xy=xy)


def parse_value(raw: str) -> int:
    """Loxone may send '50' or '50.000'."""
    try:
        return round(float(raw))
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"'{raw}' is not a number") from exc


class RateLimiter:  # pylint: disable=too-few-public-methods
    """Token bucket: `rate` units (commands or Zigbee messages) per second with
    bursts of up to `rate`."""

    def __init__(self, rate: float):
        self.rate = max(rate, 0.01)
        self.capacity = max(1.0, self.rate)
        self.tokens = self.capacity
        self.updated = time.monotonic()

    async def acquire(self, cost: int = 1):
        """Wait until a command costing `cost` units may be sent."""
        needed = min(cost, self.capacity)
        while True:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
            self.updated = now
            if self.tokens >= needed:
                self.tokens -= cost
                return
            await asyncio.sleep((needed - self.tokens) / self.rate)


class SendQueue:
    """Ordered set of resource paths. A path waits only once (coalescing): the
    value sent is always the newest wanted value at the time of sending, so
    e.g. moving a color slider never makes the queue longer than one entry
    per light, older values are simply replaced."""

    def __init__(self):
        self._pending = {}  # path -> (force, queued since)
        self._event = asyncio.Event()

    def __len__(self):
        return len(self._pending)

    def put(self, path: str, force: bool = False):
        """Queue a path (keeps its position if already queued)."""
        old_force, since = self._pending.get(path, (False, time.monotonic()))
        self._pending[path] = (old_force or force, since)
        self._event.set()

    async def get(self, ready_at=lambda path: 0.0) -> tuple[str, bool, float]:
        """Wait for and return the oldest queued (path, force, queued since)
        whose ready_at(path) time (time.monotonic) has come. Paths that are not
        ready yet (light still busy with its last command) keep their place."""
        while True:
            now = time.monotonic()
            wait = None
            for path in self._pending:
                ready = ready_at(path)
                if ready <= now:
                    force, since = self._pending.pop(path)
                    return path, force, since
                wait = ready - now if wait is None else min(wait, ready - now)
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), wait)
            except TimeoutError:
                pass


@dataclass
class Wanted:
    """Last value Loxone wants for a light or group."""

    target: Target
    value: int
    changed: float  # time.monotonic() of the last change


class LoxControl:  # pylint: disable=too-many-instance-attributes
    """Receives commands from Loxone and keeps the Hue lights in sync."""

    def __init__(self, transition_ms=1000, light_rate=10.0, group_rate=1.0,
                 resync_interval=60):
        self.transition_ms = transition_ms
        self.resync_interval = resync_interval
        self.bridge = None
        self.wanted: dict[str, Wanted] = {}  # "/lights/14" -> Wanted
        self.queues = {"lights": SendQueue(), "groups": SendQueue()}
        self.limiters = {"lights": RateLimiter(light_rate), "groups": RateLimiter(group_rate)}
        self._tasks = []
        self._unsubscribe = None
        # light id -> (state the light was sent to, time): the bridge reports
        # the new state only after a short delay, until then this one counts
        self._assumed: dict[str, tuple[Target, float]] = {}
        # path -> time.monotonic() when its last command (transition) is done
        self._busy_until: dict[str, float] = {}
        # UDP settings of hue2lox, used for the sensor template
        self.udp_prefix = "hue_event"
        self.udp_port = 1234

    # ---------------------------------------------------------------- HTTP --
    async def start_http(self, port: int):
        """Start the HTTP server (runs independently of the bridge connection)."""
        app = web.Application()
        app.router.add_get(r"/{kind:lights|groups}/{id:\d+}/{value}", self.handle)
        app.router.add_get(r"/{kind:lights|groups}/{id:\d+}/{type}/{value}", self.handle)
        app.router.add_get("/loxone-lights.xml", self.handle_template)
        app.router.add_get("/loxone-template.xml", self.handle_template)  # old name
        app.router.add_get("/loxone-sensors.xml", self.handle_sensor_template)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, port=port).start()
        except OSError as exc:
            raise SystemExit(f"ERROR: cannot use HTTP port {port} ({exc.strerror}). "
                             "Another program uses it, set HTTP_PORT to a free port.") from exc
        print(f"HTTP: listening on port {port}, Loxone Config templates: "
              f"http://<host>:{port}/loxone-lights.xml and /loxone-sensors.xml")

    async def handle(self, request):
        """Answer at once, sending happens in the background."""
        info = request.match_info
        path = f"/{info['kind']}/{info['id']}"
        try:
            value = parse_value(info["value"])
            target = decode(value, info.get("type"))
        except ValueError as exc:
            print(f"WARN: {request.path}: {exc}")
            return web.Response(status=400, text=f"{exc}\n")
        if self.bridge is not None and self.resolve(path) is None:
            print(f"WARN: {request.path}: unknown light/group {path}")
            return web.Response(status=404, text=f"unknown {path}\n")

        old = self.wanted.get(path)
        if old is None or old.target != target:
            self.wanted[path] = Wanted(target, value, time.monotonic())
            print(f"CMD: {path} = {value}")
        self.queues[info["kind"]].put(path)
        return web.Response(text="OK\n")

    async def handle_template(self, request):
        """Loxone Config template (virtual output) with all lights and groups."""
        if self.bridge is None:
            return web.Response(status=503, text="not connected to the Hue bridge\n")
        xml = build_template(f"http://{request.host}", describe_resources(self.bridge))
        return web.Response(
            text=xml, content_type="application/xml",
            headers={"Content-Disposition": 'attachment; filename="VO_Hue2Lox.xml"'})

    async def handle_sensor_template(self, _request):
        """Loxone Config template (virtual UDP input) with all sensor values."""
        if self.bridge is None:
            return web.Response(status=503, text="not connected to the Hue bridge\n")
        xml = build_sensor_template(self.udp_prefix, self.udp_port,
                                    describe_sensors(self.bridge))
        return web.Response(
            text=xml, content_type="application/xml",
            headers={"Content-Disposition": 'attachment; filename="VIU_Hue2Lox.xml"'})

    # ------------------------------------------------------ bridge binding --
    def attach(self, bridge):
        """Start working with a (re)connected bridge and re-apply all wanted values."""
        self.bridge = bridge
        self._unsubscribe = bridge.sensors.zigbee_connectivity.subscribe(
            self._on_connectivity, event_filter=EventType.RESOURCE_UPDATED)
        self._tasks = [asyncio.create_task(self._worker(kind)) for kind in self.queues]
        if self.resync_interval > 0:
            self._tasks.append(asyncio.create_task(self._resync_loop()))
        self.queue_all()

    def detach(self):
        """Stop working with the bridge (connection lost)."""
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        self.bridge = None

    def queue_all(self):
        """Queue every wanted value, the worker skips lights already in that state."""
        for path in self.wanted:
            self.queues[path.split("/")[1]].put(path)

    async def _resync_loop(self):
        while True:
            await asyncio.sleep(self.resync_interval)
            self.queue_all()

    def _on_connectivity(self, _event_type, item):
        """A light came back (power restored): send its wanted value right away."""
        if item.status != ConnectivityServiceStatus.CONNECTED:
            return
        for light in self.bridge.lights:
            if light.owner.rid == item.owner.rid and light.id_v1:
                if self._owner_of(light):
                    print(f"SYNC: {light.id_v1} is reachable again")
                    self.queues["lights"].put(light.id_v1, force=True)

    # ------------------------------------------------------------ resolving --
    def resolve(self, path: str):
        """'/lights/14' -> ('light', id), '/groups/3' -> ('grouped_light', id)"""
        if path.startswith("/lights/"):
            light = self.bridge.lights.get_by_v1_id(path)
            return ("light", light.id) if light else None
        groups = self.bridge.groups
        grouped = groups.grouped_light.get_by_v1_id(path)
        if grouped is None:
            for controller in (groups.room, groups.zone):
                zone = controller.get_by_v1_id(path)
                if zone is not None and zone.grouped_light:
                    grouped = groups.grouped_light.get(zone.grouped_light)
                    break
        return ("grouped_light", grouped.id) if grouped else None

    def group_lights(self, grouped_id: str) -> list:
        """Lights of a grouped_light (all lights for group 0 / bridge home)."""
        grouped = self.bridge.groups.grouped_light.get(grouped_id)
        if grouped is not None and grouped.owner.rtype == ResourceTypes.BRIDGE_HOME:
            return list(self.bridge.lights)
        return self.bridge.groups.grouped_light.get_lights(grouped_id)

    def _owner_of(self, light) -> str | None:
        """Path whose wanted value applies to the light: the light itself or one
        of its groups, whichever was changed last."""
        best, best_time = None, -1.0
        if light.id_v1 in self.wanted:
            best, best_time = light.id_v1, self.wanted[light.id_v1].changed
        for path, wanted in self.wanted.items():
            if not path.startswith("/groups/") or wanted.changed <= best_time:
                continue
            resolved = self.resolve(path)
            if resolved and any(m.id == light.id for m in self.group_lights(resolved[1])):
                best, best_time = path, wanted.changed
        return best

    # -------------------------------------------------------------- sending --
    async def _worker(self, kind: str):
        queue, limiter = self.queues[kind], self.limiters[kind]
        while True:
            path, force, since = await queue.get(self._ready_at)
            try:
                await self._process(path, force, since, limiter)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                print(f"ERROR: sending {path} failed: {exc!r}")

    def _ready_at(self, path: str) -> float:
        """A light or group gets its next command SAME_LIGHT_GAP after the last
        one at the earliest (the newest value is sent then)."""
        return self._busy_until.get(path, 0.0)

    def _state_of(self, light) -> tuple[Target, bool]:
        """(state to compare with, exact): what was sent last while the bridge
        may still report the old state, else the state reported by the bridge."""
        assumed = self._assumed.get(light.id)
        limit = time.monotonic() - self.transition_ms / 1000 - SETTLE_SECONDS
        if assumed and assumed[1] > limit:
            return assumed[0], True
        return light_state(light), False

    def _skip(self, path: str, reason: str):
        """Log why a command that just came from Loxone is not sent."""
        wanted = self.wanted.get(path)
        if wanted and time.monotonic() - wanted.changed < 10:
            print(f"SKIP: {path}: {reason}")

    def _plan(self, path: str, force: bool):
        """Return (resource type, id, payload, {light: state after sending}) or
        None if nothing has to be sent. The payload only contains what differs
        from the current state (every attribute is a Zigbee message)."""
        resolved = self.resolve(path)
        if resolved is None:
            print(f"WARN: unknown light/group {path}")
            return None
        rtype, rid = resolved
        if rtype == "light":
            return self._plan_light(path, rid, force)
        return self._plan_group(path, rid, force)

    def _plan_light(self, path: str, rid: str, force: bool):
        """_plan for a single light."""
        light = self.bridge.lights.get(rid)
        owner = self._owner_of(light)
        if owner is None or (owner != path and not force):
            # a newer group command is responsible for this light
            self._skip(path, f"{owner} was changed later and controls it")
            return None
        target = adapt(self.wanted[owner].target, light_caps(light))
        state, exact = self._state_of(light)
        payload = minimal_payload(target, state, self.transition_ms, force, exact)
        if payload is None:
            self._skip(path, "light already is in that state")
            return None
        return "light", rid, payload, {light.id: merge(target, state)}

    def _plan_group(self, path: str, rid: str, force: bool):
        """_plan for a group: send what at least one of its lights needs."""
        members = self.group_lights(rid)
        target = adapt(self.wanted[path].target, group_caps(members))
        keys, after = set(), {}
        for member in members:
            if self._owner_of(member) != path:
                continue
            member_target = adapt(target, light_caps(member), convert=False)
            state, exact = self._state_of(member)
            keys |= set(minimal_payload(member_target, state, 0, force, exact) or ())
            after[member.id] = merge(member_target, state)
        if not keys:
            self._skip(path, "lights already are in that state")
            return None
        payload = {key: value for key, value in to_payload(target, self.transition_ms).items()
                   if key in keys or key == "dynamics"}
        return "grouped_light", rid, payload, after

    async def _process(self, path: str, force: bool, since: float, limiter: RateLimiter):
        if self.bridge is None:
            return  # attach() queues everything again after reconnecting
        if path.startswith("/groups/") and path not in self.wanted:
            return
        plan = self._plan(path, force)
        if plan is None:
            return
        # Lights: the limit counts Zigbee messages, groups: commands
        cost = zigbee_messages(plan[2]) if plan[0] == "light" else 1
        await limiter.acquire(cost)
        # Plan again: Loxone may have sent a newer value while waiting
        plan = self._plan(path, force) if self.bridge is not None else None
        if plan is None:
            return
        rtype, rid, payload, after = plan
        await self.bridge.request("put", f"clip/v2/resource/{rtype}/{rid}", json=payload)
        now = time.monotonic()
        print(f"SEND: {path} {payload}  ({zigbee_messages(payload)} Zigbee msg, "
              f"{now - since:.1f}s in queue)")
        self._remember(path, after, now)

    def _remember(self, path: str, after: dict, now: float):
        """Note the sent states and until when the lights are busy."""
        done = now + SAME_LIGHT_GAP
        self._busy_until[path] = done
        for light_id, state in after.items():
            self._assumed[light_id] = (state, now)
            light = self.bridge.lights.get(light_id)
            if light is not None and light.id_v1 and light.id_v1 != path:
                self._busy_until[light.id_v1] = max(done, self._busy_until.get(light.id_v1, 0))


def describe_resources(bridge) -> dict[str, tuple[str, str]]:
    """v1 path -> (name, capabilities) of all lights and groups."""
    result = {}
    for light in bridge.lights:
        if light.id_v1:
            result[light.id_v1] = (light.metadata.name, light_caps(light).describe())
    controller = bridge.groups.grouped_light
    for grouped in controller:
        if not grouped.id_v1:
            continue
        if grouped.owner.rtype == ResourceTypes.BRIDGE_HOME:
            name, lights = "All lights", list(bridge.lights)
        else:
            zone = controller.get_zone(grouped.id)
            name = zone.metadata.name if zone else grouped.id_v1
            lights = controller.get_lights(grouped.id)
        result[grouped.id_v1] = (name, group_caps(lights).describe())
    return result


def sort_key(path: str):
    """'/groups/2' < '/groups/10' < '/lights/1'"""
    kind, _, number = path.strip("/").partition("/")
    return (kind, int(number) if number.isdigit() else 0)


def build_template(address: str, resources: dict[str, tuple[str, str]]) -> str:
    """XML template for Loxone Config (Virtual Output with one command per
    light/group). Lights that can do color or color temperature get the
    typed form /rgb/<v> (accepts RGB and Lumitech values), others /<v>."""
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             f'<VirtualOut Title="Hue2Lox" Comment="Hue lights via hue2lox" '
             f'Address={quoteattr(address)} CmdInit="" CloseAfterSend="true" CmdSep="">',
             '\t<Info templateType="3" minVersion="16011106"/>']
    for path in sorted(resources, key=sort_key):
        name, caps = resources[path]
        color = "rgb" in caps or "tunable" in caps
        title = f"{name} ({path.strip('/')})" if path.startswith("/lights/") else \
            f"Gruppe {name} ({path.strip('/')})"
        cmd_on = f"{path}/rgb/<v>" if color else f"{path}/<v>"
        lines.append(
            f'\t<VirtualOutCmd Title={quoteattr(title)} Comment={quoteattr(caps)} '
            f'CmdOnMethod="GET" CmdOn={quoteattr(cmd_on)} CmdOnHTTP="" CmdOnPost="" '
            f'CmdOffMethod="GET" CmdOff={quoteattr(path + "/0")} CmdOffHTTP="" CmdOffPost="" '
            f'Analog="true" Repeat="60" RepeatRate="0"/>')
    lines.append("</VirtualOut>")
    return "\n".join(lines) + "\n"


def describe_sensors(bridge) -> list[tuple[str, str, bool, str, tuple[int, int]]]:
    """(address after the prefix, title, analog, unit, (min, max)) of every
    sensor value hue2lox sends via UDP, sorted by title (= by device).
    Buttons are analog with range 0-1: in Loxone set "Validierung" with a
    timeout of 0.1 s and default value 0, a press then is a short pulse."""
    sensors = bridge.sensors

    def name(item):
        device = sensors.get_device(item.id)
        return device.metadata.name if device else item.id

    entries = [(f"{item.id_v1}/{item.metadata.control_id}/",
                f"{name(item)} Taste {item.metadata.control_id}", True, "<v>", (0, 1))
               for item in sensors.button if item.id_v1]
    for controller, suffix, label, analog, unit, value_range in (
            (sensors.motion, "/", "Bewegung", False, "<v>", (0, 1)),
            (sensors.light_level, "/", "Helligkeit", True, "<v> lx", (0, 200000)),
            (sensors.temperature, "/", "Temperatur", True, "<v.1> °C", (-50, 100)),
            (sensors.device_power, "/battery/", "Batterie", True, "<v> %", (0, 100))):
        entries += [(f"{item.id_v1}{suffix}", f"{name(item)} {label}", analog, unit, value_range)
                    for item in controller if item.id_v1]
    return sorted(entries, key=lambda entry: entry[1].lower())


def build_sensor_template(prefix: str, port: int, entries) -> str:
    """XML template for Loxone Config (Virtual UDP Input with one command per
    sensor value). Motion is digital, the rest analog (see describe_sensors)."""
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             f'<VirtualInUdp Title="Hue2Lox Sensoren" Comment="Hue sensors via hue2lox" '
             f'Address="" Port="{int(port)}">',
             '\t<Info templateType="1" minVersion="16011106"/>']
    for address, title, analog, unit, (min_val, max_val) in entries:
        check = f"{prefix}{address}\\v"
        lines.append(
            f'\t<VirtualInUdpCmd Title={quoteattr(title)} Comment={quoteattr(address)} '
            f'Address="" Check={quoteattr(check)} Signed="true" '
            f'Analog="{str(analog).lower()}" SourceValLow="0" DestValLow="0" '
            f'SourceValHigh="100" DestValHigh="100" DefVal="0" MinVal="{min_val}" '
            f'MaxVal="{max_val}" Unit={quoteattr(unit)} HintText=""/>')
    lines.append("</VirtualInUdp>")
    return "\n".join(lines) + "\n"
