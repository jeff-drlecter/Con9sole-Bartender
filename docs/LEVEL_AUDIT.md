# Follow-up ranking review — 2026-11-08

Bar integration prepared locally: rank now renders a member card with level progress, collection count and private total/week/collection navigation. The quick/home rank labels are now My Member Card. Successful recorded drinks await the same durable activity award and show only its confirmed active-mode XP delta, including level-up text when applicable. The direct path does not also dispatch an award event; unavailable integration retains the existing listener fallback. Gifts award the actor, while collection progress continues to belong to the recipient. No daily-task bonuses or extra XP paths were added. Full suite after integration: 338 tests pass, including shared text cooldown, duplicate drink receipt, preview suppression and single-path delivery feedback. Not yet deployed or verified live.

Menu change prepared locally: direct quick-bar member rank, plus home-menu total and current-week leaderboard buttons. Existing home rank and admin entries were already registered; the previous chat statement that their integration was unconfirmed was incomplete. These read-only buttons bypass the activity menu cooldown and preserve private rank/leaderboard replies. Existing posted menus need regeneration after deployment to show added buttons. Full suite: 334 tests pass. This entry does not assert deployment or live button acceptance.

Open findings (not repaired by this menu change):

| Priority | Finding | Evidence / improvement |
| --- | --- | --- |
| P1 | Membership lifecycle is not fenced | Independent audit reproduced an old departure clearing newly earned rejoin XP. Isolated root reproduction also cleared a departed profile, then a stale activity callback recreated 1 XP while the member was absent. Fence departure and credit by membership generation/current membership. |
| P1 | Returning-member Lv5 policy is missing | Owner requires leaving to reset old XP and returning to start at Lv5 (355 XP). No level join handler seeds this baseline. Apply once per verified return, without adding weekly activity or replaying prior XP. |
| P2 | Interest actions have a lifetime receipt key | Two successful joins with different interaction IDs emitted the same game/user event ID; only the first earned XP despite 120 seconds between events. Use an action-specific receipt, retaining the shared engagement cooldown. |
| P2 | Exclusion changes race queued awards | Isolated reproduction applied a channel exclusion first, then a queued text credit still awarded 1 XP. Recheck eligibility inside the ledger lock. |
| P2 | Retained engagement inventory includes cleared XP | Independent audit found retained XP events still counted as retained after leave reset. Preserve audit history but classify it by reset/membership generation. |
| P2 | Exact snapshot importer can overwrite a hybrid baseline | Independent audit imported over hybrid plus historical compensation while leaving old configuration markers. Reject incompatible import state unless an explicit reviewed rebase is performed. |
| P2 | Weekly publication cancellation leaves a permanent claim | Independent audit cancelled after claiming but before send; retry remained blocked. Introduce recoverable pending/sent publication state; Discord send and DB acknowledgement cannot be globally atomic. |

The race reproductions used temporary SQLite databases and fake Discord objects. No production XP or settings were changed, and these findings do not establish that live member scores were affected. Source allowlist updates should also reconcile thread membership immediately rather than waiting for reconnect; role-repair REST work should have a bounded budget so voice accounting is not delayed indefinitely.

---

# Owner-approved hybrid baseline update — 2026-11-07

The owner explicitly accepts public-leaderboard XP with unique current account-alias reconciliation and highest role-floor fallback, instead of waiting for an official lossless export. This supersedes the earlier requirement for an ID-bearing API export as a prerequisite for **this approximate baseline operation**. Ambiguous alias matches/duplicate public owners use role floors; public scores below a known role are held; unknown/departed rows are excluded, and members without evidence are not assigned invented zero baselines.

The full observed120 ranks must be present, captured recently, and all ten actual level-role IDs verified. The source capture time is preserved, never refreshed by re-submitting old data. Plans capture per-member source kind, roster hash and role mapping. Commit uses role/ledger locks, rechecks current identities/roles, creates a verified backup, replaces the baseline transactionally and archives the pre-capture shadow ledger. Post-capture accepted events are replayed; cooldowns are retained. Retrying the same plan is idempotent. Old Amari weekly balances remain unknown; historical bonus remains separate. Formal role/announcement activation remains gated independently.

