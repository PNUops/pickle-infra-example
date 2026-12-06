# 호스트와 플랫폼, 학생 CPU 경계

`scripts/cpu-isolation.py`는 Proxmox VE 9.2.11, 커널 `7.0.14-15-pve`와
`7.0.14-32-pve`, systemd 257을 지원 대상으로 제한해요. 정책으로 지정한 실제 버전과
설치 코드의 SHA-256, 완전한 SMT topology를 시작 전과 부팅 적용 전에 대조해요.
기본 작업은 새 후보 생성과 읽기 조회예요.
원본의 `INSTALL_REVIEWED=False`, `APPLY_REVIEWED=False`는 유지하며, 설치와 적용은
독립 검토를 마친 실행 사본과 **실제 운영자가 승인한 시작과 종료 시각**이 있어야 해요.
이 문서나 예시의 숫자가 실행 승인을 대신하지 않아요.

## CPU와 admission의 단위

같은 socket의 물리 core 0·1 전체 SMT pair는 host에, core 2–5 전체 pair는 플랫폼에,
나머지 core 전체 pair는 학생 영역에 둬요. CPU 번호에 일정한 offset이 있다고
가정하지 않고 sysfs `core_id`, `physical_package_id`, `thread_siblings_list`를 대조해요.
단일 socket과 core당 online thread 2개, 전체 core 목록이 정확히 일치해야 해요.

host는 2물리 core/4thread, 플랫폼은 4물리 core/8thread예요. 여러 플랫폼 CT가 같은
플랫폼 core를 공유할 수 있지만 각 CT의 명시적 mask는 온전한 SMT pair여야 해요.
예시의 CT는 기존 `cores: 2` 또는 `cores: 4` 값을 유지해요. 실제 배치는 CT별 config를
다시 읽어 정하고, 이미 정의된 사용자 cpuset은 자동 교체하지 않아요.

노드 등록의 schema 2 수식은 그대로예요.

`(physical.cpu_threads - reserved.cpu_threads) × allocation_ratio - committed_vcpu`

`reserve_cpu_threads=12`에는 host 4와 플랫폼 8을 합쳐요. 비율 2는 학생 영역에만
적용해요. 이미 플랫폼 DB가 합산하는 학생 VM은 `committed_vcpu`에 넣지 않아요.
보존할 외부 시험 VM만 별도로 commit해요. 예를 들어 물리 24/32thread, 외부 5/3vCPU이면
학생 admission은 19/37vCPU예요. 플랫폼 CT의 vCPU를 별도 commit에 다시 넣지 마세요.
RAM과 디스크 예약량과 실제 `cpu_threads` 컬럼의 물리 총량은 유지해요.

## 생성과 읽기 검증

`examples/cpu-isolation.json`을 환경별 보호 파일로 복사하고 실제 node, CT 분류와 설치된
PVE 라이브러리의 SHA-256을 넣어 주세요. 예시의 0 해시와 review 문구는 실제 증거가 아니에요.
정책 schema 1은 `expected_kernel` 하나만 허용해요. 검토한 두 커널을 전환 중 함께 허용해야
하면 schema 2에서 `expected_kernel_alternatives` 배열에 다른 한 버전을 기재해요. 예를 들어
현재 `7.0.14-15-pve`의 대체 버전은 `["7.0.14-32-pve"]`예요. 이 전환에서
`expected_pve_release`는 `9.2.11`로 유지하며, PVE 버전 변경은 별도로 검증해요.
`clone_inheritance_review_ref`는 **그 SHA의 설치된** clone 코드가 hook을 상속하는지 확인한
독립 검토 기록이에요. 소스 조회만으로 clone의 실행 결과나 I/O 부하 검증을 주장하지 않아요.
복구 CT는 `parked_ct_ids`에 명시하고 반드시 stopped/onboot 0이어야 해요.
새로운 미분류 LXC가 나타나면 먼저 분류를 확인해요.

