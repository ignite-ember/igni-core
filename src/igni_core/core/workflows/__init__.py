"""What a durable workflow run keeps, so it can wait and be continued.

A workflow whose ``meta`` says ``durable: true`` is replayed to continue
it: its script runs again from the top, and every step it finished
answers with the result kept here. :mod:`.records` are the shapes,
:mod:`.tables` the three tables, :mod:`.store` the reads and writes, and
:mod:`.owner` says which igni a run belongs to.
"""
