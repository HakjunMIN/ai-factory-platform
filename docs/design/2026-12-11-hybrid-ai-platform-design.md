---
title: Azure 기반 하이브리드 AI 플랫폼 설계
description: APIM 통합 모델 API와 개발자 포털, Foundry, 단일 AKS의 KubeRay 학습 및 서빙을 연결하는 구현 기준
ms.date: 2026-12-11
ms.topic: concept
---

## 설계 상태

2026-12-11 사용자가 승인한 설계안이다. 승인은 구현 계획 작성의 기준이며 Azure 배포나 비용 발생을 허용하지 않는다.
설계 승인 당시에는 Azure 배포 전이었다. 이후 검증 프로필로 배포했다. 현재 상태는 [README](../../README.md)와 [검증 기록](../guides/09-validation.md#azure-live-검증-기록)을 참조한다.

> [!NOTE]
> 이 설계의 Helm 설치 방식은 이전 구성(`oss-oriented-v1`) 기준이다. 2026-12-12부터 `main`은 Bicep으로 AKS 관리형 확장을 설치한다. 실제 배포는 [02. 플랫폼 부트스트랩](../guides/02-platform-bootstrap.md)을 따른다.

* [아키텍처 HTML](../architecture/hybrid-ai-platform.html)
* [아키텍처 PNG](../architecture/hybrid-ai-platform.png)
* [다크 테마 PNG](../architecture/hybrid-ai-platform-dark.png)

## 구축 목적과 범위

개발자가 모델의 실행 위치에 종속되지 않고 공통 API와 포털을 사용하도록 한다.
모델 개발자는 AKS에서 학습과 파인튜닝을 수행하고, 결과 모델을 같은 API 체계에 등록한다.

이번 구현 대상은 Azure Foundry와 AKS다. 온프렘 GPU 클러스터, Azure와 온프렘 간 전용 연결, 온프렘 배포 자동화는 제외한다.
하이브리드는 향후 온프렘 백엔드도 같은 API 계약으로 연결할 수 있는 방향을 의미하며, 이번에 온프렘 연동을 검증했다는 의미가 아니다.

### 합의한 결정

* Azure API Management(APIM)를 외부 모델 API의 공통 진입점으로 사용
* 별도 웹 애플리케이션 대신 APIM Managed Developer Portal 활용
* Foundry 모델과 AKS + KubeRay 모델 서빙을 공통 API로 제공
* KubeRay + Kueue 기반 학습과 파인튜닝 제공
* 단일 AKS에서 학습용 GPU 노드 풀과 서빙용 GPU 노드 풀 분리
* 포털과 API는 인터넷에서 접근하되 Microsoft Entra ID 인증 필수
* Foundry, AKS 서빙 및 데이터 서비스는 사설 연결
* 저장소에 Bicep, Kubernetes/Helm 구성, 학습·서빙 샘플, 실행·검증·정리 가이드 제공

### 비목표

* 전용 모델 개발 포털이나 학습 작업 관리 UI 신규 개발
* 에이전트 실행 플랫폼, RAG 데이터 플랫폼, MCP 서버 구축
* 모든 Foundry 모델과 모든 공급자 API의 자동 호환
* 멀티리전 재해 복구, 상용 과금 시스템, 완전 자동 모델 승격
* 동적 multi-LoRA 서빙, full-parameter 대형 모델 학습 최적화
* 단일 클러스터를 상호 신뢰하지 않는 고객 간 강한 격리 경계로 사용

실패로 간주할 구성은 인증 없는 모델 호출, APIM을 우회한 공개 서빙, 학습에 의한 서빙 GPU 점유,
샘플 실행을 실제 LLM 검증으로 오인하게 하는 CPU 대체 응답이다.

## 접근 방식 비교

### 단일 클러스터와 분리 클러스터

단일 AKS 안에서 노드 풀을 분리하는 안과 학습·서빙 AKS를 각각 구축하는 안을 비교했다.
분리 클러스터는 장애·업그레이드·권한 경계를 분리하기 유리하지만 기본 비용과 운영 대상이 증가한다.
사용자는 비용과 재현성을 고려할 수 있는 단일 AKS 구성을 선택했다.
노드 풀을 분리해도 제어 평면, 네트워크 및 클러스터 변경의 영향은 공유한다.

### 통합 게이트웨이와 추가 AI 라우터

APIM 자체가 API Gateway와 AI Gateway 기능을 제공한다. 별도의 범용 LLM 프록시를 초기 필수 구성에 추가하지 않는다.
모델 별칭에 따른 백엔드 선택은 APIM이 담당하고, Kubernetes 서비스 경로 연결은 AKS 내부 Gateway API가 담당한다.
복잡한 동적 모델 선택이 필요해질 때에만 추가 라우터를 검토한다.

### 관리형 포털과 신규 포털

사용자는 API 중심 구현에 기존 개발자 포털 UI를 활용하는 방식을 선택했다.
이번에는 APIM 포털 하나로 모델/API 탐색, 문서, 접근 신청·구독, API 테스트를 제공한다.
복수 게이트웨이와 조직 전체 API 인벤토리가 필요해지기 전까지 Azure API Center는 필수 구성에서 제외한다.

## 구성요소와 책임

### 개발자 경험

에이전트 개발자는 포털에 로그인해 모델 별칭, API 사양, 모델별 기능과 제한을 확인한다.
승인된 접근 권한을 얻은 뒤 포털 테스트 콘솔 또는 SDK에서 APIM API를 호출한다.
포털 로그인과 API 호출용 OAuth 토큰 발급은 별도 설정이며, 로그인만으로 API 호출 권한이 생기지 않는다.

모델 개발자는 같은 포털의 학습 가이드에서 환경 준비, 데이터 업로드, RayJob 제출, 로그 조회,
평가 및 배포 방법을 확인한다. 실제 관리 작업은 VNet에 연결된 관리 호스트 또는 CI 실행 환경에서 CLI/SDK로 수행한다.
일반 모델 소비자에게 Kubernetes 관리 권한이나 Ray Dashboard 접근 권한을 부여하지 않는다.

포털 메뉴 제안:

```text
AI Platform
  모델/API 카탈로그
    Foundry 모델
    AKS 파인튜닝 모델
  API 시작하기 / 호출 테스트
  접근 신청 및 구독
  모델 개발 가이드
    학습 환경 / 학습 제출 / 평가 / 서빙 배포
  운영 가이드 / 지원 범위
```

### APIM

* 사용자·애플리케이션의 Entra 토큰, audience, 허용 scope 또는 app role 검증
* 모델 별칭 allowlist와 모델별 접근 권한 검사
* 요청 수 제한, 지원되는 모델 API에 대한 토큰 사용량 집계 및 제한
* Foundry 또는 AKS 서빙 백엔드 선택, 필요한 경로 및 `model` 값 변환
* 타임아웃, 오류 응답, 상관관계 ID, 백엔드 상태 및 지연 관측
* Developer Portal에 공개할 API, Product, 문서 및 예제 관리

APIM은 학습 스케줄러, GPU 자원 관리자 또는 실험 추적 시스템이 아니다.
API 탐색은 포털의 카탈로그 기능이며, 실행 중인 서비스의 탐색·라우팅과 구분한다.

### AKS 내부 Gateway API

설계 제안은 AKS Application Routing의 관리형 Gateway API 구현이다.
APIM에서 사설 HTTPS로 접근하는 내부 Load Balancer를 사용하고,
`Gateway` 및 `HTTPRoute`가 KubeRay에서 생성한 Ray Serve Service로 전달한다.

TLS 인증서는 Key Vault와 Workload Identity로 연계한다. 인증서 검증을 끄지 않는다.
APIM의 모델별 권한·요금 정책을 이 계층에 중복 구현하지 않는다.
관리형 App Routing에 없는 Istio 보안 CRD나 EnvoyFilter 기능을 사용할 수 있다고 가정하지 않는다.
APIM 이외의 진입을 NSG, 서비스 접근 제한 및 NetworkPolicy로 차단하고 실제 소스 IP 기준으로 검증한다.

관리형 NGINX의 Azure 지원 종료 시점을 고려하여 신규 기준으로 채택하지 않는다.
근거는 [AKS Gateway API 가이드][gateway-api]와 [DNS/TLS 연계 가이드][gateway-tls]다.

### Foundry

첫 샘플은 OpenAI Chat Completions 호환 Foundry 모델 배포를 대상으로 한다.
APIM Managed Identity가 해당 모델 리소스의 최소 추론 역할로 접근한다.
Foundry 엔드포인트는 Private Endpoint와 Private DNS로 연결한다.

OpenAI 호환성이 없는 모델은 별도 API 계약이나 변환이 필요하다.
모든 Foundry 카탈로그 모델이 같은 인증, 네트워크 또는 API 기능을 지원한다고 가정하지 않는다.
리전·모델·버전·배포 SKU·할당량은 배포 시 확인하며 임의로 대체하지 않는다.

### KubeRay, Ray Serve 및 vLLM

KubeRay Operator는 `RayJob`과 `RayService`의 수명주기를 관리한다.
Ray Serve는 요청 라우팅, 배칭 및 서빙 replica를 관리하고, vLLM은 LLM 추론 엔진으로 동작한다.
서빙 애플리케이션은 OpenAI 호환 `/v1/chat/completions`를 제공한다.

1차 학습·서빙 연계 샘플은 LoRA adapter를 기준 모델과 병합한 버전 고정 모델을 사용한다.
Azure SDK와 Workload Identity로 Blob의 모델을 각 worker의 로컬 볼륨에 준비한 뒤 Ray Serve가 읽도록 한다.
학습 산출물은 초기화 과정에서 무결성·버전·필수 파일을 확인하며, 누락 시 준비 완료 상태가 되지 않는다.
동적 adapter 교체보다 재현성과 롤백 확인을 우선하는 설계 제안이다.

### Kueue

Kueue는 학습·배치 RayJob의 admission과 팀별 할당량을 관리한다.
`ResourceFlavor`, `ClusterQueue`, `LocalQueue`를 제공하고, RayJob을 `suspend: true`로 제출한다.
할당량이 허용될 때 Kueue가 작업을 승인하고 KubeRay가 RayCluster를 생성한다.

학습 GPU뿐 아니라 Ray head와 worker의 CPU·메모리 요청도 할당량에 반영한다.
Kueue의 논리적 할당량은 Azure GPU quota나 실제 노드 확보를 보장하지 않는다.
승인 후에도 물리 GPU 확보 지연으로 Pod가 Pending일 수 있으므로 큐 대기와 노드 대기를 구분해서 안내한다.

상시 서빙 RayService는 학습 큐에 넣지 않는다.
팀별 borrowing과 preemption은 학습 할당량 안에서만 동작하며 서빙 자원을 빌려주지 않는다.
근거는 [Kueue 구성][queues]과 [RayService 서빙 가이드][online-serving]다.

## 공통 모델 API 계약

초기 공통 계약은 다음으로 제한한다.

* `GET /v1/models`: 호출자에게 허용된 모델 별칭 목록
* `POST /v1/chat/completions`: `model` 별칭 기반 요청
* 비스트리밍 응답과 `stream: true`의 SSE 응답
* 모델별로 지원하는 경우에만 tool calling 제공

별칭 예시는 `foundry-chat`, `qwen-finetuned`다. 개발자는 같은 APIM base URL에서 `model` 값만 바꾼다.
내부 배포명과 사용자에게 공개하는 별칭을 분리한다.
카탈로그 메타데이터와 APIM 라우팅 설정은 같은 명시적 모델 목록에서 생성해 불일치를 방지한다.

포털의 API 테스트 콘솔은 기본 요청 검증에 활용하고, SSE의 점진적 수신과 tool calling은 SDK 샘플로 별도 검증한다.
Responses API, embeddings, 이미지·오디오 API는 첫 공통 계약에 포함하지 않는다.
공급자 고유 기능을 자동으로 공통 기능으로 변환하지 않는다.

### 오류 및 정책 원칙

* 누락·만료·잘못된 audience의 토큰은 401, 권한 없는 모델은 403
* 등록되지 않은 모델이나 잘못된 요청은 명시적 4xx
* 사용량 제한은 429로 전달하며 지원되는 경우 `Retry-After` 유지
* 백엔드 장애는 오류로 반환하며 다른 모델로 조용히 대체하지 않음
* SSE를 전체 버퍼링하지 않고 응답 중간부터 다른 백엔드로 재시도하지 않음
* 소비량은 실제 backend usage에 근거하고 Qwen의 토큰을 다른 tokenizer로 정확히 추정한다고 가정하지 않음
* 추론 프롬프트·응답 본문 로깅과 semantic cache는 기본 비활성

APIM의 unified model API는 현재 문서상 preview다.
초기 구현은 해당 preview에 의존하지 않고 일반 API·backend·policy 리소스로 구성한다.

## 단일 AKS의 자원 경계

AKS Standard를 설계 제안으로 채택한다. GPU 풀, taint, affinity, 확장 한도 및 업데이트 정책을 명시적으로 제어하기 위함이다.

* 시스템 CPU 풀에는 시스템 구성요소와 필요한 운영 컨트롤러 배치
* 사용자 CPU 풀에는 Ray head, submitter, 내부 게이트웨이 및 CPU 전처리 배치
* 학습 GPU 풀에는 학습·배치 worker만 배치
* 서빙 GPU 풀에는 추론 worker만 배치

CPU 사용자 풀 분리는 시스템 풀에 Ray 작업을 혼재시키지 않기 위한 추가 설계 제안이다.
전용 namespace, ResourceQuota, RBAC, taint/toleration 및 필수 node affinity를 함께 적용한다.
모델 소비자는 큐 이름이나 nodeSelector를 수정할 Kubernetes 권한을 갖지 않는다.

학습 RayJob은 처음에는 고정 worker 수로 제출해 admission 요청량을 예측 가능하게 한다.
서빙의 Ray Serve replica 확장, Ray worker 확장, AKS 노드 확장은 서로 다른 계층으로 관리하며 상한을 맞춘다.
서빙 노드의 최소 용량과 업데이트 시 추가 GPU 여유 용량을 별도로 계획한다.
GPU 여유가 없으면 무중단 업데이트를 보장하지 않으며 가이드에 중단 가능성을 표시한다.

지역별 GPU SKU와 가용 영역을 확인하기 전에는 3개 영역에 GPU를 배치할 수 있다고 가정하지 않는다.
단일 서빙 replica 샘플은 고가용성 검증이 아니다.

## 데이터와 모델 수명주기

```text
데이터 준비 및 버전 기록
  -> Blob 데이터 업로드
  -> Kueue 학습 admission
  -> RayJob 분산 LoRA 파인튜닝
  -> 버전별 adapter와 실행 메타데이터 저장
  -> 평가 및 모델 병합·내보내기
  -> 배포 버전 명시적 선택
  -> RayService 생성 또는 업데이트
  -> 내부 endpoint 검증
  -> APIM 별칭 등록 및 포털 공개
```

Blob 경로는 데이터, 학습 실행, 평가 결과 및 배포 모델을 분리한다.
실행 메타데이터에는 기준 모델 ID/revision, 데이터 버전, 이미지 digest, 학습 설정,
adapter 경로, 평가 결과 및 배포용 모델 파일 목록·체크섬을 포함한다.

배포는 변경 가능한 `latest`만 보고 자동 결정하지 않는다.
배포 전 평가 실행과 명시적 버전 선택을 요구하고, 이전 버전으로 되돌리는 절차를 제공한다.
영구 모델 저장소는 Blob이며 AKS 노드 디스크는 캐시다.

실험 추적 UI와 별도 모델 레지스트리 제품은 초기 필수 구성에서 제외한다.
메타데이터 manifest와 Blob의 버전별 경로가 첫 샘플의 재현성 기준이다.

## 네트워크와 인증

APIM Standard v2를 초기 설계 제안으로 사용한다.
공개 gateway·개발자 포털과 사설 백엔드를 위한 outbound VNet integration이 선택한 접근 방식에 부합한다.
리전 지원 여부는 배포 전 확인한다.

* 공개 APIM 엔드포인트와 포털에 HTTPS 및 Entra 인증 적용
* 포털 anonymous 접근·로컬 가입 제한, 조직 tenant의 승인된 사용자만 허용
* 포털 OAuth 테스트 설정, CORS origin allowlist, API용 scope/app role을 별도로 구성
* APIM의 outbound 전용 subnet, AKS subnet, Private Endpoint subnet 분리
* Azure CNI Overlay와 Cilium NetworkPolicy를 기준으로 검토하고 CIDR 중복 방지
* AKS 관리 API는 private로 구성하고 Entra RBAC 사용, local account 비활성
* Foundry, Storage, ACR, Key Vault의 공개 데이터 접근 비활성 및 Private DNS 구성
* ACR admin 계정, Storage shared key 사용 비활성
* 학습·서빙·TLS 인증서 접근용 Workload Identity와 역할 범위 분리
* Ray Dashboard, Jobs API, GCS 포트를 인터넷에 공개하지 않음

APIM private endpoint는 gateway만 대상으로 하며 포털까지 비공개로 바꾸는 수단이 아니다.
이번에는 공개 포털을 의도적으로 선택했으므로 비공개 포털을 제공한다고 설명하지 않는다.

관리 호스트의 VNet 연결은 실행 전제조건이다.
가이드는 Azure 내 관리 VM/Bastion 또는 VNet 연결 CI runner 준비 방법을 안내하되,
이번 Bicep의 기본 배포에 관리 VM, Bastion, VPN, ExpressRoute를 추가하지 않는다.
외부 노트북에서는 ARM/Bicep 작업과 APIM 호출이 가능하지만 private AKS·Storage 데이터 작업은 직접 수행할 수 없다.

예산을 제한한 단기 Azure 검증은 별도 검증 프로필(`infra/parameters/validation-spot.bicepparam`)로 수행한다.
이 프로필은 관리 호스트 대신 운영자 PC를 쓰기 위해 AKS API와 ACR의 공용 엔드포인트를 IP 규칙으로, Storage와 Key Vault를 Enforced 모드 네트워크 보안 경계로
운영자 공용 IPv4(`operatorIpRanges`)에만 열고 나머지 요청은 거부한다. Storage와 Key Vault에 경계를 쓰는 이유는 테넌트의 Modify 효과 정책이
`publicNetworkAccess`를 `Disabled`로 되돌릴 수 있기 때문이다. Private Endpoint와 Entra 인증은 유지하고 Foundry와 서빙 Gateway는 사설 전용으로 둔다.
GPU 풀은 Spot VM(정규 가격 대체 없음)과 작은 최대 노드 수를 쓴다. 기본값(`operatorIpRanges = []`, `gpuPriority = 'Regular'`)은 위의 사설 구성이며
운영 배포에는 검증 프로필을 쓰지 않는다.

컨테이너와 모델 다운로드를 위한 egress는 필요한 저장소로 허용한다.
Private Endpoint를 만들었다고 인터넷 egress까지 차단된 것은 아니며, 완전 폐쇄망 모델 미러링은 별도 범위다.
민감정보나 모델 입력을 이미지·소스·로그에 포함하지 않는다.

## 포털과 하이브리드 확장의 제약

관리형 Developer Portal은 생성만으로 공개되는 것이 아니다.
포털 활성화, identity provider, 콘텐츠와 API/Product 공개, publish 단계를 별도로 수행하고 검증한다.
일반 ARM 배포에 모든 포털 편집 내용과 Entra 앱 등록이 자동 포함된다고 가정하지 않는다.
초기에는 기본 위젯·문서 페이지와 API 테스트 콘솔을 사용하며 custom widget을 필수로 하지 않는다.

APIM Standard v2는 현재 self-hosted gateway를 지원하지 않는다.
향후 온프렘 확장은 APIM에서 사설 네트워크로 원격 endpoint에 연결하는 경로를 먼저 고려한다.
온프렘 현지 gateway 실행이 필요하면 APIM tier와 네트워크 설계를 다시 선택해야 한다.
현재 설계는 해당 비용이나 마이그레이션이 없다고 약속하지 않는다.

## 관측과 운영

* APIM 요청·오류·백엔드 지연·모델별 사용량을 Azure Monitor/Application Insights로 수집
* AKS 로그와 감사 로그, Ray/Kueue 및 GPU 지표 수집
* 큐 대기, 승인 후 Pod 대기, 학습 실패, 서빙 준비 실패를 구분
* 모델 버전, job ID, 요청 상관관계 ID로 문제 추적
* 서빙 지연과 오류, GPU 포화, quota 초과, 인증서 만료에 대한 기본 알림 제공
* 프롬프트와 생성 본문은 기본 로그에서 제외

SLO 수치는 GPU·모델·동시성 측정 후 정한다.
샘플은 TTFT, 토큰 생성 속도 및 지연 분포를 측정할 수 있게 하되 검증하지 않은 성능 수치를 제시하지 않는다.
오픈소스 KubeRay·Kueue·Ray·vLLM 애플리케이션의 지원 범위와 AKS 서비스 지원 범위를 구분한다.

## 저장소 구현 범위

다음은 승인 후 작성할 예정 구조다. 현재 모두 구현되었다는 의미가 아니다.

```text
README.md
infra/
  main.bicep
  modules/                  # network, identity, aks, storage, acr, keyvault, foundry, apim, monitoring
  parameters/               # 비밀정보 없는 예제
platform/
  operators/                # 고정 버전 KubeRay/Kueue Helm 설정
  queues/                   # 학습 ResourceFlavor/ClusterQueue/LocalQueue
  gateway/                  # 내부 HTTPS Gateway/HTTPRoute
  policies/                 # namespace, RBAC, quotas, NetworkPolicy
  apim/                     # OpenAPI, policy, 모델 목록
samples/
  training/                 # RayJob LoRA 학습
  evaluation/               # 평가 및 병합·내보내기
  serving/                  # RayService + Ray Serve LLM/vLLM
  client/                   # Foundry/AKS 공통 호출 및 SSE
scripts/                    # 사전검사, 렌더링, 설치, 제출, 검증, 범위 제한 정리
tests/                      # API 계약, manifest, 인증/라우팅 관련 검증
docs/
  architecture/
  guides/
  design/
  plans/
```

### Bicep와 클러스터 구성의 경계

Bicep는 Azure 리소스, 역할 할당, federated identity, private endpoint, DNS,
APIM API/backend/policy 및 모델 배포용 인프라를 담당한다.
Helm/Kubernetes 리소스와 모델 데이터 업로드는 별도 bootstrap 단계로 구분한다.
스크립트는 Bicep outputs를 명시적으로 읽으며 출력 문자열을 `eval`로 실행하지 않는다.

포털 활성화·게시와 Entra 앱 등록은 API 지원 범위에 따라 자동화 단계 또는 명시적 설정 가이드로 제공한다.
자동화하지 못한 설정을 완료했다고 표시하지 않는다.
인증에 필요한 비밀 값은 Key Vault 또는 안전한 입력을 사용하며 저장소·배포 outputs에 넣지 않는다.

### 샘플 기준

Azure 공식 샘플의 Qwen2.5-7B LoRA 학습과 vLLM 배치 추론을 기준으로 구성한다.
공식 온라인 서빙 예제는 Aurora 기상 모델이므로 그대로 LLM 예제라고 제공하지 않는다.
LLM용 RayService와 OpenAI 호환 호출 경로를 추가하고 실제 학습 결과와 연결한다.

공식 학습 예제는 A100 GPU 4개를 요구한다.
서빙 GPU는 별도 용량이므로 학습용 GPU 4개만으로 두 경로의 동시 운영을 검증했다고 설명하지 않는다.
학습 worker 수와 GPU quota는 배포한 학습 풀 최대 노드 수(`trainMaxCount`)를 따른다. 검증 프로필은 worker 2개로 분산 학습 경로를 확인하며,
이 결과를 공식 예제의 4 GPU 학습 결과와 같다고 설명하지 않는다.
VM 단위 실제 GPU 수와 비용은 선택한 SKU에 따라 달라진다.

GPU 생성과 Foundry 모델 배포는 명시적 파라미터로 켜도록 하고, 자동 배포하지 않는다.
GPU 없는 모드는 IaC·큐·manifest 검증용이며 LLM 학습·서빙 성공으로 처리하지 않는다.
더 작은 모델 프로파일은 핵심 경로 구현 후 추가 여부를 판단하며 최초 완료 조건을 대체하지 않는다.

Ray/KubeRay/Kueue/PyTorch/CUDA/vLLM/LLaMA-Factory 호환 버전과 이미지 digest는 구현 단계에서 고정한다.
최신 문서의 코드를 이전 이미지에 그대로 적용하지 않는다.
모델·데이터의 원본, revision, 라이선스 및 이용 조건을 가이드에 기록한다.

## 배포 단계와 안전장치

1. Azure 모델·GPU 가용성, quota, 권한, 관리 호스트, DNS·TLS 전제조건 확인
2. Bicep build와 정적 검사, 사용자가 실행하는 what-if 검토
3. 별도 비용·배포 승인 후 Azure 인프라 생성
4. Entra·포털 설정, TLS 인증서 준비, private endpoint 및 DNS 연결 확인
5. VNet 연결 실행 환경에서 Helm 및 namespace·큐·Gateway 구성
6. 모델·데이터 준비, RayJob 학습 및 평가·내보내기
7. RayService readiness와 내부 endpoint 검증
8. APIM 백엔드·별칭 공개, 포털·SDK에서 양쪽 모델 호출 검증
9. 롤백·보존·정리 절차 검증

인프라 배포와 모델 API 공개를 분리해, 준비되지 않은 서빙 backend를 성공 상태로 공개하지 않는다.
정리 스크립트는 생성한 리소스만 대상으로 하며 데이터 삭제는 별도 확인을 요구한다.
설계 승인이나 코드 작성 승인은 실제 Azure 배포·비용 발생 승인을 대신하지 않는다.

## 완료 검증 기준

* Bicep compile과 관련 정적 검사를 통과하고, 미검증 Azure 배포 항목은 명시
* namespace, queue, GPU node affinity 및 요청량을 검증하는 manifest 검사 제공
* 유효하지 않은 토큰·권한·모델 별칭에 대해 지정한 오류 반환 확인
* 같은 client/base URL에서 Foundry와 AKS 모델 호출 및 SSE 수신 확인
* 공개 네트워크에서 AKS 서빙·데이터 backend 직접 접근 불가 확인
* 학습 큐 초과 제출은 대기하고 기존 서빙 GPU에는 배치되지 않음 확인
* RayJob 성공, adapter와 메타데이터 저장, 평가·병합 모델 생성 확인
* 동일 모델 버전을 RayService가 실제 적재했음을 메타데이터와 응답으로 확인
* GPU·이미지·모델 파일 문제 시 명시적 실패와 진단 절차 확인
* APIM 포털 활성화·게시·Entra 로그인·API 테스트를 실제 확인
* 사용자 승인 없이 Azure 배포·GPU 비용 발생 작업을 수행하지 않음

로컬 정적 검사, CPU smoke test, 실제 GPU 통합 검증 결과를 별도 표로 기록한다.
실제 GPU와 Azure 접근이 없으면 해당 항목은 미실행으로 남기고 플랫폼 전체 검증 완료라고 표시하지 않는다.

## 구현자에게 위임한 결정

모듈 내부 구조, 검증 도구 선택, 호환되는 고정 버전, 리소스 이름 규칙은 구현자가 정한다.
리전, Foundry 모델·버전, GPU SKU·개수, DNS 이름, 인증서와 Entra 앱 식별자는 배포 입력으로 둔다.
해당 값은 사전검사 없이 임의 선택하거나 다른 모델·리전으로 자동 대체하지 않는다.

설계 제안인 APIM Standard v2, AKS Standard, 관리형 Gateway API, 사용자 CPU 풀,
LoRA 병합 모델 서빙, private AKS 관리 경로는 설계 승인 시 함께 확인할 사항이다.
이미 합의한 토폴로지·범위·인터페이스를 바꾸는 결정은 사용자와 다시 합의한다.

## 공식 근거

* [Ray + Kueue 전체 개요][ray-overview]
* [공식 Terraform 인프라 구성][ray-infrastructure]
* [Kueue 큐 구성][queues]
* [LLM 분산 LoRA 학습][llm-training]
* [vLLM 배치 추론][batch-inference]
* [Aurora 온라인 서빙과 RayService의 큐 제외][online-serving]
* [APIM AI Gateway 기능][ai-gateway]
* [APIM Developer Portal][developer-portal]
* [APIM v2 티어 기능과 제한][apim-v2]
* [APIM 네트워크 구성][apim-network]
* [APIM의 OpenAI 호환 모델 API][openai-compatible]
* [APIM 모델 API 인증·인가][model-auth]
* [Foundry OpenAI v1 API][foundry-api]
* [AKS 관리형 Gateway API][gateway-api]
* [AKS Gateway API DNS/TLS][gateway-tls]
* [Ray Serve LLM Quickstart 원문][ray-llm]
* [Ray Serve LLM 설정 원문][ray-llm-config]

[ray-overview]: https://learn.microsoft.com/en-us/azure/aks/ray-overview
[ray-infrastructure]: https://learn.microsoft.com/en-us/azure/aks/deploy-ray-infrastructure
[queues]: https://learn.microsoft.com/en-us/azure/aks/configure-ray-kueue-queues
[llm-training]: https://learn.microsoft.com/en-us/azure/aks/ray-train-llm
[batch-inference]: https://learn.microsoft.com/en-us/azure/aks/ray-batch-inference
[online-serving]: https://learn.microsoft.com/en-us/azure/aks/ray-online-serving
[ai-gateway]: https://learn.microsoft.com/en-us/azure/api-management/genai-gateway-capabilities
[developer-portal]: https://learn.microsoft.com/en-us/azure/api-management/developer-portal-overview
[apim-v2]: https://learn.microsoft.com/en-us/azure/api-management/v2-service-tiers-overview
[apim-network]: https://learn.microsoft.com/en-us/azure/api-management/virtual-network-concepts
[openai-compatible]: https://learn.microsoft.com/en-us/azure/api-management/openai-compatible-llm-api
[model-auth]: https://learn.microsoft.com/en-us/azure/api-management/api-management-authenticate-authorize-ai-apis
[foundry-api]: https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle
[gateway-api]: https://learn.microsoft.com/en-us/azure/aks/app-routing-gateway-api
[gateway-tls]: https://learn.microsoft.com/en-us/azure/aks/app-routing-gateway-api-dns-tls
[ray-llm]: https://github.com/ray-project/ray/blob/master/doc/source/serve/llm/quick-start.md
[ray-llm-config]: https://github.com/ray-project/ray/blob/master/doc/source/serve/llm/user-guides/configuration.md