PVE host root에서 실행해요. 파일은 root 소유 보호 경로에 두고 기존 출력 파일은 보존해요.

```bash
python3 scripts/cpu-isolation.py collect \
  --policy /root/cpu-isolation.json --output /root/cpu-isolation-before.json
python3 scripts/cpu-isolation.py render \
  --policy /root/cpu-isolation.json \
  --inventory /root/cpu-isolation-before.json \
  --inventory-sha256 '<실제 출력 SHA-256>' --output /root/cpu-isolation-candidate
```

`render`는 5분 이내의 inventory, 전체 topology와 PVE 코드 pin, guest 분류를 확인하고
새 디렉터리에 후보만 만들어요. `collect`는 조회 결과 파일 하나를 새로 쓰며 host 설정을
바꾸지 않아요. 명령 stderr, 프로세스 env와 guest config 본문은 출력하지 않아요.

적용 후 `check --output`은 전체 읽기 observation을 새 보호 파일에 기록하고,
그 canonical SHA와 thread inventory canonical SHA, 보호 authority SHA에 묶인
`pve-cpu-isolation-native-v1` 결과를 출력해요. authority는 실행 승인 참조이며 native 사실
증거를 대신하지 않아요.

```bash
python3 /usr/local/libexec/pickle-cpu-isolation.py check \
  --output /root/cpu-isolation-after.json
```

## 영속 후보와 시작 경계

- `system.slice`, `user.slice`, `init.scope`의 `AllowedCPUs`와 root의 `lxc.monitor`,
  `lxc.pivot` mask는 host thread 4개를 사용해요.
- `/lxc`는 플랫폼 thread 8개의 **normal** `root` partition이에요.
  requested와 exclusive, exclusive.effective, effective가 모두 그 집합과 일치해야 해요.
  `isolated`나 `root invalid (...)`는 받지 않아요. normal partition의 scheduler
  load balancing은 유지해요.
- CT config에 `lxc.cgroup2.cpuset.cpus`를 추가해요. 설치된 pvestatd가 이 명시적 설정을
  자동 재배치 대상에서 제외하는 코드도 SHA로 고정해요. payload `/lxc/<ctid>/ns`와
  실제 thread mask를 별도로 조회해요.
- `qemu.slice`의 `AllowedCPUs`와 cpuset 상속은 학생 집합을 모든 자식 scope의 상한으로
  제한해요. 현재의 모든 QEMU와 템플릿에 동일한 root 실행 hook을 연결해요.
- `pickle-cpu-isolation.service`는 `pve-cluster` 뒤, `pve-guests`와 `qemu.slice` 전에 부모 경계를
  준비해요. LXC는 매 시작의 `ExecStartPre`, enrolled QEMU는 PVE의 매 `pre-start` hook에서
  읽기 검증을 다시 수행해요. invalid partition과 mask/topology drift, 미분류 CT, 빠진 hook은
  시작 전에 실패해요. `RemainAfterExit=yes` 자체는 매 VM 검증이나 runtime 감시가 아니에요.

PVE의 hook은 config에 연결된 guest만 검사해요. **임의의 특권 관리자가 새 hook 없는
QEMU config를 직접 만드는 것까지 막는 글로벌 PVE hook은 없어요.** 일반 API clone의
범위는 모든 카탈로그 템플릿에 hook이 있고, 정확한 clone 코드와 실제 owned clone에서
상속을 검증한 뒤에만 인정해요. 새 템플릿은 enrollment 전 활성화하지 않아요.
다른 node로 이동하기 전에도 같은 executable과 정책, hook volume과 CPU 경계를 확인해야 해요.

