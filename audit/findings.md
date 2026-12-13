# Findings

审计得到的事实记录。只在做 audit 或改规则时读；Conductor、Master、Worker 不读本文件。

本文件只追加。一条发现写：当时的配置、原先的预期、实际观察、证据、处置。日期、模型、数字都写在这里，不写进规则正文。规则因某条发现而改时，commit message 引用编号，并把该条的"处置"改成 commit。发现被后来的数据推翻时，不删，在该条下加一行"后续"。

不写用户原话和私有项目的细节；证据指向 `audit/reports/` 里的报告（不进 git）。

| 字段 | 内容 |
| --- | --- |
| 配置 | Conductor / Master / Worker 各用什么模型，规则版本（本仓库 commit） |
| 预期 | 规则或直觉原本认为会怎样；没有预期就写"无" |
| 观察 | 实际看到的，带分母 |
| 证据 | 报告路径和章节 |
| 处置 | 未处理 / 不处理（原因）/ commit |

## 2026-11-09 审计：LocalTune（11-04 → 11-09）

配置：Conductor 先是 Claude Fable 5.1（11-04），后是 deepseek-v4.1-flash（11-05 起）；Master、Worker 全程 deepseek-v4.1-flash，经 omp。规则版本 87e85ad → fc77227。约 70 张票，250 个派发。证据均在 `audit/reports/2026-11-09-localtune.md` 及同名目录下的底稿。

### F-001 Master 是否派 Worker 取决于 Spec 怎么写，和票大小无关

- 预期：票越小，Master 越倾向自己实现。
- 观察：自己实现的票中位 274 行，派 Worker 的中位 491 行，范围几乎重叠。派了 Worker 的 Master 按天是 13/13、10/13、14/14、14/22、0/10；转折点是 Conductor 的 Spec 从某张票起不再写"派 Worker"。
- 处置：7ed67fa（C3.8、R4.10、C5.8）。未在真实派发里验证。
- 后续（2026-11-28，`v1.0` 三项目 19 个有 transcript 的 Master）：18/19 正常派 Worker，唯一未派者 2.7 min 中止，三层塌缩归零。证据：`audit/reports/2026-11-28-v1.0.md` §3。

### F-002 Orca 的派发 preamble 会让 Master 认定自己是 Worker

- 预期：Spec 指向 `roles/master.md`，身份门足以让它按 Master 行事。
- 观察：4 个 Master 的 Spec 明确要求派 Worker，仍自己写了代码；它们的推理引用了 preamble 里"你是被派发的 worker，自己完成本任务"。
- 处置：7ed67fa（master.md 身份门）。未在真实派发里验证。
- 后续（2026-11-28，`v1.0`）：0 例因 preamble 误认身份而跳过派发。证据：`audit/reports/2026-11-28-v1.0.md` §3。

### F-003 flash Worker 的完成报告是可信的

- 预期：小模型会虚报通过。
- 观察：115 个报告里的数字有 101 个能和工具输出对上，没有相矛盾的。107 个首次完成里 87 个跑了测试且最后一次全过，1 个测试失败但在正文里说明了。但 146 个 `worker_done` 全部报 `succeeded`，没有人用过 `--outcome failed`。
- 处置：7ed67fa（spec.md【结束】加 `--outcome failed`；报告可信这一点不需要处置）。未在真实派发里验证。
- 后续（2026-11-28，`v1.0`）：模型分化明显——Claude Worker 共 22 次诚实使用 `--outcome failed`（size 超标、e2e 失败、额度耗尽等），但 flash Worker 仍为 0 次。证据：`audit/reports/2026-11-28-v1.0.md` §2–§3。

### F-004 Review 的形式成立，但挡不住行为错误

