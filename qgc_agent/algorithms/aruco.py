"""OpenCV ArUco adapter. Import from a camera process, outside Runtime."""

import math


class ArucoDetector:
    def __init__(self, *, dictionary, camera_matrix, distortion, marker_size_m, max_error_px=2.0):
        import cv2
        import numpy as np

        self.cv = cv2
        self.np = np
        self.matrix = np.asarray(camera_matrix, dtype=float)
        self.distortion = np.asarray(distortion, dtype=float)
        self.marker_size = float(marker_size_m)
        self.max_error = float(max_error_px)
        if (self.matrix.shape != (3, 3) or not np.isfinite(self.matrix).all()
                or min(self.matrix[0, 0], self.matrix[1, 1]) <= 0
                or self.distortion.size not in (4, 5, 8, 12, 14)
                or not np.isfinite(self.distortion).all()
                or not .02 <= self.marker_size <= 2 or not .1 <= self.max_error <= 10):
            raise ValueError("相机内参、畸变或标记尺寸无效")
        if not isinstance(dictionary, str) or not dictionary.startswith("DICT_"):
            raise ValueError("请显式配置 OpenCV ArUco 字典")
        code = getattr(cv2.aruco, dictionary, None)
        if type(code) is not int:
            raise ValueError("未知 ArUco 字典")
        self.detector = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(code))
        half = self.marker_size / 2
        self.square = np.asarray([
            [-half, half, 0], [half, half, 0], [half, -half, 0], [-half, -half, 0],
        ])

    def detect(self, image, *, optical_to_ned, camera_position_ned):
        """Produce a registry summary using the camera pose at this exposure."""
        np, cv = self.np, self.cv
        rotation = np.asarray(optical_to_ned, dtype=float)
        origin = np.asarray(camera_position_ned, dtype=float)
        if (rotation.shape != (3, 3) or origin.shape != (3,)
                or not np.isfinite(rotation).all() or not np.isfinite(origin).all()
                or not np.allclose(rotation.T @ rotation, np.eye(3), atol=.001)
                or not math.isclose(float(np.linalg.det(rotation)), 1, abs_tol=.001)):
            raise ValueError("需要曝光时刻有效的相机光学系到本地 NED 位姿")
        if image is None or image.ndim not in (2, 3) or image.shape[0] * image.shape[1] > 12_000_000:
            raise ValueError("图像无效或超过像素限额")
        height, width = image.shape[:2]
        corners, ids, _ = self.detector.detectMarkers(image)
        detections = []
        if ids is None:
            return {"detections": detections}
        for code, quad in zip(ids.ravel(), corners):
            points = np.asarray(quad, dtype=float).reshape(4, 2)
            ok, orientation, offset = cv.solvePnP(
                self.square, points, self.matrix, self.distortion, flags=cv.SOLVEPNP_IPPE_SQUARE,
            )
            if not ok:
                continue
            translation = offset.reshape(3)
            if not np.isfinite(translation).all() or translation[2] <= 0:
                continue
            projected, _ = cv.projectPoints(self.square, orientation, offset, self.matrix, self.distortion)
            residual = np.linalg.norm(projected.reshape(4, 2) - points, axis=1)
            rms = float(np.sqrt(np.mean(residual ** 2)))
            if not math.isfinite(rms) or rms > self.max_error:
                continue
            center = points.mean(axis=0) / (width, height)
            if not ((0 <= center) & (center <= 1)).all():
                continue
            position = origin + rotation @ translation
            detections.append({"id": str(int(code)), "kind": "aruco",
                               "confidence": 1 - .2 * rms / self.max_error,
                               "center": center.tolist(), "position_ned": position.tolist(),
                               "distance_m": float(np.linalg.norm(translation)),
                               "marker_size_m": self.marker_size})
        return {"detections": sorted(detections, key=lambda marker: -marker["confidence"])[:32]}
