"""A call that needs igni server's model list, made before the list arrived."""

from __future__ import annotations


class ModelListNotLoadedError(RuntimeError):
    """igni server's model list has not arrived yet: nothing was done, and asking again soon works.

    A cloud VM reads its models from igni server once it is signed in,
    which after a restart can take longer than a call waits
    (:class:`~igni_core.backend.model_list_wait.ModelListWait`). The call
    fails with the ``not_ready`` code rather than calling a model unknown
    against an empty list.
    """

    MESSAGE = "the model list has not arrived from igni server yet; try again shortly"

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


__all__ = ["ModelListNotLoadedError"]
