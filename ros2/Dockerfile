# The ROS 2 node in a container, for computers without ROS 2 (Raspberry Pi OS, BlueOS). It talks to the
# opensonar service of the same computer (host network) and publishes its pings as ROS 2 topics.
# Build from the repository root (docs/EMBEDDED.md):
#   docker build -f ros2/Dockerfile -t opensonar-ros .                               (on the Pi itself)
#   docker buildx build --platform linux/arm64 -f ros2/Dockerfile -t opensonar-ros --load .   (from a PC)
# Run (the service already running on the host, `opensonar-server`):
#   docker run -d --restart unless-stopped --network host --ipc host --name opensonar-ros opensonar-ros
FROM ros:humble-ros-base
RUN apt-get update && apt-get install -y --no-install-recommends python3-zmq python3-numpy \
    && rm -rf /var/lib/apt/lists/*
COPY ros2/opensonar_msgs /ws/src/opensonar_msgs
COPY ros2/opensonar_ros /ws/src/opensonar_ros
RUN . /opt/ros/humble/setup.sh && cd /ws && colcon build --event-handlers console_direct- \
    && rm -rf build log src
RUN sed -i '/setup.bash" --/a source "/ws/install/setup.bash" --' /ros_entrypoint.sh
# Raw pings, beam frames, info and diagnostics; no image (a Pi makes images slowly: the topside can make
# them from the raw pings). Any parameter can be changed with more `-p name:=value` after the image name.
CMD ["ros2", "run", "opensonar_ros", "sonar_node", "--ros-args", "-p", "start_service:=false", \
     "-p", "publish_image:=false", "-p", "source:=192.168.1.45"]
