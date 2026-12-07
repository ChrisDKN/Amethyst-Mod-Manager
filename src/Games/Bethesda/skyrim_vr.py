from pathlib import Path

from Games.base_game import WizardTool
from Games.Bethesda.bethesda_base import DirectScriptExtenderGame


class SkyrimVR(DirectScriptExtenderGame):
    _script_extender_name = "SKSEVR"
    plugins_use_star_prefix = True
    plugins_include_vanilla = False
    supports_esl_flag = True
    vanilla_plugins = [
        "Skyrim.esm", "Update.esm",
        "Dawnguard.esm", "HearthFires.esm", "Dragonborn.esm",
        "SkyrimVR.esm",
    ]
    vanilla_dlc_plugins: list[str] = []
    # Skyrim VR has fixed masters and no Creation Club manifest.
    synthesis_registry_name = "Skyrim VR"

    @property
    def reshade_dll(self) -> str:
        return "dxgi.dll"

    @property
    def reshade_arch(self) -> int:
        return 64

    @property
    def wizard_tools(self) -> list[WizardTool]:
        return self._base_wizard_tools() + [
            WizardTool(
                id="run_pandora_skyrimvr",
                label="Run Pandora",
                description="Install or run Pandora Behaviour Engine+.",
                dialog_class_path="wizards.pandora.PandoraWizard",
            ),
            WizardTool(
                id="run_pgpatcher_skyrimvr",
                label="Run PGPatcher",
                description="Install PGPatcher, deploy mods, and run PGPatcher.exe.",
                dialog_class_path="wizards.pgpatcher.PGPatcherWizard",
            ),
            WizardTool(
                id="install_se_skyrimvr",
                label="Install Script Extender (SKSEVR)",
                description="Download and install SKSEVR into the game folder.",
                dialog_class_path="wizards.script_extender.ScriptExtenderWizard",
                extra={
                    "download_url": "https://skse.silverlock.org/beta/sksevr_2_00_12.7z",
                    "archive_keywords": ["sksevr"],
                },
            ),
            WizardTool(
                id="run_wrye_bash_skyrimvr",
                label="Run Wrye Bash",
                description="Download and run Wrye Bash.",
                dialog_class_path="wizards.wrye_bash.WryeBashWizard",
            ),
            self._xlodgen_wizard_tool("skyrimvr"),
            *self._xedit_wizard_tools(
                build="TES5VREdit", id_suffix="skyrimvr", qac=False,
                nexus_url="https://www.nexusmods.com/skyrimspecialedition/mods/164?tab=files",
                nexus_file_id=495506,
            ),
            WizardTool(
                id="run_skygen_skyrimvr",
                label="SkyGen - Patch Generator",
                description="Scan your load order for BOS / SkyPatcher patch coverage and generate new patches.",
                dialog_class_path="wizards.skygen.SkyGenWizard",
                extra={"_full_width_overlay": True},
            ),
            WizardTool(
                id="run_plugin_audit_skyrimvr",
                label="Plugin Audit & Cleanup",
                description=(
                    "Scan load order for safe-to-disable plugins, then clean up orphaned "
                    "SkyGen BOS/SkyPatcher INIs for plugins that must stay enabled."
                ),
                dialog_class_path="wizards.plugin_audit.PluginAuditWizard",
                extra={"_full_width_overlay": True},
            ),
        ]

    @property
    def name(self) -> str:
        return "Skyrim VR"

    @property
    def game_id(self) -> str:
        return "skyrimvr"

    @property
    def exe_name(self) -> str:
        return "SkyrimVR.exe"

    @property
    def steam_id(self) -> str:
        return "611670"

    @property
    def nexus_game_domain(self) -> str:
        return "skyrimspecialedition"

    @property
    def loot_game_type(self) -> str:
        return "SkyrimVR"

    @property
    def loot_masterlist_repo(self) -> str:
        return "skyrimvr"

    @property
    def custom_routing_rules(self) -> list:
        from Utils.deployment import CustomRule
        return [
            CustomRule(
                rule_id='skyrim_vr:ba8a5a10a017', dest='', filenames=['sksevr_loader.exe'],
                flatten=True, loose_only=True,
            ),
            CustomRule(
                rule_id='skyrim_vr:94020df19209', dest='', filenames=['sksevr*.dll'], flatten=True,
                loose_only=True,
            ),
            CustomRule(
                rule_id='skyrim_vr:42b2892ccb1f', dest='', folders=['Data'], flatten=True,
                loose_only=True,
            ),
            CustomRule(
                rule_id='skyrim_vr:d77e45d2c1b6', dest='', folders=['bindings'], flatten=True,
                loose_only=True,
            ),
            CustomRule(
                rule_id='skyrim_vr:7bcf1a7ed4b0', dest='', folders=['src'], flatten=True,
                loose_only=True,
            ),
            self._saves_routing_rule([".ess"]),
        ]

    _APPDATA_SUBPATH = Path("drive_c/users/steamuser/AppData/Local/Skyrim VR")
    _APPDATA_SUBPATH_GOG = None
    _MYGAMES_SUBPATH = Path("Skyrim VR")
    _MYGAMES_SUBPATH_GOG = None
    _CUSTOM_INI_FILENAME = "FalloutCustom.ini"
    _ARCHIVE_INI_FILENAME = "Skyrim.ini"
    _ARCHIVE_PREFS_INI_FILENAME = "SkyrimPrefs.ini"
    _PROFILE_SAVES_INI_FILES = ("SkyrimVR.ini",)

    @property
    def _script_extender_exe(self) -> str:
        return "sksevr_loader.exe"

    @property
    def _script_extender_runtime_ini(self) -> Path:
        return Path("Data/SKSE/skse.ini")
