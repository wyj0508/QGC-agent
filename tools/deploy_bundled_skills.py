"""Install the repository's Skill packages into the configured Skill directory."""

import argparse
from pathlib import Path

from qgc_agent.config import ConfigService, ControlLimits
from qgc_agent.skills import BUNDLED_SKILLS, SkillManager


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-root", help="Override the configured Skill directory")
    args = parser.parse_args()
    root = args.skills_root or ConfigService().load().skills_root
    manager = SkillManager(root, control=None, telemetry=None, limits=ControlLimits())
    source = Path(__file__).resolve().parents[1] / "examples" / "skills"
    for name in BUNDLED_SKILLS:
        item = manager.ensure_bundled_skill(str(source / name))
        manifest = item.get("manifest", item)
        enabled = manager.status(name)["enabled"]
        print(f"{name}\t{manifest['version']}\t{manifest.get('role', 'primary')}\t"
              f"{'enabled' if enabled else 'disabled'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