# Current deployed status — 2026-11-08 (Hong Kong)

**ACTIVE: Con9sole-Bartender took over at10:28 Hong Kong.** The owner-approved hybrid baseline, ordinary historical compensation, actual voice awards and test-account role recovery are complete. This replaces the earlier NO-GO status for the current accepted scope; dated audit entries below are history.

| Area | Verified result | Practical boundary |
| --- | --- | --- |
| Baseline | Full120 public rows;87 unique current aliases plus5 role floors committed with backup;12 Unknown treated departed |19 unmatched ranks held; members without evidence were not assigned invented zero profiles |
| Historical activity | Full1,898-scope retained-text scan; shared60s net replay; two members compensated once with verified backup |Deleted messages and historical Booster bonuses not inferred; old Amari weekly balances unknown |
| Text/Bot | Shared60s,1 ordinaryXP, no extra activity cap, Booster×2 |Third-party activity requires a supported, allowlisted observable result; private interactions are not globally observable |
| Voice | Actual four-person call credited25XP each after five minutes; timer and attendance-race defects fixed |AFK/deaf/stage listeners excluded; no invented offline attendance |
| Roles | All10 safe mappings verified; real test Lv30 role removed/restored; reviewed cutover plan had1upgrade,91keep,101untouched,0held |Missing-profile role holders/conflicts/protected downgrades block takeover |
| Cutover | Complete managed-role snapshot and verified backup; active settings/jobs/watermarks committed atomically; initial queue drained |No historical upgrade-announcement burst; all accepted scores retained |
| Old Amari | Everyone blacklisted, voice disabled, announcements off, rewards verified empty |Old XP retained; restore mappings/settings from the captured snapshot if reverse cutover is required |
| Validation |333 tests pass plus independent audit and live acceptance |This is evidence for the accepted Con9sole scope, not a guarantee of zero future bugs or universal Amari feature parity |

No manual public announcement or old-XP deletion was performed. The current admin panel reports active and completed role reconciliation. Historical entries below retain prior findings and do not reimpose an official lossless export prerequisite.

---
# Historical audit trail (superseded where the current table differs)

# Independent replacement audit — PR53

Date: 2026-11-06 (Asia/Hong_Kong). User explicitly requested an independent auditor alongside implementation.

**Verdict: NO-GO for replacing Amari.** The draft may be tested off/preview. Neither the original 226 passing tests nor the new audit regressions prove full product/data parity. No production cutover, Amari setting change or real score migration has occurred.

## Findings and disposition

| Finding | Priority | Disposition |
| --- | --- | --- |
| Independent progression curve changed level speed | P1 | Replaced with formula matching current official XP Info table. Checked 1–100 and 390–490, including highest reward400. Runtime verification remains open. |
| Level-only import loses within-level progress and weekly balance | P1 | Discord commit path blocked. Complete raw-XP importer is not yet implemented or proven. |
| Activation accepted two booleans and any nonempty reward mapping | P1 | Hard release gate `REPLACEMENT_READY=False`; true flags cannot bypass it. Gate may only be changed after evidence below passes. |
| Older concurrent role event could overwrite newer level | P1, reproduced | Global role-effect lock, latest durable total reread, current Discord member fetched before actual role mutation. Deterministic auditor race tests pass. |
| Config mutation during awaited role REST calls | P2 | Mode, source, exclusions and reward mappings use role-lock→ledger-lock ordering. Confirmed pause waits for current side effects, then blocks subsequent writes. |
| Mute/stream events reset every attendee's voice timer | P1 | Reconcile actual eligible set; unaffected peers retain time. 3→2, deaf2→1 and mute/stream regressions pass. |
| Cached voice attendance earned XP during gateway disconnect | P1 | Explicit disconnect fence, readiness guard, clear on ready/resume and no offline backfill. |
| Imported Amari snapshot plus retained preview double counts overlap | P1 | Identified and documented; level-only write blocked. Requires provenance/cutoff-aware migration, not additive snapshot import. |
| No verified XP/config/role recovery and reverse cutover | P1 operational | OPEN. Pause/image rollback is not recovery. Keep activation blocked. |
| Parser fixtures invented rather than captured from gateway | P2 | OPEN. Browser observation only establishes public results exist; no actual payload or real preview award has been verified. |
| Queued older events could duplicate latest milestone announcements | P2 | Durable notice watermark; suppress across process/Ledger restart, retry failed HTTP on later reconciliation. |
| Failed role assignment still announced membership | P2 | Notice watermark seeded before role write; role failure returns before announcing. Retry regression passes. |
| Reward roles could contain moderation powers | P2 | Reject moderation/channel/webhook/message/thread management powers in addition to admin/manage-guild/manage-roles; recheck for real Discord members during reconciliation. |

