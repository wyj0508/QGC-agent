# Upstream algorithms

## PythonRobotics

MIT. Upstream commit `ef64608ceb0012f2a0b3d532fddc80243e807cfa`.
[Source tree](https://github.com/AtsushiSakai/PythonRobotics/tree/ef64608ceb0012f2a0b3d532fddc80243e807cfa)

- `PythonRobotics/pure_pursuit.py` and `PythonRobotics/potential_field_planning.py` are preserved examples. Runtime uses the bounded adapters in `qgc_agent/algorithms`.
- The grid sweep planner, grid map and angle utility preserve their upstream directory layout. The local changes make plotting lazy and replace the two-dimensional SciPy rotation with a NumPy matrix. For Skill use the planner runs within the worker and returns bounded path data.
- `path_cruise` uses the preview target on the current path segment and plans deceleration at its endpoint.
- `lidar_avoid` uses potential terms to rank already feasible detour candidates. Coverage and clearance remain hard constraints.
- `area_survey` and `search_target` support `"planner":"grid_sweep"` as a startup option. It requires NumPy.

## OpenCV

Apache-2.0. The downloaded reference example and license are from OpenCV 4.11.0.
[Upstream marker detection example](https://github.com/opencv/opencv/blob/4.11.0/samples/cpp/tutorial_code/objectDetection/detect_markers.cpp)

The adapter calls the installed OpenCV Python bindings in a separate perception process.
It requires calibrated camera intrinsics, marker size, a dictionary and the optical-to-NED pose at exposure. `tools/aruco_sensor.py` accepts an image and a metadata JSON file with
`vehicle`, `sensor_id`, `calibration`, `camera_pose` and `frame`. The
`calibration` object contains `dictionary`, `camera_matrix`, `distortion`
and `marker_size_m`. The `camera_pose` object contains
`optical_to_ned` and `camera_position_ned`. The `frame` object carries the
registry timestamp, sequence, calibration ID and raw reference.
Only accepted marker summaries are submitted to Runtime. For `visual_follow`
or `search_target`, set `target_kind` to `aruco` to select these observations.

## Polygon geometry

`geofence_guard` optionally uses the installed [Shapely](https://github.com/shapely/shapely) library. Keep the three-axis `bounds_ned` and supply `polygon_ne`
as a JSON string containing north/east vertices. The buffered polygon and
vertical bounds both apply to the trajectory and braking projection.
