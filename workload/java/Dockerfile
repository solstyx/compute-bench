ARG BUILD_IMAGE=eclipse-temurin:11-jdk
ARG RUN_IMAGE=eclipse-temurin:11-jre
FROM ${BUILD_IMAGE} AS build
WORKDIR /src
COPY ComputeWorkload.java .
RUN javac --release 8 -d /app ComputeWorkload.java
FROM ${RUN_IMAGE}
COPY --from=build /app /app
ENV JAVA_TOOL_OPTIONS="-XX:+UseG1GC"
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["java", "-cp", "/app", "ComputeWorkload"]
