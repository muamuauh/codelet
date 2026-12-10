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

__all__ = [
    "AISupervisor",
    "ApprovalMemory",
    "AutonomyAuditLog",
    "CheckpointManager",
    "StuckDetector",
    "SupervisorDecision",
    "build_workspace_pulse",
    "check_hard_invariant",
    "collect_inline_nudges",
    "generate_next_steps",
]
