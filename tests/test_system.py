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


if __name__ == "__main__":
    unittest.main()