- 预期：Master 看 diff 并自己跑验收命令，就能拦住缺陷。
- 观察：144 次 Worker 完成后 137 次 Master 看了 diff 并跑了测试或构建。但 25 次 Worker 修补里 14 次是行为不对而测试没测出来，测试失败只有 2 次。用户纠正 Conductor 的 48 次里 26 次是交付了错的结果。有 2 张票的缺口写在 Master 自己的报告里，仍然关了。
- 处置：7ed67fa（C1.7、C5.7、R5.9）。未在真实派发里验证。

### F-005 换强模型当 Conductor，用户纠正的频率相近，类型不同

- 预期：Fable 当 Conductor 时用户介入明显更少。
- 观察：Fable 31 轮用户发言里 10 次纠正，flash 119 轮里 38 次。交付错结果 7 对 19，流程问题 2 对 11，误解 1 对 4，汇报不清 0 对 4。多数纠正是设计取舍，用户有意不事先说清。样本是一个项目，两段时间做的票不同，不是对照实验。
- 处置：7ed67fa（C1.7、C1.8；取舍类纠正不靠规则消除）。未在真实派发里验证。

### F-006 Spec 里的必写句随 Conductor 会话推进而消失

- 预期：规则写了"Spec 必须写一句…"，Conductor 每次都会写。
- 观察：第一个 flash Conductor 会话 10/10 份 Spec 带全部必写句，之后约一半，最后 14 份全没有。Master 和 Worker 只看 Spec，所以下游当天就变。
- 处置：7ed67fa（必写句移入 master.md R12；`tools/spec_check.py`）。未在真实派发里验证。
- 后续（2026-11-28，`v1.0`）：显著生效。Master Spec 重放 19/19（100%，含 flash Conductor 8/8）；Worker Spec 重放 103/110（93.6%，显著高于此前 54%）。证据：`audit/reports/2026-11-28-v1.0.md` §3。

### F-007 记录类规则在后期不再执行

- 预期：无。
- 观察：决策记录 Fable 10 条、第一个 flash 会话 15 条、之后三个会话 0 条。没有验收段的票从 0/23 变成 10/22。Master 带 SHA 的写回 55/72，最后一天 0/10。`models.json` notes 最后一天 0/10。2 张票没有票文件。
- 处置：7ed67fa（`tools/ticket_check.py`、C6.1；决策记录仍靠 C2.4）。未在真实派发里验证。

### F-008 Conductor 实际承担了合并

- 预期：Master 集成，Conductor 不碰代码。
- 观察：最后一个 flash Conductor 会话跑了约 34 次 `git merge`，3 次替 Worker 提交工作区，2 次改源码解冲突。规则没有写 worktree 分支由谁合并。Fable 没有写产品代码。
- 处置：7ed67fa（C1.4、C4.11、R6.3）。未在真实派发里验证。
- 后续（2026-11-28，`v1.0`）：大幅收敛。`slacking-off` 与 `host-telemetry` 的 Conductor 产品代码写入均为 0；仅 `stackRPG` 偶发 1 次 Conductor 直接改源码修 bug。证据：`audit/reports/2026-11-28-v1.0.md` §3。

### F-009 agent 选了需要用户额外投入的方案，没有说明代价

- 预期：无。
- 观察：用户没有指定部署方式，agent 按业界惯例做了自动部署，需要用户给仓库配 token。用户的习惯是打 `latest` 后手动重启，没有理会，票挂了五天。
- 处置：7ed67fa（C1.6）。未在真实派发里验证。

### F-010 审计把"没有记录"写成了"没做"

- 预期：票和 transcript 足以判断遗留。
- 观察：遗留清单里 3 条经用户核对不成立。没有记录有三种可能：没做；用户在体系外做了、没告诉 agent；告诉了但没记下来。审计分不出这三种。
- 处置：`audit/README.md` 已加核对步骤。

### F-011 设计检查点从未打回过