## Actual XP table evidence

Read current official `https://amaribot.com/xp-info` via the user's browser. Its table matches:

| Level | Total XP |
| --- | --- |
| 1 | 35 |
| 2 | 55 |
| 3 | 115 |
| 5 | 355 |
| 15 | 3,955 |
| 50 | 48,055 |
| 75 | 109,555 |
| 100 | 196,055 |
| 390 | 3,026,455 |
| 400 | 3,184,055 |
| 490 | 4,782,455 |

The closed-form curve is inferred from these displayed values, not from hidden application code. Website says its values are estimated; live runtime comparison is still mandatory. Current signed-in account's Developer Portal states no access and directs to its support team. No keys were created, copied or exposed. Historical API documentation alone is not proof of current export access.

## Required acceptance evidence

| Gate | Required evidence | Current state |
| --- | --- | --- |
| Data completeness | Every in-scope user ID/raw XP/level/within-level progress/weekly XP and relevant rewards; counts, checksum, source time | Missing |
| Runtime progression | Amari rank examples across low/high levels; actual normal/Booster text and eligible voice awards | Missing |
| Cutoff accounting | Explicit timestamp T, no overlap/loss across snapshot, shadow and new events; no additive double counting | Missing |
| Reward integrity | All10 mappings, safe roles/hierarchy, current authoritative membership, pre/post role snapshot | Partial code; live check missing |
| Third-party activity | Captured sanitized ordinary/pet/kill/death/rescue/edit fixtures; correct real ID and single preview award | Missing |
| Failure/recovery | Durable data backup+restore, external role restore, restart/outage/403/database failures, inverse migration of new XP | Missing |
| Deployment capacity | Live current Fly memory/CPU/storage and normal command behavior under representative load | Missing |
| Announcement policy | Accepted generic milestone behavior or exact original templates/modes/ping; failure semantics | Decision/implementation gap |

All gates must have concrete evidence before changing `REPLACEMENT_READY`. There is no admin UI override for missing evidence.

## Functional differences still requiring a decision or implementation

- Only generic milestone notices currently; ten existing custom announcement strings are captured but not automatically restored. No custom announcement editor, all-level mode or weekly winner announcement.
- No complete raw-XP/weekly import/export or role/XP recovery tool. Legacy level-only CSV is preview-only.
- New policy retains XP on leave while current Amari clears it. This is a deliberate proposed change, not parity.
- Text and bot activities share a cooldown and activities have a daily limit; these are new anti-farm policies.
- Voice amount25/5minutes is based on documented multiplier×interval, not observed live credit. Filtering policies may differ from Amari.
- Rank card is a private embed, not Amari's customizable image. Ranking UI is Top10, without exact personal rank or historical-week selector.
- Generic role/channel multipliers and original command aliases are not all implemented. Current Con9sole settings only require Booster×2; broader Amari feature parity is not claimed.

