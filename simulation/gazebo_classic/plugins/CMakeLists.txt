cmake_minimum_required(VERSION 3.16)
project(qgc_depth_transport LANGUAGES CXX)

find_package(PkgConfig REQUIRED)
pkg_check_modules(GAZEBO REQUIRED IMPORTED_TARGET gazebo)
pkg_check_modules(OGRE REQUIRED IMPORTED_TARGET
    OGRE OGRE-Paging OGRE-Terrain OGRE-RTShaderSystem OGRE-Overlay)
add_library(qgc_depth_transport SHARED depth_transport.cc)
target_compile_features(qgc_depth_transport PRIVATE cxx_std_17)
target_link_libraries(qgc_depth_transport PRIVATE PkgConfig::GAZEBO PkgConfig::OGRE)
