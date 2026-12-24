"""agno's ``FileTools`` whose ``save_file`` writes with the cloud VM's unprivileged user's file rights.

The ``Write`` tool's toolkit: the method the model sees is agno's own, name, signature and docstring unchanged;
only the write runs inside ``AgentFileRights.for_path``, so in a VM it reaches what the user's shell could (the
agent's memory folder excepted, which stays igni's). Elsewhere it is agno's ``save_file`` as is.
"""

from __future__ import annotations

from agno.tools.file import FileTools
from agno.utils.log import log_error

from igni_core.core.agent_user.file_rights import AgentFileRights


class AgentFileTools(FileTools):
    """``FileTools`` with ``save_file`` under the agent user's file rights."""

    def save_file(
        self, contents: str, file_name: str, overwrite: bool = True, encoding: str = "utf-8"
    ) -> str:
        """Saves the contents to a file called `file_name` and returns the file name if successful.

        :param contents: The contents to save.
        :param file_name: The name of the file to save to.
        :param overwrite: Overwrite the file if it already exists.
        :return: The file name if successful, otherwise returns an error message.
        """
        if not AgentFileRights.applies():
            return super().save_file(contents, file_name, overwrite, encoding)
        try:
            _, file_path = self._check_path(file_name, self.base_dir)
            kept = AgentFileRights.owner_of(file_path)
            if kept is not None:
                answer = super().save_file(contents, str(kept), overwrite, encoding)
                return str(file_name) if answer == str(kept) else answer
            with AgentFileRights.as_agent():
                return super().save_file(contents, file_name, overwrite, encoding)
        except Exception as e:
            log_error(f"Error saving to file: {str(e)}")
            return f"Error saving to file: {e}"
