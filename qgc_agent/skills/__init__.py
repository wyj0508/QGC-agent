"""可部署 Skill：manifest 校验、生命周期与能力注册。"""

from .manifest import SkillManifest, SkillManifestError, load_manifest
from .manager import SkillManager

BUNDLED_SKILLS = (
    "qgc_ops", "geometry", "flight_check", "geofence_guard", "orbit_poi",
    "path_cruise", "area_survey", "lidar_avoid", "depth_avoid", "search_target",
    "visual_follow", "aruco_land",
)

__all__ = ["SkillManifest", "SkillManifestError", "load_manifest", "SkillManager"]
