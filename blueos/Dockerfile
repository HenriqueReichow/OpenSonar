# BlueOS extension: the opensonar service and its web page, recordings in /usr/blueos/extensions/opensonar.
# Build from the repository root (docs/EMBEDDED.md):
#   docker buildx build --platform linux/arm64,linux/arm/v7 -f blueos/Dockerfile -t USER/blueos-opensonar:4.3.0 --push .
FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1

COPY pyproject.toml README.md /src/
COPY src /src/src
RUN pip install --no-cache-dir "/src[server]" && rm -rf /src
COPY blueos/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

WORKDIR /data
EXPOSE 9450 4545 4546

LABEL version="4.3.0"
LABEL type="device-integration"
LABEL tags='["sonar", "imaging-sonar", "recording", "data-collection"]'
LABEL authors='[{"name": "Henrique Reichow", "email": "reichowhenrique@gmail.com"}]'
LABEL company='{"about": "Open software for imaging sonars", "name": "opensonar", "email": "reichowhenrique@gmail.com"}'
LABEL readme="https://raw.githubusercontent.com/HenriqueReichow/OpenSonar/master/docs/EMBEDDED.md"
LABEL links='{"github": "https://github.com/HenriqueReichow/OpenSonar"}'
LABEL requirements="core >= 1.1"
# host network: multicast discovery of the sonar, and the service ports for a topside `opensonar gui --host`
LABEL permissions='{\
  "HostConfig": {\
    "NetworkMode": "host",\
    "Binds": ["/usr/blueos/extensions/opensonar:/data"]\
  }\
}'

ENTRYPOINT ["/entrypoint.sh"]
