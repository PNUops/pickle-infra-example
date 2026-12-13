# Lightsail SSH relay (user-provisioned)

The external relay that gives users a stable public `:22` without any
campus-inbound port. **Not created by this repo's scripts** — the operator
provisions the AWS Lightsail instance (Seoul, Debian 13 (trixie), static public
IPv4, ~$5/mo) and applies the two templates here. Topology, transport IPs, and the
PROXY-protocol trust rule are described below; the relay's assigned public IP is
recorded with the operator (it fills the `ssh.example.ac.kr` A record).

## Topology

```
user ── :22 ──▶ HAProxy (mode tcp, send-proxy-v2)
                     │  100.64.0.2:22 over WireGuard
                     ▼
        WireGuard wg0 = 100.64.0.1/30  (ListenPort 51820)
                     │  outbound-initiated tunnel (campus dials out; relay has
                     ▼  no Endpoint — the campus peer roams in from behind NAT)
        sshgw LXC 100.64.0.2  →  sshgw-proxyfront :22  →  sshpiperd  →  VM
```

릴레이가 WireGuard **listener**이고 캠퍼스 sshgw가 `PersistentKeepalive`를 유지하며
릴레이의 공개 `:51820`으로 연결합니다. HAProxy는 **PROXY v2** 헤더에 실제 클라이언트 IP를
담습니다. sshgw 방화벽은 `wg0`의 릴레이 피어 `100.64.0.1`에서 오는 `:22` 연결만
허용하며, shim은 유효한 PROXY v2 헤더가 없는 연결을 SSH 배너 없이 끊습니다. 헤더가
잘못되거나 송신자가 릴레이 피어가 아니면 TCP 송신자 IP를 클라이언트 IP로 대신 신뢰하지
않고 연결을 끊습니다. 내부 브리지에서 직접 연결하거나 비허용 송신자가 헤더를 위조한
경우와 릴레이 피어가 손상된 헤더를 보낸 경우도 거부되는지 확인해야 합니다.

## Bring-up (after the instance exists)

1. Open **TCP 22** and **UDP 51820** in the Lightsail public firewall for the
   SSH relay. Keep the instance's own admin SSH on a **different** port.
2. `apt-get install -y wireguard-tools haproxy`.
3. `wireguard/wg0.conf.template` → `/etc/wireguard/wg0.conf`: generate the
   relay keypair (`wg genkey | tee privkey | wg pubkey > pubkey`), fill
   `PrivateKey` and the sshgw peer `PublicKey` (printed by
   `create-sshgw-lxc.sh`). Give the relay **public** key + the relay's public
   IP back to the campus side to fill the `[Peer]` block in the sshgw
   `/etc/wireguard/wg0.conf`. `systemctl enable --now wg-quick@wg0`.
4. `haproxy/haproxy.cfg.template` → `/etc/haproxy/haproxy.cfg`;
   `systemctl enable --now haproxy`.
5. Point `ssh.example.ac.kr` (A record, DNS-only — a CDN cannot proxy SSH) at the relay public
   IP — only after end-to-end verification.

WireGuard keys live in `/etc/wireguard/` on each side (mode 600); the AWS/relay
SSH key is held by the operator on pve-node. Never commit any of these values.

## LLM HTTPS와 인증서 갱신 중계

`pickle-llm-relay.service`는 같은 인스턴스에서 SSH용 HAProxy와 별도로 동작해요.
공인 IPv4 TCP 443은 `llm.example.ac.kr` SNI의 TLS를 캠퍼스 오리진
`203.0.113.10:443`으로 그대로 전달해요. 오리진이 TLS를 종료하고 인증서를 제시해요.
오리진에는 릴레이 IP가 접속 주소로 보이고, 원래 접속 IP는 릴레이의 시스템 저널에 남아요.

TCP 80은 `llm.example.ac.kr`의 정확한 HTTP-01 챌린지 경로만 기존 오리진 `:80`으로
전달해요. 운영 Certbot이 쓰는 webroot와 갱신 타이머는 캠퍼스에 있어요.

1. 기존 80·443 리스너와 Lightsail IPv4 방화벽 규칙, DNS 원본 값과 TTL을 확인해요.
2. `lightsail/haproxy/pickle-llm-relay.cfg`를 `/etc/haproxy/pickle-llm-relay.cfg`에,
   `lightsail/systemd/pickle-llm-relay.service`를 `/etc/systemd/system/`에 root 소유
   모드 0644로 설치해요. `haproxy -c -f /etc/haproxy/pickle-llm-relay.cfg`와
   `systemd-analyze verify /etc/systemd/system/pickle-llm-relay.service`를 통과한 뒤
   `systemctl daemon-reload`, `systemctl enable --now pickle-llm-relay.service`를 실행해요.
3. Lightsail의 IPv4 TCP 80·443을 열고, 외부에서 `curl --resolve`로 공인 릴레이 IP
   `198.51.100.10`을 지정해요. `https://llm.example.ac.kr/v1/models`의 TLS, 인증서 지문과
   무인증 401을 오리진 직접 접속 결과와 비교해요. 운영 webroot의 임시 챌린지 파일은
   HTTP 80에서 읽은 본문까지 대조한 뒤 지워요. SSH 22도 새 연결로 확인해요.
4. 검증이 통과하면 `llm.example.ac.kr`의 A 레코드를 릴레이 IP로 바꿔요. 권한 서버와
   외부 리졸버 응답, DNS 강제 지정 없이 HTTPS를 확인해요. 운영 Certbot에서
   `certbot renew --cert-name llm.example.ac.kr --dry-run`으로 HTTP-01 갱신을 검증해요. 실패하면
   A 레코드와 `dns-llm` 감시 항목의 기대 주소를 전환 전 값으로 복구해요.
   DNS 캐시에 릴레이가 남는 동안 서비스가 응답할 수 있으면 최소 기존 TTL 동안
   릴레이를 유지해요. 권한 DNS와 감시 결과가 원복 값을 확인하는지 검증해요.
