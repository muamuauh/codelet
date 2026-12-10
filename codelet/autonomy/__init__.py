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

__all__ = [
    "AISupervisor",
    "ApprovalMemory",
    "AutonomyAuditLog",
    "CheckpointManager",
    "SupervisorDecision",
    "check_hard_invariant",
]
