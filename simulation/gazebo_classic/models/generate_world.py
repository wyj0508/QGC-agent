"""Add optional sensor outputs to the built PX4 Classic Iris model."""

import argparse
import os
from pathlib import Path
import xml.etree.ElementTree as ET


def node(parent, tag, value=None, **attrs):
    child = ET.SubElement(parent, tag, attrs)
    if value is not None:
        child.text = str(value)
    return child


def sensor(link, name, kind, pose, rate):
    element = node(link, "sensor", name=name, type=kind)
    node(element, "pose", pose)
    node(element, "always_on", "true")
    node(element, "update_rate", rate)
    return element


def ray(link, name, pose, rate, horizontal, vertical, maximum):
    element = sensor(link, name, "ray", pose, rate)
    config = node(element, "ray")
    scan = node(config, "scan")
    for axis, values in (("horizontal", horizontal), ("vertical", vertical)):
        section = node(scan, axis)
        samples, minimum, angle_max = values
        for field, value in (("samples", samples), ("resolution", 1),
                             ("min_angle", minimum), ("max_angle", angle_max)):
            node(section, field, value)
    limits = node(config, "range")
    for key, value in (("min", 0.08), ("max", maximum), ("resolution", 0.01)):
        node(limits, key, value)


def camera(link, name, kind, pose, directory):
    element = sensor(link, name, kind, pose, 15 if kind == "depth" else 20)
    camera_config = node(element, "camera")
    node(camera_config, "horizontal_fov", 1.8 if name == "down_rgb" else 1.2)
    resolution = node(camera_config, "image")
    node(resolution, "width", 320 if kind == "depth" else 640)
    node(resolution, "height", 240 if kind == "depth" else 480)
    node(resolution, "format", "R8G8B8")
    limits = node(camera_config, "clip")
    node(limits, "near", 0.1)
    node(limits, "far", 30)
    plugin = node(element, "plugin", name=f"{name}_transport", filename="libqgc_depth_transport.so")
    node(plugin, "frame_file", directory / f"{name}.frame")
    if kind == "depth":
        node(plugin, "topic", "~/iris/base_link/front_depth/image")


def marker(world, marker_id, pose, grid):
    model = node(world, "model", name=f"aruco_{marker_id}")
    node(model, "static", "true")
    node(model, "pose", pose)
    link = node(model, "link", name="panel")
    cell = .8 / 6

    def tile(name, x, y, z, size, color):
        visual = node(link, "visual", name=name)
        node(visual, "pose", f"{x} {y} {z} 0 0 0")
        box = node(node(visual, "geometry"), "box")
        node(box, "size", f"{size} {size} .001")
        material = node(visual, "material")
        node(material, "ambient", color)
        node(material, "diffuse", color)
        node(material, "emissive", color)
        node(visual, "cast_shadows", "false")

    tile("white_quiet_zone", 0, 0, 0, .8 + 2 * cell, "1 1 1 1")
    tile("black_marker", 0, 0, .002, .8, "0 0 0 1")
    for row, bits in enumerate(grid):
        for col, bit in enumerate(bits):
            if bit == "1":
                tile(f"cell_{row}_{col}", (col - 2.5) * cell, (2.5 - row) * cell,
                     .004, cell, "1 1 1 1")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_model", type=Path)
    parser.add_argument("world_template", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    model = ET.parse(args.base_model).getroot().find("model")
    link = model.find("link[@name='base_link']") if model is not None else None
    if link is None:
        parser.error("The generated Iris SDF must contain model/ link base_link")
    enabled = {}
    for name in ("IMU", "LIDAR_3D", "GROUND_RANGE", "DEPTH_CAMERA", "FRONT_RGB", "DOWN_RGB", "GPS"):
        flag = os.environ.get(name, "1")
        if flag not in ("0", "1"):
            parser.error(f"{name} must be 0 or 1")
        enabled[name] = flag == "1"
    if enabled["IMU"]:
        node(sensor(link, "qgc_imu", "imu", "0 0 0 0 0 0", 100), "topic", "imu")
    if enabled["LIDAR_3D"]:
        ray(link, "lidar_3d", "0 0 0.23 0 0 0", 10, (360, -3.14159, 3.14159), (16, -.26, .26), 30)
    if enabled["GROUND_RANGE"]:
        ray(link, "ground_range", "0 0 -0.08 0 1.5707963 0", 30, (1, 0, 0), (1, 0, 0), 25)
    if enabled["DEPTH_CAMERA"]:
        camera(link, "front_depth", "depth", "0.24 0 0.04 0 0 0", args.output.resolve().parent)
    if enabled["FRONT_RGB"]:
        camera(link, "front_rgb", "camera", "0.24 0.06 0.04 0 0 0", args.output.resolve().parent)
    if enabled["DOWN_RGB"]:
        camera(link, "down_rgb", "camera", "0 0 -0.08 0 1.5707963 0", args.output.resolve().parent)
    if enabled["GPS"]:
        node(sensor(link, "qgc_gps", "gps", "0 0 0.12 0 0 0", 5), "topic", "fix")
    pose = model.find("pose")
    if pose is None:
        pose = node(model, "pose")
    pose.text = "0 0 0.83 0 0 0"
    world = ET.parse(args.world_template)
    scene = world.getroot().find("world")
    scene.append(model)
    if enabled["FRONT_RGB"]:
        marker(scene, 23, "4.5 0 2.2 0 -1.5707963 0",
               ("000000", "011010", "011010", "010000", "000100", "000000"))
    if enabled["DOWN_RGB"]:
        marker(scene, 7, "0 0 .015 0 0 0",
               ("000000", "011000", "001000", "011110", "000100", "000000"))
    ET.indent(world)
    world.write(args.output, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    main()
