# -*- coding: utf-8 -*-
r"""``clean_git_env()`` is ``os.environ`` minus every ``GIT_*`` variable, except
``GIT_AUTHOR_*`` / ``GIT_COMMITTER_*`` that the test sets itself (a fixture needs an
identity to commit). Pass it as ``env=clean_git_env()`` on every git call over a temp
repo, and on every child process whose tool runs git there. ``GIT_DIR``,
``GIT_INDEX_FILE``, ``GIT_WORK_TREE``, ``GIT_CONFIG_*`` etc. never reach the child."""
from __future__ import print_function

import os

IDENTITY_PREFIXES = ("GIT_AUTHOR_", "GIT_COMMITTER_")


def clean_git_env(**overrides):
    """os.environ without GIT_* (test-set identities kept), with ``overrides`` applied last."""
    env = dict((name, value) for name, value in os.environ.items()
               if not name.startswith("GIT_") or name.startswith(IDENTITY_PREFIXES))
    env.update(dict((name, str(value)) for name, value in overrides.items()))
    return env