- 预期：检查点能拦住有问题的设计。
- 观察：所有检查点的回复都是"同意"加补充，Fable 和 flash 都是。28 个 Master 用 `ask` 等了检查点。
- 处置：7ed67fa（C3.7）。未在真实派发里验证。
- 后续（2026-11-28，`v1.0`）：已改善。`PROJECT-126-L-1` 检查点出现实质改正；`host-telemetry` 的 flash Conductor 两次硬核验打回 Master 交付。证据：`audit/reports/2026-11-28-v1.0.md` §3。

### F-012 部分规则在 omp 下执行不了

- 预期：无。
- 观察：`--effort high` 被 omp 拒绝；上下文交接和额度自查只有 Claude 的做法。第一次 omp 交接时新 session 退出了，Conductor 仍报成功。
- 处置：7ed67fa（模型 ID 改为引用 `models.json`；agent 专属做法单独成文）。未在真实派发里验证。

## 2026-11-09 审计：规则文本（3980961 → 44881e9）

证据：`audit/reports/2026-11-09-3980961.md`。

### F-013 规则文件在十一天里被写成了事故日志

- 预期：规则只写现行做法。
- 观察：`roles/conductor.md` 从 16.5 KB 涨到 29.4 KB，带日期的行从 8 行到 22 行；出现互相更正的并存条款、单次事故的实测数据、项目专属内容。`models.json` 一个订阅下有 42 条 notes，多数是某个项目的细节。有两条规则本身要求这样做：一条让 Conductor 把用户的每次追问"加一条"，一条把 notes 格式定为带日期。
- 处置：7ed67fa（规则重写；`audit/lint.py`；AGENTS.md"改规则"）。未在真实派发里验证。

## 2026-11-28 审计：`v0.9` → `v1.0` 跨项目对照（11-10 → 11-22）

配置：`v0.9`（`7ed67fa`）123 派发，以 `omp / deepseek-v4.1-flash` + Cursor 为主；`v1.0`（`9ca115d`）268 派发，分两组对照——贵栈（`claude-fable-5-2` Conductor + `claude-opus-5-5` Master + Haiku/Sonnet Worker，`slacking-off` 84 派发、`stackRPG` 57 派发）与全 flash 栈（`omp / deepseek-v4.1-flash`，`host-telemetry` 68 派发），另附 `cats-toilet` 59 派发。证据均在 `audit/reports/2026-11-28-v1.0.md`。

### F-014 独立 Review 在强模型与全 flash 桶下均稳定拦出真实缺陷

- 预期：合并前由独立只读 Worker 审查，能挡住实现者自测盲区，但成本与跨模型收益未知。
- 观察：`v1.0` 三项目共 11 个 Master 派了独立 Review Worker。强模型桶（Sonnet / Opus）拦出移动端遮挡阻断、12 条排版文案与 5 条“测试直接改状态绕过需求路径”；全 flash 互审（`host-telemetry`）同样拦出多个 P0/P1 缺陷并全部触发 Bounded Repair 闭环。
- 处置：保留为现行核心机制；无需改规则。

### F-015 同规则 `v1.0` 下，全 flash 的机械流程遵守率追平强模型，但判断与常识仍明显弱于 Fable

- 预期：便宜模型在长会话里会再次丢掉规则。
- 观察：配合 `tools/` 检查脚本后，`host-telemetry` 全 flash 栈 Master Spec 达标 8/8（100%）、`verify.py` 27 次、`ticket_check.py` 16 次、两次打回 Master、未释放终端 0 个；但对话中仍频繁出现常识与自主判断失误（无故停下、错算休眠唤醒时刻、僵化坚持 24h、未按要求发往远端执行）。强模型 Fable 桶在产品探索与判断上摩擦极低。
- 处置：待通过 `pro` / `lite` 双档位（后续双 Bot）按任务性质分流，而非强求单一模型通吃。

### F-016 `tools/ticket_check.py` 与 `C5.5` 互相冲突且存在需求段解析误报

