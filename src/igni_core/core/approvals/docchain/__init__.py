"""Asks recorded in DocChain, and decided there (CORE-3, CORE-4, CORE-5).

An ask of tier 1 or higher is published to DocChain as an ``agent_action``
document, so it can be decided from anywhere: the phone, the portal,
DocChain itself (:mod:`.publisher`). A decision recorded there reaches the
run that asked through igni server's ``approval_decided`` item, and on every
window attach; igni reads the decisions itself, checks them against what it
asked, and settles the ask as a window's answer would (:mod:`.intake`).
After an approved call runs, what came of it is published as an
``agent_action_result`` built on the ask (:mod:`.publisher`).

The design and its gaps are in ``docs/design/docchain-approvals.md``.
"""
