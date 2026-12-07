FROM python:3.13.18-slim-bookworm@sha256:281d39ff02e3b389401586134ff9e6572954687822a58055ec07a60ded4e0b7f

RUN /usr/local/bin/python3 --version && /usr/bin/timeout --version
USER 10001:10001
WORKDIR /tmp
ENTRYPOINT ["/usr/local/bin/python3", "-I", "-B"]
CMD ["--version"]