- 预期：`ticket_check.py` 能零误报重放并卡住关票质量。
- 观察：`ticket_check.py` 仅认 `- ` 列表，导致用 `1.` 编号或引用段落写需求的 16 张 `HT-*` 票和 `PROJECT-126-L-1/L-2` 被误报为“需求段是空的”；同时 `C5.5` 要求把待用户审核项写成 `- [ ]` 清单，但 `ticket_check.py` 对任意 `- [ ]` 一律报错；`PENDING` 正则也误命中归档总结句。
- 处置：待修（`v1.1` 修 `tools/ticket_check.py`）。

### F-017 未释放终端回潮且 `user_requested` 与未清理新 worktree 混在一起

- 预期：`C4.10` / `R8` 在结束前清空全部终端和 worktree。
- 观察：`v1.0` 出现 22 个 `terminal_not_released`（`slacking-off` 16、`stackRPG` 3、`cats-toilet` 3），全部标为 `retained/owned user_requested`。经核对包含两种情况：用户主动接管对话触发 Orca custody 保护，以及新 worktree Worker 默认 `keepOpenByDefault` 未显式释放且已合并 worktree 未删。
- 处置：待修（`audit.py` 拆分统计；`v1.1` 明确 `C4.10` / `R8` 释放非用户接管终端并清理已合并 worktree）。

### F-018 静态单表 `models.json` 导致会话中途频繁口头切换订阅，且 Cursor 编排失败率极高

- 预期：`models.json` 的静态 `routing` 足以指导各层选型。
- 观察：三个项目中多次出现用户在会话中途反复手工调整订阅/额度边界（禁止调某订阅、临时全走便宜模型）；同时 Cursor 经 Orca 派发在 `v0.9`（7/8 失败）和 `v1.0`（6+ 次 stopped/closed）均表现出极高失败率，仍排在编码顺位第一造成空转。
- 处置：待修（`v1.1` 新增本机订阅/额度感知只读工具，把 `models.json` 升级为按用途声明 + `pro`/`lite` 双 profile，并将 Cursor 移出日常编码池）。

### F-019 项目技术决策污染个人 LifeOS 决策日志，且 Conductor 偶用宿主 subagent 导致审计缺口

- 预期：所有决策进 `LifeOS/decision/<year>.md`，所有委托动作在 Orca 库可审计。
- 观察：`LifeOS/decision/2026.md` 定位为个人生活决策库，被项目细节塞到 99 KB；`stackRPG` 实际把项目决策留在目标仓库 `docs/design/` 更合理。另 `stackRPG` Conductor 调用 5 次宿主内置 subagent 做调研，Orca 库与 `audit.py` 均不可见。
- 处置：待修（`v1.1` 改 `C2.4` 将项目决策归入目标仓库；`C1.4`/`C4` 明确 Conductor 亦不调宿主 subagent，统一走 Orca 并记录 `rules=<VERSION>`）。

## 2026-12-08 观察：远程主机借用与并发过载（`echolet` 远程执行）

配置：Conductor 为 Antigravity；Master 与 Worker 均为 `omp / opencode-go/deepseek-v4.1-flash`，规则版本 `v1.1`。远端借用 4 核 23 GiB ARM64 服务器（常驻 k3s 集群，空闲可用内存 ~13 GiB）。

### F-020 盲发多路重编译打挂小规格远端主机

- 预期：Master 把多路定向修复并行派发到远端主机即可加速收尾。
- 观察：Master 在 4 核 ARM64 远端主机上一次性并行派发 3 个 Rust 修复 Worker，未检查目标主机实时压力与并发上限，导致远端 Orca runtime 失联（`remote_runtime_unavailable`），3 个远端 Worker 无法回收，Master 被迫改回自实现兜底。后续改为单并发 + `CARGO_BUILD_JOBS=2` 后连续 4 张票均稳定完成。
- 处置：`v1.2` 新增只读容量门禁 `tools/host_capacity.py`（优先查 `host-telemetry` PSI 与内存指标，无后端时降级实时探针），并在 `references/orca.md` 与 `roles/master.md` R4.12 要求派发重编译前执行。

