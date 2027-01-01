"""A folder igni lends the image's unprivileged user to build in, and then takes back.

Code a person brought (an extension built from source) runs as that user, who can write none of igni's own places.
igni makes one folder there the user's for the build. Every extension's process is the same user, so once the build
is over igni takes the folder back: from then on no process of the user can change it, whichever extension it is.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from igni_core.core.agent_user.schemas import AgentIdentity


class AgentBuildFolder:
    """One folder inside a place of igni's, the user's only while they build in it."""

    #: The permissions a file keeps when igni takes it back: nobody but igni writes, and no set-id bits.
    KEPT = 0o755

    def __init__(self, path: Path, identity: AgentIdentity) -> None:
        self._path = path
        self._identity = identity

    def lend(self) -> None:
        """Make the folder, which must not exist, and give it to the user."""
        self._path.mkdir(mode=self.KEPT)
        os.chown(self._path, self._identity.uid, self._identity.gid, follow_symlinks=False)

    def take_back(self) -> None:
        """Make the folder, and everything in it that is the user's, igni's own.

        The user's processes may still be running, so each folder is igni's before it is listed: nothing in it can
        be swapped for a link after that. Links are never followed, and what is neither file, folder nor link goes.
        """
        folder = os.open(self._path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._take_folder(folder)
        finally:
            os.close(folder)

    def _take_folder(self, folder: int) -> None:
        if self._is_the_users(os.fstat(folder)):
            os.chown(folder, os.geteuid(), os.getegid())
            os.chmod(folder, self.KEPT)
        for name in os.listdir(folder):
            entry = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                try:
                    self._take_folder(child)
                finally:
                    os.close(child)
            elif not (stat.S_ISREG(entry.st_mode) or stat.S_ISLNK(entry.st_mode)):
                os.unlink(name, dir_fd=folder)
            elif self._is_the_users(entry):
                os.chown(name, os.geteuid(), os.getegid(), dir_fd=folder, follow_symlinks=False)
                if stat.S_ISREG(entry.st_mode):
                    os.chmod(name, stat.S_IMODE(entry.st_mode) & self.KEPT, dir_fd=folder)

    def _is_the_users(self, found: os.stat_result) -> bool:
        return found.st_uid == self._identity.uid


__all__ = ["AgentBuildFolder"]
