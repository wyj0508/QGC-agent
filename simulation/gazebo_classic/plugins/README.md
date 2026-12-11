# Gazebo Classic 深度话题

`depth_transport.cc` 订阅 Gazebo 渲染器的深度帧回调，把单通道浮点深度发布为 `gazebo.msgs.ImageStamped`。启用深度相机时由启动脚本构建并加载。