### F-021 借用远端主机缺少基线快照与合并即清闭环，依赖上下文记忆易残留

- 预期：项目结束后靠会话记录清理远端 worktree、工具链与临时包。
- 观察：跨多张票推进时远端累计残留 6 个未删 worktree；临时安装的依赖与工具链仅靠对话上下文记录，一旦发生压缩或交接即丢失追踪。
- 处置：`v1.2` 新增 `tools/remote_clean_check.py`（借用前 `snapshot` 落基线、结束前 `check` 做只读 diff 并输出卸载命令），并在 `references/orca.md`、`roles/master.md` R4.12 与 `roles/conductor.md` C8 明确 worktree 合并即删与结束前零残留核验。

### F-022 Master 将项目 Spec 文件误写入编排仓库 `specs/`

- 预期：编排仓库只保存通用规则与工具，项目运行期产物不进入编排仓库。
- 观察：某次 Master 把实现与 Review Spec 直接写进 `ceo-orchestration/specs/`，污染了编排仓库工作区。
- 处置：`v1.2` 删除 `specs/`，在 `roles/master.md` R3.3 明确 Spec 文件必须落在 `~/.local/state/` 等运行目录、不得写入编排仓库，并在 `audit/lint.py` 增加 `specs/` 目录拦截。

## 2026-12-11 观察：运行期目录约定（规则文本核对）

配置：规则版本 `v1.3`；未做真实派发对照。

### F-023 `~/.local/state/` 成为默认落点后，宿主目录堆积零散运行期产物

- 预期：Spec 和构建中间产物写在编排仓库之外的临时位置，不污染长期目录，产品用户数据各按 OS 惯例存放。
- 观察：`R3.3` 点名 `~/.local/state/` 后，Spec、构建临时目录和不对外发布的运行期数据散落进共享的宿主状态目录，既无法按任务整体清理，也与产品用户数据混放；已发布产品自身还把用户数据拆进多个 `$HOME` dot/XDG 目录，卸载后难以收干净。
- 证据：无独立报告；规则文本与目标目录清单核对。
- 处置：`v1.4`（`roles/master.md` R3.3、`roles/conductor.md` C3.4、`audit/lint.py` 提示文本）改为两级运行时目录契约：非发布产物进 `<目标仓库>/.runtime/`；已发布产品的用户数据收敛到单一 `<APP>_HOME` 根目录。

## 2026-12-12 观察：Ticket 两处存放契约（规则文本核对）

配置：规则版本 `v1.4`；未做真实派发对照。

### F-024 工程 Ticket 与高层项目意图共用记忆仓库 `tasks/`

- 预期：个人记忆仓库的 `tasks/` 同时承载高层项目目标与工程 Ticket，工程记录与代码分仓演进。
- 观察：新项目的工程 Ticket、子 Ticket、验收证据和写回混在 LifeOS `tasks/` 里，与高层意图争同一目录，也不随交付代码的 SHA 一起审计；工程记录与目标仓库同生命周期，应随代码提交。
- 处置：`v1.5` 把新项目的工程 Ticket 及写回放到 `<目标仓库>/progress/`，记忆仓库 `tasks/` 只放高层项目意图与目标；已有的记忆仓库工程 Ticket 原位兼容，不迁移。`roles/conductor.md` C1.11 记顶层 Chief Of Staff 以高层目标启动项目 Conductor，C2/C5/C6/C8 与 `roles/master.md` R2/R3/R7 同步存放位置。

## 2026-12-12 观察：认知档与仓库可见性正交（规则文本核对）

配置：规则版本 `v1.5`；agent-fleet `tools/probe.py` 只有可见性一个轴；未做真实派发对照。

### F-025 选型只看仓库可见性，0→1 的大脑工作被派给低成本执行模型

- 预期：`--repo public` 默认低成本档、`--repo private` 默认 pro 档，就能同时管住隐私与花费。
- 观察：可见性只回答"哪些订阅有资格碰这个仓库"，不回答"这件事需要哪类脑子"。公开仓库上的开放调研、产品 / 信息架构设计、无现成轮子的架构取舍和只拿到高层目标的 Conductor 被默认路由到低成本执行模型，产出需要前沿模型返工；反过来，私有仓库里照冻结蓝图的大批量执行全都占用 pro 额度。低成本模型擅长有明确验收命令的大 token 执行（照蓝图写码与测试、对着失败信号排障、打包与 CI、机械采集、常规 Review），成本约为前沿模型的 1/10–1/20。
- 证据：无独立报告；规则文本、agent-fleet 路由策略与派发记录核对。
- 处置：`v1.6` 引入与可见性正交的第二个轴"认知档"（`brain` / `hands`，判据：开工前能否写出验收命令）。agent-fleet `tools/probe.py` 新增 `--cognitive-tier`、`--task-nature` 与 `profile_matrix`（public×hands→lite、private×hands→pro、任意×brain→brain；brain 不回退低成本档、无候选即失败；不传新 flag 时行为不变），`tools/model_pool.py` 透传这两个 flag 并在本地 `models.json` 回退路径上按同一矩阵解析。`roles/conductor.md` C1.11 / C3.9 / C3.10 / C4.3 与 `roles/master.md` 适用范围 2、额度 2、R3.5、R4.4、R4.8 写入认知档选型与 Brain→Hands 两段交接；不再默认 `--profile pro`。

## 2026-12-12 观察：v1.6 运行审计与机械门禁缺口（多方审计）

配置：规则版本 `v1.6`；审计窗口 33 个派发，含跨机远程派发；公开仓库不记录主机与私有仓库明细。

### F-026 审计漏掉远程派发，隐私与合入门禁靠人判断

- 预期：`audit.py` 覆盖窗口内全部派发；隐私、合并前 Review、M 票分层和 worktree 清理都能机械判定。
- 观察：48.5% 的派发走远程链路，只落在 `remote_dispatches`，`audit.py` 只读数本地 `dispatch_contexts`，近半数派发与 token 不进 summary；`model_pool.py` 在省略 `--repo` 时总把默认 `--repo public` 传给 agent-fleet probe，未按目标仓库实际可见性判断；目标仓库没有 GitHub Actions workflow 时 `verify.py` 把 CI 一律判失败。33 个派发中，独立 Review 以 `$0.04-$0.07` 的代价发现 1 个 P1 和 13 个 P2，未 Review 的返工约 26.6 分钟；同时看到一张 M 票上有 3 个以上 `depth=1` 派发且没有 Master 层，以及合并早于独立 Review 的情况。
- 证据：多方审计报告与 `audit.py` 窗口输出，运行在本机，不进 git。
- 处置：`v1.7` 让 `audit.py` 合入 `remote_dispatches` 并新增 `privacy_violation`、`merge_before_review`、`flat_m_task`、`leftover_worktree` 四个机械 flag；新增 `tools/merge_gate.py` 合入门禁；`model_pool.py` 透传 `--repo-path` 并在本地路径按仓库可见性失败关闭；`verify.py` 对无 workflow 的仓库报 `ci: not_configured`，`--require-ci` 才失败。

## 待验证

还没有数据的问题。有了数据就写成一条发现，并从这里删掉。

- 现有规则里哪些在起作用。办法：用只含不变量的极简版规则跑几张票，审计后对比。
- Master 这一层在中小票（<300 行）上让结果好了多少，以及“直接实现 + 独立 Review”相对“Master + 单 Worker”的成本收益对比。
- `v1.1`（`ticket_check.py` 修复、`model_pool.py` 订阅感知、项目决策归仓、全走 Orca、版本分桶）在真实派发里的效果。
- `v1.6` 两段交接（大脑蓝图 → 手脚执行）相对"全程前沿模型"和"全程低成本模型"的返工率与花费对比。
