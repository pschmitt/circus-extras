import copy
import unittest
from unittest.mock import patch

from circus_extras.consumer_builds import plans, wrapper_flake, wrapper_lock


class ConsumerBuildTests(unittest.TestCase):
    def setUp(self):
        self.producer = {
            "original": {"type": "github", "owner": "example", "repo": "producer"},
            "locked": {"type": "github", "rev": "a" * 40, "__final": True},
            "locks": {
                "root": "root",
                "nodes": {
                    "root": {"inputs": {"nixpkgs": "nixpkgs", "home-manager": "hm"}},
                },
            },
        }
        self.consumer = {
            "root": "root",
            "nodes": {
                "root": {"inputs": {"demo": "demo", "nixpkgs": "nixpkgs", "home-manager": "hm"}},
                "demo": {"inputs": {"nixpkgs": ["nixpkgs"], "home-manager": ["home-manager"]}},
                "hm": {
                    "original": {"type": "github", "repo": "home-manager"},
                    "locked": {"type": "github", "rev": "b" * 40},
                    "inputs": {"nixpkgs": ["nixpkgs"]},
                },
                "nixpkgs": {
                    "original": {"type": "tarball", "url": "https://example.org/nixpkgs"},
                    "locked": {"type": "tarball", "url": "https://example.org/nixpkgs", "narHash": "sha256-abc"},
                },
            },
        }
        self.declaration = {
            "pilot": {
                "repository": "example/consumer",
                "ref": "main",
                "input": "demo",
                "follows": ["nixpkgs", "home-manager"],
                "packages": {"aarch64-linux": ["demo"]},
            },
        }

    def test_uses_consumer_lock_even_for_tarball_inputs(self):
        lock = wrapper_lock(self.producer, self.consumer, "demo", ["nixpkgs", "home-manager"])
        nodes = lock["nodes"]
        aliases = nodes["root"]["inputs"]
        hm = nodes[aliases["consumer-home-manager"]]
        nixpkgs = nodes[aliases["consumer-nixpkgs"]]
        self.assertEqual(nixpkgs["locked"], self.consumer["nodes"]["nixpkgs"]["locked"])
        self.assertEqual(hm["inputs"]["nixpkgs"], aliases["consumer-nixpkgs"])
        self.assertNotIn("__final", nodes["producer"]["locked"])

    def test_source_only_input_is_declared_as_non_flake(self):
        self.consumer["nodes"]["hm"]["flake"] = False
        self.consumer["nodes"]["hm"].pop("inputs")
        lock = wrapper_lock(self.producer, self.consumer, "demo", ["nixpkgs", "home-manager"])
        flake = wrapper_flake(lock, "aarch64-linux", ["demo"]).decode()
        self.assertIn('"consumer-home-manager" = { "flake" = false;', flake)

    def test_unrelated_consumer_changes_do_not_reschedule(self):
        def fingerprint(lock, consumer_sha):
            with patch("circus_extras.consumer_builds.read_consumer_lock", return_value=lock):
                with patch("circus_extras.consumer_builds.nix_json", side_effect=[self.declaration, self.producer]):
                    return next(plans("example/producer", "a" * 40, "example/consumer", consumer_sha))[2]

        expected = fingerprint(self.consumer, "1" * 40)
        updated = copy.deepcopy(self.consumer)
        updated["nodes"]["root"]["inputs"]["unrelated"] = "elsewhere"
        self.assertEqual(fingerprint(updated, "2" * 40), expected)
        updated["nodes"]["nixpkgs"]["locked"]["narHash"] = "sha256-def"
        self.assertNotEqual(fingerprint(updated, "3" * 40), expected)


class ConsumerInputTests(unittest.TestCase):
    LOCK = {
        "root": "root",
        "nodes": {
            "root": {"inputs": {"rbw": "rbw", "nixpkgs": "nixpkgs", "via": ["rbw", "inner"]}},
            "rbw": {"locked": {"type": "github", "owner": "pschmitt", "repo": "rbw"}, "inputs": {"inner": "inner"}},
            "inner": {"locked": {"type": "github", "owner": "pschmitt", "repo": "nested"}},
            "nixpkgs": {"locked": {"type": "github", "owner": "NixOS", "repo": "nixpkgs"}},
            "tool": {"locked": {"type": "github", "owner": "pschmitt", "repo": "transitive-only"}},
        },
    }

    def test_only_direct_inputs_of_the_consumers_owner_pass(self):
        from circus_extras.consumer_builds import consumer_input
        self.assertEqual(consumer_input(self.LOCK, "pschmitt/rbw", "pschmitt/nixos-config"), "rbw")
        self.assertEqual(consumer_input(self.LOCK, "PSchmitt/RBW", "pschmitt/nixos-config"), "rbw")
        self.assertEqual(consumer_input(self.LOCK, "pschmitt/nested", "pschmitt/nixos-config"), "via")  # a root follows
        self.assertIsNone(consumer_input(self.LOCK, "NixOS/nixpkgs", "pschmitt/nixos-config"))   # other owner
        self.assertIsNone(consumer_input(self.LOCK, "pschmitt/transitive-only", "pschmitt/nixos-config"))
        self.assertIsNone(consumer_input(self.LOCK, "pschmitt/unknown", "pschmitt/nixos-config"))
