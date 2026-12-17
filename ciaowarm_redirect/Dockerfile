FROM alpine:3.20

RUN apk add --no-cache python3 iptables nftables iproute2 iputils

COPY run.py /run.py

CMD ["python3", "-u", "/run.py"]
