"""Packaging checks for Python services. Run from the repo root:

    python3 -m unittest discover -s .github/scripts/tests -v

`dockerizePip: non-linux` means "build in Docker on macOS and Windows, install directly on
Linux". CI runs on Linux, so a service set that way is packaged with wheels built for the
runner's glibc. The Lambda python3.11 runtime has an older glibc, and the function then fails
at import time (for example `GLIBC_2.28 not found` from `cryptography`). Docker has to be used
everywhere so the package is the same whether it is built on a laptop or in CI.
"""

import glob
import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class DockerizedPythonPackaging(unittest.TestCase):
    def test_no_service_builds_python_wheels_on_the_host(self):
        offenders = []
        for path in sorted(glob.glob(os.path.join(REPO_ROOT, "*", "serverless.yml"))):
            with open(path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if line.lstrip().startswith("#"):
                        continue
                    m = re.match(r"\s*dockerizePip:\s*(\S+)", line)
                    if m and m.group(1).strip("'\"").lower() != "true":
                        offenders.append(f"{os.path.relpath(path, REPO_ROOT)}:{n}: dockerizePip: {m.group(1)}")
        self.assertEqual(offenders, [], "use `dockerizePip: true` so CI builds Lambda-compatible wheels")


if __name__ == "__main__":
    unittest.main()
