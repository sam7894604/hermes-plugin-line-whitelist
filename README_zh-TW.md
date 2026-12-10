# hermes-plugin-line-whitelist

> [English](README.md) · **繁體中文**

給 [Hermes Agent](https://github.com/NousResearch/hermes-agent) LINE 閘道用的權限控制外掛。陌生人和新群組會先進「待審」，管理員在卡片或 Web console 上核准或忽略；任何「誰可以跟機器人說話」的變更，都要在確認管道上按 ✅ 才生效。

功能：

- **白名單＋待審佇列**：未授權的私訊、群組、聊天室排進待審，管理員可在 LINE、Telegram、Discord 卡片或 Web console 核准。
- **群組模式**：全員可對話，或只限指定成員；每個群組可單獨設定要不要 @ 才回應。
- **所有變更都要確認**：群內管理員指令（`授權本群`、`授權 @成員`、`開放全員`、`取消授權`、`名單`）和 `line_whitelist` 助理工具都只會「提出」變更，管理員在確認管道按 ✅ 或在 Web console 確認後才生效，24 小時後過期。
- **群組旁聽**：已授權群組裡沒 @ 機器人的訊息會留作下次 @ 時的脈絡，包含最近的圖片與檔案。
- **Web console**：Hermes Dashboard 的「LINE 白名單」分頁，有待處理、群組與成員、私訊白名單、已忽略、7 天授權紀錄和設定。設計說明在 [`docs/line-console/`](docs/line-console/README.md)。
- **Telegram `/line` 面板**：在 Telegram 查看與編輯 LINE 群組。

## 組成

| 目錄 | 類型 | 用途 |
|---|---|---|
| `platforms/line` | 平台覆寫 | 繼承內建 LINE adapter：白名單、待審、群內指令、@ 規則、旁聽、`line_whitelist` 工具 |
| `platforms/telegram` | 平台覆寫 | 繼承內建 Telegram adapter：授權卡片與 `/line` 面板 |
| `platforms/discord` | 平台覆寫 | 繼承內建 Discord adapter：授權卡片（另有可選的 `? `／`?? ` 選項按鈕，見其 README） |
| `line-whitelist` | dashboard | Web console 分頁 |

三個 `platforms/*` 會用子類別**取代 Hermes 內建的 LINE、Telegram、Discord adapter**。如果和你的 Hermes 版本不相容，會記一筆 ERROR 並改回內建 adapter，平台照常運作，只是少了這些功能。因為覆寫了核心 adapter，這個外掛不適合放進 Hermes 官方外掛目錄，請直接從這個 repo 安裝。

不需要 Telegram 或 Discord 卡片的話，可以不啟用那兩個覆寫。

## 安裝

```bash
git clone https://github.com/sam7894604/hermes-plugin-line-whitelist "${HERMES_HOME:-$HOME/.hermes}/line-whitelist-plugin"
bash "${HERMES_HOME:-$HOME/.hermes}/line-whitelist-plugin/install.sh"
hermes plugins enable line-whitelist platforms/line platforms/telegram platforms/discord
hermes plugins list
hermes gateway restart
```

更新：`git pull` 後重啟 gateway（Dashboard 若是獨立服務也要重啟）。

## 設定

1. **關掉 allow-all**：`LINE_ALLOW_ALL_USERS` 不設或設為 `false`，否則所有人都算授權，白名單沒有作用。已寫在 `LINE_ALLOWED_*` 環境變數裡的 ID 仍然有效。修改 `$HERMES_HOME/.env` 裡這幾個值不用重啟就會生效；這類群組在 Web console 顯示「在 .env 管理」，不能從 console 移除。
2. **至少設定一位 LINE 管理員**（`config.yaml` 的 `platforms.line.admins`，LINE userId `U…`）。管理員永遠能對話、能用群內指令，並在和機器人的 1:1 聊天室收到確認卡片。其他設定之後可在 Web console 的「設定」修改。
3. **其他平台的卡片管理員**（選用）：`platforms.line.card_admins.telegram`／`discord` 填使用者 ID；`unauthorized_notify` 可設成 `telegram:<chat id>`；`approval_channels` 決定哪些平台能確認。卡片只送給有指名的人；一個平台沒指名任何人，就不送卡片。
4. **讓助理工具只在 LINE 出現**：把 `line_whitelist` 加進其他平台的 `known_plugin_toolsets.<平台>`，並保留在 `platform_toolsets.line`。非管理員和子代理的呼叫一律拒絕。

詳細流程見 [`platforms/line/PERMISSIONS.md`](platforms/line/PERMISSIONS.md)。

## 啟用前要知道的事

- **LINE 卡片會用掉推播額度**：送到管理員 LINE 聊天室的卡片是 push 訊息，會算進 LINE 官方帳號每月的訊息額度（免費方案額度很少）。每個新來源、每個待確認變更都會給每位 LINE 管理員送一張。若在意，可把 `approval_channels.line` 設為 `false`，改用 Telegram、Discord 或 Web console 核准。一般回覆會盡量用免費的 reply token。
- **卡片不會送到 home channel**：舊版在平台沒有指名管理員時，會把卡片送到 Hermes 的 home channel（`LINE_HOME_CHANNEL` 等），那裡常是群組，會讓群組名稱和 ID 曝光，而且沒人按得了。現在沒有指名對象的平台不送卡片；如果什麼都送不出去而只有 LINE home channel，它只會收到一句不含名稱和 ID 的提醒。
- **非卡片管理員按按鈕**時，會看到「只有卡片管理員能操作」以及自己的 Telegram／Discord ID，方便請管理員在 Web console 設定裡加入。

## 授權

[MIT](LICENSE)