## Residual reliability boundaries

- Roles/announcements are retried on the next qualifying reconciliation, not by a durable background repair queue. This remains an activation-readiness gap for users who stop generating events after a failure.
- Discord REST send and SQLite notice acknowledgement cannot be atomic. A process crash after send but before marking the watermark may duplicate a notice. Tests cover queued-event duplicates and HTTP failure retry, not impossible global exactly-once semantics.
- A successful role add/remove sequence is externally non-atomic. Serial ordering and authoritative rereads reduce risk but do not substitute for a recovery drill.

## Review independence

The auditor read implementation/docs, independently reproduced the stale-role downgrade and added `tests/test_level_audit.py`; the implementer changed production code. Auditor tests use no production secrets/data and do not log into Discord. Final production replacement verdict remains NO-GO regardless of offline pass count.

## Continuation — executable transfer/recovery and parity work

The follow-up implementation adds `features/level_migration.py` plus offline-only `scripts/level_transfer.py`:

- Strict JSON, exact ID/XP types, independent roster/count matching, exact level/within-level validation, source freeze/cutover provenance.
- Atomic raw-XP replacement of preview totals. Accepted post-cutover journal events are replayed once; earlier shadow scores are discarded. Late pre-cutover message events are rejected by source timestamp.
- Shared cooldowns and same-day activity caps reconstructed from bridge events. Post-cutover manual adjustments/departures refuse migration pending an explicit policy instead of silently losing data.
- Original Amari weekly counter preserved as `amari-legacy`; it is not mislabeled as a known calendar week. Zero-XP members are included in the independent scope.
- SQLite backup API, standalone DELETE-journal artifacts, SHA256 and exact staged-byte validation, sidecar rejection, schema/integrity checks, all-table guild checks, restore forced off, and mandatory current-state checkpoint before restore.
- Level-role restore **plan** only, with canonical ID normalization and rejection of duplicate/unsafe role IDs. Actual Discord role application remains a separate live acceptance item.
- Durable role-repair jobs with backoff and version-specific acknowledgement. Failed users cannot monopolize the first repair batch. No further user interaction is required for retry while gateway is ready/active.
- Personal total rank, paginated rankings, historical ISO week/legacy counter selection, weekly top3 preview/publication command, ten original custom notices and editable all/milestone/off announcement policy.
- The latest observed original level log contains ordinary levels14/28/44/3/4/8/46/16/35/6, so the compatibility default is now all-level notices, ping on. `clear_on_leave` matches the verified Amari setting on, with optional retention and pre-clear archive. These replace the prototype's proposed policy differences.

Read-only public leaderboard observation covered **120 unique ranks**, including **12 Unknown entries**. All120 displayed XP/level pairs satisfy the current curve. The page provides no stable Discord IDs, so this is useful runtime level evidence, **not** a complete identity-safe migration export. Unknown names are not guessed or matched by rank.

Independent auditor added `tests/test_level_migration_audit.py` and reproduced/fixed reset cooldowns/caps, lost post-T adjustments, incompatible schema restore, normalized role-ID mistakes and a WAL overlay checksum bypass. All source fixes were performed by the implementer; auditor maintained its own tests.

These are implemented/tested primitives. No real source freeze, real score import, live role restore or inverse writeback to Amari has occurred. CLI requires Bot stopped and feature off; its `--offline` flag is an operator attestation, not proof that an external process has stopped. Never run it concurrently with the Bot.

### OFF diagnostic release acceptance

260 offline tests pass, including14 independent original audit regressions and10 independent migration audit regressions. Inspector now refuses exports outside the exact source allowlist; both view-channel and history permissions are required. Default unsupported messages return structural metadata only. Explicit private raw payload export is restricted to Administrator and the trusted Bot/thread. Standard fixture text is labeled as best-effort replacement requiring review, not guaranteed anonymization. No capture is automatically written to git.

