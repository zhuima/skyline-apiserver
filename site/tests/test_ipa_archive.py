"""Synthetic Ironic deploy archive. No controller, device, database or credentials needed."""
import datetime as dt
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import collector
import ipa_archive
import ipa_feed
import site_deployment_history as history

NODE = "10000000-0000-4000-8000-000000000002"
OTHER = "10000000-0000-4000-8000-000000000003"


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        mock = patch.object(ipa_archive, "DEPLOY_DIR", self.directory)
        mock.start()
        self.addCleanup(mock.stop)
        self.start = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)-dt.timedelta(minutes=3)
        self.name = NODE + "_demo_" + self.when(62).strftime("%Y-%m-%d-%H-%M-%S") + ".tar.gz"
        rows = [
            (2, "device_hints", "Root device found /dev/sda matches hints"),
            (3, "extensions.standby", "Starting to download image from https://example.invalid/DO_NOT_COPY"),
            (4, "extensions.standby", "Verifying image SHA256 checksum"),
            (10, "extensions.standby", "Image has been downloaded"),
            (11, "extensions.standby", "Image has been downloaded"),
            (13, "extensions.standby", "Non-step text DO_NOT_COPY"),
            (16, "extensions.standby", "Image successfully written to device /dev/sda"),
            (17, "partition_utils", "Config drive successfully copied to partition 2"),
            (40, "extensions.base", "Command install_bootloader completed"),
        ]
        data = "".join(
            f"Jan 12 10:00:00 host ipa[5]: {self.when(t):%Y-%m-%d %H:%M:%S}.000 5 "
            f"INFO ironic_python_agent.{module} [ctx] {line}\n"
            for t, module, line in rows
        ).encode()
        with tarfile.open(self.directory / self.name, "w:gz") as archive:
            part = tarfile.TarInfo("journal")
            part.size = len(data)
            archive.addfile(part, io.BytesIO(data))
        (self.directory / self.name).chmod(0o600)

    def when(self, seconds):
        return self.start + dt.timedelta(seconds=seconds)

    def test_journal_whitelist_and_deduplication(self):
        facts = ipa_archive.read_archive(self.name)
        self.assertEqual([x["step"] for x in facts], ["write_image"] * 6 + ["prepare_instance_boot"])
        self.assertNotIn("DO_NOT_COPY", json.dumps(facts))
        self.assertIsNone(ipa_archive.step_fact("ironic_python_agent.extensions.base", "INFO",
                                               "Command install_bootloader completed with error"))

    def test_window_and_persistence_filter(self):
        with patch.object(ipa_feed, "load_archive_reader", return_value=ipa_archive):
            facts = list(ipa_feed.ipa_records(None))
        self.assertEqual(len(facts), 7)
        path = self.directory / "events.json"
        path.write_text(json.dumps(facts + [dict(facts[0],node=OTHER),dict(facts[0],archived=0)]))
        steps = [(60,"tear_down_agent"), (30,"prepare_instance_boot"), (0,"write_image")]
        rows = [dict(collector.event(self.when(t).timestamp(),"Ironic","step",NODE),
                     step=step,outcome="start") for t,step in steps]
        bound = list(collector.archive_records(rows, path))
        self.assertEqual(len(bound), 7)
        self.assertTrue(all(x["source"]=="IPA 归档" and x["node"]==NODE and history.fact(x) for x in bound))
        with patch.object(history, "database") as db:
            seen = history.save(bound,set())
            self.assertEqual(len(seen), 7)
            db.assert_called_once()
            db.reset_mock()
            history.save(bound,seen)
            db.assert_not_called()

    def test_reject_outside_directory_and_writable_archive(self):
        with self.assertRaises(ValueError):
            ipa_archive.read_archive(self.directory.parent / self.name)
        (self.directory / self.name).chmod(0o666)
        with self.assertRaises(ValueError):
            ipa_archive.read_archive(self.name)


if __name__ == "__main__":
    unittest.main()
