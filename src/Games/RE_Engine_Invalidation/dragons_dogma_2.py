"""Dragons Dogma 2 game handler."""

from Games.RE_Engine_Invalidation.re_engine_invalidation_base import REEngineInvalidationBase
from Utils.deployment import CustomRule


class DragonsDogma2(REEngineInvalidationBase):

    supports_pak_mods = True

    @property
    def name(self) -> str:
        return "Dragons Dogma 2"

    @property
    def game_id(self) -> str:
        return "dragons_dogma_2"

    @property
    def exe_name(self) -> str:
        return "DD2.exe"

    @property
    def steam_id(self) -> str:
        return "2054970"

    @property
    def nexus_game_domain(self) -> str:
        return "dragonsdogma2"

    @property
    def mod_required_top_level_folders(self) -> set[str]:
        return super().mod_required_top_level_folders | {"pak_mods"}

    @property
    def custom_routing_rules(self) -> list[CustomRule]:
        return super().custom_routing_rules + [
            CustomRule(
                rule_id="dragons_dogma_2:pak_mods",
                dest="pak_mods",
                extensions=[".pak"],
                flatten=True,
            ),
        ]
