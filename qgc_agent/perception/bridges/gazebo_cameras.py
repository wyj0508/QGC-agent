"""Reduce sensor_lab camera frames to calibrated detections and depth sectors."""

import math
import struct

import cv2
import numpy as np

from .gazebo_classic import (DEPTH_CALIBRATION_ID, DOWN_RGB_CALIBRATION_ID,
                             FRONT_RGB_CALIBRATION_ID, MARKER_SIZE)

IDENTIFIERS = {
    "front_rgb": FRONT_RGB_CALIBRATION_ID,
    "down_rgb": DOWN_RGB_CALIBRATION_ID,
    "front_depth": DEPTH_CALIBRATION_ID,
}
MARKERS = {"front_rgb": 23, "down_rgb": 7}
HALF_FOV = .6
HEADER = struct.Struct("=QII")
ImageError = cv2.error


def decode_frame(payload, sensor):
    stamp, width, height = HEADER.unpack_from(payload)
    depth = sensor == "front_depth"
    expected = (320, 240) if depth else (640, 480)
    if (width, height) != expected or len(payload) != HEADER.size + width * height * (4 if depth else 3):
        raise ValueError("Gazebo camera frame dimensions do not match calibration")
    image = np.frombuffer(payload, dtype=np.float32 if depth else np.uint8, offset=HEADER.size)
    return stamp, image.reshape((height, width) if depth else (height, width, 3))


def depth_sectors(image):
    height, width = image.shape
    focal = width / (2 * math.tan(HALF_FOV))
    ratios = (np.arange(width) + .5 - width / 2) / focal
    azimuth = np.degrees(np.arctan(ratios))
    # Use the near-horizontal image rows. Lower rows can measure the floor.
    belt = image[height // 2 - 4:height // 2 + 4]
    values = np.where(np.isposinf(belt), 30, np.where(np.isneginf(belt), .1, belt))
    values = np.where((values > 0) & np.isfinite(values), np.clip(values, .1, 30), np.nan)
    horizontal = values * np.sqrt(1 + ratios ** 2)
    sectors = []
    edge = math.degrees(HALF_FOV)
    boundaries = [-edge, *range(-30, 31, 5), edge]
    for left, right in zip(boundaries, boundaries[1:]):
        columns = (azimuth >= left) & (azimuth < right)
        ranges = horizontal[:, columns]
        if ranges.size and np.isfinite(ranges).all():
            sectors.append([left, right, float(ranges.min())])
    return sectors


def rotate_body_to_ned(vector, attitude):
    roll, pitch, yaw = attitude[:3]
    forward, right, down = vector
    right, down = (right * math.cos(roll) - down * math.sin(roll),
                   right * math.sin(roll) + down * math.cos(roll))
    forward, down = (forward * math.cos(pitch) + down * math.sin(pitch),
                     -forward * math.sin(pitch) + down * math.cos(pitch))
    return (forward * math.cos(yaw) - right * math.sin(yaw),
            forward * math.sin(yaw) + right * math.cos(yaw), down)


class MarkerDetector:
    def __init__(self):
        aruco = getattr(cv2, "aruco", None)
        if aruco is None:
            self.detect = None
            return
        dictionary = aruco.getPredefinedDictionary(aruco.DICT_4X4_50)
        if hasattr(aruco, "ArucoDetector"):
            self.detect = aruco.ArucoDetector(dictionary).detectMarkers
        else:
            self.detect = lambda image: aruco.detectMarkers(image, dictionary)

    def detections(self, sensor, image, pose=None):
        height, width = image.shape[:2]
        gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
        corners, ids, _ = self.detect(gray)
        if ids is None and sensor == "down_rgb":
            # Separate the rendered black marker from the dark blue landing pad.
            _, binary = cv2.threshold(gray, 45, 255, cv2.THRESH_BINARY)
            corners, ids, _ = self.detect(binary)
        if ids is None or pose is None:
            return []
        position, attitude = pose
        focal = width / (2 * math.tan(.9 if sensor == "down_rgb" else HALF_FOV))
        camera = np.array([[focal, 0, (width - 1) / 2], [0, focal, (height - 1) / 2], [0, 0, 1]])
        half = MARKER_SIZE / 2
        square = np.array([[-half, half, 0], [half, half, 0], [half, -half, 0], [-half, -half, 0]])
        detections = []
        for marker_id, points in zip(ids.ravel(), corners):
            if marker_id != MARKERS[sensor]:
                continue
            pixels = points.reshape(4, 2)
            ok, rotation, translation = cv2.solvePnP(square, pixels, camera, None, flags=cv2.SOLVEPNP_ITERATIVE)
            if not ok or not np.isfinite(translation).all():
                continue
            right, down, forward = map(float, translation.ravel())
            reprojection, _ = cv2.projectPoints(square, rotation, translation, camera, None)
            if not .1 < forward <= 30 or np.max(np.linalg.norm(reprojection.reshape(4, 2) - pixels, axis=1)) > 3:
                continue
            if sensor == "front_rgb":
                body = (forward + .24, right - .06, down - .04)
            else:
                body = (-down, right, forward + .08)
            offset = rotate_body_to_ned(body, attitude)
            center = pixels.mean(axis=0)
            detections.append({
                "id": str(marker_id), "kind": "aruco", "confidence": 1.0,
                "center": [float(center[0] / width), float(center[1] / height)],
                "position_ned": [a + b for a, b in zip(position, offset)],
                "distance_m": math.hypot(*body), "marker_size_m": MARKER_SIZE,
            })
        return detections
