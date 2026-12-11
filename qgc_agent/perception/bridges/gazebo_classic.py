"""Convert this scene's Gazebo Classic CPU ray scans to Runtime lidar sectors."""

import math
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

from qgc_agent.control import ControlError
from qgc_agent.perception.telemetry import VehicleKey


TOPIC = "/gazebo/sensor_lab/iris/base_link/lidar_3d/scan"
CALIBRATION_ID = "gazebo-classic-sensor-lab-lidar"
DEPTH_CALIBRATION_ID = "gazebo-classic-front-depth"
FRONT_RGB_CALIBRATION_ID = "gazebo-classic-front-rgb"
DOWN_RGB_CALIBRATION_ID = "gazebo-classic-down-rgb"
MARKER_SIZE = .8
SECTOR_WIDTH = 5
SECTOR_COUNT = 360 // SECTOR_WIDTH


def read_scans(lines):
    """Read complete LaserScanStamped messages from Classic's gz topic echo."""
    fields = {}
    ranges = []
    started = None
    for line in lines:
        if line == "time {\n":
            fields, ranges, started = {}, [], time.monotonic()
        elif started is not None and line == "}\n" and ranges:
            yield started, fields, ranges
            started = None
        elif started is not None and line.startswith("  ") and not line.startswith("   "):
            name, sep, value = line.strip().partition(":")
            if not sep:
                continue
            if name == "ranges":
                try:
                    ranges.append(float(value))
                except ValueError:
                    ranges.append(math.nan)
            elif name in {"sec", "nsec", "count", "vertical_count", "angle_min",
                          "angle_step", "vertical_angle_min", "vertical_angle_step",
                          "range_min", "range_max"}:
                try:
                    fields[name] = float(value)
                except ValueError:
                    continue


