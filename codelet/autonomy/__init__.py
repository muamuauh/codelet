"""Autonomy & Proactivity modules for codelet.

All features in this package are opt-in and independently togglable via
`Config.autonomy` (Settings Center -> Autonomy).
"""
from .supervisor import (
    AISupervisor,
    ApprovalMemory,
    AutonomyAuditLog,
    SupervisorDecision,
    check_hard_invariant,
)
from .checkpoint import CheckpointManager
from .advisor import (
    StuckDetector,
    build_workspace_pulse,
    collect_inline_nudges,
    generate_next_steps,
)
from .verifier import VerifyResult, detect_verify_command, run_verification
from .goals import GoalRunManager
from .reflector import (
    accept_experience_proposal,
    accept_experience_proposal_detail,
    propose_experience_card,
    undo_experience_proposal,
)
from .watchers import WatcherManager, normalize_watcher_rule

__all__ = [
    "AISupervisor",
    "ApprovalMemory",
    "AutonomyAuditLog",
    "CheckpointManager",
    "GoalRunManager",
    "StuckDetector",
    "SupervisorDecision",
    "VerifyResult",
    "WatcherManager",
    "accept_experience_proposal",
    "accept_experience_proposal_detail",
    "build_workspace_pulse",
    "check_hard_invariant",
    "collect_inline_nudges",
    "detect_verify_command",
    "generate_next_steps",
    "normalize_watcher_rule",
    "propose_experience_card",
    "run_verification",
    "undo_experience_proposal",
]
