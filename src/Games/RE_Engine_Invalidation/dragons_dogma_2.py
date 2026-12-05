"""Dragons Dogma 2 game handler."""

from Games.RE_Engine_Invalidation.re_engine_invalidation_base import REEngineInvalidationBase


class DragonsDogma2(REEngineInvalidationBase):

    supports_pak_mods = True

    # Pre-4.x mods ship these older suffixes (seen in DD2 Pak Bridge logs and the CCS demo list).
    pak_name_suffix_variants = {
        ".tex.251211553": (".tex.760230703",),
        ".user.3": (".user.2",),
        ".pfb.18": (".pfb.17",),
        ".mdf2.51": (".mdf2.40",),
        ".mesh.260421070": (".mesh.231011879",),
    }

    pak_names_list_url = "https://raw.githubusercontent.com/Ekey/REE.PAK.Tool/main/Projects/DD2_STM_Release.list"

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