Conditional approval is for OFF diagnostic deployment and existing-core smoke tests only. Main source settings/scores remain Amari-owned. No migration CLI, source freeze or activation is part of this release.

## Application response source correction — 2026-11-07

Live OFF diagnostics report Bot=True and Webhook=True for the selected game card. Discord documents interaction followups at `/webhooks/{application_id}/{interaction_token}` and exposes server-supplied `application_id` on messages. Accept this path only when application ID, webhook ID and author ID all match, plus the existing exact source allowlist. Arbitrary incoming webhooks remain rejected. Official references: https://github.com/discord/discord-api-docs/blob/main/developers/resources/message.mdx and https://github.com/discord/discord-api-docs/blob/main/developers/interactions/receiving-and-responding.mdx . Actual three-ID agreement and parser acceptance require live validation.

## Real game payload acceptance — 2026-11-07

PR56 deployment completed (Fly run42338138300). The selected original application response passed exact application/webhook/author agreement and source configuration while mode stayed OFF. Standard inspection confirmed trusted source, recognized normal battle format and an existing Discord member identity match. Pet inspection initially failed; explicit Administrator-only private raw inspection showed the owner line is followed by level/species details. Parser now anchors the first line, rejects pet fallback when mentions exist, and redacted real normal/pet projections are regression fixtures. No real account name or source message ID is committed in the fixtures.

This proves read-only source/normal-identity acceptance, not an actual XP award, pet binding, repeated-card behavior or successful Amari cutover. Those checks remain open.

## Owner cooldown policy — 2026-11-07

Bot activity is an additional path through the same 60-second text engagement cooldown; neither path gets a separate claim. Voice remains independently every 300 seconds. Owner rejected the additional 60-per-day bot cap; the default and live configuration must use activity_daily_cap=0 (unlimited). A 65-event regression verifies no daily cap while text shares the activity cooldown and voice retains its own interval. Optional positive caps remain backward-compatible for explicit future configuration only.

## Historical request and read-only collector — 2026-11-07

Owner requests Amari baseline migration plus Adventure Frontier compensation from 2026-08-18 00:00 Hong Kong. A separate persistent history audit database records immutable card IDs, timestamps and hashes, fixed source/cutoff scope and resumable cursors. Raw content/account names are not retained. Ordinary cards provide historical ID/name-hash collision evidence; late-edited cards never supply an owner association. Pets resolve only after all source collection and require a unique historical owner plus an exact current account-name hash. Renamed/departed/ambiguous identities stay unawarded. Current preview text/activity events are considered when excluding nearby candidates.

This is read-only collection and provisional game-only counting, not compensation or snapshot import. All candidates still lack historical Amari text-award evidence and historical Booster evidence. No changes to live XP, cooldowns, weekly periods or reward roles occur. An exact ID-bearing Amari baseline is still required; leaderboard display names are not safe ID evidence. Unknown rows are treated as departed per owner instruction. Validation: 276 tests pass, including collector isolation, crash/resume/idempotent observations, owner collisions and exclusion of late-edit identity evidence.

## Retained historical text evidence — 2026-11-07

The read-only history_text command fixes its user scope and baseline cutoff before scanning. It enumerates current message-capable channels, active threads and public/private archived threads, refuses missing permissions, persists only target user/message IDs and timestamps, and checkpoints atomically with observations. Status and replay also recheck the saved scope's permissions. Replays exclude users outside that fixed scope.

The evidence preview greedily replays text plus recognized game cards under the shared cooldown, subtracting text-only accepted events. A game that merely displaces a later text award is not counted as an extra XP. Post-baseline cards are excluded and an ambiguous initial cooldown is held. Results are **base-XP candidates**, never automatic bonus writes: retained history cannot recover deleted messages or historical Booster membership. No current cooldown, total, weekly score, roles or announcements are changed.

## Historical compensation preview and guarded writer

