"""Unit tests for the Loxone Config template (run with: python -m unittest -v)"""
# pylint: disable=missing-function-docstring

import asyncio
import time
import unittest
import xml.etree.ElementTree as ET

from lox_control import RateLimiter, SendQueue, build_sensor_template, build_template

RESOURCES = {
    "/lights/14": ("Wohnzimmer Decke", "rgb+tunable"),
    "/lights/2": ("Küche & Essen", "dim"),
    "/lights/24": ("Tannenbaum", "onoff"),
    "/lights/61": ("Bett Rechts", "tunable"),
    "/groups/3": ("Wohnzimmer", "rgb+tunable"),
}


class TestTemplate(unittest.TestCase):
    """Virtual output template for Loxone Config"""

    def setUp(self):
        self.root = ET.fromstring(build_template("http://10.1.5.10:8090", RESOURCES).encode())
        self.cmds = {c.get("CmdOff"): c for c in self.root.iter("VirtualOutCmd")}

    def test_address(self):
        self.assertEqual(self.root.get("Address"), "http://10.1.5.10:8090")

    def test_one_command_per_resource_sorted(self):
        offs = [c.get("CmdOff") for c in self.root.iter("VirtualOutCmd")]
        self.assertEqual(offs, ["/groups/3/0", "/lights/2/0", "/lights/14/0",
                                "/lights/24/0", "/lights/61/0"])

    def test_typed_url_for_color_and_tunable(self):
        self.assertEqual(self.cmds["/lights/14/0"].get("CmdOn"), "/lights/14/rgb/<v>")
        self.assertEqual(self.cmds["/lights/61/0"].get("CmdOn"), "/lights/61/rgb/<v>")
        self.assertEqual(self.cmds["/lights/2/0"].get("CmdOn"), "/lights/2/<v>")
        self.assertEqual(self.cmds["/lights/24/0"].get("CmdOn"), "/lights/24/<v>")

    def test_analog_get_and_names_escaped(self):
        cmd = self.cmds["/lights/2/0"]
        self.assertEqual(cmd.get("Title"), "Küche & Essen (lights/2)")
        self.assertEqual(cmd.get("Analog"), "true")
        self.assertEqual(cmd.get("CmdOnMethod"), "GET")
        self.assertEqual(self.cmds["/groups/3/0"].get("Title"), "Gruppe Wohnzimmer (groups/3)")


SENSORS = [
    ("/sensors/12/1/", "Dimmer Bett Taste 1", True, "<v>", (0, 1)),
    ("/sensors/57/battery/", "Flur Sensor Batterie", True, "<v> %", (0, 100)),
    ("/sensors/57/", "Flur Sensor Bewegung", False, "<v>", (0, 1)),
]


class TestSensorTemplate(unittest.TestCase):
    """Virtual UDP input template for Loxone Config"""

    def setUp(self):
        self.root = ET.fromstring(build_sensor_template("hue_event", 7000, SENSORS).encode())
        self.cmds = list(self.root.iter("VirtualInUdpCmd"))

    def test_port_and_count(self):
        self.assertEqual(self.root.get("Port"), "7000")
        self.assertEqual(len(self.cmds), 3)

    def test_check_with_prefix_and_value(self):
        self.assertEqual([c.get("Check") for c in self.cmds],
                         ["hue_event/sensors/12/1/\\v", "hue_event/sensors/57/battery/\\v",
                          "hue_event/sensors/57/\\v"])

    def test_digital_and_analog(self):
        self.assertEqual([c.get("Analog") for c in self.cmds], ["true", "true", "false"])
        self.assertEqual(self.cmds[1].get("Unit"), "<v> %")

    def test_button_range_for_validation(self):
        self.assertEqual((self.cmds[0].get("MinVal"), self.cmds[0].get("MaxVal"),
                          self.cmds[0].get("DefVal")), ("0", "1", "0"))


class TestSendQueue(unittest.TestCase):
    """Coalescing queue that waits for busy lights"""

    def test_newer_values_replace_older_ones(self):
        async def run():
            queue = SendQueue()
            for path in ("/lights/1", "/lights/2", "/lights/1", "/lights/1"):
                queue.put(path)
            self.assertEqual(len(queue), 2)
            first, second = await queue.get(), await queue.get()
            return first[0], second[0], len(queue)
        self.assertEqual(asyncio.run(run()), ("/lights/1", "/lights/2", 0))

    def test_busy_light_keeps_its_place_but_others_go_first(self):
        async def run():
            queue = SendQueue()
            busy = {"/lights/1": time.monotonic() + 0.2}
            queue.put("/lights/1")
            queue.put("/lights/2")
            start = time.monotonic()
            first = (await queue.get(lambda p: busy.get(p, 0)))[0]
            second = (await queue.get(lambda p: busy.get(p, 0)))[0]
            return first, second, time.monotonic() - start
        first, second, took = asyncio.run(run())
        self.assertEqual((first, second), ("/lights/2", "/lights/1"))
        self.assertGreaterEqual(took, 0.18)


class TestRateLimiter(unittest.TestCase):
    """Token bucket counting Zigbee messages"""

    def test_cost_counts(self):
        async def run():
            limiter = RateLimiter(10)
            start = time.monotonic()
            for _ in range(3):
                await limiter.acquire(3)  # 9 of 10 messages: no wait
            quick = time.monotonic() - start
            await limiter.acquire(3)  # needs 2 more messages = 0.2 s
            return quick, time.monotonic() - start
        quick, total = asyncio.run(run())
        self.assertLess(quick, 0.05)
        self.assertGreaterEqual(total, 0.18)


if __name__ == "__main__":
    unittest.main()
