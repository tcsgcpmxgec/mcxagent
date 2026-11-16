import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DockerfileTests(unittest.TestCase):
    def test_every_package_and_root_module_is_copied_into_the_image(self):
        text = open(os.path.join(ROOT, "Dockerfile")).read()
        copied = set(re.findall(r"^COPY --chown=\S+ (\S+?)/? \./", text, flags=re.M))
        packages = {d for d in os.listdir(ROOT) if os.path.isfile(os.path.join(ROOT, d, "__init__.py"))}
        modules = {f for f in os.listdir(ROOT) if f.endswith(".py")}
        missing = sorted((packages | modules) - copied)
        self.assertEqual(missing, [], f"not copied by the Dockerfile (the service would fail to start): {missing}")


if __name__ == "__main__":
    unittest.main()
