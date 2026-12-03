ARG RUN_IMAGE=python:3.12-slim
FROM ${RUN_IMAGE}
COPY app.py /app.py
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["python3", "-B", "/app.py"]