The history_bonus preview includes the exact net base-XP changes, evidence hash, member scope, baseline, time range and policy. The owner authorized historical compensation under the original ordinary1-XP/shared60s policy. After the full retained-history scan, the release gate permits that base-only compensation. It does not infer missing messages or historical Booster bonuses; an exact preview digest, explicit base_only flag and verified backup remain required. The formal replacement gate remains false.

The prepared writer creates a verified backup and atomically adds compensated totals plus administrator adjustment records and a durable full-manifest marker in existing settings (no schema change). Same-manifest retries are no-ops; another historical batch is rejected. It preserves current weekly counters, cooldowns, receipts and events, seeds notice watermarks and leaves mode OFF. Tests cover restore and rollback when a later member fails. No compensation had been applied when this preview was prepared; live execution is recorded separately.

## Live voice timer defect and correction

The real existing call exposed zero new voice XP. Inspection of the installed discord.py Guild class confirms that afk_channel_id is not a public property; afk_channel is the supported property. The old timer and diagnostic used the unsupported attribute, which raises AttributeError. Production now reads the public AFK channel object; a regression uses an actual Guild instance, avoiding the fake attribute that masked this bug.

The independent auditor also reproduced a second failure: a voice listener could remove another member's clock while the first award awaited SQLite, causing KeyError and stopping the loop. The timer now revalidates current membership and missing clocks, checks gateway/cohort again under the credit lock, never revives removed clocks after awaiting, and preserves newly added listener clocks. Five independent interleaving regressions cover departure, deafening, disconnect, lock wait and new joins. All320 offline tests pass; live25XP/5-minute acceptance is still required after this correction.

## Live voice acceptance and test-account role recovery preparation

Live diagnostics after the AFK/race correction show four eligible humans, a continuously running timer and25 durable voice XP per user after the first five-minute interval. Current Amari settings were re-read: voice on, multiplier5, cooldown5minutes, minimum2; ordinary text cooldown60 and no blacklists match the replacement configuration.

The role_drill command is restricted to an explicitly selected test member with one pre-existing managed level role. It persists a full mapping/join identity/original-role recovery intent, creates a verified database backup containing that snapshot, then observes actual removal and immediately restores and fetch-verifies the role. Rejoins, changed mappings, unsafe roles and concurrent new level roles fail closed; stale rejoin grants are rolled back. Pending recovery retries with timeout/backoff even while ordinary scoring is off. This does not alter XP or other roles. Formal activation remains gated pending the live drill and cutover evidence.

## Authorized activation release

The actual four-person voice award and test-account Lv30 removal/restoration were verified live. The independent reviewer approved advancing under the owner-accepted hybrid baseline and ordinary historical compensation scope. All333 tests pass before the activation release.

Activation now requires the linked baseline/compensation, exact ten safe mappings, completed observed role drill, recent multi-member voice awards, current ready/cache state and announcement permissions. A complete private role-change preview and matching digest are mandatory. Held conflicts, missing-profile role holders and protected downgrades block activation; members without a profile or level role stay untouched, never receive invented zero profiles or removal jobs.

Before active mode, the complete current managed-role snapshot is persisted and included in a verified backup. Roles/members are checked again after the backup, then active settings, notice watermarks and jobs for verified profiles commit atomically. No historical level notices are bulk-published. Role repair processes20 at a time, and the admin panel reports remaining jobs. Old Amari settings must be verified disabled before the authorized cutover; if cutover fails, restore the recorded old settings. No old XP deletion or manual public announcement is part of this operation.

## 分享畫面加分

符合語音計分條件時，分享者每連續分享畫面滿 5 分鐘，額外獲得 1 EXP。一般語音計時照常進行。觀看直播、只開鏡頭或開關分享按鈕不會額外得分。停止分享、轉房或失去語音資格會結束這段計時。斷線、重新啟動或暫停計分後，由重新確認資格起計，不補發未觀測時段。