def scan_sectors(fields, ranges):
    count = int(fields["count"])
    rows = int(fields["vertical_count"])
    if count < SECTOR_COUNT or rows < 1 or len(ranges) != rows * count:
        return []
    minimum, maximum = fields["range_min"], fields["range_max"]
    if not 0 < minimum < maximum or not math.isfinite(maximum):
        return []
    # Use the two rings bracketing horizontal. Lower rings see the ground
    # and would report a wall around the aircraft at ordinary flight heights.
    vertical = [fields["vertical_angle_min"] + row * fields["vertical_angle_step"]
                for row in range(rows)]
    selected = [row for row, angle in enumerate(vertical) if abs(angle) <= math.radians(2)]
    if not selected:
        return []
    nearest = [math.inf] * SECTOR_COUNT
    missing = set()
    for column in range(count):
        # Gazebo FLU is left-positive. BODY_FRD azimuth is right-positive.
        angle = -math.degrees(fields["angle_min"] + column * fields["angle_step"])
        sector = int(((angle + 180) % 360) // SECTOR_WIDTH)
        for row in selected:
            distance = ranges[row * count + column]
            if math.isnan(distance):
                missing.add(sector)
                continue
            # Gazebo reports +inf for no return and -inf for a hit within range_min.
            horizontal = min(maximum, max(minimum, distance)) * math.cos(vertical[row])
            nearest[sector] = min(nearest[sector], horizontal)
    return [[i * SECTOR_WIDTH - 180, (i + 1) * SECTOR_WIDTH - 180, value]
            for i, value in enumerate(nearest) if math.isfinite(value) and i not in missing]


class GazeboClassicLidar:
    """Runtime-owned adapter for a locally launched sensor_lab session."""

    def __init__(self, registry, telemetry, link_id, clock):
        self.registry = registry
        self.telemetry = telemetry
        self.vehicle = VehicleKey(link_id, 1, 1)
        self.clock = clock
        self._stop = Event()
        self._lock = Lock()
        self._thread = None
        self._camera_thread = None
        self._process = None
        self._session = None

    def start(self):
        if not shutil.which("gz") or not shutil.which("stdbuf"):
            return
        self._stop.clear()
        self._thread = Thread(target=self._run, name="qgc-gazebo-lidar", daemon=True)
        self._thread.start()
        self._camera_thread = Thread(target=self._read_cameras, name="qgc-gazebo-cameras", daemon=True)
        self._camera_thread.start()

    def stop(self):
        self._stop.set()
        with self._lock:
            if self._process is not None:
                self._process.terminate()
        if self._thread is not None:
            self._thread.join(timeout=3)
        if self._camera_thread is not None:
            self._camera_thread.join(timeout=3)

    def matches(self, vehicle):
        if vehicle != self.vehicle:
            return False
        with self._lock:
            session = self._session
        if session is None or not self._local_px4(*session[1:]):
            return False
        snap = self.telemetry.snapshot(vehicle)
        return snap is not None and snap.endpoint_px4 == ("127.0.0.1", 18570)

    def mission_profile_path(self, vehicle):
        if not self.matches(vehicle):
            return None
        with self._lock:
            session = self._session
        if session is not None:
            path = session[2].parent / "mission_profile.json"
            if path.is_file():
                return path
        return None

    @staticmethod
    def _local_px4(pid, rootfs):
        try:
            process = Path("/proc") / str(pid)
            return (process.stat().st_uid == os.getuid()
                    and (process / "cwd").resolve(strict=True) == rootfs
                    and (process / "exe").resolve(strict=True).name == "px4")
        except OSError:
            return False

    def _discover(self):
        temp = Path(os.environ.get("TMPDIR") or "/tmp")
        sessions = []
        for marker in temp.glob("qgc-gazebo-classic.*/lidar.session"):
            try:
                directory = marker.parent
                stat = directory.stat()
                if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                    continue
                uri, pid = marker.read_text().splitlines()
                address = urlsplit(uri)
                if address.scheme != "http" or address.hostname != "127.0.0.1" or not address.port:
                    continue
                pid = int(pid)
                rootfs = (directory / "rootfs").resolve()
                if pid > 0 and self._local_px4(pid, rootfs):
                    sessions.append((uri, pid, rootfs))
            except (OSError, ValueError):
                continue
        return sessions[0] if len(sessions) == 1 else None

    def _run(self):
        while not self._stop.is_set():
            session = self._discover()
            with self._lock:
                self._session = session
            if session:
                reader = Thread(target=self._subscribe, args=(session,), daemon=True)
                reader.start()
                while reader.is_alive():
                    reader.join(.5)
                    if self._stop.is_set() or not self._local_px4(*session[1:]):
                        with self._lock:
                            if self._process is not None:
                                self._process.terminate()
            self._stop.wait(1)

    def _subscribe(self, session):
        env = dict(os.environ, GAZEBO_MASTER_URI=session[0], GAZEBO_IP="127.0.0.1")
        with self._lock:
            if self._stop.is_set():
                return
            try:
                process = subprocess.Popen(
                    ["stdbuf", "-oL", "gz", "topic", "-e", TOPIC], env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                )
            except OSError:
                return
            self._process = process
        source = uuid.uuid4().hex
        last_stamp = None
        sequence = time.monotonic_ns()
        try:
            for received, fields, ranges in read_scans(process.stdout):
                if self._stop.is_set() or not self._local_px4(*session[1:]):
                    break
                if not self.matches(self.vehicle) or time.monotonic() - received >= .3:
                    continue
                try:
                    stamp = (fields["sec"], fields["nsec"])
                    if stamp == last_stamp:
                        continue
                    last_stamp = stamp
                    sectors = scan_sectors(fields, ranges)
                except (KeyError, ValueError, OverflowError):
                    continue
                if not sectors:
                    continue
                sequence += 1
                self._ingest(sectors, source, sequence, received)
        finally:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
            with self._lock:
                self._process = None

    def _read_cameras(self):
        try:
            from .gazebo_cameras import HEADER, IDENTIFIERS, ImageError, MarkerDetector, decode_frame, depth_sectors
        except ImportError:
            return
        detector = MarkerDetector()
        stamps = {}
        while not self._stop.wait(.05):
            with self._lock:
                session = self._session
            if session is None or not self.matches(self.vehicle):
                continue
            now = self.clock()
            snap = self.telemetry.snapshot(self.vehicle, now=now)
            pose = None
            if (snap is not None and snap.field_fresh(snap.position_ned, now, .3)
                    and snap.field_fresh(snap.attitude, now, .3)):
                pose = snap.position_ned.value, snap.attitude.value
            for sensor, calibration in IDENTIFIERS.items():
                try:
                    with (session[2].parent / f"{sensor}.frame").open("rb") as frame:
                        header = frame.read(HEADER.size)
                        stamp = HEADER.unpack(header)[0] if len(header) == HEADER.size else None
                        if stamp is None or stamps.get(sensor) == stamp:
                            continue
                        stamps[sensor] = stamp
                        age = time.monotonic() - stamp / 1e9
                        if not 0 <= age < .35:
                            continue
                        _, image = decode_frame(header + frame.read(640 * 480 * 3 + 1), sensor)
                    if sensor == "front_depth":
                        sectors = depth_sectors(image)
                        if not sectors:
                            continue
                        frame_id, unit, summary = "BODY_FRD", "m", {"sectors": sectors}
                    else:
                        frame_id, unit = "CAMERA_OPTICAL", "pixel"
                        if detector.detect is None:
                            continue
                        summary = {"detections": detector.detections(sensor, image, pose)}
                    self.registry.ingest(self.vehicle, sensor, {
                        "sequence": stamp, "sample_time": now - age,
                        "clock_domain": "host_monotonic", "frame_id": frame_id, "unit": unit,
                        "calibration_id": calibration, "raw_ref": f"{calibration}:{stamp}",
                        "summary": summary,
                    })
                except (OSError, ValueError, ControlError, ImageError):
                    continue

    def _ingest(self, sectors, source, sequence, received):
        try:
            self.registry.ingest(self.vehicle, "lidar", {
                "sequence": sequence, "sample_time": self.clock() - (time.monotonic() - received),
                "clock_domain": "host_monotonic", "frame_id": "BODY_FRD", "unit": "m",
                "calibration_id": CALIBRATION_ID,
                "raw_ref": f"gazebo:{source}:{sequence}",
                "summary": {"sectors": sectors},
            })
        except ControlError:
            # The registry may reject a frame that expired while being processed.
            return
