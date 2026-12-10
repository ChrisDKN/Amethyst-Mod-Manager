import os
import sys
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import update_wiki_games
from update_wiki_games import rewrite_games_table

HOME_PAGE = textwrap.dedent("""\
    # Amethyst

    ## Supported games

    Intro written by hand.

    <table>
    <tr><th>Game</th><th>Notes</th><th>Game</th><th>Notes</th></tr>
    <tr><td>Daggerfall Unity</td><td>Native Linux build</td><td>Skyrim</td><td>Normal, SE and VR</td></tr>
    <tr><td>Removed Game</td><td>old note</td><td></td><td></td></tr>
    </table>

    Outro written by hand.

    ## Building from source

    Steps.
    """)
GAME_NAMES = ["Daggerfall Unity", "Mount & Blade II: Bannerlord", "Prey (2017)", "Skyrim"]
HANDLER_WITH_A_BROKEN_CONSTRUCTOR = textwrap.dedent("""\
    from Games.base_game import BaseGame


    class WorkingGame(BaseGame):
        name = "Working Game"
        game_id = "working_game"
        exe_name = "working.exe"

        def get_game_path(self): return None
        def get_mod_data_path(self): return None
        def get_mod_staging_path(self): return None


    class BrokenGame(WorkingGame):
        def __init__(self):
            raise RuntimeError("constructor failed")
    """)


def rewrite_quietly(page: str) -> str:
    with redirect_stdout(StringIO()):
        return rewrite_games_table(page, GAME_NAMES)


class RewriteGamesTableTest(unittest.TestCase):
    def test_lists_every_game_and_keeps_notes_and_hand_written_text(self):
        expected = textwrap.dedent("""\
            # Amethyst

            ## Supported games

            Intro written by hand.

            <table>
            <tr>
              <th>Game</th><th>Notes</th>
              <th>Game</th><th>Notes</th>
            </tr>
            <tr><td>Daggerfall Unity</td><td>Native Linux build</td><td>Prey (2017)</td><td></td></tr>
            <tr><td>Mount &amp; Blade II: Bannerlord</td><td></td><td>Skyrim</td><td>Normal, SE and VR</td></tr>
            </table>

            Outro written by hand.

            ## Building from source

            Steps.
            """)

        self.assertEqual(expected, rewrite_quietly(HOME_PAGE))

    def test_second_run_changes_nothing(self):
        once = rewrite_quietly(HOME_PAGE)

        self.assertEqual(once, rewrite_quietly(once))

    def test_keeps_a_note_on_its_own_line(self):
        page = HOME_PAGE.replace("<td>Daggerfall Unity</td><td>", "<td>Daggerfall Unity</td>\n  <td>")

        self.assertIn("<td>Daggerfall Unity</td><td>Native Linux build</td>", rewrite_quietly(page))

    def test_keeps_links_and_line_breaks_in_a_note_as_written(self):
        note = 'See <a href="https://example.com/?a=1&amp;b=2">the guide</a><br>VR too'
        page = HOME_PAGE.replace("<td>Normal, SE and VR</td>", f"<td>{note}</td>")

        self.assertIn(f"<td>Skyrim</td><td>{note}</td>", rewrite_quietly(page))

    def test_warns_about_a_note_whose_game_is_gone(self):
        log = StringIO()
        with redirect_stdout(log):
            rewrite_games_table(HOME_PAGE, GAME_NAMES)

        self.assertTrue(log.getvalue().startswith("::warning::"))
        self.assertIn("Removed Game", log.getvalue())
        self.assertIn("old note", log.getvalue())

    def test_refuses_a_page_without_the_games_table(self):
        with self.assertRaises(ValueError):
            rewrite_games_table("## Supported games\n\nNo table.\n\n## Next\n", GAME_NAMES)


class MainTest(unittest.TestCase):
    def test_stops_before_writing_the_page_when_a_handler_constructor_fails(self):
        # Real discovery: needs PYTHONPATH=src and the app's bundled dependencies.
        from Utils.games import discovery

        with TemporaryDirectory() as folder:
            games_dir = Path(folder, "Games")
            Path(games_dir, "Broken").mkdir(parents=True)
            Path(games_dir, "Broken", "broken.py").write_text(HANDLER_WITH_A_BROKEN_CONSTRUCTOR, encoding="utf-8")
            custom_handlers = Path(folder, "Custom Handlers")
            custom_handlers.mkdir()
            Path(custom_handlers, "game.json").write_text('{"name": "Custom Game"}', encoding="utf-8")
            home_page = Path(folder, "Home.md")
            home_page.write_text(HOME_PAGE, encoding="utf-8")
            argv = ["update_wiki_games.py", str(custom_handlers), str(home_page)]

            with (patch.object(discovery, "_find_games_dir", return_value=games_dir),
                  patch.dict(os.environ, {"XDG_CONFIG_HOME": str(Path(folder, "config"))}),
                  patch.object(sys, "argv", argv), redirect_stdout(StringIO()), redirect_stderr(StringIO()),
                  self.assertRaises(SystemExit) as stop):
                update_wiki_games.main()

            self.assertIn("constructor failed", str(stop.exception.code))
            self.assertEqual(HOME_PAGE, home_page.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
