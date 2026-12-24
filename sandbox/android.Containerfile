# Android build sandbox for crewforge (profile `android` in sandbox/profiles.yaml).
# Build: scripts/sandbox-images.sh build android
# Other preinstalled SDK versions: scripts/sandbox-images.sh build android --build-arg ANDROID_PLATFORM=35 \
#                                    --build-arg BUILD_TOOLS=35.0.0
# The profile copies this SDK to a writable workspace cache on first use, so Gradle can add the
# packages a project needs on a build with network; what is preinstalled here only saves downloads.
ARG JDK=17
FROM docker.io/library/eclipse-temurin:${JDK}-jdk

ARG CMDLINE_TOOLS=17093898
ARG ANDROID_PLATFORM=36
ARG BUILD_TOOLS=36.0.0

ENV ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk
ENV PATH=${PATH}:${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git unzip \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p ${ANDROID_HOME}/cmdline-tools \
 && curl -fsSL -o /tmp/cmdline-tools.zip \
      "https://dl.google.com/android/repository/commandlinetools-linux-${CMDLINE_TOOLS}_latest.zip" \
 && unzip -q /tmp/cmdline-tools.zip -d ${ANDROID_HOME}/cmdline-tools \
 && mv ${ANDROID_HOME}/cmdline-tools/cmdline-tools ${ANDROID_HOME}/cmdline-tools/latest \
 && rm /tmp/cmdline-tools.zip

RUN yes | sdkmanager --licenses > /dev/null \
 && sdkmanager --install "platform-tools" "platforms;android-${ANDROID_PLATFORM}" "build-tools;${BUILD_TOOLS}" \
 && chmod -R a+rX ${ANDROID_HOME}

WORKDIR /workspace
