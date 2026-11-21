"""Human approval workflow for proposed micro-edits (SPEC-00 §9).

The state machine is the contract::

    draft -> proposed -> (approved | partially_approved | rejected | rerun_requested)
    approved | partially_approved -> exported
    rerun_requested -> proposed

Persistence is injected through a narrow ``repo`` object (``save_approval``,
``load_approval``, ``append_rejected``); this module imports no database.

Failure modes
-------------
* :class:`~aesp.core.errors.ConflictError` on an illegal transition (``details["from"]`` /
  ``details["to"]``), a subset approval with no ids, or ids that were never accepted.
* :class:`~aesp.core.errors.AespError` ``E_APPROVAL_REQUIRED`` on export before approval.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from aesp.core.errors import AespError, ConflictError, ErrorCode
from aesp.core.models import (
    ApprovalPayload,
    ApprovalState,
    GuardrailReport,
    MicroEdit,
    Passage,
)
from aesp.postedit.diff import hunks as diff_hunks
from aesp.postedit.guardrails import GuardrailValidator

_ALLOWED: dict[ApprovalState, set[ApprovalState]] = {
    ApprovalState.DRAFT: {ApprovalState.PROPOSED},
    ApprovalState.PROPOSED: {
        ApprovalState.APPROVED,
        ApprovalState.PARTIALLY_APPROVED,
        ApprovalState.REJECTED,
        ApprovalState.RERUN_REQUESTED,
    },
    ApprovalState.RERUN_REQUESTED: {ApprovalState.PROPOSED},
    ApprovalState.APPROVED: {ApprovalState.EXPORTED},
    ApprovalState.PARTIALLY_APPROVED: {ApprovalState.EXPORTED},
    ApprovalState.REJECTED: set(),
    ApprovalState.EXPORTED: set(),
}

_DECISIONS: dict[str, ApprovalState] = {
    "approve": ApprovalState.APPROVED,
    "approve_subset": ApprovalState.PARTIALLY_APPROVED,
    "reject": ApprovalState.REJECTED,
    "rerun": ApprovalState.RERUN_REQUESTED,
}


class ApprovalRepo(Protocol):
    """The narrow persistence surface an :class:`ApprovalService` needs."""

    def save_approval(self, payload: ApprovalPayload) -> None: ...

    def load_approval(self, passage_id: str) -> ApprovalPayload | None: ...

    def append_rejected(self, passage_id: str, rule: str, payload: Mapping[str, Any]) -> None: ...


class ApprovalService:
    """Propose, decide and export approvals; all guardrail work happens in :meth:`propose`."""

    def __init__(
        self,
        repo: ApprovalRepo | None = None,
        policy: Mapping[str, Any] | None = None,
    ) -> None:
        self.repo = repo
        self.validator = GuardrailValidator(policy)

    def propose(
        self,
        passage: Passage,
        refined: str,
        edits: Sequence[MicroEdit],
    ) -> ApprovalPayload:
        """Validate ``edits`` against the refined draft and return a ``proposed`` payload.

        The refined draft survives byte-for-byte when every edit is rejected. Rejections are
        forwarded to ``repo.append_rejected`` when a repo is present, and every one of them stays
        visible in ``guardrail_report.rejected``.
        """
        report = self.validator.validate(passage, refined, edits)
        accepted = [edit for edit in edits if edit.id in report.accepted]
        edited = self.validator.apply(refined, accepted)
        payload = ApprovalPayload(
            passage_id=passage.id,
            original=passage.text,
            refined=refined,
            edited=edited,
            hunks=diff_hunks(refined, edited),
            edits=list(edits),
            guardrail_report=report,
            state=ApprovalState.PROPOSED,
        )
        if self.repo is not None:
            for record in report.rejected:
                self.repo.append_rejected(
                    passage.id, str(record.get("rule", "UNKNOWN")), dict(record)
                )
            self.repo.save_approval(payload)
        return payload

    def decide(
        self,
        payload: ApprovalPayload,
        decision: str,
        edit_ids: Sequence[str] | None = None,
        *,
        decided_by: str | None = None,
    ) -> ApprovalPayload:
        """Apply ``decision`` and return a new payload; the input payload is not mutated."""
        if decision not in _DECISIONS:
            raise ConflictError(
                f"unknown approval decision {decision!r}",
                **{"from": str(payload.state), "to": decision, "allowed": sorted(_DECISIONS)},
            )
        target = _DECISIONS[decision]
        self._assert_allowed(payload, target)

        update: dict[str, Any] = {
            "state": target,
            "revision": payload.revision + 1,
        }
        _ = decided_by

        if decision == "approve_subset":
            chosen = self._choose(payload, edit_ids)
            edited = self.validator.apply(payload.refined, chosen)
            update["edited"] = edited
            update["hunks"] = diff_hunks(payload.refined, edited)
        elif decision == "approve":
            update["edited"] = payload.edited
        elif decision == "reject":
            update["edited"] = payload.refined
            update["hunks"] = []
        elif decision == "rerun":
            update["edited"] = payload.refined

        decided = payload.model_copy(update=update)
        if self.repo is not None:
            self.repo.save_approval(decided)
        return decided

    def export(self, payload: ApprovalPayload) -> ApprovalPayload:
        """Mark an approved payload as exported; refuse anything not approved."""
        if payload.state not in (ApprovalState.APPROVED, ApprovalState.PARTIALLY_APPROVED):
            raise AespError(
                ErrorCode.E_APPROVAL_REQUIRED,
                f"passage {payload.passage_id} is {payload.state} and cannot be exported",
                details={"passage_id": payload.passage_id, "state": str(payload.state)},
            )
        exported = payload.model_copy(
            update={"state": ApprovalState.EXPORTED, "revision": payload.revision + 1}
        )
        if self.repo is not None:
            self.repo.save_approval(exported)
        return exported

    # -- internals -----------------------------------------------------------------
    def _assert_allowed(self, payload: ApprovalPayload, target: ApprovalState) -> None:
        if target not in _ALLOWED[payload.state]:
            raise ConflictError(
                f"cannot move approval from {payload.state} to {target}",
                **{"from": str(payload.state), "to": str(target)},
            )

    @staticmethod
    def _choose(
        payload: ApprovalPayload, edit_ids: Sequence[str] | None
    ) -> list[MicroEdit]:
        wanted = [str(edit_id) for edit_id in (edit_ids or [])]
        if not wanted:
            raise ConflictError(
                "approve_subset requires a non-empty edit_ids list",
                **{"from": str(payload.state), "to": str(ApprovalState.PARTIALLY_APPROVED)},
            )
        accepted = set(payload.guardrail_report.accepted)
        unknown = [edit_id for edit_id in wanted if edit_id not in accepted]
        if unknown:
            raise ConflictError(
                "approve_subset named edits that were not accepted",
                edit_ids=unknown,
            )
        return [edit for edit in payload.edits if edit.id in wanted]


def empty_report() -> GuardrailReport:
    """Convenience for callers building a payload before validation."""
    return GuardrailReport()
