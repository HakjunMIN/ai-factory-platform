---
title: 07. 개발자 포털과 모델 공개
description: 준비 상태를 확인한 모델만 공개하고, Entra 로그인 기반 관리형 개발자 포털에서 모델 탐색, 구독 신청, API 테스트를 제공하는 절차
---

## 적용 범위

* 대상: 모델을 공개하는 모델 개발자, 포털과 Entra 앱을 관리하는 플랫폼 관리자, 포털 이용 절차를 안내하는 운영 담당자
* 범위
  * 모델 공개: [publish_model.py](../../scripts/publish_model.py)
  * 인프라: [apim.bicep](../../infra/modules/apim.bicep)의 Product 공개 상태, Product 표시 그룹, 익명 사용자 로그인 이동, 테스트 콘솔 OAuth 서버 연결
  * 매개변수: [example.bicepparam](../../infra/parameters/example.bicepparam)과 [validation-spot.bicepparam](../../infra/parameters/validation-spot.bicepparam)의 `MODEL_API_PRODUCT_PUBLISHED`, `TEST_CONSOLE_AUTHORIZATION_SERVER`
  * 수동 작업: 포털 Entra identity provider, 테스트 콘솔 OAuth 서버 생성, 포털 페이지와 메뉴, 포털 게시, 구독 승인