같은 클러스터의 라이브 마이그레이션에서는 대상 `pre-start` 시점에 VM 설정의 소유자가
아직 source 노드예요. 대상 노드의 전체 CPU 검증을 유지하고, PVE가 전달한 source가 같은
클러스터의 유일한 QEMU 설정 소유자인지 확인해요. 원본 설정이 PVE가 읽은 digest와 일치하고
`migrate` lock과 등록된 hook이 있어야 해요. 템플릿이거나 source VM이 실행 중이 아니거나
affinity가 대상 학생 CPU 영역을 벗어나면 시작을 거부해요. 같은 source 노드와 VMID의
활성 `qmigrate` 작업이 정확히 하나 있고 해당 UPID의 worker가 실행 중인지 확인한 뒤,
설정 소유자와 원본 바이트를 다시 읽어요. 일반 기동은 대상 노드에 등록된 VM 설정을 요구해요.

local storage는 기존 dir `/var/lib/vz`와 모든 기존 content를 보존한 채 `snippets` 한 종류를
CAS digest 아래 추가해요. 새 실행 파일은
`/var/lib/vz/snippets/pickle-cpu-isolation-hook.py`이고 mode는 0755, 소유자는 root예요.
기존 hook과 cpuset, control unit, enable link가 있으면 설치를 거부해요.
기존 drop-in은 `pve-guests.service.d/example-production-network.conf` 한 파일만
SHA `4bd160888cfc1743de5f7fd89b59b9dbba37ddd10080506fd03b95a0868e587e`,
root:root 소유와 0600 권한, 단일 링크 조건으로 허용해요. 필수 network dependency의 원래
바이트와 inode, mtime/ctime, 소유, mode를 읽기 inventory에 묶고, 설치 전 재조회 및
설치/enable/activation 뒤에 보존됐는지 확인해요. 이 파일을 교체하거나
CPU manifest의 새 파일로 생성하지 않아요. 다른 기존 override와 내용, 권한과
설치 중 추가된 override는 거부해요. 기존 network 파일이 없으면 임의로
만들지 않아요. 실패한 이전 시도와 프로그램, before 자료는 보존하고, 보완한
프로그램에는 새 stage와 새 native inventory를 사용해요.
PVE GET의 storage content CSV는 같은 capability 집합이어도 순서가 달라질 수
있어요. 읽기 projection은 기존 네 종류 또는 그 집합에 `snippets`를 더한
경우에만 순서를 정렬해요. 중복과 누락, 다른 capability, 문자열 아닌 값은
거부하며 digest, raw `storage.cfg` SHA와 다른 설정 필드는 그대로 CAS 비교해요.

## 학생 child controller 유지

마지막 QEMU가 중지되면 systemd는 `qemu.slice`의 child controller를 회수할 수
있어요. slice 자체의 `AllowedCPUs`와 effective mask가 학생 집합이어도
`cgroup.subtree_control`은 비게 돼요. 기존 pre-start는 이 상태를 성공으로
취급하지 않아요. `examples/pickle-student-cpu-controller.service.template`은 학생
집합의 idle process 하나를 같은 slice에 두어 child cpuset 요구를 유지해요.

템플릿의 `{student_cpus}`는 **현재 native topology에서 산출한 `masks.student`의
정확한 문자열**로 채워요. 온전한 SMT pair 분류와 현 policy를 다시 검증하고,
CPU 번호 offset이나 문서의 범위를 실제값으로 대신하지 마세요. 압축 범위와
나열형이 같은 집합을 나타내더라도 검토된 배치의 문자열과 바이트를 그대로 사용해요.
이 템플릿은 설치 프로그램이 아니며 기존 `cpu-isolation.py`의 정책과 프로그램, 설치
manifest를 바꾸거나 부모 cpuset을 직접 적용하지 않아요.

unit은 `Type=exec`, `Slice=qemu.slice`, 같은 학생 `AllowedCPUs`,
`ExecStart=/usr/bin/sleep infinity`, `Restart=always`를 사용해요.
기존 CPU unit에 `Requires`와 `After`를 두고, `pve-guests.service`보다 먼저
시작해요. `WantedBy=multi-user.target pve-guests.service`가 만드는 두 `.wants`
링크만 추가해요. `pve-guests.service`의 강한 `Requires`로 연결하면 controller의
수동 정지가 PVE의 `stopall`로 전파될 수 있으므로 `.requires` 링크를 만들지 않아요.
CPU unit → qemu slice → 학생 controller → PVE guest 시작 순서이며,
기존 CPU oneshot의 `RemainAfterExit`나 준비 기록으로 실제 프로세스 관측을 대신하지 않아요.

