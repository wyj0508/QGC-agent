"""Process one timestamped image and submit only its ArUco summary to Runtime."""

import argparse
import json
from pathlib import Path

import cv2

from qgc_agent.algorithms.aruco import ArucoDetector
from qgc_agent.interfaces.ipc import RuntimeClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--socket")
    args = parser.parse_args()
    metadata = json.loads(args.metadata.read_text(encoding="utf-8"))
    detector = ArucoDetector(**metadata["calibration"])
    image = cv2.imread(str(args.image), cv2.IMREAD_GRAYSCALE)
    summary = detector.detect(image, **metadata["camera_pose"])
    frame = dict(metadata["frame"], summary=summary, frame_id="CAMERA_OPTICAL", unit="pixel")
    response = RuntimeClient(args.socket).call(
        "sensor.ingest", {"sensor_id": metadata["sensor_id"], "vehicle": metadata["vehicle"], "frame": frame},
    )
    print(json.dumps(response, ensure_ascii=False))
    return 0 if response.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
