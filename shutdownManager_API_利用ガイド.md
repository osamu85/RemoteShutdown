# shutdownManager API 利用ガイド

この文書は、別アプリから `shutdownManager` の次の情報を取得・操作するための仕様です。

- Backburner 自動シャットダウンが ON か OFF か
- Backburner の残りジョブ数
- 自動シャットダウンの ON / OFF 切り替え

## 接続先

`shutdownManager.py` が動作しているPCのIPアドレスを `<SHUTDOWN_MANAGER_IP>` に指定します。

```text
http://<SHUTDOWN_MANAGER_IP>:8765
```

例：対象PCのIPアドレスが `192.168.11.10` の場合

```text
http://192.168.11.10:8765
```

APIの応答は JSON です。以下の状態取得・ON/OFF操作APIには、現在の実装では認証トークンは不要です。

## 推奨：ON/OFFと残りジョブ数を一度に取得する

### リクエスト

```http
GET /api/v1/status HTTP/1.1
Host: <SHUTDOWN_MANAGER_IP>:8765
```

完全なURL：

```text
http://<SHUTDOWN_MANAGER_IP>:8765/api/v1/status
```

### 応答例

```json
{
  "auto_shutdown": {
    "enabled": true,
    "empty_count": 0,
    "consecutive_failures": 0,
    "shutdown_sent": false,
    "poll_interval_seconds": 120,
    "required_consecutive_results": 3
  },
  "jobs": {
    "manager_available": true,
    "not_started": 2,
    "active": 1,
    "actionable": 3,
    "completed": 5,
    "suspended": 1,
    "unknown": 0,
    "total": 9,
    "checked_at": "2026-07-17T00:00:00+00:00",
    "last_success_at": "2026-07-17T00:00:00+00:00",
    "error": null,
    "consecutive_failures": 0,
    "treated_as_empty": false
  }
}
```

別アプリで主に使う値：

| 欲しい情報 | JSONの場所 | 意味 |
|---|---|---|
| 自動シャットダウンのON/OFF | `auto_shutdown.enabled` | `true` がON、`false` がOFF |
| 残りジョブ数 | `jobs.actionable` | 未開始ジョブ `not_started` と実行中ジョブ `active` の合計 |
| Backburner接続状態 | `jobs.manager_available` | `true` なら最新ポーリングに成功 |
| 最終確認時刻 | `jobs.checked_at` | UTCのISO 8601文字列 |
| エラー内容 | `jobs.error` | 正常時は `null`、失敗時は文字列 |

「残りジョブ数」には `jobs.actionable` を使用してください。`jobs.total` は完了済み・停止中なども含む全ジョブ数なので、残作業数としては使用しません。

`shutdownManager` は通常120秒ごとにBackburnerを確認するため、値は最大でおよそ120秒前の状態です。

## 状態を個別に取得する

自動シャットダウン状態だけを取得：

```http
GET /api/v1/auto-shutdown/status
```

残りジョブ情報だけを取得：

```http
GET /api/v1/jobs/status
```

通常は、両方をまとめて取得できる `GET /api/v1/status` を推奨します。

## 自動シャットダウンをONにする

```http
POST /api/v1/auto-shutdown/on
```

本文は不要です。成功時はHTTP 200で、更新後の自動シャットダウン状態がJSONで返ります。

## 自動シャットダウンをOFFにする

```http
POST /api/v1/auto-shutdown/off
```

本文は不要です。成功時はHTTP 200で、更新後の自動シャットダウン状態がJSONで返ります。

## Python実装例（requests）

```python
import requests

BASE_URL = "http://<SHUTDOWN_MANAGER_IP>:8765"


def get_shutdown_manager_status() -> tuple[bool, int]:
    response = requests.get(f"{BASE_URL}/api/v1/status", timeout=5)
    response.raise_for_status()
    data = response.json()

    jobs = data["jobs"]
    if not jobs["manager_available"] or jobs["actionable"] is None:
        raise RuntimeError(f"Backburnerの状態を取得できません: {jobs.get('error')}")

    auto_shutdown_enabled = bool(data["auto_shutdown"]["enabled"])
    remaining_jobs = int(jobs["actionable"])
    return auto_shutdown_enabled, remaining_jobs


def set_auto_shutdown(enabled: bool) -> bool:
    action = "on" if enabled else "off"
    response = requests.post(
        f"{BASE_URL}/api/v1/auto-shutdown/{action}",
        timeout=5,
    )
    response.raise_for_status()
    return bool(response.json()["enabled"])


enabled, remaining = get_shutdown_manager_status()
print("自動シャットダウン:", "ON" if enabled else "OFF")
print("残りジョブ数:", remaining)
```

## JavaScript実装例（fetch）

```javascript
const BASE_URL = "http://<SHUTDOWN_MANAGER_IP>:8765";

async function getShutdownManagerStatus() {
  const response = await fetch(`${BASE_URL}/api/v1/status`);
  if (!response.ok) {
    throw new Error(`shutdownManager API: HTTP ${response.status}`);
  }

  const data = await response.json();
  if (!data.jobs.manager_available || data.jobs.actionable == null) {
    throw new Error(
      `Backburnerの状態を取得できません: ${data.jobs.error ?? "原因不明"}`,
    );
  }

  return {
    autoShutdownEnabled: data.auto_shutdown.enabled,
    remainingJobs: data.jobs.actionable,
  };
}

async function setAutoShutdown(enabled) {
  const action = enabled ? "on" : "off";
  const response = await fetch(
    `${BASE_URL}/api/v1/auto-shutdown/${action}`,
    { method: "POST" },
  );
  if (!response.ok) {
    throw new Error(`shutdownManager API: HTTP ${response.status}`);
  }
  const data = await response.json();
  return data.enabled;
}
```

## curl / PowerShellでの確認

状態取得：

```powershell
curl.exe "http://<SHUTDOWN_MANAGER_IP>:8765/api/v1/status"
```

ON：

```powershell
curl.exe -X POST "http://<SHUTDOWN_MANAGER_IP>:8765/api/v1/auto-shutdown/on"
```

OFF：

```powershell
curl.exe -X POST "http://<SHUTDOWN_MANAGER_IP>:8765/api/v1/auto-shutdown/off"
```

## エラー時の重要な扱い

- HTTP通信失敗、タイムアウト、JSON解析失敗は「状態不明」として扱ってください。
- `jobs.manager_available` が `false` の場合、`jobs.actionable` などの件数は `null` です。これを `0` に変換しないでください。
- `actionable == 0` は「残りジョブなし」ですが、`actionable == null` は「取得失敗」です。両者を区別してください。
- ON/OFF操作後は、POSTの応答に含まれる `enabled` を確認してください。
- APIはLAN内のHTTP通信で、HTTPSではありません。インターネットへ直接公開しないでください。

## 別アプリ側のCodexへ渡す指示例

```text
添付の「shutdownManager_API_利用ガイド.md」に従い、
GET /api/v1/status から自動シャットダウンのON/OFFとBackburnerの残りジョブ数を表示してください。
ON/OFFの表示には auto_shutdown.enabled、残りジョブ数には jobs.actionable を使ってください。
jobs.manager_available が false、または jobs.actionable が null の場合は0件と表示せず、
「Backburner状態を取得できません」と表示してください。
必要なら POST /api/v1/auto-shutdown/on と /off を呼ぶ切り替えUIも追加してください。
接続先は http://<SHUTDOWN_MANAGER_IP>:8765 です。
```