별도 승인된 창에서 다음을 먼저 확인해요.

- 기존 CPU unit의 enabled/active 상태, 원래 policy와 프로그램, hook, guest/storage
  config와 설치 기록의 SHA와 소유와 mode, inode, mtime/ctime가 일치해요.
- QEMU guest와 numeric scope, process, 전체 thread가 모두0이고, parent의 direct
  process도0이에요. 학생 requested/effective mask와 플랫폼 exclusive root,
  host mask를 actual 읽기 자료로 확인해요. unknown child나 task, 미분류 guest는 거부해요.
- 새 unit 파일, runtime unit과 override, drop-in과 같은 이름의 enable/alias 링크가
  없고, 새 별도 소유 디렉터리와 시도 namespace도 없어요. 기존 파일을 교체하지 않아요.
- source가 운영 중인 준비 단계라면 실제 source 상태를 다시 관측해요. 이 과정이
  source 동결과 서비스 정지, 운영 DB 쓰기, 공개 진입 전환을 허용하지 않아요.

새 후보는 root 소유 보호 경로에 만들고 unit 문법을 검증해요. 기존 후보와 실패
자료를 재사용하거나 덮어쓰지 않아요.

```bash
systemd-analyze verify /root/new-student-controller/pickle-student-cpu-controller.service
```

독립 검토와 실제 node와 unit/program SHA, 새 nonce, UTC 시작/종료를 묶은 승인 아래에서
unit을 root:root 소유와 0644 권한으로 **exclusive 배치**하고, 원본 inventory와 소유 기록은
`/etc/pickle/student-cpu-controller/<새 nonce>/`의 root:root 소유의 0700 디렉터리 안에
0600으로 보존해요. 승인된 새 unit만 start/enable하며 기존 CPU unit과 guest를
재시작하지 않아요. 아래 명령은 보호 배치와 모든 선행 검사를 완료한 뒤의 순서예요.

```bash
systemctl daemon-reload
systemctl start pickle-student-cpu-controller.service
# Complete process ownership and whole-CPU verification before enabling.
systemctl enable pickle-student-cpu-controller.service
```

다음 읽기 검증은 단순 `active` 응답과 구분해요.

- 실제 MainPID와 프로세스 birth, 실행 파일, argv, cgroup이 소유한 sleep process와
  일치하고, 해당 unit의 모든 실제 TID affinity가 학생 집합 안에 있어요.
- `qemu.slice` child cpuset과 requested/effective mask가 유효하며 기존 전체 CPU
  검증, normal root partition과 원래 파일/guest/storage 메타데이터 보존이 통과해요.
- unit 바이트와 실제 fragment/drop-in, root 소유와 mode를 대조하고 정확한
  `multi-user.target.wants`와 `pve-guests.service.wants` 두 링크만 같은 unit을 가리켜요.
- enable 뒤에도 같은 실제 owner와 원래 상태를 다시 조회하고 별도 완료 기록을
  남겨요. 타임아웃이나 unknown PID, 추가 alias, CAS 불일치는 partial로 보존하며 자동 replay하지 않아요.

```bash
systemctl show pickle-student-cpu-controller.service \
  -p MainPID -p ControlGroup -p FragmentPath -p DropInPaths -p ActiveState -p UnitFileState
python3 /usr/local/libexec/pickle-cpu-isolation.py check \
  --output /root/new-student-controller-after.json
```