* 현재 상태: 단위 테스트, Bicep 컴파일, Checkov와 Azure live 검증(포털 로그인, 구독 승인, 테스트 콘솔 호출, 두 모델 공개)을 마쳤다. 테스트 콘솔의 authorization code 토큰 발급은 관리형 포털 제약으로 실패해 Bearer 헤더 우회로 검증했다([live 확인 결과](#live-확인-결과)).
* 선행 조건
  * [06. 공통 모델 API](06-model-api.md)의 Entra API 앱, `api-auth.json`, 정책 적용 완료
  * AKS 모델: [05. 사설 HTTPS 모델 서빙](05-serving.md)의 RayService가 공개할 export id로 응답
  * Foundry 모델: `deployFoundryModel=true` 배포 완료

## 구성

| 항목 | 생성 주체 | 내용 |
|------|------|------|
| 모델 공개 | [publish_model.py](../../scripts/publish_model.py) | backend 준비 상태 확인 후 정책 적용, 마지막에 카탈로그 저장 |
| 포털 활성화 | Bicep | `developerPortalStatus: Enabled`. 활성화만으로 공개되지 않는다. |
| Product `ai-models` 공개 상태 | Bicep 매개변수 `modelApiProductPublished` | 기본 `false`. 환경 변수 `MODEL_API_PRODUCT_PUBLISHED=true`로 재배포해 공개 |
| Product 표시 그룹 | Bicep | `developers` 그룹만 연결. `guests`(익명 사용자)에게는 표시하지 않는다. |
| 익명 사용자 로그인 이동 | Bicep | `portalconfigs/default`의 `signin.require: true` 사용. 로그인하지 않은 사용자를 로그인 페이지로 보낸다. StandardV2는 이전 `portalsettings/signin` API를 거부한다(`MethodNotAllowedInPricingTier`). |
| 테스트 콘솔 OAuth 서버 연결 | Bicep 매개변수 `testConsoleAuthorizationServer` | 수동 생성한 OAuth 서버를 이름으로 API에 연결. 기본값 빈 문자열은 연결 없음 |
| 포털 Entra identity provider | 수동 | Bicep에 선언하지 않는다. 재배포가 설정을 바꾸지 않는다. |
| 테스트 콘솔 OAuth 서버 | 수동 | client secret을 포함하므로 저장소와 Bicep에 두지 않는다. |
| 포털 페이지와 메뉴 | 수동 | 기본 제공 위젯만 사용 |
| 포털 게시 | 수동 | 설정이나 콘텐츠 변경 후마다 게시 |

* 관리형 포털 콘텐츠는 ARM 템플릿으로 관리되지 않는다([공식 FAQ](https://learn.microsoft.com/azure/api-management/developer-portal-faq)). 수동 작업은 아래 확인 항목으로 결과를 남긴다.
* Product 공개 상태를 매개변수로 둔 이유: Bicep에 `notPublished`를 고정하면 포털에서 수동 공개한 Product가 재배포 때 비공개로 돌아간다.

## 권한

| 작업 | 주체 | 필요 권한 |
|------|------|------|
| app role, scope, authorized client application 설정 | API 앱 소유자 | Entra 앱 등록 소유자 |
| app role 할당, admin consent | Entra 관리자 | Cloud Application Administrator 또는 Application Administrator |
| 테스트 콘솔 클라이언트 앱 등록 | API 앱 등록자 | Entra 앱 등록 권한 |
| 포털 identity provider, OAuth 서버, 포털 편집·게시, 구독 승인 | 플랫폼 관리자 | APIM의 API Management Service Contributor. 포털 편집에 `Microsoft.ApiManagement/service/users/token/action` 필요 |
| Product 공개 재배포 | 배포 주체 | [01. 권한과 Entra 준비](01-prerequisites.md#권한과-entra-준비)의 배포 주체 권한 |
| 모델 공개 | 모델 개발자 또는 플랫폼 관리자 | AKS 모델: 05의 서빙 상태 조회 권한. Foundry 모델: Foundry 계정 Reader. 공통: APIM의 API Management Service Contributor, 카탈로그 파일 변경 권한 |

## 포털 로그인과 API 호출 권한

포털 로그인과 API 호출 권한은 별도로 설정한다. 포털에 로그인해도 모델 호출 권한이 생기지 않는다.

| 구분 | 포털 로그인 | API 호출 |
|------|------|------|
| 목적 | 모델·API 문서 확인, 구독 신청, 구독 키 확인 | 모델 목록 조회, 모델 호출 |
| Entra 구성 | 포털 identity provider용 앱 | 06의 API 앱, 클라이언트 앱(SDK, 테스트 콘솔) |
| 결과 | APIM 사용자 계정, `developers` 그룹 소속 | API 앱 audience의 access token |
| 권한 판단 | APIM 그룹에 따라 Product 표시 | 구독 키, 토큰의 app role(`roles`), delegated 토큰의 scope(`scp`) |
| 승인 주체 | 로그인 즉시 사용 | 구독: APIM 관리자 승인. app role: Entra 관리자 할당 |

* 모델 호출에는 승인된 구독 키와 해당 모델의 app role을 가진 토큰이 모두 필요하다.
* 구독 승인만 받은 사용자는 `GET /v1/models`에서 빈 목록을 받고, 모델 호출은 403 `model_forbidden`이다.

## 관리자: Entra 앱 구성

### API 앱 app role 허용 유형

| app role | 허용 유형(`allowedMemberTypes`) | 할당 대상 |
|------|------|------|
| `Models.Foundry.Invoke` | `User`, `Application` | 사용자·그룹(사용자 로그인 클라이언트), 서비스 주체·관리 ID(서비스 간 호출) |
| `Models.Aks.Invoke` | `User`, `Application` | 위와 같음 |

* `User`: Entra 관리 센터 > Enterprise apps > API 앱 > Users and groups에서 사용자나 그룹에 role을 할당한다.
  * 그룹 할당은 Microsoft Entra ID P1 또는 P2가 필요하고 중첩 그룹은 적용되지 않는다([공식 문서](https://learn.microsoft.com/entra/identity/enterprise-apps/assign-user-or-group-access-portal)).
* `Application`: 클라이언트 앱의 API permissions > Application permissions에서 role을 추가하고 admin consent를 부여한다.
  * 관리 ID와 workload identity는 포털 화면이 없으므로 Microsoft Graph로 할당한다([공식 문서](https://learn.microsoft.com/entra/identity/managed-identities-azure-resources/how-to-assign-app-role-managed-identity)).

```bash
# API_SP_ID: API 앱 서비스 주체 object ID, CLIENT_SP_ID: 관리 ID 서비스 주체 object ID, ROLE_ID: app role ID
az rest --method POST \
  --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$CLIENT_SP_ID/appRoleAssignments" \
  --body "{\"principalId\": \"$CLIENT_SP_ID\", \"resourceId\": \"$API_SP_ID\", \"appRoleId\": \"$ROLE_ID\"}"
```

* API 앱 Enterprise app의 Properties에서 Assignment required를 Yes로 설정한다.
  할당되지 않은 사용자와 앱은 토큰을 받지 못한다([공식 문서](https://learn.microsoft.com/entra/identity/enterprise-apps/application-properties)).
  정책의 app role 확인과 함께 두 단계로 차단한다.

### delegated scope와 consent

* API 앱의 Expose an API에 scope `Models.Invoke`를 둔다. 동의 주체는 Admins only로 설정하고 admin consent를 부여한다.
* API 앱과 클라이언트 앱 모두 `requestedAccessTokenVersion=2`로 설정한다. 06의 audience 설정과 맞춘다.
* delegated 토큰은 scope `Models.Invoke`와 모델의 app role을 모두 가져야 한다. scope만 있으면 403 `model_forbidden`, app role만 있으면 403 `insufficient_scope`다.
* 개발자가 `az login` 계정으로 SDK 샘플을 실행하려면 Azure CLI를 authorized client application으로 추가한다([공식 문서 예시](https://learn.microsoft.com/azure/azure-sovereign-clouds/private/foundry-local/how-to-configure-authentication#step-4-authorize-azure-cli)).
  1. API 앱 > Expose an API > Authorized client applications > Add a client application
  2. Client ID `04b07795-8ddb-461a-bbee-02f9e1bf7b46`(Azure CLI), scope `Models.Invoke` 선택
  * 이 설정은 동의 절차만 생략한다. app role 할당과 Assignment required 검사는 그대로 적용된다.

### 테스트 콘솔 클라이언트 앱

* 포털 테스트 콘솔 전용 앱 등록을 만든다. API 앱, 포털 identity provider 앱과 분리한다.
  1. 플랫폼: Web. redirect URI는 OAuth 서버 생성 후 추가한다.
  2. Certificates & secrets에서 client secret을 만든다. 값은 APIM OAuth 서버에만 입력하고 저장소, 셸 기록, 문서에 남기지 않는다.
  3. API permissions > Delegated permissions에 API 앱의 `Models.Invoke`를 추가하고 admin consent를 부여한다.
* client secret 만료일을 운영 일정에 등록한다. 만료되면 테스트 콘솔 토큰 발급이 실패한다. SDK 호출은 영향을 받지 않는다.

## 관리자: 포털 로그인 구성

1. 포털 Entra identity provider를 추가한다([공식 문서](https://learn.microsoft.com/azure/api-management/api-management-howto-aad)).
   * Azure portal > APIM > Developer portal > Portal overview에서 Microsoft Entra ID 로그인을 사용 설정한다.
   * 허용 tenant는 이 조직 tenant 하나만 지정한다.
2. 이메일·비밀번호 로그인을 막는다.
   * 서버 측 차단은 Bicep이 한다(`portalconfigs/default`의 `enableBasicAuth: false`).
     검증 결과 기본 인증 로그인 요청은 비밀번호가 맞아도 data API가 `401`과 `WWW-Authenticate: Basic realm="", auth_type_disabled`로 거부했고, 포털은 `Please provide a valid email and password.`를 표시했다.
   * 배포 직후 로그인 페이지에는 이메일·비밀번호 양식, Sign up, Forgot password 링크가 그대로 보인다. 이 화면 요소는 포털 콘텐츠다([공식 FAQ](https://learn.microsoft.com/azure/api-management/developer-portal-faq)).
     사용자 혼란을 막으려면 포털 편집기에서 Sign in, Sign up 페이지의 해당 위젯을 지우고 게시한다.
   * Developer portal > Identities에 Username and password가 남아 있으면 삭제한다.
3. 익명 사용자의 로그인 페이지 이동은 Bicep이 설정한다(`portalconfigs/default`의 `signin.require`). Azure portal의 Developer portal > Identities > Settings > **Redirect anonymous users to sign-in page**와 같은 설정이다. 별도 작업이 없다.
   * 이 리소스는 PUT 시 포털 구성 전체를 교체한다. Bicep은 기본 인증 비활성(`enableBasicAuth: false`), 위임 비활성, CORS와 CSP 비활성 값을 함께 선언한다. Azure portal에서 이 값을 바꾸면 다음 재배포에서 되돌아간다.
4. Product 표시 확인: Products > `ai-models` > Access control에 `Developers`만 있고 `Guests`가 없어야 한다.
5. 기본 Product(Starter, Unlimited)와 Echo API가 있으면 `model-api`가 포함되지 않았음을 확인한다. 사용하지 않으면 삭제한다.

```bash
RG=$(.venv/bin/python -c 'import json; print(json.load(open("outputs/deployment.json"))["resourceGroup"]["value"])')
APIM_NAME=$(.venv/bin/python -c 'import json; print(json.load(open("outputs/deployment.json"))["apimName"]["value"])')
az apim product list --resource-group "$RG" --service-name "$APIM_NAME" --query "[].{name:name, state:state}" -o table
az apim product api list --resource-group "$RG" --service-name "$APIM_NAME" --product-id ai-models --query "[].name" -o tsv
```

* 두 번째 명령의 기대 출력은 `model-api` 한 줄이다. 다른 Product에서 같은 명령을 실행해 `model-api`가 없어야 한다.
* 처음 Entra로 로그인하면 포털이 Complete sign up 페이지를 표시한다.
  * 이메일은 토큰 값으로 채워진다. 토큰에 `given_name`, `family_name`이 없으면 이름 칸이 비어 있어 사용자가 입력한다.
  * 제출하면 APIM 사용자(identity provider `Aad`)가 생성되고 `developers` 그룹에 속한다. 배포 후 검증에서 확인했다.
* `signup` 포털 설정은 Bicep에서 변경하지 않는다.

> [!WARNING]
> `APIM_PUBLISHER_EMAIL`은 APIM 기본 관리자 사용자(`users/1`)의 이메일이 된다. APIM 사용자 이메일은 고유해야 하므로, 같은 이메일의 Entra 사용자는 첫 로그인 가입에서 `Server error. Unable to send request.`를 받는다(data API `POST /users` 503).
> 게시자 이메일에는 포털에 로그인하지 않는 팀 공용 주소를 쓴다. 이미 배포했다면 관리자 사용자의 이메일을 바꾼 뒤 다시 로그인한다.

```bash
APIM_ID=$(az apim show --resource-group "$RG" --name "$APIM_NAME" --query id -o tsv)
az rest --method patch --uri "$APIM_ID/users/1?api-version=2024-05-01" \
  --body '{"properties": {"email": "<팀 공용 주소>"}}'
```

## 관리자: API 테스트 콘솔 OAuth 구성

포털 테스트 콘솔이 사용자 로그인(authorization code)으로 토큰을 받도록 OAuth 2.0 서버를 만든다([공식 문서](https://learn.microsoft.com/azure/api-management/api-management-howto-oauth2)).

1. Azure portal > APIM > Developer portal > OAuth 2.0 + OpenID Connect > OAuth 2.0 > Add

   | 항목 | 값 |
   |------|------|
   | Name | 예: `ai-platform-entra`. 이후 매개변수 값으로 사용 |
   | Client registration page URL | `http://localhost`(사용하지 않는 필수 값) |
   | Authorization grant types | Authorization code만 선택 |
   | Authorization endpoint URL | `https://login.microsoftonline.com/<tenant ID>/oauth2/v2.0/authorize` |
   | Authorization request method | POST 추가 선택. GET은 필수로 항상 포함된다. ARM·`az rest`로 만들면 `["GET", "POST"]`이고 `["POST"]`만 보내면 `Authorization using GET is required by specification`으로 거부된다. |
   | Token endpoint URL | `https://login.microsoftonline.com/<tenant ID>/oauth2/v2.0/token` |
   | Default scope | `api://<API 앱 client ID>/Models.Invoke` |
   | Client ID, Client secret | 테스트 콘솔 클라이언트 앱 값 |

2. 화면에 표시된 redirect URI(`https://<포털 host>/signin-oauth/code/callback/<Name>`)를 테스트 콘솔 클라이언트 앱의 Web redirect URI에 추가한다.
3. OAuth 서버를 API에 연결한다. 포털 화면이 아니라 Bicep 매개변수로 연결해 재배포 때 연결이 유지되게 한다.

   ```bash
   export TEST_CONSOLE_AUTHORIZATION_SERVER=ai-platform-entra
   ```

   이후 [01. 사전 준비](01-prerequisites.md)의 배포 명령으로 재배포한다. 존재하지 않는 이름을 넣으면 배포가 실패할 수 있으므로 1단계 후에 설정한다.
4. 포털을 게시한다(아래 포털 게시).

* Client credentials grant는 OAuth 서버에 추가하지 않는다. 테스트 콘솔이 사용자 확인 없이 앱 권한 토큰을 발급하게 된다.
* 테스트 콘솔 호출도 같은 정책을 거친다. 사용자의 app role이 없으면 403이고, 구독 키는 콘솔이 사용자의 승인된 구독에서 채운다.
* 테스트 콘솔은 요청마다 `Cache-Control`, `x-ms-client-request-id` 헤더를 붙인다. 06 정책의 CORS 허용 헤더에 두 헤더가 들어 있다.
  빠지면 APIM이 preflight에 `Access-Control-Allow-Origin` 없이 응답하고, 브라우저가 요청을 막아 콘솔이 `503 Network error occurred`를 표시한다.
* 콘솔에 로그인할 사용자는 API 앱 app role이 하나 이상 할당되어 있어야 한다. Assignment required가 Yes이므로 할당이 없으면 Entra가 `AADSTS50105`로 토큰 발급을 거부한다.

> [!WARNING]
> 관리형 개발자 포털의 OAuth callback(`/signin-oauth/code/callback/<Name>`)은 URL이 길면 본문 없는 404(`Microsoft-IIS/10.0`)를 반환한다.
> 검증에서 경로와 query string 합계 2,045자는 처리되고(`invalid_grant` 응답) 2,095자는 404였다. IIS `maxQueryString` 기본값 2,048과 일치한다.
> 게스트 계정의 authorization code가 2,007자여서 `state`, `session_state`를 더한 callback(2,152자)이 404로 끝나 콘솔 토큰을 받지 못했다. 같은 증상의 이슈: [api-management-developer-portal#2160](https://github.com/Azure/api-management-developer-portal/issues/2160).
> 저장소 설정으로는 해결되지 않는다. 우회 방법은 Azure CLI로 받은 사용자 토큰을 콘솔의 `Authorization` 헤더에 `Bearer <토큰>`으로 직접 넣는 것이다.
> 위 Azure CLI 사전 승인이 필요하다. 토큰은 약 1시간 뒤 만료되며, 화면 공유와 스크린샷에 노출하지 않는다.

```bash
az account get-access-token --scope "api://<API 앱 client ID>/.default" --query accessToken -o tsv
```

## 모델 개발자: 모델 공개

### 공개 조건

| backend | 확인 방법 | 공개 조건 |
|------|------|------|
| AKS | [status.py](../../scripts/status.py)의 serving 판정(05와 같음) | 배포 outputs의 `gpuEnabled`가 `true`, Ready, `backendModel` 일치, 실행 중 revision이 `--revision` 값 하나 |
| Foundry | `az cognitiveservices account deployment show` | 카탈로그 `backendModel`이 outputs의 `foundryDeploymentName`과 같음, `provisioningState`가 `Succeeded` |

* `gpuEnabled`, `foundryDeploymentName` 조건은 backend 확인 전에 검사하고, 맞지 않으면 종료 코드 2로 끝난다.
* Foundry 계정 이름은 outputs의 `foundryEndpoint` host 첫 부분에서 읽는다. Bicep이 계정 이름과 하위 도메인을 같게 만든다.

### 카탈로그 준비

1. Foundry를 공개하려면 `outputs/deployment.json`의 `foundryDeploymentName.value`를 확인한다. 값이 없거나 `null`이면 먼저 [02. 배포](02-platform-bootstrap.md#배포)에서 `deployFoundryModel=true`로 모델을 배포하고 outputs를 갱신한다.
2. [models.json](../../config/models.json)에서 `foundry-chat`의 `backendModel`을 `configure-foundry-deployment`에서 위 배포 이름으로 바꾼다. `alias`는 그대로 두고 `published`는 공개 명령이 변경하게 한다.

별도 카탈로그를 사용하면 서빙 배포(`deploy.sh`), 정책 적용(`scripts.model_api`), 공개(`scripts.publish_model`), 정리(`cleanup.sh`)에 모두 같은 `--models <경로>`를 전달한다.

### 실행

```bash
# AKS 파인튜닝 모델: 05에서 배포한 export id
.venv/bin/python -m scripts.publish_model --context outputs/deployment.json --alias qwen-finetuned --revision "$EXPORT_ID"

# Foundry 모델: revision 없음
.venv/bin/python -m scripts.publish_model --context outputs/deployment.json --alias foundry-chat
```

* 처리 순서: 카탈로그·설정 및 공개 후보 검사 → 정책 렌더링 → backend 상태 확인 → 임시 카탈로그 작성·검증 → 정책 적용 → 카탈로그 교체
  * 상태 확인 전에는 `published: true`를 저장하지 않는다. 정책 적용이 실패하면 카탈로그도 바뀌지 않는다.
  * 저장은 같은 디렉터리의 임시 파일을 검증한 뒤 교체한다. 저장 시 `models.json`이 들여쓰기 2칸 형식으로 다시 쓰인다(내용 변경 없음).
* 성공 출력: `published <별칭> on <APIM 이름>; published aliases: <게시 별칭 목록>`
* 정책이 게이트웨이에 반영되기까지 몇 초가 걸린다. 검증에서 `GET /v1/models`에 별칭이 나타나기까지 2~9초였다. 공개 직후 호출이 404이거나 목록에 별칭이 없으면 10초 뒤 다시 호출한다. 공개 해제도 같다.
* 종료 코드

| 코드 | 의미 | 예시 출력 |
|------|------|------|
| 0 | 공개 완료 | `published qwen-finetuned on apim-...; published aliases: qwen-finetuned` |
| 1 | Azure·kubectl 호출 실패 | `error: ...; catalog is unchanged` |
| 2 | 설정 오류 | `error: qwen-finetuned: AKS models need --revision with the EXPORT_ID that RayService serves` |
| 3 | 공개 조건 불충족 | `error: qwen-finetuned: backend serves revision 'run-002', requested 'run-003'; catalog and API policy are unchanged` |

* 변경된 [models.json](../../config/models.json)은 검토 후 저장소에 반영한다. 다음 `model_api.py` 실행이 이 파일을 기준으로 정책을 만든다.

### 공개 해제와 revision 변경

* 공개 해제: `models.json`에서 해당 모델을 `published: false`로 바꾸고 정책을 다시 적용한다. 별도 해제 명령은 없다.

  ```bash
  .venv/bin/python -m scripts.model_api --context outputs/deployment.json
  ```

* revision 변경: 05에서 새 export id로 `deploy.sh`를 실행한다. 공개 중인 별칭이 있으면 `deploy.sh`는 `--allow-published-change` 없이 거부한다.
  * `--allow-published-change`로 적용하면 새 revision이 준비되는 즉시 공개 별칭이 그 revision으로 응답한다. APIM 라우팅은 revision과 무관하게 같은 사설 endpoint로 간다.
  * serving 판정이 Ready가 된 뒤 `deploy.sh`가 출력한 `publish_model` 명령(새 `--revision`)을 실행한다. 그 전까지 카탈로그의 `artifactRevision`은 마지막으로 확인한 이전 revision이다.
  * 공개 별칭이 확인 전 revision으로 응답하지 않아야 하면 먼저 공개를 해제하고 배포한 뒤 다시 공개한다. 해제 기간에는 해당 별칭 호출이 404다.

## Product 공개와 포털 게시 순서

1. 모델 공개: `publish_model`로 최소 1개 모델을 공개한다. 공개 모델이 없으면 구독자는 빈 모델 목록만 본다.
2. Product 공개: `MODEL_API_PRODUCT_PUBLISHED=true`로 재배포한다.

   ```bash
   export MODEL_API_PRODUCT_PUBLISHED=true
   ```

   * 재배포 명령은 [02. 배포](02-platform-bootstrap.md#배포)와 같다. 재배포 후 06의 정책 적용(`scripts.model_api`)을 다시 실행한다.
   * 포털 화면에서 Product를 공개했다면 이 값도 `true`로 맞춘다. 맞추지 않으면 다음 재배포 때 비공개로 돌아간다.
3. 포털 콘텐츠 구성: 아래 메뉴 구성을 적용한다.
4. 포털 게시: 설정과 콘텐츠를 반영한다.
5. 확인: 아래 live 확인 항목을 수행한다.

## 포털 콘텐츠 구성

### 메뉴

| 메뉴 | 페이지 구성 | 사용 위젯 | 내용 |
|------|------|------|------|
| 모델/API 카탈로그 > Foundry 모델 | 텍스트 페이지 | 텍스트 | 별칭 `foundry-chat`, 카탈로그 `capabilities` 값, 필요 app role, 요청 제한 |
| 모델/API 카탈로그 > AKS 파인튜닝 모델 | 텍스트 페이지 | 텍스트 | 별칭 `qwen-finetuned`, 카탈로그 `capabilities` 값, 필요 app role, 요청 제한, 학습 데이터 범위 |
| API 시작하기 / 호출 테스트 | 기본 APIs 페이지와 텍스트 페이지 | API 목록, API 상세(테스트 콘솔), 텍스트 | base URL, 토큰과 구독 키 준비, [08. 에이전트 클라이언트](08-agent-client.md) 요약 |
| 접근 신청 및 구독 | 기본 Products 페이지와 텍스트 페이지 | Product 목록, Product 상세(구독), 텍스트 | 구독 신청과 app role 신청이 별도임을 안내 |
| 모델 개발 가이드 > 학습 환경 / 학습 제출 / 평가 / 서빙 배포 | 텍스트 페이지 4개 | 텍스트 | [02](02-platform-bootstrap.md)~[05](05-serving.md) 가이드 요약과 저장소 링크 |
| 운영 가이드 / 지원 범위 | 텍스트 페이지 | 텍스트 | 오류 코드, correlation ID 전달 방법, 지원 범위와 문의 경로 |

* Standard v2 포털 한도: 페이지 50개, 기본 제공 위젯 50개, 미디어 15개(파일당 500 KB), 페이지당 메타데이터 350 KB.
  custom widget과 custom HTML code widget은 v2 tier에서 지원하지 않는다([공식 문서](https://learn.microsoft.com/azure/azure-resource-manager/management/azure-subscription-service-limits#limits---developer-portal-in-api-management-v2-tiers)).
* 위 구성은 페이지 9개 내외로 한도 안이다.
* 포털 페이지에 tenant ID, 구독 키, 토큰, 사설 IP, 내부 hostname을 쓰지 않는다. 공개 base URL과 별칭만 기재한다.
* 모델 기능 표기는 카탈로그 `capabilities`와 같아야 한다. 현재 두 모델 모두 chat, streaming만 `true`이고 tools는 검증 전이라 `false`다.
* 카탈로그를 바꾸면 포털 페이지도 갱신하고 다시 게시한다.

### 접근 신청 안내 내용

1. 포털에서 `ai-models` Product 구독을 신청한다. 승인 전 상태는 Submitted다.
2. 사내 신청 절차로 필요한 app role 할당을 요청한다. 포털 구독 승인과 별개다.
3. APIM 관리자가 구독을 승인하면 포털 Profile에서 구독 키를 확인한다.
4. 서비스 간 호출은 클라이언트 앱이나 관리 ID 기준으로 app role을 신청한다.

### 구독 승인

* Azure portal > APIM > Subscriptions에서 Submitted 상태 구독을 확인하고 Activate한다.
* 승인 전 신청자의 app role 할당 여부를 함께 확인한다. 구독만 승인하면 호출은 403이다.

## 포털 게시

* 포털 설정(identity provider, OAuth 서버, Product)이나 콘텐츠를 바꾼 뒤마다 게시한다. 게시 전에는 방문자에게 반영되지 않는다.
* Azure portal: APIM > Developer portal > Portal overview > Publish
* CLI(portal revision 생성):

```bash
APIM_ID=$(az apim show --resource-group "$RG" --name "$APIM_NAME" --query id -o tsv)
az rest --method put \
  --uri "$APIM_ID/portalRevisions/r$(date -u +%Y%m%d%H%M%S)?api-version=2024-05-01" \
  --body '{"properties": {"description": "portal update", "isCurrent": true}}'
```

## live 확인 결과

2026-12-11 ~ 2026-12-12(UTC), [09의 검증 프로필](09-validation.md#검증-프로필)(StandardV2, `japaneast`)에서 확인했다.

| 영역 | 기대 결과 | live 결과 |
|------|------|------|
| 익명 접근 | 로그인 페이지로 이동, `ai-models` Product와 API 미표시 | 통과. `/apis` 접속이 `/signin?returnUrl=%2Fapis`로 이동했다. |
| 기본 인증 차단 | 이메일·비밀번호 로그인 거부 | 통과. data API가 `401 auth_type_disabled`로 거부했다. 로그인 페이지의 양식과 Sign up 링크는 포털 콘텐츠라 남아 있다([포털 로그인 구성](#관리자-포털-로그인-구성) 2단계). |
| Entra 로그인 | 조직 계정으로 로그인, APIM 사용자 생성 | 통과. Complete sign up 제출 후 `developers` 그룹 사용자가 생성됐다. 게시자 이메일과 같은 계정은 503으로 실패해 `users/1` 이메일을 바꾼 뒤 성공했다(위 WARNING). |
| 모델 탐색 | AI Models API 표시 | 통과. Product 공개 전에는 APIs 페이지가 비어 있었고(`No APIs to display`), 공개 재배포 후 AI Models가 표시됐다. |
| 권한 신청 | Submitted, 관리자 승인 후 구독 키 표시 | 통과. 신청 직후 Submitted, `az rest`로 `state: active` 변경 후 Profile에 Active와 키가 표시됐다. |
| 콘솔 토큰 발급 | authorization code로 사용자 토큰 발급 | 실패. role 미할당 사용자는 `AADSTS50105`(의도한 동작). role 할당 후에는 callback URL이 길어 404가 났다(위 WARNING). 아래 행은 Bearer 헤더 우회로 확인했다. |
| API 테스트 | role이 있는 모델만 목록에 표시, 호출 200 | 통과. 구독 키만 보내면 401. 두 role 토큰으로 `GET /v1/models`가 `foundry-chat`, `qwen-finetuned`를 반환했고, 두 모델의 `POST /v1/chat/completions`가 200이었다. `qwen-finetuned` 응답은 ViGGO 기대 MR과 일치했다. Foundry role만 있는 토큰의 목록은 `foundry-chat` 하나였다(게이트웨이 직접 호출로 확인). |
| 권한 없는 모델 | 403 `model_forbidden` | 통과. Foundry role만 있는 토큰으로 `qwen-finetuned`를 호출해 403 `model_forbidden`을 받았다. |
| 재배포 유지 | Product 공개 상태와 OAuth 서버 연결 유지 | 통과. 재배포 후 `ai-models`는 공개·승인 필수 상태, `model-api`의 OAuth 서버 연결, `users/1` 이메일, 모델 API 정책이 유지됐다. |
| 모델 공개 반영 | 공개 직후 목록에 표시 | 통과. `publish_model` 종료 후 2~9초 뒤 목록에 나타났다([실행](#실행)). |
| SDK SSE | chunk가 도착 순서대로 나뉘어 출력 | 통과. [08. 에이전트 클라이언트](08-agent-client.md)의 `stream.py`가 응답을 나뉜 chunk로 출력했다. |

* 콘솔 검증에 쓴 토큰은 포털에 로그인한 사용자의 토큰이 아니다. 두 role 토큰은 운영자 Azure CLI 사용자 토큰, Foundry role만 있는 토큰은 테스트 클라이언트 앱의 client credentials 토큰이다. 콘솔이 넣은 구독 키는 포털 사용자의 승인된 구독 키다.
* 포털 로그인 세션이 만료되면 `/signin`으로 이동한다. Microsoft Entra ID 버튼으로 다시 로그인하면 Entra 세션이 남아 있는 동안 비밀번호 입력 없이 돌아온다.

## 검증 기록

### 로컬 검증

* `pytest tests/test_publish_model.py`: 22건 통과
  * 준비 안 됨, revision 불일치·혼재, 다른 모델, AKS revision 누락, Foundry 미준비·다른 deployment에서 `PublicationError`
  * 실패 시 카탈로그 내용 불변과 임시 파일 미잔존, 정책 적용 후에만 카탈로그 저장, CLI 종료 코드 0과 3
* `pytest tests/test_infra_contract.py`: 18건 통과. Product 공개 상태 매개변수(기본 `false`), `developers` 그룹 연결, `signin` 설정, OAuth 서버 매개변수 연결 포함
* `az bicep build --file infra/main.bicep`: exit 0, 경고 없음
* Checkov 3.4.14: ARM 60개 리소스 중 통과 99건, 실패 14건. 추가 리소스 2개에 해당 검사가 없고 건수는 변하지 않았다.
* 회귀 검출 확인: 다음 항목을 각각 일시 변경했을 때 테스트가 실패하는 것을 확인했다.
  * revision 확인 제거, Ready 확인 제거, 모델 이름 확인 제거, AKS revision 필수 제거
  * 정책 적용 전 카탈로그 저장, 임시 파일 미삭제, Foundry 항상 준비로 판정, 상태 확인 생략

### Azure live 검증

* 위 [live 확인 결과](#live-확인-결과) 표
* StandardV2 전체 배포에서 `portalconfigs/default`가 적용됐다. 익명 사용자 이동과 기본 인증 거부가 이 설정으로 동작했다. 이전 `portalsettings/signin`은 `MethodNotAllowedInPricingTier`로 실패해 `a69bdb0`에서 바꿨다.
* 처음 Entra 로그인 사용자는 `signup` 설정을 바꾸지 않은 상태에서 Complete sign up을 거쳐 생성됐다.
* 포털 게시는 CLI `portalRevisions`로만 했다. 게시 후 OAuth 서버 선택과 콘솔 호출이 동작했다.
* live 검증에서 수정한 결함: `6f8368a`(검증 프로필의 포털 매개변수 누락), `74cc894`(콘솔 요청 헤더의 CORS 거부)
* 확인하지 않은 항목
  * 존재하지 않는 OAuth 서버 이름을 매개변수로 넣었을 때의 배포 검증 동작
  * Azure portal Publish 버튼과 CLI 게시 결과 비교
  * 포털 편집기에서 기본 인증 양식을 지운 화면
  * callback URL이 2,048자 이하로 끝나는 계정의 authorization code 콘솔 로그인

## 다음 단계

* 에이전트 개발자는 [08. 에이전트 클라이언트](08-agent-client.md)에서 SDK로 같은 base URL의 두 모델을 호출한다.
* 운영 검증: [09. 검증](09-validation.md)
* 지표, 로그, 알림, 정리: [10. 운영과 정리](10-operations-and-cleanup.md)
