"""Exception hierarchy mapped onto the Observer exit codes (TASK.md section 4)."""


class ObserverError(Exception):
    """Base error carrying a stable exit code and machine readable code."""

    exit_code = 1
    reason = "internal_error"

    def __init__(self, message="", *, reason=None, exit_code=None):
        super().__init__(message)
        self.message = message
        if reason is not None:
            self.reason = reason
        if exit_code is not None:
            self.exit_code = exit_code


class InvalidRequest(ObserverError):
    """Exit 2: malformed request, unknown identifier, missing input."""

    exit_code = 2
    reason = "invalid_request"


class OpBusy(ObserverError):
    """Exit 3: another mutation holds the state lock."""

    exit_code = 3
    reason = "busy"


class PolicyDenied(ObserverError):
    """Exit 4: an administrator policy forbids the operation."""

    exit_code = 4
    reason = "policy_denied"


class InsufficientData(ObserverError):
    """Exit 5: not enough trustworthy data to decide."""

    exit_code = 5
    reason = "insufficient_data"


class CandidateRejected(ObserverError):
    """Exit 6: candidate failed validation, was denied activation or was rolled back."""

    exit_code = 6
    reason = "candidate_rejected"


class RecoveryFailed(ObserverError):
    """Exit 7: rollback could not restore a working generation."""

    exit_code = 7
    reason = "recovery_failed"


class IntegrityError(ObserverError):
    """Content no longer matches the manifest recorded at build time.

    This is an internal invariant violation; it is surfaced as exit 7 because
    the state store cannot be trusted until repaired from a snapshot.
    """

    exit_code = 7
    reason = "integrity_error"


class NotFound(InvalidRequest):
    reason = "not_found"