같은 승인 정책의 영속 unit은 새 guest가 없는 동안에도 학생 controller를 유지해요.
그 사실만으로 reboot과 첫 정상 clone, 새 io-wq/vhost, I/O 부하 검증을 완료했다고
기록하지 마세요. 이전 mask를 저장한 io-wq context나 새로운 escape는 실제 TID
census에서 거부하고 원래 관측을 보존해요. projection으로 특정 원인을 분류한
결과는 actual 전체 검증이나 CPU readiness가 아니에요.

원복은 별도의 현재 승인 창과 실제 QEMU0, completed ownership, 변경없는 unit
바이트/stat과 두 링크, 현재 PID/birth/cgroup을 모두 확인한 뒤에만 자기 unit을
stop/disable하고 회수해요. 다른 alias가 있거나 현재 PID가 달라졌으면 자동
원복하지 않아요. `.wants` 관계를 유지하므로 이 정리가 PVE 전체 guest 정지로
전파되지 않아요. 원래 empty parent와 기존 CPU/guest/storage 상태를 다시
대조하며 완료와 실패 기록은 보존해요. 기존 policy와 프로그램, 설치 manifest와
source는 이 원복의 대상이 아니에요.

child controller 수명주기는 [systemd 257 cgroup 구현](https://github.com/systemd/systemd/blob/v257/src/core/cgroup.c),
의존성과 enable 링크는 [systemd 257 unit 명세](https://github.com/systemd/systemd/blob/v257/man/systemd.unit.xml)를
참조해요. [PVE guest unit](https://github.com/proxmox/pve-manager/blob/master/services/pve-guests.service)의
`ExecStop`은 전체 guest 정지 동작이므로 약한 시작 의존성을 유지해요.

## 승인 창의 설치 순서와 실패

독립 검토자는 manifest 전량, 실제 설치 코드 SHA와 unit ordering을 확인해요.
실행 사본에서 **두 named guard만** 승인된 값으로 바꾸고 다시 해시를 고정해요.
일괄 `False` 치환은 하지 않아요. approval JSON은 정확한 node와 canonical policy SHA,
실행 program SHA와 보호 authority canonical SHA, 실제 사용자 승인 기록 참조/해시, UTC 시작/종료, 새 32hex nonce, 영속 부팅
재적용 승인을 담아요. 코드가 보호 파일을 받아들이는 것은 사람의 권한 확인을 대신하지 않아요.

```bash
python3 /root/reviewed-cpu-isolation.py install \
  --policy /root/cpu-isolation.json \
  --inventory /root/cpu-isolation-before.json \
  --inventory-sha256 '<실제 새 inventory SHA-256>' \
  --admission /root/cpu-isolation-approval.json \
  --authority /root/cpu-isolation-authority.json
```

첫 실제 효과 전에 `/var/backups/pickle-cpu-isolation-<nonce>`를 0700으로 새로 만들어요.
전체 guest config와 storage config, before observation은 host 내부 0600 backup에 보존해요.
새 정책은 `/etc/pickle/cpu-isolation/`, 프로그램은 `/usr/local/libexec/`에 O_EXCL로 설치하며
승인 기록과 전체 파일 manifest를 고정해요. guest 수정은 PVE config lock과 전체 원본 SHA
CAS 아래 수행하고, 다른 필드의 canonical digest가 보존됐는지 조회해요.

PID1의 `init.scope`는 runtime 합성 scope이므로 unit-file 문법 검사 인수에서 제외해요.
`[Scope] AllowedCPUs` drop-in과 실제 requested/effective mask 검사는 유지해요.
unit 문법 검사 뒤 부모 mask를 적용하고 실제 partition과 모든 thread, hook, CT mask를 조회해요.
이 검증이 통과한 뒤 daemon-reload와 영속 unit enable과 첫 start를 수행하고 active 상태와
최종 조회를 기록해요. 실제 효과 직전마다 승인 시각을 다시 확인하며, guest와 storage
config lock 안에서도 deadline을 검사해요. 창이 끝나면 남은 효과를 진행하지 않아요.
게스트와 서비스를 정지하거나 재시작하지 않으며, VM 수와 cores, onboot도 바꾸지 않아요.
영속 boot 재적용은 완료된 첫 설치, 설치 manifest와 실제 byte, 승인 기록을 다시 확인하고
boot ID별 새 시도 기록을 남겨요. 이전 incomplete 기록은 재실행하지 않아요.

타임아웃이나 CAS 실패, unit 오류, 부분 쓰기 뒤에는 소유 시도와 backup을 보존하고
`installation-incomplete.json`을 남겨요. 실패한 install/boot를 자동 replay하거나
파일을 지워 다시 시도하지 않아요. source를 아직 동결하지 않은 단계라면 source 운영을
그대로 두고 전환을 중단해요.

원복은 독립 검토 후 정확한 자기 시도의 현재 after hash를 대조하여, 이번에 추가한
hook과 CT cpuset, snippets content, unit 파일과 enable link만 회수하고 원래 cgroup mask를
보호 before 기록과 비교해 복구해요. 다른 관리자가 변경한 파일과 guest, storage는 과거 전체
config로 덮어쓰지 않아요. `root` partition을 `member`로 바꾸면 하위 partition에 영향을
줄 수 있으므로 현재 descendants부터 확인해요. 이 프로그램은 자동 원복을 제공하지 않아요.

## 입증 범위와 남은 native 검증

출력의 `userland_masks_equal`은 requested/effective cpuset과 QEMU와 vhost TID census의
실제 관계만 뜻해요. `/qemu.slice` numeric scope와 실제 QEMU 프로세스, running guest ID가
같고, 모든 TID가 고유하며 start tick이 안정적이고 학생 집합 안에 있어야 해요.
host 밖 vhost helper와 누락되거나 변경된 thread census는 거부해요.

normal partition은 hardware IRQ와 RPS/RFS, unbound workqueue를 자동 제외하지 않아요.
`irq_and_kernel_workers_verified=false`와 `performance_or_full_protection_claim=false`를
유지해요. 별도 I/O 관측과 owned CPU/I/O 부하와 플랫폼 latency 검증에서 잔여 영향을 기록하고,
source 동결 전 host 준비 기준과 공개 후 실제 학생 clone 기준을 구분해 판정해 주세요.
부팅 인자와 패키지, 호스트 IP, 파일시스템을 이 도구가 바꾸지 않아요.

오프라인 테스트는 kernel이나 호스트의 cgroup에 접근하지 않아요.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_cpu_isolation.py
```

기본 모델 테스트 통과만으로 설치와 재부팅, PVE hook/clone 상속, I/O 부하 검증이 끝났다고
기록하지 마세요. 기술 의미는 [Linux cgroup v2 문서](https://github.com/torvalds/linux/blob/master/Documentation/admin-guide/cgroup-v2.rst)와
[systemd 257의 AllowedCPUs 명세](https://github.com/systemd/systemd/blob/v257/man/systemd.resource-control.xml)를 따라요.

## 설치된 격리 프로그램과 정책 갱신

이미 검증된 설치의 프로그램과 훅을 갱신할 때는 `scripts/cpu-isolation-rebind.py`를 사용해요.
현재 프로그램의 실제 custody와 cgroup 경계를 먼저 검증합니다. 기존에 허용한 커널은
복구 부팅용으로 유지해요. CPU 집합, 게스트 분류, PVE 릴리스와 설치 코드 pin이 바뀌면
이 갱신 경로를 사용할 수 없어요. 갱신 중 CPU 격리 서비스나 VM을 재시작하지 않아요.

보호된 후보 디렉터리에 검토한 실행 파일 `program.py`와 canonical `policy.json`을 두세요.
부팅 재적용이 승인된 후보의 `APPLY_REVIEWED`와 실행 파일 SHA-256을 확인하세요.
기존 형식의 새 승인 기록과 함께 canonical authority JSON을 제공해요. Authority에는
`schema_version=1`, `operation=installed-cpu-isolation-rebind`, `node`, `before`와
`candidate`가 있어야 해요. `before`는 실제 기존 `policy`, `program`, `hook`,
`approval`, `authority`, `manifest`의 SHA-256이고, `candidate`는 새 `program`과
`policy`의 SHA-256이에요. 기존 설치와 새 승인의 nonce는 달라야 해요.

```bash
python3 -B scripts/cpu-isolation-rebind.py \
  --candidate-dir /root/cpu-isolation-candidate \
  --program-sha256 '<candidate-program-sha256>' \
  --approval /root/cpu-isolation-candidate/approval.json \
  --authority /root/cpu-isolation-candidate/authority.json
```

읽기 점검이 통과하면 승인 창에서 같은 명령에 `--apply`를 넣어요. 설치 직전·직후 파일과
현재 부팅에서의 실제 마스크를 검사하고 완료 기록을 저장해요. 여러 파일을 교체하는
동안에는 혼합된 파일 구성이 훅의 custody 검증을 통과하지 않으므로 새 게스트 시작과
이전을 겹쳐 실행하지 마세요. 이 갱신을 끝냈다는 결과는 현재 커널의 증거예요. 다른 커널은
격리된 환경에서 먼저 확인하고, 실제 부팅 뒤에는 설치된 도구의 `check`를 다시 실행하세요.

### 외부 QEMU 예약 회수

외부 QEMU를 모두 퇴역시킨 경우에는 별도 승인을 받아 `--reservation-retirement`로
root 소유 0600의 canonical JSON 증거를 지정해요. 기존 정책에서 바꿀 값은
`committed_vcpu` 하나이며 새 값은 `0`이에요. 실행 파일과 훅, 커널 정책, CPU 마스크와
비율, unit 파일은 기존과 일치해야 해요.

증거에는 schema 1과 현재 `node`, `boot_id`, UTC `observed_at_utc`, 고정된 운영 DB
인벤토리의 `db_inventory_sha256`, 현재 `managed_qemu_vmids`, 퇴역한 VM의 `retired`
목록을 담아요. 운영 DB 인벤토리는 해당 노드에 등록된 비삭제 VM을 기준으로 만들고,
중지된 VM도 목록에 포함해요. 퇴역 항목마다 `vmid`, 기존 예약에 포함된 `vcpu`,
보호된 근거의 `evidence_sha256`을 확인해요. 권한 문서에는 증거 원본의
`reservation_retirement_sha256`을 더해 기존 설치와 후보 정책에 함께 묶어요.

실행기는 15분 이내의 증거를 사용하고, 실제 비템플릿 QEMU 전체가 승인된 등록 목록과
같고 퇴역 VMID가 클러스터 인벤토리와 로컬 `local-lvm` 볼륨에 남아 있지 않은지 확인해요.
퇴역 vCPU 합계가 기존 예약과 일치할 때만 같은 학생 CPU 집합에서 그만큼 가용 vCPU를
다시 계산해요. 시도 폴더에 원본 증거, 이전 파일과 후보, 실행 전후 결과를 보존해요.
`rebind-complete.json`에는 증거 해시와 검증된 `allocatable_vcpu`를 기록해요. 배치 DB의
CPU 한도 반영은 기존 메모리와 디스크 한도를 보존하는 별도 작업이에요.

### 중단된 시도 복구

시도가 중간에 끊겼다면 같은 부팅에서 정확한 보호 경로로만 복구해요.

```bash
python3 -B scripts/cpu-isolation-rebind.py \
  --recover-attempt '/var/backups/pickle-cpu-isolation-<attempt-nonce>'
```

이 명령은 현재 부팅과 게스트 상태를 대조하며, 갱신 전후 어느 쪽에도 속하지 않는
파일은 덮어쓰지 않아요. 복구가 거부되면 보호 기록을 보존하고 커널을 바꾸기 전에
실제 파일 구성을 먼저 확인하세요.

최종 갱신 날짜는 2026-12-06이에요.
