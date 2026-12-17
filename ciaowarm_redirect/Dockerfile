FROM alpine:3.20

RUN apk add --no-cache python3 iptables iproute2 iputils

COPY run.py /run.py
COPY integration /integration

CMD ["python3", "-u", "/run.py"]
