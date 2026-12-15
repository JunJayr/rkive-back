"""Configurable approval-workflow foundation.

This module centralizes RKIVE's default research workflow semantics without
hardcoding them into review endpoints. Institutions can extend this into
database-backed rules (stage gates, required roles, chair confirmation) as the
next step.
"""

DEFAULT_DEFENSE_STAGES = [
    {"key": "panel_nomination", "label": "Panel Nomination", "requires": []},
    {"key": "concept", "label": "Concept Defense", "requires": ["panel_nomination"]},
    {"key": "proposal", "label": "Proposal Defense", "requires": ["concept"]},
    {"key": "final", "label": "Final Defense", "requires": ["proposal"]},
    {"key": "manuscript", "label": "Manuscript Publication", "requires": ["final"]},
]

DEFAULT_DECISION_ROLES = {
    "adviser": "Guides the research over time; may review assigned work where authorized.",
    "panelist": "Evaluates assigned research applications, defenses, and manuscripts.",
    "committee_chair": "Coordinates formal committee decisions; confirms reviews/outcomes (assignment-based).",
    "admin": "System administration only (accounts, departments, documents, configuration); never makes academic approvals. Exceptional interventions are separately audited and never substitute for approvals.",
    "dean": "Final defense approval after Department Head recommendation.",
}


def get_workflow_config():
    return {
        "defense_stages": DEFAULT_DEFENSE_STAGES,
        "decision_roles": DEFAULT_DECISION_ROLES,
        "principles": [
            "Separate system control, academic administration, and academic approval.",
            "Committee chairperson is an assignment-based faculty permission.",
            "Faculty can be adviser on one group and panelist on another without separate accounts.",
            "Approval sequencing should be configurable per institution (foundation).",
        ],
    }
