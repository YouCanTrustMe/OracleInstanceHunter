"""oci_client: the image cache (looked up once a day, dropped when OCI says the image is gone)."""

import unittest
from unittest import mock

import oci.exceptions

import _setup  # noqa: F401
import config
import oci_client


class ImageCache(unittest.TestCase):
    def setUp(self):
        oci_client._image.update(id=None, at=0.0)
        self.finds = []

        def find(compute):
            self.finds.append(1)
            return f"image-{len(self.finds)}"
        p = mock.patch("oci_client._find_ubuntu_arm_image", find)
        p.start()
        self.addCleanup(p.stop)

    def test_looked_up_once_then_cached(self):
        self.assertEqual(oci_client._image_id(None), "image-1")
        self.assertEqual(oci_client._image_id(None), "image-1")
        self.assertEqual(len(self.finds), 1)

    def test_looked_up_again_after_a_day(self):
        oci_client._image_id(None)
        oci_client._image["at"] -= oci_client.IMAGE_CACHE_S + 1
        self.assertEqual(oci_client._image_id(None), "image-2")

    def test_image_id_from_env_wins(self):
        with mock.patch.object(config, "IMAGE_ID", "fixed"):
            self.assertEqual(oci_client._image_id(None), "fixed")
        self.assertEqual(self.finds, [])

    def launch_fails(self, status, message):
        compute = mock.Mock()
        compute.launch_instance.side_effect = oci.exceptions.ServiceError(status, "X", {}, message)
        with mock.patch("oci.core.ComputeClient", return_value=compute), \
                mock.patch("oci_client._build_oci_config", return_value={}), \
                mock.patch("oci_client._read_ssh_public_key", return_value="ssh-ed25519 x"):
            with self.assertRaises(oci.exceptions.ServiceError):
                oci_client.launch_instance("arm", "x:EU-TEST-1-AD-1")

    def test_withdrawn_image_is_looked_up_again(self):
        self.launch_fails(404, "Image not found")
        self.assertIsNone(oci_client._image["id"])

    def test_capacity_error_keeps_the_cache(self):
        self.launch_fails(500, "Out of host capacity.")
        self.assertEqual(oci_client._image["id"], "image-1")

    def test_success_returns_at_once_without_waiting_for_the_ip(self):
        compute = mock.Mock()
        compute.launch_instance.return_value.data.id = "ocid1.vm"
        with mock.patch("oci.core.ComputeClient", return_value=compute), \
                mock.patch("oci_client._build_oci_config", return_value={}), \
                mock.patch("oci_client._read_ssh_public_key", return_value="ssh-ed25519 x"):
            r = oci_client.launch_instance("arm", "x:EU-TEST-1-AD-1")
        self.assertEqual((r["name"], r["id"]), ("arm", "ocid1.vm"))
        compute.get_instance.assert_not_called()

    def test_waiting_for_the_ip_never_raises(self):
        with mock.patch("oci_client._build_oci_config", side_effect=OSError("no key")):
            self.assertIsNone(oci_client.wait_for_public_ip("ocid1.vm"))
