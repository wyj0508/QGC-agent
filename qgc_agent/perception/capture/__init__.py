"""Save a fresh image from an external camera spool without acquiring flight control."""

from copy import deepcopy
from dataclasses import asdict
import os
from pathlib import Path
import re
import stat
from threading import Event, RLock, Thread
import uuid

from ...control import ControlError
from ...missions.admission import camera_readiness


def capture_sensor(text):
    match = re.fullmatch(r"\s*(?:请|帮我)?\s*(?:用?\s*(前视|下视)(?:相机|摄像头)?\s*)?"
                         r"(?:拍照|拍(?:摄)?(?:一|1)?张(?:照片|图)?|拍摄照片)[。！!\s]*", text)
    if not match:
        return None
    return "down_rgb" if match[1] == "下视" else "front_rgb"


class CaptureService:
    def __init__(self, runtime):
        self.runtime = runtime
        self._lock = RLock()
        self._records = {}
        self._active = {}
        self._cancels = {}

    def start(self, vehicle, session_id, sensor_id, *, wait_s=8, calibration_id=""):
        if sensor_id not in ("front_rgb", "down_rgb"):
            raise ControlError("invalid_camera", "只能选择前视或下视 RGB 相机")
        if type(wait_s) not in (int, float) or not .5 <= wait_s <= 30:
            raise ControlError("invalid_timeout", "拍摄等待须在 0.5–30 秒内")
        if not isinstance(calibration_id, str) or len(calibration_id) > 256:
            raise ControlError("invalid_camera", "相机标定标识不合法")
        config = self.runtime.config
        if not self.runtime.started:
            raise ControlError("runtime_unavailable", "请先启动 Runtime")
        if not config.capture_source_dir:
            raise ControlError("camera_not_configured", "请先配置拍摄输入目录 capture_source_dir")
        source = Path(config.capture_source_dir).expanduser().resolve()
        if not source.is_dir():
            raise ControlError("camera_spool_missing", "拍摄输入目录不存在或不可访问")
        output = Path(config.capture_output_dir).expanduser().resolve()
        if output == source or output.is_relative_to(source):
            raise ControlError("capture_output_conflict", "拍摄保存目录须独立于相机输入目录")
        now = self.runtime.clock()
        frame = self.runtime.sensors.read(vehicle, sensor_id, "capture")
        admission = camera_readiness(frame, submitted_at=now, calibration_id=calibration_id)
        if admission.state == "rejected":
            raise ControlError(admission.code, admission.message)
        capture_id = uuid.uuid4().hex
        cancel = Event()
        key = vehicle, sensor_id
        with self._lock:
            if key in self._active or len(self._active) >= 8:
                raise ControlError("camera_busy", "该相机已有拍摄任务，或拍摄任务已满")
            if len(self._records) >= 64:
                oldest = next(item for item in self._records if item not in self._active.values())
                self._records.pop(oldest)
            record = {"capture_id": capture_id, "vehicle": vehicle.to_dict(), "session_id": session_id,
                      "sensor_id": sensor_id, "state": "waiting", "reason_code": admission.code,
                      "condition": asdict(admission), "message": "等待拍摄请求之后的新帧。"}
            self._records[capture_id] = record
            self._active[key] = capture_id
            self._cancels[capture_id] = cancel
            record["created_at"] = now
            pending = deepcopy(record)
            Thread(target=self._run, args=(capture_id, key, source, output, now, wait_s, calibration_id, cancel),
                   name="qgc-capture", daemon=True).start()
        return pending

    def list(self, vehicle, session_id):
        with self._lock:
            return [deepcopy(row) for row in reversed(self._records.values())
                    if row["vehicle"] == vehicle.to_dict() and row["session_id"] == session_id]

    def cancel(self, vehicle, session_id, capture_id):
        with self._lock:
            record = self._records.get(capture_id)
            if not record or record["vehicle"] != vehicle.to_dict() or record["session_id"] != session_id:
                raise ControlError("capture_not_found", "当前会话没有这个拍摄任务")
            pending = self._cancels.get(capture_id)
            if pending:
                pending.set()
            return deepcopy(record)

    def stop_all(self):
        with self._lock:
            for cancel in self._cancels.values():
                cancel.set()

    def _update(self, capture_id, **fields):
        with self._lock:
            self._records[capture_id].update(fields)

    def _run(self, capture_id, key, source, output, submitted, wait_s, calibration_id, cancel):
        vehicle, sensor_id = key
        try:
            while self.runtime.started and not cancel.is_set() and self.runtime.clock() - submitted < wait_s:
                frame = self.runtime.sensors.read(vehicle, sensor_id, "capture")
                decision = camera_readiness(frame, submitted_at=submitted, calibration_id=calibration_id)
                self._update(capture_id, condition=asdict(decision), reason_code=decision.code)
                if decision.state == "rejected":
                    raise ControlError(decision.code, decision.message)
                if decision.state == "ready":
                    self._update(capture_id, state="running", message="正在保存新帧")
                    try:
                        path = _save_image(source, output, frame["raw_ref"], capture_id, cancel)
                    except FileNotFoundError:
                        self._update(capture_id, state="waiting", reason_code="image_pending",
                                     message="等待相机把原图写入输入目录")
                    else:
                        self._update(capture_id, state="completed", reason_code="", image_path=str(path),
                                     sample_time=frame["sample_time"], calibration_id=frame.get("calibration_id"),
                                     message=f"照片已保存到 {path}")
                        return
                else:
                    self._update(capture_id, state="waiting", message=decision.message)
                cancel.wait(.1)
            if cancel.is_set() or not self.runtime.started:
                self._update(capture_id, state="cancelled", reason_code="capture_cancelled", message="拍摄任务已取消")
            else:
                self._update(capture_id, state="failed", reason_code="capture_timeout", message="等待新相机帧或原图超时")
        except (OSError, ControlError, ValueError) as exc:
            self._update(capture_id, state="cancelled" if cancel.is_set() else "failed",
                         reason_code=getattr(exc, "code", "capture_failed"),
                         message=str(exc))
        finally:
            with self._lock:
                self._active.pop(key, None)
                self._cancels.pop(capture_id, None)
                result = deepcopy(self._records[capture_id])
            self.runtime._on_event("capture_finished", result)


def _save_image(source, output, raw_ref, capture_id, cancel):
    raw = Path(raw_ref)
    path = (source / raw).resolve()
    extension = path.suffix.lower()
    if not path.is_relative_to(source) or extension not in (".jpg", ".jpeg", ".png"):
        raise ControlError("invalid_capture_source", "原图引用须指向输入目录内的 JPEG 或 PNG")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 20 * 1024 * 1024:
            raise ControlError("invalid_capture_source", "原图须为不超过 20 MiB 的普通文件")
        header = reader.read(8)
        valid = header == b"\x89PNG\r\n\x1a\n" if extension == ".png" else header.startswith(b"\xff\xd8\xff")
        if not valid:
            raise ControlError("invalid_capture_image", "图片格式与文件扩展名不匹配")
        reader.seek(0)
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = output / (capture_id + extension)
        temporary = destination.with_suffix(".pending")
        try:
            with temporary.open("xb") as writer:
                remaining = info.st_size
                while remaining and not cancel.is_set():
                    chunk = reader.read(min(remaining, 65536))
                    if not chunk:
                        break
                    writer.write(chunk)
                    remaining -= len(chunk)
                if not cancel.is_set() and (remaining or reader.read(1)):
                    raise ControlError("capture_changed", "相机文件在读取期间变化")
            if cancel.is_set():
                raise ControlError("capture_cancelled", "拍摄任务已取消")
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination
