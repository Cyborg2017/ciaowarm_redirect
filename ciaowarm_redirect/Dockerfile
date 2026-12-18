FROM alpine:3.20

RUN apk add --no-cache python3 iptables iproute2 iputils conntrack-tools
# Best effort: ensure the legacy backend binary exists for backend detection
RUN apk add --no-cache iptables-legacy || true

COPY run.py /run.py

CMD ["python3", "-u", "/run.py"]
