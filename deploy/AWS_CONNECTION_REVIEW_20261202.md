# AWS 운영 연결 권한 검토안 — 아직 연결되지 않음

## 목적

모바일에서 채팅으로 요청하면 연결된 GitHub에서 작업을 준비하고 AWS 젠텍스 서버의 상태 확인·정상 배포를 실행하는 흐름이다. 현재 AWS 직접 도구 연결이나 SSH 접속은 확보되지 않았다. 이 문서는 권한 검토안이며 IAM 생성, SSM 등록, 명령 실행, 앱 배포를 수행하지 않았다.

## 자동 검토 거절과 변경

공개 main 브랜치의 JSON을 상시 root 프로그램이 읽어 배포·복구를 실행하는 제안은 자동 승인 검토가 거절했다. 지속적 root 접근 경계와 영향 범위가 명시적으로 승인되지 않았다는 사유였다. 해당 프로그램은 저장소에 게시하거나 서버에 설치하지 않았으며 배포 대상에서 제거했다.

대안은 AWS 공식 Systems Manager와 GitHub OIDC의 제한된 권한 연결이다. `aws_ops_permissions.py`는 검토할 CloudFormation JSON만 출력한다. AWS CLI·리소스 생성 호출은 하지 않는다.

## 승인받을 범위

- 대상: 사전 등록한 zenthex 관리 노드 한 대의 정확한 ARN. 다른 서버나 와일드카드 대상은 허용하지 않는다.
- 신원: card1224-wq/ZENTHEX의 `zenthex-ops` GitHub 환경을 사용하는 OIDC 세션. 장기 AWS 비밀키는 GitHub나 채팅에 저장하지 않는다.
- 명령: AWS에 고정한 `ZenthexRestrictedOperations` 문서만. status/deploy 두 값과 32자리 요청 ID 외에 임의 명령/코드/경로 인자를 받지 않는다.
- status: 안전한 릴리스·엔진 상태와 요청 ID를 확인한다. 원본 로그, 주문 ID, 보유 수량, 손익, 키는 출력하지 않는다.
- deploy: 완전 정지·보유/Studio 작업/복구 기록 없음·실거래 권한 잠금 조건을 확인한 뒤 기존 root 소유 자동 배포기만 요청한다. queued는 배포 완료가 아니며 이후 실제 릴리스가 맞는지 확인한다.
- 매수·매도·시작·복구 파일 삭제·복구 잠금 우회·서비스 임의 재시작·IAM/청구/SSH 전체 권한은 허용하지 않는다.
- AWS의 GetCommandInvocation은 부여하지 않는다. 다른 노드의 명령 결과를 읽을 수 있는 광범위한 결과 조회 권한을 피하고, 안전한 공개 nonce 응답과 기존 health/status만 확인한다.

## 최초 설정과 완료 조건

권한 범위를 사용자가 승인한 뒤에만 진행한다. 승인 후 GitHub 보호 환경을 생성하고 main만 배포하도록 제한하며, 필수 검토자를 설정해 초기 권한 사용을 확인한다. 일반 배포를 매번 검토할지 여부도 사용자와 명확히 정한다. 승인이 없는 환경을 연결 완료로 처리하지 않는다.

Lightsail은 AWS 공식 절차로 SSM 관리 노드에 먼저 등록해야 한다. 등록 역할·활성화 코드는 AWS 계정 안에서만 다루고 채팅으로 받지 않는다. 보호 환경과 AWS 대상 노드가 확정되기 전 템플릿을 적용하지 않는다. 계정의 기존 OIDC 제공자 유무와 SSM 계층/비용 조건도 실제 설정에서 확인한다.

이후 GitHub 작업 파일과 연결 설정을 구성하고 새로운 status 요청을 보내, 동일 RequestId가 `/static/ops-result.json`으로 돌아오는지 확인해야 연결 완료다. 현재 템플릿만으로 실행 가능한 연결이 완성되었다고 말하지 않는다. 현재 보유 TRUMP 복구는 별도 작업이며 위 deploy 경로는 복구 잠금을 해제하지 않는다.

## 근거

- GitHub OIDC/AWS: https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws
- AWS Systems Manager 권한: https://docs.aws.amazon.com/service-authorization/latest/reference/list_ssm.html
- Lightsail의 Systems Manager 등록: https://www.repost.aws/knowledge-center/add-lightsail-to-systems-manager
