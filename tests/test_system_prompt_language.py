"""Language-conditional sections of the system prompt resolve per target language."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from util.skills.system import _render_prompt, load_system_prompt

REPO_ROOT = Path(__file__).resolve().parent.parent
SYSTEM_MD = REPO_ROOT / "data" / "skills" / "system.md"


def _render(raw: str, language: str, source_language: str = "English") -> str:
    with patch.dict(
        os.environ,
        {"language": language, "source_language": source_language},
        clear=False,
    ):
        return _render_prompt(raw)


def _render_system(language: str, source_language: str = "English") -> str:
    with patch.dict(
        os.environ,
        {
            "language": language,
            "source_language": source_language,
            "DAZED_GAME_ROOT": "",
        },
        clear=False,
    ):
        return load_system_prompt(None)


class LangBlockMechanicsTests(unittest.TestCase):
    def test_matching_language_keeps_if_branch(self):
        raw = "A{{#IF lang:Spanish}}ES{{#ELSE}}DEF{{#ENDIF}}B"
        self.assertEqual(_render(raw, "Spanish"), "AESB")

    def test_other_language_keeps_else_branch(self):
        raw = "A{{#IF lang:Spanish}}ES{{#ELSE}}DEF{{#ENDIF}}B"
        self.assertEqual(_render(raw, "Russian"), "ADEFB")

    def test_empty_language_falls_back_to_default_else(self):
        raw = "A{{#IF lang:Spanish}}ES{{#ELSE}}DEF{{#ENDIF}}B"
        self.assertEqual(_render(raw, ""), "ADEFB")

    def test_name_list_and_case_insensitive(self):
        raw = "X{{#IF lang:spanish, es}}Y{{#ENDIF}}Z"
        self.assertEqual(_render(raw, "SPANISH"), "XYZ")
        self.assertEqual(_render(raw, "es"), "XYZ")
        self.assertEqual(_render(raw, "German"), "XZ")

    def test_multiple_blocks_resolve_independently(self):
        raw = (
            "{{#IF lang:Spanish}}a{{#ELSE}}b{{#ENDIF}}"
            "{{#IF lang:Russian}}c{{#ELSE}}d{{#ENDIF}}"
        )
        self.assertEqual(_render(raw, "Spanish"), "ad")
        self.assertEqual(_render(raw, "Russian"), "bc")
        self.assertEqual(_render(raw, "French"), "bd")


class SystemMdLanguageTests(unittest.TestCase):
    def test_russian_rendering_keeps_russian_rules(self):
        text = _render_system("Russian")
        for expected in (
            "## RULE 7 — RUSSIAN GRAMMAR",
            "я пришла",
            "ты vs вы",
            "<Хаар>Привет.",
            "Как дела?",
            "\\fiслово\\fr",
            "Russian vocalizations",
        ):
            self.assertIn(expected, text)
        for absent in (
            "SPANISH GRAMMAR",
            "usted",
            "¡Hola!",
            "\\fipalabra\\fr",
            "{{#IF",
            "{{#ELSE",
            "{{#ENDIF",
        ):
            self.assertNotIn(absent, text)

    def test_spanish_rendering_swaps_target_specific_rules(self):
        text = _render_system("Spanish")
        for expected in (
            "## RULE 7 — SPANISH GRAMMAR",
            "tú vs usted",
            "ser vs estar",
            "<Haar>¡Hola!",
            "¿Cómo estás?",
            "\\fipalabra\\fr",
            "Spanish vocalizations",
            "Natural word order",
        ):
            self.assertIn(expected, text)
        for absent in (
            "RUSSIAN GRAMMAR",
            "ты vs вы",
            "я пришла",
            "<Хаар>Привет.",
            "\\fiслово\\fr",
            "{{#IF",
            "{{#ELSE",
            "{{#ENDIF",
        ):
            self.assertNotIn(absent, text)

    def test_source_language_still_substitutes(self):
        text = _render_system("Spanish", source_language="English")
        self.assertIn("translates English text into Spanish", text)

    def test_raw_prompt_keeps_phrases_prompt_tests_depend_on(self):
        raw = SYSTEM_MD.read_text(encoding="utf-8").casefold()
        self.assertIn("proper names", raw)
        self.assertIn("natural word order", raw)


if __name__ == "__main__":
    unittest.main()