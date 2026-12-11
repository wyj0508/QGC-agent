#include <chrono>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <functional>
#include <memory>
#include <string>

#include <gazebo/common/Image.hh>
#include <gazebo/gazebo.hh>
#include <gazebo/msgs/msgs.hh>
#include <gazebo/rendering/DepthCamera.hh>
#include <gazebo/sensors/DepthCameraSensor.hh>
#include <gazebo/sensors/CameraSensor.hh>
#include <gazebo/transport/transport.hh>

namespace gazebo
{
class QgcDepthTransport final : public SensorPlugin
{
  public: void Load(sensors::SensorPtr source, sdf::ElementPtr config) override
  {
    if (config->HasElement("frame_file"))
      frameFile = config->Get<std::string>("frame_file");
    sensor = std::dynamic_pointer_cast<sensors::DepthCameraSensor>(source);
    auto rgb = std::dynamic_pointer_cast<sensors::CameraSensor>(source);
    if (!sensor && rgb && rgb->Camera())
    {
      connection = rgb->Camera()->ConnectNewImageFrame(
          [this](const unsigned char *data, unsigned int width, unsigned int height,
                 unsigned int, const std::string &format)
          {
            if (format == "R8G8B8")
              SaveFrame(data, width, height, 3);
          });
      return;
    }
    if (!sensor || !sensor->DepthCamera() || !config->HasElement("topic"))
    {
      gzerr << "QGC depth transport requires a rendered depth camera and a topic\n";
      return;
    }
    node.reset(new transport::Node);
    node->Init(sensor->WorldName());
    publisher = node->Advertise<msgs::ImageStamped>(config->Get<std::string>("topic"), 2);
    connection = sensor->DepthCamera()->ConnectNewDepthFrame(
        [this](const float *data, unsigned int width, unsigned int height,
               unsigned int, const std::string &) { Publish(data, width, height); });
  }

  private: void SaveFrame(const void *data, uint32_t width, uint32_t height, size_t pixelSize)
  {
    using namespace std::chrono;
    const auto now = steady_clock::now();
    if (frameFile.empty() || now - lastFrame < milliseconds(150))
      return;
    lastFrame = now;
    const uint64_t stamp = duration_cast<nanoseconds>(now.time_since_epoch()).count();
    const std::string temporary = frameFile + ".tmp";
    std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
    output.write(reinterpret_cast<const char *>(&stamp), sizeof(stamp));
    output.write(reinterpret_cast<const char *>(&width), sizeof(width));
    output.write(reinterpret_cast<const char *>(&height), sizeof(height));
    output.write(static_cast<const char *>(data), width * height * pixelSize);
    output.close();
    if (output)
      std::rename(temporary.c_str(), frameFile.c_str());
  }

  private: void Publish(const float *data, unsigned int width, unsigned int height)
  {
    SaveFrame(data, width, height, sizeof(float));
    if (!publisher->HasConnections())
      return;
    msgs::ImageStamped message;
    msgs::Set(message.mutable_time(), sensor->LastMeasurementTime());
    auto *image = message.mutable_image();
    image->set_width(width);
    image->set_height(height);
    image->set_pixel_format(common::Image::R_FLOAT32);
    image->set_step(width * sizeof(float));
    image->set_data(reinterpret_cast<const char *>(data), width * height * sizeof(float));
    publisher->Publish(message);
  }

  private: std::string frameFile;
  private: std::chrono::steady_clock::time_point lastFrame;
  private: sensors::DepthCameraSensorPtr sensor;
  private: transport::NodePtr node;
  private: transport::PublisherPtr publisher;
  private: event::ConnectionPtr connection;
};
GZ_REGISTER_SENSOR_PLUGIN(QgcDepthTransport)
}
