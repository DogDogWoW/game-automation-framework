"""Bundle the same Agent Skill for wheel and source installations."""
from pathlib import Path
from shutil import copyfile

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithSkill(build_py):
    def run(self):
        super().run()
        folder = Path("skills/game-automation-framework")
        for source in [folder / "SKILL.md", folder / "knowledge.toml", *folder.glob("references/*.md")]:
            dest = Path(self.build_lib) / "game_automation_framework" / "_bundled" / source
            dest.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, dest)


setup(cmdclass={"build_py": BuildWithSkill})
