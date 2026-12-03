ARG BUILD_IMAGE=golang:1.25
FROM ${BUILD_IMAGE} AS build
WORKDIR /src
COPY go.mod main.go ./
RUN CGO_ENABLED=0 go build -trimpath -o /workload .
FROM scratch
COPY --from=build /workload /workload
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/workload"]
