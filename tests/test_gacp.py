"""Preserve the installed Git helper contract while adding safe rebasing."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class GitHelperTests(unittest.TestCase):
    """Check existing defaults, initial pushes, and failure short-circuiting."""

    def test_git_sequences(self):
        source = (ROOT / "src/bash/functions").read_text()
        helper = source.split("# Git add commit and push", 1)[1].split(
            "\ngres()", 1
        )[0]
        tracked = ["add .", "commit -m custom message", "rev-parse --verify @{upstream}",
                   "pull --rebase", "push"]
        cases = [
            ("gacp 'custom message'", "", True, tracked, 0),
            ("gacp", "", True,
             ["add .", "commit -m minor update", *tracked[2:]], 0),
            ("gacp 'custom message'", "add .", True, tracked[:1], 1),
            ("gacp 'custom message'", "commit -m custom message", True, tracked[:2], 1),
            ("gacp 'custom message'", "pull --rebase", True, tracked[:4], 1),
            ("gacp 'custom message'", "push", False,
             [*tracked[:3], "push", "rev-parse --abbrev-ref HEAD",
              "push --set-upstream origin feature"], 0),
            ("gacp 'custom message'", "all-pushes", False,
             [*tracked[:3], "push", "rev-parse --abbrev-ref HEAD",
              "push --set-upstream origin feature"], 1),
        ]
        for shell in ("bash", "zsh"):
            if not shutil.which(shell):
                continue
            for command, failure, upstream, expected, code in cases:
                with self.subTest(shell=shell, command=command, failure=failure):
                    with tempfile.TemporaryDirectory() as folder:
                        root = Path(folder)
                        (root / "helper").write_text(helper)
                        log = root / "git.log"
                        script = r'''
. ./helper
. ./helper
imsg() { :; }
kmsg() { :; }
emsg() { :; }
git() {
  printf '%s\n' "$*" >> "$GIT_LOG"
  if [ "$1" = commit ]; then [ "$#" -eq 3 ] || return 9; fi
  [ "$*" != "$FAIL_COMMAND" ] || return 7
  if [ "$1" = push ] && [ "$FAIL_COMMAND" = all-pushes ]; then return 7; fi
  case "$*" in
    'rev-parse --verify @{upstream}') [ "$HAS_UPSTREAM" = yes ]; return $? ;;
    'rev-parse --abbrev-ref HEAD') printf '%s\n' feature ;;
  esac
  return 0
}
'''
                        result = subprocess.run(
                            [shell, "-c", script + command], cwd=folder,
                            env=dict(os.environ, GIT_LOG=str(log),
                                     FAIL_COMMAND=failure,
                                     HAS_UPSTREAM="yes" if upstream else "no"),
                            capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(result.returncode, code, result.stderr)
                        self.assertEqual(log.read_text().splitlines(), expected)
