FROM alpine:3.20

RUN apk add --no-cache python3 iptables iproute2 iputils conntrack-tools

COPY run.py /run.py

CMD ["python3", "-u", "/run.py"]
