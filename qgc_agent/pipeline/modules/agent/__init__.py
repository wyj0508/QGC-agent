from .intent import MODULES as INTENT
from .matching import MODULES as MATCHING
from .planning import MODULES as PLANNING
from .conditions import MODULES as CONDITIONS, PROVIDERS as CONDITION_PROVIDERS
from .parallel import MODULES as PARALLEL
from .derivation import MODULES as DERIVATION
from .strategy import MODULES as STRATEGY

GROUPS = (INTENT, MATCHING, PLANNING, CONDITIONS, PARALLEL, DERIVATION, STRATEGY,)
