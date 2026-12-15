"""Toolbar command catalogue for the OptiFEM workbench."""

from OptiFEM.commands.apply_optimum import MILESTONE as APPLY_OPTIMUM_MILESTONE
from OptiFEM.commands.apply_optimum import SPEC as APPLY_OPTIMUM
from OptiFEM.commands.edit_contacts import MILESTONE as EDIT_CONTACTS_MILESTONE
from OptiFEM.commands.edit_contacts import SPEC as EDIT_CONTACTS
from OptiFEM.commands.edit_constraints import MILESTONE as EDIT_CONSTRAINTS_MILESTONE
from OptiFEM.commands.edit_constraints import SPEC as EDIT_CONSTRAINTS
from OptiFEM.commands.edit_loads import MILESTONE as EDIT_LOADS_MILESTONE
from OptiFEM.commands.edit_loads import SPEC as EDIT_LOADS
from OptiFEM.commands.edit_parameters import MILESTONE as EDIT_PARAMETERS_MILESTONE
from OptiFEM.commands.edit_parameters import SPEC as EDIT_PARAMETERS
from OptiFEM.commands.edit_parts import MILESTONE as EDIT_PARTS_MILESTONE
from OptiFEM.commands.edit_parts import SPEC as EDIT_PARTS
from OptiFEM.commands.new_study import MILESTONE as NEW_STUDY_MILESTONE
from OptiFEM.commands.new_study import SPEC as NEW_STUDY
from OptiFEM.commands.run_study import MILESTONE as RUN_STUDY_MILESTONE
from OptiFEM.commands.run_study import SPEC as RUN_STUDY

COMMAND_SPECS = (
    NEW_STUDY,
    EDIT_PARAMETERS,
    EDIT_PARTS,
    EDIT_LOADS,
    EDIT_CONTACTS,
    EDIT_CONSTRAINTS,
    RUN_STUDY,
    APPLY_OPTIMUM,
)

COMMAND_MILESTONES = {
    NEW_STUDY.name: NEW_STUDY_MILESTONE,
    EDIT_PARAMETERS.name: EDIT_PARAMETERS_MILESTONE,
    EDIT_PARTS.name: EDIT_PARTS_MILESTONE,
    EDIT_LOADS.name: EDIT_LOADS_MILESTONE,
    EDIT_CONTACTS.name: EDIT_CONTACTS_MILESTONE,
    EDIT_CONSTRAINTS.name: EDIT_CONSTRAINTS_MILESTONE,
    RUN_STUDY.name: RUN_STUDY_MILESTONE,
    APPLY_OPTIMUM.name: APPLY_OPTIMUM_MILESTONE,
}

COMMAND_NAMES = tuple(spec.name for spec in COMMAND_SPECS)

__all__ = ["COMMAND_SPECS", "COMMAND_NAMES", "COMMAND_MILESTONES"]
