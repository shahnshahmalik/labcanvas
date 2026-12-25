import os
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from app import system

GB = 10**9
PARTS = [NS(mountpoint="/data", device="/dev/sdb1", fstype="ext4")]


class DisksTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for name, value in (("DRIVES", os.path.join(self.dir.name, "drives")), ("_in_container", lambda: True)):
            p = patch.object(system, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.parts = list(PARTS)

    def disks(self, **env):
        usage = lambda m: NS(total=500 * GB, used=GB, free=499 * GB, percent=0.2)  # noqa: E731
        with patch.object(system.psutil, "disk_partitions", lambda all: self.parts), \
                patch.object(system.psutil, "disk_usage", usage), patch.dict(os.environ, env):
            r = system._disks()
        return [d["name"] for d in r["disks"]], r["disks_partial"]

    def share(self, *names):
        for n in names:
            path = os.path.join(system.DRIVES, n)
            os.makedirs(path)
            self.parts.append(NS(mountpoint=path, device="/dev/" + n, fstype="ext4"))

    def test_says_when_drives_may_be_missing(self):
        self.assertEqual(self.disks(), (["/data"], True))

    def test_shared_drives_by_name(self):
        self.share("USB", "Backup")
        self.assertEqual(self.disks(), (["Backup", "USB"], False))

    def test_disk_paths_still_work(self):
        self.share("USB")
        self.assertEqual(self.disks(LABCANVAS_DISK_PATHS="/data, /other"), (["/data", "/other"], False))

    def test_without_docker(self):
        with patch.object(system, "_in_container", lambda: False):
            self.assertEqual(self.disks(), (["/data"], False))


class MachineTest(unittest.TestCase):
    """What a container can't know about its machine must not be shown as if it were the machine's."""

    def info(self, container, comm, links):
        files = {"/proc/2/comm": comm, "/proc/loadavg": "0.14 0.35 0.40 3/1667 85"}
        for name, (here, peer) in links.items():
            files[f"/sys/class/net/{name}/ifindex"], files[f"/sys/class/net/{name}/iflink"] = here, peer
        addrs = {n: [NS(family=system.socket.AF_INET, address="172.20.0.2")] for n in links}
        with patch.object(system, "_in_container", lambda: container), patch.object(system, "_read", files.get), \
                patch.object(system.psutil, "net_if_addrs", lambda: addrs), patch.object(system.psutil, "pids", lambda: [1, 2, 3]):
            return {**system._processes(), "ips": system._ips()}

    def test_container(self):
        i = self.info(True, None, {"eth0": ("2", "62")})
        self.assertEqual(i, {"processes": None, "threads": 1667, "ips": []})

    def test_on_the_machine_or_sharing_its_network_and_processes(self):
        for container in (False, True):
            i = self.info(container, "kthreadd", {"eth0": ("2", "2")})
            self.assertEqual((i["processes"], len(i["ips"])), (3, 1))

    def test_address_the_dashboard_was_opened_with(self):
        got = lambda ips, host: [x["address"] for x in system.with_address({"info": {"ips": ips}}, host)["info"]["ips"]]  # noqa: E731
        self.assertEqual(got([], "192.168.1.20"), ["192.168.1.20"])
        self.assertEqual(got([{"address": "10.0.0.5"}], "192.168.1.20"), ["10.0.0.5"])
        for host in ("127.0.0.1", "pi.local", None):
            self.assertEqual(got([], host), [])


if __name__ == "__main__":
    unittest.main()
