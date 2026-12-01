# Welcome 卡的 Helper 代驗

新人可在任何一張真正的 Welcome 卡按「我是人類」為自己驗證。Helper 代驗則從該新人本次入會的 Welcome 訊息選「應用程式 → 幫呢位新人驗證」，核對私下顯示的暱稱、帳號及會員 ID，再確認派發 Verified。取消或確認逾時，可重新從原卡開啟。代驗只適用於已通過 Discord 入群守則的成員。曾經驗證而現時沒有 Verified 的成員須交管理員覆核。

## 部署後一次性設定

指令同步後，由管理員進入「伺服器設定 → 整合 → Con9sole 助手」，選取單一訊息指令「幫呢位新人驗證」，為指定 Helper 身份組開啟使用權限。沿用指令的管理伺服器預設權限，勿把指令開放給 @everyone 或改整個應用程式的權限。Helper 只需使用此指令；派發 Verified 由助手執行。Discord 的指令顯示範圍以伺服器整合設定為準。[Discord 指令權限](https://docs.discord.com/developers/interactions/application-commands#permissions)

## 驗收

- 普通會員從公開 Welcome 卡使用「我是人類」，在訊息的「應用程式」選單不應見到代驗指令。
- 用 Helper 身份在目標新人的 Welcome 卡開啟代驗。確認前核對沒有派角色，取消後亦沒有派角色。以管理員身份重複核對可見性。
- 只有成功確認才應見到新的 Verified 角色變更。私人會員角色日誌會顯示發起人、Helper／管理員代驗、助手執行帳戶及受影響的新人。
- 用舊入會紀錄的卡、一般訊息或沒有權限的帳戶均不可派角色。正式 Discord 的選單可見性、角色與日誌需在部署及設定後驗收。
