# proxsync

[![Version](https://img.shields.io/badge/version-2.1.2-blue.svg)](https://github.com/XiuJie2/proxsync)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/)
[![NetBox 4.5–4.6](https://img.shields.io/badge/NetBox-4.5%20–%204.6-green.svg)](https://netbox.dev/)
[![Proxmox VE](https://img.shields.io/badge/Proxmox-VE%20%2B%20PBS-orange.svg)](https://www.proxmox.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

將 **Proxmox Virtual Environment (PVE)** 與 **Proxmox Backup Server (PBS)** 的資產資料自動同步到 **NetBox** 的原生插件。支援多叢集、多 PBS 伺服器、排程同步、Webhook 事件驅動，以及 Discord 通知。

---

## 目錄

- [專案截圖](#專案截圖)
- [功能特色](#功能特色)
- [系統需求](#系統需求)
- [安裝](#安裝)
- [設定](#設定)
- [使用方式](#使用方式)
- [資料對應](#資料對應)
- [專案結構](#專案結構)
- [設定優先級](#設定優先級)
- [常見問題](#常見問題)
- [開發](#開發)
- [授權](#授權)
- [致謝](#致謝)

---

## 專案截圖

<!--
  將截圖放進 docs/screenshots/ 目錄，檔名對應下方即可自動顯示。
  建議尺寸：1600x900 或以上，PNG 格式。
-->

### Dashboard

![Dashboard](docs/screenshots/dashboard.png)

### PVE Cluster 詳情

![PVE Cluster](docs/screenshots/pve-cluster.png)

### Sync Jobs 同步歷史

![Sync Jobs](docs/screenshots/sync-jobs.png)

### 備份通知範例（舊版 Telegram 截圖，待更新為 Discord）

![Notification](docs/screenshots/telegram-notification-smaller.png)

---

## 功能特色

### Proxmox VE 同步

- 節點 → NetBox **Device**（CPU、記憶體、網路介面、Primary IP）
- VM / CT → NetBox **Virtual Machine**（狀態、規格、磁碟、標籤）
- QEMU Guest Agent 整合，從執行中 VM 取得實際 IP 位址
- 配置漂移偵測：自動發現 VM 的 CPU / 記憶體設定變更
- 節點放置檢查：VM 描述 (Notes) 內若標記 `node: <預期節點>`，當實際所在節點與標記不符時透過 Discord 提醒
- Guest Agent 異常提醒：VM 執行中卻取不到 IP（QEMU Guest Agent 未啟用或未安裝）時透過 Discord 提醒
- VM 佈建規劃驗證：每次同步自動比對「VM 佈建」規劃中的記錄——VM 是否已建立、QEMU Guest Agent 是否配置好、IP 是否可取得且與規劃一致，全部通過即自動標記規劃記錄為完成，否則持續提醒
- IP 衝突自動判斷：兩台 VM 設定了相同 IP 時，若雙方都在開機中則無法自動判斷、發 Discord 通知交由人工處理；若一開一關，自動把 IP 歸給開機中的那台
- 備份逾期提醒：PBS 與 Veeam 各自獨立判斷，互不影響，通知都以 VM 為單位（不針對備份任務發送）。PBS 監控的 VM 由每台 PBS 伺服器各自設定：「備份檢查的叢集」中、同時具備該伺服器每日/每週/每月其中一組全部標籤，且沒有「忽略標籤」（Settings 頁，預設 `NO-Backup`）的 VM，PBS 備份超過「PBS Backup Settings」頁設定的天數（預設 7 天）或 PBS 從未備份就提醒；Veeam 不看這兩個標籤，監控所有在 Veeam 備份任務中的 VM（只留有舊還原點、已不在任何任務中的 VM 不檢查），以下任一就是異常：逾期（依備份任務名稱判斷：含 Everyday 為 1 天、含 Everymonth 為 31 天，其他任務用「Veeam Backup Settings」頁的天數，預設 7 天）、最後一次備份失敗（包含任務找不到 VM 而沒有處理，原因取自 Veeam 的 session log）。伺服器頁另外標示超過時間沒執行的任務（Everymonth 任務 32 天），只標示不發通知。沒選叢集的 PBS 伺服器不檢查任何 VM（備份仍會同步記錄）；有選叢集時，同步也只把備份對應到這些叢集的 VM，VMID 跨叢集重複時才對得準；Veeam 在「Veeam Backup Settings」頁限定監控叢集。PBS 逾期在 PBS 同步後發送、Veeam 異常在 Veeam 同步後發送（PVE 叢集同步不發），透過獨立的 Discord 頻道每台 VM 發一則（PBS 開頭 🟠、Veeam 開頭 🟢）；同一台 VM 20 小時內只提醒一次，但異常內容改變（例如又失敗一次）會馬上再通知；Dashboard 告警區的數字就是會收到提醒的 VM 數
- 增量同步：透過 SQLite state_db 追蹤變更，避免全量更新

### 多叢集支援

- 每個 PVE 叢集獨立設定連線、NetBox Site、Cluster、Cluster Type
- VM serial key 以 `vmid::cluster_id` 為複合鍵，正確處理跨叢集 vmid 重複的情況
- 節點名稱衝突時（不同叢集有同名節點）自動加上叢集名稱後綴

### Proxmox Backup Server 同步

- PBS 主機 → NetBox **Device**（版本、規格、網路介面）；PBS 設定可關聯已上架的設備（預設依節點名稱自動關聯），同步只更新系統資訊，不會覆寫設備的型號、角色、站點與機櫃位置
- 同步連續失敗達設定次數（預設 2 次）時發送告警，恢復後再通知一次
- 讀取所有 Datastore 備份快照，更新對應 VM 的 **Backup Status**（最後備份時間、大小）
- 支援多台 PBS 伺服器，每台獨立設定

### Veeam Backup & Replication 監控

- 透過 **WinRM + Veeam PowerShell** 讀取備份任務與還原點（Community Edition 的 REST API 不開放 job / session / restore point，因此不走 REST API）
- 每個備份任務的最後一次執行結果（Success / Warning / Failed）與每台 VM 的結果、失敗原因
- 每台 VM 的最新還原點，寫入 **Veeam Backup Status**（與 PBS 的 Backup Status 分開記錄、分開顯示）
- 依還原點內的 Proxmox VMID + 節點名稱對應 NetBox VM，跨叢集 VMID 重複時不會對錯
- 任務失敗 / 警告時透過備份告警 Discord 頻道通知，同一次執行只通知一次
- 已啟用的任務超過設定時數（預設 26 小時）沒有執行時告警（偵測排程停擺）
- Repository 容量顯示，剩餘空間低於設定比例（預設 10%）時告警
- 伺服器頁顯示授權用量（Community Edition 上限 10 個 instance，用滿時標示）
- 依 Host IP 自動關聯 NetBox 中執行 Veeam 的設備或 VM
- 同步連續失敗達設定次數時告警，恢復後再通知一次
- NetBox VM 頁面右側新增「備份狀態」面板，PBS 與各台 Veeam 分列
- 支援多台 Veeam 伺服器，每台獨立設定

### 排程自動同步

- 每個 PVE 叢集、PBS 伺服器和 Veeam 伺服器均可設定同步週期：`hourly`、`every_3h`、`every_6h`、`daily`、`weekly`
- 由系統 cron 每 15 分鐘執行 `run_scheduled_syncs` management command，自動觸發到期的同步
- 同步中時不重複觸發（避免排隊堆積）

### 事件驅動（Webhook）

- 內建 Webhook 接收端點，接收 PVE 事件（VM 啟動/停止/遷移/備份完成）
- 接收到事件後自動觸發對應同步任務
- HMAC-SHA256 簽名驗證（可選）

### Web UI 管理

- **Dashboard**：PVE 叢集狀態、PBS 伺服器狀態、同步統計、Webhook URL 一鍵複製
- **PVE Clusters**：新增／編輯／刪除 PVE 叢集連線設定
- **PBS Servers**：新增／編輯／刪除 PBS 伺服器連線設定
- **Sync Jobs**：完整同步歷史，含狀態、執行時間、VM 統計
- **Webhook Events**：查看所有收到的 Webhook 事件及處理狀態
- **Backup Status**：每台 VM 的備份狀態一覽
- **Settings**：NetBox API、Discord 通知、Webhook 密鑰等設定

### 通知

- Discord Bot 整合，同步成功／失敗／異常時傳送通知
- 透過頻道 ID 指定通知目標（Discord 開發者模式下右鍵頻道「複製頻道 ID」取得）

---

## 系統需求

| 元件 | 版本需求 |
|---|---|
| Python | 3.12+ |
| NetBox | 4.5 – 4.6.x |
| Proxmox VE | 6.0+ |
| Proxmox Backup Server | 2.x（可選） |
| Veeam Backup & Replication | 13（可選）；伺服器需開啟 WinRM（預設 5985）並安裝 PowerShell 7（VBR 13 安裝時內含） |
| Redis | 任意版本（NetBox RQ Worker 需要） |
| arping | 可選；VM 佈建頁的 IP 空閒偵測需要，見下方 FAQ |

---

## 安裝

### 1. 安裝插件

```bash
/opt/netbox/venv/bin/pip install proxsync
```

### 2. 啟用插件

在 NetBox 的 `configuration.py` 中加入：

```python
PLUGINS = [
    "pve_sync_plugin",
]
```

### 3. 建立資料表

```bash
cd /opt/netbox/netbox
/opt/netbox/venv/bin/python manage.py migrate pve_sync_plugin
/opt/netbox/venv/bin/python manage.py collectstatic --no-input
```

### 4. 重啟服務

```bash
sudo systemctl restart netbox netbox-rq
```

### 5. 設定排程自動同步

在 crontab 加入以下排程，每 15 分鐘檢查一次是否有到期的同步任務：

```bash
crontab -e
```

加入：

```
*/15 * * * * cd /opt/netbox/netbox && /opt/netbox/venv/bin/python manage.py run_scheduled_syncs >> /var/log/netbox-pve-scheduled-sync.log 2>&1
```

### 6. 在 Web UI 完成設定

前往 `Plugins → Proxmox Sync → Settings`，填入 NetBox URL、API Token，以及 Discord 通知設定（可選）。

接著前往 `Plugins → Proxmox Sync → PVE Clusters → Add` 新增第一個 PVE 叢集連線。

> 設定好 cron 後，只需在各叢集設定中選擇同步週期，系統即會自動執行。

---

## 設定

所有設定均可在 Web UI 完成，無需修改設定檔。

### 基本設定

前往 `Plugins → Proxmox Sync → Settings`：

| 欄位 | 說明 |
|---|---|
| NetBox URL | NetBox API 位址（如 `http://localhost:8001`） |
| NetBox Token | NetBox API Token |
| Discord Bot Token | Discord 機器人 Token（可選，於 Discord Developer Portal 建立） |
| Discord Channel ID | 通知目標頻道 ID（開發者模式下右鍵頻道「複製頻道 ID」） |
| Webhook Secret | Webhook HMAC 簽名密鑰（可選，留空則不驗證） |
| Default Site | 預設對應的 NetBox Site 名稱 |
| Default Cluster Type | 預設叢集類型名稱 |
| State DB Path | 狀態資料庫路徑（預設 `/var/lib/netbox/pve-sync-state.db`） |

### 新增 PVE 叢集

前往 `Plugins → Proxmox Sync → PVE Clusters → Add`：

| 欄位 | 說明 |
|---|---|
| Name | 叢集識別名稱（用於日誌、排程識別） |
| PVE Host | PVE API URL，如 `https://pve01:8006` |
| PVE User | API 使用者，如 `root@pam` |
| PVE Token | API Token 名稱 |
| PVE Secret | API Token 密鑰 |
| NetBox Site | 對應的 NetBox Site |
| NetBox Cluster Type | 叢集類型（預設 `Proxmox`） |
| NetBox Cluster | 對應的 NetBox Cluster 名稱 |
| Sync Schedule | 自動同步週期（`Disabled`／`Hourly`／`Every 3 hours` 等） |
| Enabled | 是否啟用此叢集同步 |

### 新增 PBS 伺服器

前往 `Plugins → Proxmox Sync → PBS Servers → Add`：

| 欄位 | 說明 |
|---|---|
| Name | 伺服器識別名稱 |
| PBS Host | PBS API URL，如 `https://pbs01:8007` |
| PBS Token Name | API Token，如 `root@pam!apitoken` |
| PBS Token Secret | Token 密鑰 |
| PBS Node Name | PBS 節點名稱 |
| NetBox Site | 對應的 NetBox Site |
| Sync Schedule | 自動同步週期 |
| Enabled | 是否啟用 |

### 新增 Veeam 伺服器

前往 `Plugins → Proxmox Sync → Veeam Servers → Add`：

| 欄位 | 說明 |
|---|---|
| Name | 伺服器識別名稱 |
| Host | Veeam B&R 伺服器主機名稱或 IP |
| WinRM Port | 預設 `5985`（HTTP，NTLM 加密）；HTTPS 通常為 `5986` |
| WinRM Use HTTPS / Verify SSL | 使用 HTTPS 時勾選 |
| Username / Password | 可透過 WinRM 登入並執行 Veeam PowerShell 的 Windows 帳號（建議建立專用帳號） |
| Sync Schedule | 自動同步週期（每次約需 20–60 秒，主要花在載入 Veeam 模組） |
| Enabled | 是否啟用 |

> 連線密碼（PVE secret、PBS token secret、Veeam 密碼）以 NetBox 的 `SECRET_KEY` 衍生的金鑰加密儲存，且不會出現在 NetBox 變更紀錄中。**更換 `SECRET_KEY` 後需重新輸入這些密碼。**
>
> NTLM 需要 `pywinrm>=0.5`（使用 pyspnego）。舊版 pywinrm 走 `ntlm-auth`，在 OpenSSL 3 上會因 MD4 被停用而失敗（`unsupported hash type md4`）。

---

## 使用方式

### 手動觸發同步

**PVE 同步**：Dashboard 頁面右上角選擇叢集後點擊「Sync Now」

**PBS 同步**：Dashboard 頁面 PBS Servers 區塊點擊各伺服器的 `⟳` 按鈕，或進入 PBS 伺服器詳情頁點擊「Sync This PBS Server Now」

**VM 頁面同步**：在 NetBox Virtual Machine 詳情頁頂部點擊「Proxmox Sync」按鈕，觸發該 VM 所屬叢集的同步

### Management Command

```bash
cd /opt/netbox/netbox

# 同步指定叢集
/opt/netbox/venv/bin/python manage.py pve_sync --cluster production

# 等待完成並取得結果
/opt/netbox/venv/bin/python manage.py pve_sync --cluster production --wait --timeout 300

# 檢查哪些叢集即將觸發（不實際執行）
/opt/netbox/venv/bin/python manage.py run_scheduled_syncs --dry-run

# 手動執行所有到期的排程同步
/opt/netbox/venv/bin/python manage.py run_scheduled_syncs
```

### Webhook 接收

Webhook 端點（無需認證，支援 HMAC 驗證）：

```
POST /plugins/pve-sync/webhook/
```

請求格式：

```json
{
  "event": "vm-started",
  "node": "pve01",
  "vmid": 100,
  "vmname": "web-server-01"
}
```

支援的事件類型：`vm-started`、`vm-stopped`、`vm-migrated`、`backup-done`、`backup-failed`、`configuration-change`

若設定了 `webhook_secret`，需在 Header 加入：

```
X-PVE-Signature: <hmac-sha256-hex>
```

### REST API

```bash
# 觸發同步
POST /api/plugins/pve-sync/jobs/trigger/

# 查詢同步任務
GET /api/plugins/pve-sync/jobs/

# 查詢 PVE 叢集設定
GET /api/plugins/pve-sync/clusters/

# 查詢備份狀態（PBS）
GET /api/plugins/pve-sync/backup-status/

# 查詢 Veeam 伺服器 / 各 VM 的 Veeam 備份狀態
GET /api/plugins/pve-sync/veeam-servers/
GET /api/plugins/pve-sync/veeam-backup-status/?problem=true
```

---

## 資料對應

### PVE → NetBox

| PVE | NetBox | 備註 |
|---|---|---|
| 節點 | dcim.Device | 節點名稱為設備名稱；跨叢集同名時自動加上叢集後綴 |
| 節點狀態 `online` | `active` | 其他狀態對應 `offline` |
| 節點網路介面 | dcim.Interface + ipam.IPAddress | 含 MAC 與 IP |
| VM / CT | virtualization.VirtualMachine | |
| `status: running` | `active` | |
| `status: stopped` | `offline` | |
| `vcpus` | vcpus | |
| `memory` | memory_mb | |
| `ostype` | platform | 自動建立 |
| PVE tags | NetBox Tags | |
| 網路介面 MAC | VMInterface | |
| QEMU Agent IP | IPAddress | 僅執行中 VM |

### PBS → NetBox

| PBS | NetBox | 備註 |
|---|---|---|
| PBS 節點 | dcim.Device | 含 CPU、記憶體、磁碟資訊 |
| 備份快照 | PveBackupStatus.last_backup | 取各 VM 最新快照 |
| 快照大小 | PveBackupStatus.backup_size | bytes |
| 備份狀態 | `success`（≤7天）/ `failed`（>7天） | |

### Veeam → NetBox

| Veeam | NetBox | 備註 |
|---|---|---|
| 備份任務最後一次執行 | VeeamServerConfig.job_summary | 結果、時間、失敗的 VM 與原因 |
| 每台 VM 在最後一次執行的結果 | VeeamBackupStatus.last_result | `success` / `warning` / `failed` / `running` |
| 最新還原點 | VeeamBackupStatus.last_restore_point | 以 VBR 伺服器本地時間換算時區 |
| 還原點中的 Proxmox VMID / 節點 | 對應 VirtualMachine | VMID 重複時再比節點、VM 名稱，無法判斷則跳過 |

---

## 專案結構

```
proxsync/
├── pve_sync_plugin/
│   ├── __init__.py               # PluginConfig（v2.1.0）
│   ├── models.py                 # PveSyncJob / PveClusterConfig / PbsServerConfig
│   │                             # PveBackupStatus / PvePluginSettings / PveWebhookEvent
│   ├── views.py                  # Web UI views
│   ├── urls.py                   # URL 路由
│   ├── forms.py                  # 表單
│   ├── tables.py                 # 列表表格
│   ├── filtersets.py             # 篩選
│   ├── navigation.py             # 側欄選單
│   ├── choices.py                # Enum（同步狀態、排程週期）
│   ├── tasks.py                  # RQ 背景任務（PVE / PBS 同步、Webhook 處理）
│   ├── signals.py                # VM 建立時自動建立 PveBackupStatus
│   ├── template_content.py       # VM 詳情頁注入「Proxmox Sync」按鈕
│   ├── utils.py                  # get_plugin_config()（DB → config → env 優先級）
│   ├── view_helpers.py           # has_active_sync_job() 等共用 helper
│   ├── sync/
│   │   ├── engine.py             # PVE 同步引擎（OptimizedPVEToNetBoxSync）
│   │   └── config_bridge.py      # DB 設定 → 同步引擎所需的 config dict
│   ├── management/commands/
│   │   ├── pve_sync.py           # manage.py pve_sync
│   │   └── run_scheduled_syncs.py# manage.py run_scheduled_syncs（排程驅動）
│   ├── migrations/               # 資料庫 Migration
│   ├── templates/pve_sync/       # Django 模板
│   └── api/                      # REST API（序列化、ViewSet、路由）
│
├── pve_sync.py                   # PVE 同步引擎核心
├── pbs_sync.py                   # PBS 同步腳本
├── state_db.py                   # SQLite 增量同步狀態管理
├── config.py                     # 設定讀取（env / YAML）
├── pyproject.toml
└── requirements.txt
```

---

## 設定優先級

`get_plugin_config(key)` 依以下順序取值：

1. **Web UI Settings**（`PvePluginSettings` 資料表，有快取）
2. **`PLUGINS_CONFIG["pve_sync_plugin"]`**（`configuration.py`）
3. **環境變數**（`NB_API_URL`、`NB_API_TOKEN`、`DISCORD_BOT_TOKEN` 等）
4. **預設值**

---

## 常見問題

**Q：排程同步設定好後沒有自動執行**

確認 cron 是否已設定：

```bash
sudo crontab -l | grep run_scheduled_syncs
```

若沒有輸出，請按照「安裝 → 步驟 5」加入 cron 排程。另可手動執行確認邏輯：

```bash
cd /opt/netbox/netbox
/opt/netbox/venv/bin/python manage.py run_scheduled_syncs --dry-run
```

**Q：同步失敗，提示「No enabled PVE cluster config found」**

前往 `Plugins → Proxmox Sync → PVE Clusters → Add` 新增叢集設定，確認 `Enabled` 已勾選。

**Q：PBS 伺服器顯示同步成功，但 NetBox 裝置清單看不到設備**

確認 PBS Host 與 PBS Node Name 設定正確，且插件可連線至 PBS API（`https://pbs-host:8007`）。若連線失敗，同步任務會記錄為失敗狀態。可至 `Sync Jobs` 查看詳細錯誤訊息。

**Q：兩個叢集有相同的 vmid，同步後 VM 資料互相覆蓋**

v2.1.0 已修正此問題，VM 以 `vmid::cluster_id` 為複合鍵區分，不同叢集的相同 vmid 會正確同步為獨立的 NetBox VM。若你正在使用舊版，請升級至 v2.1.0。

**Q：兩個叢集有相同名稱的節點（如都叫 `pve`），裝置名稱衝突**

v2.1.0 已修正：同一 Site 下節點名稱衝突時，會自動改為 `{node}-{cluster_name}` 後綴格式（如 `pve-智楊老師`）。

**Q：Discord 通知未收到**

1. 確認 Bot Token 正確，且 Bot 已被邀請加入目標伺服器
2. 確認 Bot 在目標頻道有「發送訊息」權限
3. 確認 Channel ID 正確（Discord 開發者模式下右鍵頻道「複製頻道 ID」取得），並在 Settings 頁面更新後儲存

**Q：Webhook 回應 500 錯誤**

確認 NetBox 版本為 4.5+，且 `netbox-rq` 服務正在執行：

```bash
systemctl status netbox-rq
```

**Q：PBS 備份狀態沒有更新到 NetBox VM**

PBS 備份記錄需透過 `pve_vmid` custom field 與 NetBox VM 比對。若 VM 尚未設定 `pve_vmid`，可在 NetBox 建立 Integer 類型的 `pve_vmid` custom field，並執行一次 PVE 同步填入數值。

**Q：`/var/lib/netbox/` 目錄不存在**

```bash
mkdir -p /var/lib/netbox
chown netbox:netbox /var/lib/netbox
```

**Q：VM 佈建頁的 IP 探測一直顯示「Ping 無回應」，但該 IP 明明已經被使用**

IP 探測順序為 NetBox IPAM → ARP → Ping → 常見 TCP Port，前提是這台伺服器本身要能觸及目標網段：

1. 確認此伺服器的網卡有加到目標網段（`ip a`），否則探測是走路由跨網段，ARP 完全用不上，且許多主機（尤其 Windows 預設防火牆）不回應跨網段的 ICMP，會被誤判為空閒。
2. 確認已安裝 `arping`（`apt install iputils-arping` 或對應套件），並授予 `CAP_NET_RAW`，因為 `netbox`/`netbox-rq` 服務是以非 root 使用者執行，`arping` 預設需要 root 才能送出原始封包：
   ```bash
   sudo setcap cap_net_raw+ep $(which arping)
   ```
   套件升級後 capability 可能被重置，需要重新執行上述指令。
3. 即使以上都設定好，若目標主機連 TCP 也完全擋，仍可能誤判為空閒——最準確的做法還是把該網段實際已分配的 IP 匯入 NetBox IPAM。

---

## 開發

```bash
# 複製專案
git clone https://github.com/XiuJie2/proxsync.git
cd proxsync

# 安裝至 NetBox venv（開發模式）
/opt/netbox/venv/bin/pip install -e .

# 套用 migration
cd /opt/netbox/netbox
/opt/netbox/venv/bin/python manage.py migrate pve_sync_plugin

# 重啟
systemctl restart netbox netbox-rq
```

---

## 授權

MIT License

---

## Maintainer

This project is maintained by **Li Shi Jie (李仕傑)**.

- **GitHub:** [@XiuJie2](https://github.com/XiuJie2)
- **PyPI:** [lixiujie85](https://pypi.org/user/lixiujie85/)

The GitHub account **@XiuJie2** and the PyPI maintainer account **lixiujie85** are both operated by Li Shi Jie.

---

## 致謝

- [Proxmox](https://www.proxmox.com/) — 優秀的虛擬化與備份平台
- [NetBox](https://netbox.dev/) — 強大的網路基礎設施管理系統
- [pynetbox](https://github.com/netbox-community/pynetbox) — Python NetBox API 客戶端
- [proxmoxer](https://github.com/proxmoxer/proxmoxer) — Proxmox API 封裝
