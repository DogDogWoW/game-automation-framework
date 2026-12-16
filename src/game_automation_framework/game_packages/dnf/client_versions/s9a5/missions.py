"""Mission contracts that are specific to the S9A5 fixture."""
from game_automation_framework.dev_versions import Missions

ROUTES = Missions(profiles={"ordinary": ("run_dungeon",), "story": ("progress_mainline",)},
                  story_consent=("story",))