沿用語音狀態事件和現有計時工作，不接收影音。每段獨立的 vs: 收據列入語音、總分和完成當刻的香港週榜，不增加每日任務次數或延後普通語音派分。管理員可用 /levels voice_check 私下查看計時。

只有一位合資格玩家時，分享畫面也能按一般語音速率計分。整段或部分時間依靠單人分享取得資格的語音分使用 `vsolo:` 收據，沿用一般語音冷卻。只有完整的多人語音計分週期才算入隊友語音任務。分享者的隊友進出時，只要分享者保持資格，語音及分享計時就會繼續。

例如分享者先獨自分享 1 分鐘，隊友再加入 5 分鐘。分享者在第 5 分鐘獲得一般語音分和分享獎勵。若當天是隊友語音任務，兩人在第 6 分鐘完成任務，沿用每日任務完成紀錄。分享者不會因此多領一份一般語音分。

回退時保留已派發的 EXP 和所有收據。每日任務須繼續排除 `vsolo:` 及 `vs:`，以免當天重新開啟任務時誤領獎勵。重建語音冷卻時保留 `vsolo:`，只排除額外分享獎勵 `vs:`。

### 私人語音檢查

管理員使用 `/levels voice_check` 可查看有權檢視的語音房和舞台。總數只計可見房間內的真人，包括未符合計分資格的玩家。分區名稱亦按權限顯示。每頁最多 8 人，以 `page` 指定頁碼。每次查詢都會重新讀取現況，進出房後頁次可能改變。

同房有兩位或以上合資格玩家，或唯一合資格玩家正在分享畫面時，才會開始計時。單人分享時仍按實際人數顯示。連線未確認、伺服器暫時不可用、會員快取不完整或查詢期間權限失效時，助手不會顯示會員明細或判定空閒。計時工作停止或計分暫停時，會標示計時已暫停。顯示零人只代表可見範圍，發布前仍須核對連線、約局與正式環境的檢查結果。查詢不重設計時、不派分、不通知其他成員。

### C9-32 語音 EXP 中斷復原（候選）

正式計分沿用語音計時與分享完成檢查。核對同一次入會後，普通語音通過冷卻才可連同同一會員、同一房間已完成的分享段寫入 `voice_pending`。第一筆交易同時保留原有普通冷卻和收據。分享獎勵固定每段一分，獨立於普通冷卻。第二筆交易把原金額、完成時間、事件鍵寫入既有帳本，更新香港週榜及角色工作，並清除已核實的待入帳紀錄。

- 啟動或重連時沿用會員核對，之後同一會員再次核對亦可續辦。只在 active 且同一入會紀錄時復原。缺席或暫停時保留待核。帳本證據衝突或早於接管時間時不入帳。離會清分或確認新一輪入會會清除上一輪待入帳項目。
- `v:`、`vsolo:`、`vs:` 沿用原有任務資格。復原不重播每日獎勵或直接發送訊息。原有角色及升級工作仍依原流程處理。第一筆交易前中斷、未輪到核對的其他會員、未完成時間及離線時段均無證據可補。不可憑七日收據或語音房人數推算。
- 驗收使用合成資料。執行 `PYTHONPATH=tests python -m unittest tests.test_voice_exp_recovery tests.test_level_voice_races tests.test_level_membership tests.test_level_baseline tests.test_level_migration tests.test_community_levels tests.test_daily_community_tasks`。涵蓋子程序突然退出、六條獨立 SQLite 連線競爭、跨週、退會重入及備份還原。
- 回退前先停寫及備份，核對 `SELECT count(*) FROM voice_pending` 為零。非零須先由相容版核實並結清，有衝突就停止交接。保留整個帳本及新增表，舊程式可使用已入帳結果，但不會處理待入帳項目。不可刪表、清冷卻或用舊快照覆蓋新分數。既有還原工具只在舊備份其餘表完全匹配時，於暫存副本新增空表，還原後仍強制關閉計分。
