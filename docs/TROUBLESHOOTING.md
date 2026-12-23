# VMware 故障排查

## 模块短信存储已满

`1.14.0-vmware.2` 起，短信完整入库后自动回收 ModemManager 管理的模块或 SIM 存储副本，
网页历史保留在本地 SQLite。升级会退役旧 `keep`/`when_full` 和环境变量保留策略。
同一规则适用于所有已匹配 SIM 身份的蜂窝设备，不按模块品牌区分。

一条长短信可能占用多个物理槽位，ModemManager 对象数量不能代替实际剩余容量。换卡遗留的
旧对象在原历史记录核验或完整原始存档后回收，不会导入当前卡；状态报告、空正文及其他
完整对象同样先存档。归属不明的旧对象保留在隔离存档中，不能猜成当前号码的短信。
未完成拼接、数据库保存失败、当前 SIM 身份不可核验或内容变化时保留对象并重试。
更新、恢复或备份期间也会等待管理锁释放，再核验本地保存结果并清理设备副本。
不要清空归属账本或批量删卡内短信来模拟恢复。

SCR Prime 等普通 PC/SC 读卡器通过 VoWiFi 收到的短信直接入库，不使用蜂窝模块的 ME 存储。
同一卡换到另一设备或切回原 eSIM 时，识别到原 SIM 后继续使用原线路和历史。手机号可变且
可能为空，因此以已确认的 SIM 身份匹配；主动删除线路和历史不属于普通换卡流程。

`1.9.4-vmware.56` 修复 eSIM 启用结果待确认后，访问恢复在飞行模式等待、基带等待或
读卡退避期间仍占用能力切换锁，导致关闭飞行模式被 `another device operation is running`
拒绝的问题。后台先检查同请求的宿主状态，只有实际恢复访问或核验配置时才进入读卡互斥；
等待状态不阻塞关闭飞行模式。真实并发操作仍拒绝新请求，界面显示“其他设备操作尚未结束，
请稍候。”，不会自动重试开关或把未确认的 eSIM 启用结果改成成功。等待任务完成后再重试。

`1.9.4-vmware.55` 修复 eSIM 重命名时模块通道重建导致读卡代次变化后，完成反馈和忙状态
清理被跳过的问题。昵称可能已写入、接口也已返回成功，但旧版页面仍禁用操作；刷新页面可清除
这次残留，不会重复写卡。新版在同一 USB 代次和原启用配置下完成反馈，并仅在原卡身份已确认、
通道恢复成功时恢复原运行线路；换卡、切换其他配置或 USB 代次变化仍阻止旧任务恢复。

`1.9.4-vmware.54` 起，设置中的线路上限只限制同时运行的 VoWiFi Engine，保存第 33 张及
更多 SIM 不再被拒绝，也不占用端口。新线路显示“等待空闲运行名额”时，卡片已经保存，
停止不用的运行线路或在 1–32 范围内提高运行上限即可；不需要删除历史卡片。后台恢复会
重新核对同卡、设备及用户开关状态，用户主动停止或换卡会取消旧任务。

停止时移除受管 Engine 后，其端口可供其他线路使用。配置里保留的上次端口是偏好而非
占用证明；自动模式启动时若发生冲突会重新分配，手动端口冲突仍拒绝启动。Control 重启
从 Docker 实际容器重建占用判断，Created 残留未清理时继续占用名额，Docker 不可读时
拒绝新启动，不能通过修改生成配置或绕过端口检查恢复。

若已显示 SIM 运营商却无法开启 VoWiFi，先区分读卡失败与自动建线失败。
`1.9.4-vmware.52` 及更早版本的默认 RTP 端口步长只能容纳 28 组，保存 28 条线路后即使
上限设置为 32，也可能出现 `no free port block available for a new line`，被界面误报为
“请插入可读取的 SIM”。`.53` 保留已有端口并从空闲间隙继续分配，所有服务和 RTP 端口仍
检查实际占用。更新后正常发现流程会重新读取在场卡并建线，无需删卡、重装驱动或修改生成配置。
若确实达到配置上限，删除不用的保存线路或在 1–32 范围内提高上限；端口真正耗尽时先处理
占用。后台对未完成建线退避重试，不能以绕过冲突检查或启动未确认身份的线路代替恢复。

`1.9.4-vmware.52` 区分 eSIM 下载、配置启用、桥接恢复和漫游注册。
下载成功后启用返回 `6F00` 或 PC/SC 暂不可用，不能据此推断下载失败或配置被删除；须继续核对
同一 USB 代次的目标配置实读结果。页面会保留待核实的列表、重试只读缓存，并突出显示本次切换
目标；真实换设备仍清除旧视图。白屏保护中的“重新加载视图”只恢复页面，不重复下载或启用。
自动选网仍可能因无线环境或运营商限制而超时；已确认自动模式时保留搜网，不在超时恢复阶段
反复注销。扫描结束即显示候选网络，恢复原选网设置期间仍保持互斥，不能同时提交另一选网操作。

`1.9.4-vmware.48` 为 eSIM 配置增加“本地备注”：仅保存到本网关，保留卡内昵称，
不访问读卡器或停止 VoWiFi。实际读卡、卡内改名和下载继续独占访问；读取和下载由后端
负责恢复操作前正在运行的线路，换卡、USB 代次改变或用户中途停线时不自动恢复。下载窗口
只在确认提交后停线，打开或取消窗口不会停线；下载结果与原线路恢复结果分别显示。
“已请求启动”只说明已通过启动前检查，不等于 IMS 已注册或真实通话已验证。

“重新导入模块保留短信”读取的是 ModemManager 中仍保留的蜂窝短信，不恢复已经删除的
VoWiFi 短信。飞行模式停用蜂窝服务、仅 VoWiFi 模式、设备状态过期或 SIM 未就绪时，
入口会说明原因并禁止提交。关闭飞行模式后等待当前 SIM 就绪即可重试，蜂窝数据可以保持
关闭；程序不会为了导入自行开启射频、启动 ModemManager 或争用桥接串口。

`1.9.4-vmware.47` 在普通 PC/SC 读卡器启用 eSIM 时不请求 CAT REFRESH，避免读卡器没有
初始化 CAT 终端时被卡端拒绝；模块桥接继续使用原有启用与初始化流程。启用后仍重新读取
目标卡身份和订阅，未确认时不得报成功或恢复旧线路启动意图；失败不自动重放启用命令。
此兼容性修正通过模拟回归验证，具体卡片的启用、IMSI、IMS 和通话仍须分别实测。

`1.9.4-vmware.46` 为 lpac 的启用、禁用和删除操作补充底层失败阶段：标识/请求编码、
APDU 通信、响应长度、卡状态字、响应标签及结果字段解析。只保存固定阶段、PC/SC 短码、
SW 和明确的卡端结果，不保存原始 APDU 或卡身份；初始化及清理阶段的错误不混入本次配置
命令。旧操作没有采集到的信息不能补算，需以之后用户主动操作产生的新结果为准。
lpac 随 Control venv 按提交构建和原子激活，manifest 校验工具摘要及补丁指纹，回滚恢复
对应版本；不再让更新静默沿用旧共享工具。构建使用假 APDU 传输验证诊断，不访问实卡。
这些诊断不能替代实卡切换验收，也不自动重放切卡或删卡。

`1.9.4-vmware.45` 将切卡、禁用和删卡失败保留在对应配置行的“上次操作失败”中，刷新页面
或重新读取卡列表不会清除失败；后续成功的配置操作会更新该结果。日志中的 `lpac failed
diagnostic=...` 只包含白名单阶段、工具码、卡端原因及明确提供的 PC/SC/SW 短码，不保存
原始 APDU、卡身份或服务器响应。工具码 `-1` 不等于卡端结果；只有 lpac 明确返回配置状态、
策略拒绝等固定原因时才显示对应卡端结果。内部编码、通信或解析错误仍标为结果未确认，
不得据此断言卡损坏，也不自动重放切卡或删卡。VoWiFi 的“国家出口不可用”应先核对该线路
需要的出口是否已配置、启用及运行就绪；其他国家出口测试通过不能代替它。

`1.9.4-vmware.44` 将配置读写就绪与订阅可用分开：缓存未核实时禁用写操作，但实时读取
配置成功后允许明确选择其他配置，不要求当前不可用的订阅先恢复。USIM/IMSI、IMS 和通话
仍需独立验收；读取配置成功不代表线路可用。

`1.9.4-vmware.43` 区分已保存的开关目标与实际射频状态，关闭飞行模式后的 `sim-missing`
会使本次操作失败，不再只凭编排结束报成功。只有同请求的宿主结果可推进 Control 恢复，旧
ready 与当前 USB/订阅不匹配时不发布为当前状态，私有审计仍保留。
同卡、同 USB 代次的历史启用失败若无法读取所选 SE，允许一次有界受管 SIM 访问恢复；保持
配置状态待确认，初始化后重新读取配置，不重放下载/启用、不猜 PIN、不启动未验证线路。
基带 ICCID 相同但 IMSI 不可用仍不算初始化完成。缓存中的“上次读取”不是实时启用证明；
订阅未就绪时仍可读取，但暂不提供配置写操作。实卡结果须另行验证。

`1.9.4-vmware.42` 修复 PIN 重试计数被当成 PIN 必需证据的问题。IMSI 返回 `6985` 等
非安全状态错误时保留订阅未就绪并退避重试，不错误进入 PIN 终态。旧启用失败任务只有在
最新操作、同一 USB 代次、桥接实卡身份及所选 SE 启用项均匹配时才恢复初始化；不重放启用
或下载，不复活用户取消或换卡任务。飞行模式中的基带初始化保持等待，关闭飞行模式后继续
原受管任务；订阅未可读时不会反复重建桥接或把等待错误标成终止失败。

`1.9.4-vmware.41` 补充读卡任务终态日志：只记录状态、身份/订阅是否可用、线路是否匹配和
是否需要 PIN，不记录卡身份、读卡器序列号或 PIN。软截止后的完成、PIN 限制与任务丢失
必须分别核对，不能仅凭“读取中”日志或桥接 ICCID 已确认就认定完整订阅已读出。

`1.9.4-vmware.40` 修复启用返回失败但实卡已切换时取消恢复的问题。新版先实读所选 SE 的启用
状态：目标已启用则继续原有恢复与建线，结果不明时保持旧线停用并显式报告，随后由读卡监测器
重新识别当前卡；不自动重放启用或下载。任务已经退出的“读取中”会进入退避重试，仍运行的
读卡任务继续持有锁。下载受理与 SE 探测按物理模块互斥，lpac 超时后强制回收进程再释放所有权。
日志保留下载认证、安装和启用阶段及分类，不保存激活码或服务端原始响应。

`1.9.4-vmware.39` 修复 eSIM 读取与切卡在同一模块不同虚拟卡槽上并发的缺口；普通 LPA
操作与切卡共用物理设备锁，PC/SC 探测也按物理模块串行。切卡后先有界确认所选卡槽可读且
身份与目标相符，再处理通知，最后仍执行所有已分配卡槽的完整身份核验。
桥接报告通道就绪不能替代 PC/SC 插卡与身份确认；初始化失败不再仅归为未知错误，日志只记录
白名单阶段和封闭原因，不输出通知地址或卡身份。旧失败不会因升级自动改成成功；读卡器空闲时
通过“读取”确认通知，再执行“全部处理”。投递失败仍保留，不能以删除通知代替成功投递。

`1.9.4-vmware.38` 修复飞行模式已生效、蜂窝数据已关闭，却仍显示“正在开启 / 正在刷新切换后的
蜂窝 SIM 身份”的误报。停用的 ModemManager 可能保留上一张卡的身份，不能把它与当前桥接的
差异当作正在刷新。新版仅比较当前可用的蜂窝样本；旧卡驻网信息仍不显示，明确的飞行模式等待、
初始化与失败任务仍保留。无需为清除此提示而切换射频或重新检测设备。

`1.9.4-vmware.37` 修复“VoWiFi 已关闭”与“线路已停止”反复切换，以及正常连接说明被实时
Engine 文案覆盖的问题。原因为设备轮询与状态推送对同一功能使用不同解释，不代表设备反复
启停。概览和设备页的稳定开关状态共用固定说明，操作进度、真实故障、离线和未完成配置仍优先
呈现；后台状态继续保留线路原始原因。更新后刷新页面加载新前端。

`1.9.4-vmware.36` 区分 eSIM 通知列表读取成功为空与读取失败；只有前者能取代旧投递错误。
配置行的 `reader_unavailable / 0 次尝试 / 0 秒` 若来自切卡前置恢复失败，且同设备、同卡随后
已有完整桥接和更新驻网证据，将不再作为当前读卡故障显示；通知区仍要求点击“读取”核验待办，
不会自动投递、删除通知或把历史失败改成成功。正常每 10 秒只读缓存对账补足漏掉的完成推送。
实际通知投递失败仍保留。手填手机号保存后直接同步共享显示与其他浏览器，旧的后台查询结果
不能覆盖已确认的保存结果；手动号码不从 eSIM 昵称猜测，未提交的号码草稿不会被后台同步覆盖。

`1.9.4-vmware.35` 为 eSIM 配置下方的小字增加设备状态轮询对账。正常仍由 WebSocket 即时
刷新；若完成推送丢失，下一次成功的设备刷新（正常前台轮询间隔 10 秒）也会更新同一任务的
提示。无需点击“读取”或重启线路；同任务按更新时间选新状态，不借用其他设备、配置或任务的
成功结果，也不把尚在进行的选网仅凭驻网采样当作完成。

`1.9.4-vmware.34` 只在界面展示时于国家区号和本地号码之间加入一个空格；输入、拨号、API、
存储和复制值均不改变。短号、USSD 或包含 `*`、`#` 的非标准号码保持原样。

`1.9.4-vmware.33` 移除了号码复制按钮的浏览器原生 tooltip 及 hover 变色，避免高缩放桌面上
出现突兀的大提示或视觉跳变。号码仍可点击复制，操作结果继续由页面固定 toast 反馈，键盘焦点
仍有清晰轮廓。

`1.9.4-vmware.32` 不再把 profile 的持久恢复审计当成永久行内告警。已停用 profile 的历史恢复
结果不显示；当前启用 profile 只有在同设备、同卡、桥接完整且更新的有效驻网采样全部成立时，
才隐藏已经被事实取代的失败。仍未解决的当前故障和待投递通知继续保留，后台终态任务也不删除、
不改写为成功。

`1.9.4-vmware.31` 支持 UICC 合法返回的扩展逻辑通道 4–19。三个 VPCD 槽是并发会话容量，不是
固定通道号；切换 eSIM 后若基带占用某个低编号，桥接获得 `[1, 2, 4]` 仍是正常分配，应按 ETSI
扩展 CLA 编码继续运行，不得关闭无所有权证据的 3 号通道。若旧恢复任务已经失败，但同一模块、
同一启用 profile 在其后已有更新的桥接就绪、基带身份一致和有效驻网采样，eSIM 页将其显示为
历史失败后的当前恢复；原任务记录不改写成成功，也不据此声称自动选网设置已保存。

`1.9.4-vmware.30` 修复更新重启后模块 VPCD reader 仍在、但 eSIM 页面只剩原生读卡器的故障。
若日志先出现 `unsupported logical channel allocated: 4`，随后出现
`MANAGE CHANNEL OPEN failed: 006a81`，表示旧桥接的逻辑通道未及时释放，且失败重试继续耗尽了
后续通道；这不表示 USB 模块或 eSIM 配置被删除。新版给桥接完整的有界清理时间，并只回收当前
进程刚申请或明确持有的通道。已经耗尽的旧会话仍需对同一物理模块执行一次有界 SIM/UIM 槽刷新
或完整 USB 重插；不得猜测通道号逐个关闭，也不得使用无型号证据的通用 `AT+CFUN=1,1`。

`1.9.4-vmware.28` 区分选网操作历史与当前驻网事实。`operation_timeout` / `network_timeout` 表示
截止时未确认，并不等于运营商拒绝；模块可能在超时后继续注册。只有 `finished_at` 之后的新鲜
ModemManager 样本、有效 PLMN、SIM/设备仍在场且状态为 home/roaming/registered 时，界面才将
红色失败改为“曾超时、当前已驻网”。这不会把任务改成成功，也不会声称请求的自动/手动模式已
保存。明确拒绝码、陈旧样本、searching 或手动目标不匹配仍分别保留错误或黄色提醒。

`1.9.4-vmware.27` 把“请求已接受”和“硬件/运营商已连接”分开。设备开关应立即显示持久任务阶段
（保存目标、停止线路、硬件收敛、恢复线路），切页或刷新后继续查询同一任务；`starting` 只表示
业务连接尚未完成，不再永久锁死关闭开关。若任务显示 `interrupted`，Control 在执行期间发生过
重启：系统不会重放可能有副作用的动作，应以当前 desired/actual 状态为准后人工重试。设备重检
在宿主完成后仍需等待 Control 确认新 PC/SC 代次，但现在有硬截止；服务重启带任务 ID 并拒绝
另一范围覆盖；eSIM 下载可恢复安全阶段与封闭错误码，但不会保存或回显激活码、确认码、ICCID、
原始 lpac metadata。飞行模式等待不再消耗 eSIM 蜂窝初始化预算。

`1.9.4-vmware.26` 区分 direct-serial 单路径终态与 MM+direct 双路径终态。飞行模式下
ModemManager 没有运行，direct 返回 PhoneFailure 只能写为 `sim_access_failed_direct`；不得据此
声称 MM 路径也失败。新版终态会保存已尝试路径；旧版没有这项证据的双路径记录按单路径保守
迁移。两种终态都停止自动重试，后续恢复须由明确的设备重检或新 USB 代次触发。

`1.9.4-vmware.25` 修复大疆模块真实换卡后旧桥接仍显示 ready 的问题。桥接首次直接读卡成功
后，确认另一身份会立即结束当前代次；连续三轮身份不可验证也会发布
`card_identity_unavailable` 并退出，编排器随后有界重建。换卡后的旧 PIN、SWu、IMS 文件只属
上一容器代次，不能当作新卡健康证据；须以新桥接的 `iccid_verified=true`、新线路 USIM/SWu/IMS
时间戳为准。单次身份读取失败不会重建，且退出只清理该桥接持有的明确逻辑通道。

`1.9.4-vmware.24` 将“配置文件已启用、VPCD 可读、基带 SIM 已初始化、蜂窝已驻网”分成
独立状态。飞行模式中切卡会显示等待条件；关闭飞行模式后，同一 USB 与当前卡代次先完成
基带身份核验，再恢复射频并运行一次有界自动选网。新切卡、USB 重新枚举或用户主动选网会
取消旧任务；服务重启会从 owner-only 任务记录继续，超过期限进入明确失败而不是永久处理中。

卡身份读取超过 8 秒时显示“仍在读取”，不会释放 PC/SC 所有权或启动第二次 APDU；独立工作
进程达到硬截止时才进入失败并释放资源。完整/单设备重检必须等本次 SIM 读取完成，并分别报告
硬件发现、SIM 可读性和驻网状态。飞行模式或关闭数据承载仍可完成硬件/SIM 检测，不要求驻网。

本机 ModemManager 1.23 的公开 3GPP D-Bus 属性不包含 QMI 拒绝原因；模块插件只把该 indication
写入 journal。网关仅提取发生时间、服务域、RAT、标准原因和确实存在的 PLMN，并绑定 MM 服务、
USB 与 SIM 代次。`ps-services-not-allowed` 显示为 LTE/EPS 原因码 7；没有 PLMN 时显示未知，
不得猜运营商，也不得把它改写成普通搜网超时。该拒绝证明访问网络未提供 PS/EPS 服务，不能
单独证明套餐、欠费、APN、漫游授权、eSIM 损坏或硬件故障；这些仍需服务商账户侧证据。

模块通过 MM 连续三次 PhoneFailure 后只进行有界 direct-serial 尝试；两条路径都失败会停止
自动重试并提示重新检测。直接 `AT+CFUN` 必须收到 OK 且 `AT+CFUN?` 回读一致才发布射频状态。
系统不再仅凭 `2c7c:0125` 发送通用 `AT+CFUN=1,1` 重启，也不盲关未证明归属的逻辑通道。
通知失败按读卡占用、卡/reader 不可用、处理进程、网络传输、远端拒绝、中断或未知分类；记录
安全阶段、次数和耗时，只有成功处理或用户明确删除才清除待处理状态。

`1.9.4-vmware.23` 修复“网络已注册，但切卡仍在等待恢复”的两处调度延迟。新请求若在
后台处理一轮任务时到达，下一轮会立即处理，不再把它当成睡眠前已知的输入；尚未完成的
桥接恢复不进入 15 秒空闲退避，每轮等待最多 1 秒。该上限仅指后台轮询等待，不代表
切卡、SIM 槽刷新或通知处理能在 1 秒内完成。日志中的 `queue_ms` 可核对请求排队时间，
恢复总耗时仍结合 Control 的 `bridge_ms`、`notification_ms`、`card_refresh_ms` 分阶段查看。

`1.9.4-vmware.22` 修复切卡刚完成时过早处理 eSIM 通知的问题。PC/SC `0x8010000B`
表示读卡共享冲突，不能据此判断卡不是 eUICC，也不表示配置文件启用失败。模块现在先恢复
桥接，再在启动线路前处理通知；仅对此临时冲突最多尝试三次，执行预算共 45 秒。
若配置文件下仍显示“通知待处理”，在读卡器空闲时点击“读取”，再在通知区点击“全部处理”。
通知提示单独保留，不把切卡成功等同于通知处理成功；Control 中断留下的旧处理中状态也会过期。
切卡完成后监测器只复用同一实卡、仍存活的同一桥接及同一次维护窗口内的全槽核验。
新桥接、维护事件、实际拔插或主动重检仍需重新验证，不能用缓存掩盖真实换卡。

`1.9.4-vmware.21` 区分 eSIM 品牌、电话号码地区和 SIM 归属网络。例如 Saily 美国 `+1` 号码
可同时使用 `454-00` 的技术归属；界面分别标注，不把香港归属网当作美国号码的国家。
ModemManager 返回裸号码时，仅匹配同一 SIM/MM 代次的 `AT+CNUM` 号码及国际类型 `145`
来恢复跨区号码的 `+`，不会因为号码是 11 位就直接补 `+1`。号码地区使用独立号码计划元数据。
“正在应用”属于访问网络注册。注册与失败恢复共用 180 秒总预算；阶段、剩余时间与终态留在
原反馈位置。切换 eSIM 后保存为自动选网，清空原手动 PLMN 和扫描上下文；飞行模式或正在
使用的数据连接仍受原有门禁保护。测试通过不代表运营商必然允许某张 SIM 接入某个访问网。

`1.9.1-vmware.18` 将设备的原始硬件名称与界面显示名称分开。SCR Prime 的自动名称不包含
PC/SC 序列号和槽号；同类新设备使用同一默认名称，SIM/线路信息用于区分当前卡。需要自定义时，
在“设备 → 硬件 → 设备名称”保存；该名称会同步用于概览、设备侧栏、详情、诊断、SIM/线路下拉、
eSIM reader 选择和 SIM 配置。清空输入可恢复默认名称。若设备换 USB 路径，只有硬件身份和策略
均无歧义时才连同自定义名称迁移；冲突记录保持不变并等待人工确认。

`1.9.1-vmware.17` 会在 PC/SC 维护窗口期间及结束后，以就绪 VPCD 桥接发布的当前 ICCID
重新核对内存中的卡与线路绑定。完整 USB 重插或换卡即使保留相同 reader 名称，也不会继续把
旧线路的 eSIM 缓存显示为当前卡；若旧 Engine 确实仍占用该 reader，只停止这个有直接占用证据
的线路，再按普通热插拔流程绑定并启动新线路。原生 SCR 仍使用实时插卡读取，不从模块元数据
猜测身份。

设置页“重启全部网关服务”通过独立 transient unit 调用 `mddctl restart`。成功时由重新启动的
orchestrator 结束等待状态；任务无法启动或超过有界时间仍未发生重启时显示失败。排障可查看
`journalctl -u mdd-sim-gateway-restart.service`，不要把一直显示“处理中”当作已经重启。

## 整夜稳定性观察

`1.9.1-vmware.15` 的概览和设备 VoWiFi“连接历史”可选择过去 15/30 分钟、1/3/6/12 小时，
以及 1/2/3/7/14/30 天，默认 1 天，并在当前浏览器记住选择。图表、在线率、断线次数、
最长断线及明细均按所选范围统计；较长范围最多列出最近 20 次断线，并明确提示。
历史存储同步延长以支持 30 天视图，升级前已经清理的数据无法补回；没有采样的时段仍显示
“无记录”，不算作断线或在线。切换范围期间显示加载状态，旧请求不会覆盖新范围；刷新失败
会保留同一范围最后成功的数据并提供重试。保号页面原有两天内自动统计范围保持不变。

`1.9.1-vmware.16` 将范围控件整合到连接历史标题旁，窄卡片自动换行。时间条提示浮于卡片
上方并避开屏幕边缘，长原因自动折行；鼠标悬停、键盘聚焦或触屏点击均可查看。按 Escape、
点击外部、滚动页面或切换范围会收起提示，避免保留已经移动或过期的详情。

从 `1.9.1-vmware.5` 起，线路在状态变化时和每 5 分钟写入一次健康记录。IKE 记录初始
请求超时、CHILD/IKE 换密钥发送、拒绝、兼容尝试、成功及失活退出；Control 记录 IMS
连接状态与底层错误码、恢复动作、线路国家和 PLMN。新日志只接受固定字段，不记录号码、
卡身份、地址、节点名称、SIP 正文或密钥。浏览器记录后台读取的超时、HTTP/网络错误及恢复，
请求有 15 秒截止时间，恢复联网后上报最多 20 条待发送记录。

```bash
sudo mddctl stability --hours 24
sudo mddctl stability --hours 48 --json
```

该命令只读，支持 1–168 小时，汇总每条线路的事件、换密钥拒绝码和 IMS 传输断开码。
没有记录代表尚无证据，不能据此判为稳定。网页“连接历史”仍使用原始状态统计，启动、
更新和主动停止要结合事件时间判断；不要把容器 `RestartCount=0` 当成未发生删除重建。
在整夜测试前记下启用国家和开始时间，次日保存上述摘要及设置页的脱敏支持包，便于对齐
各线路掉线是否同时发生。通话、收发短信和双向音频仍需各自实机验收。

记录位于受管数据目录的 `instances/<线路>/logs/stability-{ike,control}.jsonl`，浏览器
记录位于 `logs/stability-control.jsonl`。按 UTC 日期或 2 MiB 大小轮转，每类保留当前文件及
最多 6 个归档；写入时删除超过 7 天未更新的文件。每条线路这两类日志合计最多约 28 MiB，
停止线路的过期文件在下次写入时清理。支持包包含这些文件的有界片段；完整原始日志继续
仅限主机管理员读取，分享支持包前仍需复核。

运营商明确返回 `NO_PROPOSAL_CHOSEN (14)` 时，CHILD 换密钥可以在同一 IKE 会话中尝试
一次不附加 KE 的提案，保留原来协商的 ESP 加密、完整性算法及新 nonce 派生。接受后该
会话沿用此模式；若再次明确拒绝，保留旧 SA 并回到原有有界重试。默认先尝试 PFS，静默
超时只重传原始字节，IKE SA 换密钥仍使用 DH。兼容提案是否被某一运营商接受，以
`child_rekey_complete` 为准，不能只看 `child_rekey_fallback`。IMS TCP 保活为 30 秒，
保留 Asterisk 的传输关闭后立即重注册及有活跃通话时禁止自动重建的保护；此措施不能
保证消除运营商或国家出口的所有中断。

## 常规健康检查

先运行：

```bash
sudo mddctl status
sudo mddctl doctor
sudo mddctl logs
```

需要提交机器可读结果时使用：

```bash
sudo mddctl doctor --json
```

JSON 不包含 IMSI、ICCID、IMEI、号码、凭据或消息正文。分享其他日志前仍需人工复核。

## 1. 一键命令在下载或 sudo 前失败

- 必须以普通用户运行，不能先 `sudo bash`。
- 需要 `sudo`；最小系统若没有 Git，bootstrap 会在一次权限确认后通过 apt 安装 Git。
- `--ref` 只接受 `vmware` 或精确 40 位十六进制提交。
- 自定义源码/数据路径必须是无空白的绝对非根路径。

只看动作：

```bash
bash <(wget -qO- https://raw.githubusercontent.com/suyi-92/mdd-sim-gateway/vmware/bootstrap.sh) install --dry-run --require-scr-prime --require-cellular
```

## 2. 系统或资源预检停止

支持范围只包含 x86_64 的 Ubuntu 24.04/26.04 和 Debian 12/13。检查：

```bash
uname -m
. /etc/os-release; printf '%s %s\n' "$ID" "$VERSION_ID"
ps -p 1 -o comm=
free -h
df -hT /
test -c /dev/net/tun && echo TUN_OK
ss -ltnp | grep ':8443'
```

虚拟硬盘显示 64 GiB、`df` 仍很小时，只扩大了 VMware 的磁盘层，没有扩分区/文件系统。
使用 `lsblk -f` 与 `findmnt /` 确定真实布局后再扩容；不要猜设备名。

## 3. 安装 NetworkManager 后地址或 SSH 变化

安装器会停止并报告 before/after 地址。证据位于：

```text
/etc/mdd-sim-gateway/network/default-interface
/etc/mdd-sim-gateway/network/default-gateway
/etc/mdd-sim-gateway/network/default-source
/etc/mdd-sim-gateway/network/address-before.json
/etc/mdd-sim-gateway/network/routes-before.json
/etc/mdd-sim-gateway/network/backend-before
```

检查：

```bash
ip -4 route show default
ip -4 route get 1.1.1.1
nmcli device status
networkctl status
```

若主网卡本来不由 NetworkManager 管理，确认以下策略仍存在且只允许 GSM：

```bash
sudo cat /etc/NetworkManager/conf.d/90-mdd-cellular-only.conf
```

不要为了让蜂窝上网而把桥接主网卡改成静态 IP；继续使用路由器 DHCP 保留。

## 4. SCR Prime：Windows 看得到，VM 看不到

这是 VMware 直通层问题，尚未进入 Linux 驱动：

1. Windows 服务中确认 VMware USB Arbitration Service 正常；
2. Workstation → VM → Removable Devices 中把 SCR Prime 连接到 guest；
3. 不要让 Windows 智能卡服务/厂商软件继续占用设备；
4. 客户机执行：

   ```bash
   lsusb -d 04d9:c001
   ```

未出现 `04d9:c001` 时，不要重装 libccid；驱动无法修复未直通的 USB。

## 5. SCR Prime：lsusb 可见，pcsc_scan 不可见

逐层检查：

```bash
sudo systemctl status pcscd --no-pager
sudo journalctl -u pcscd -n 100 --no-pager
timeout 15 pcsc_scan -n
sudo mddctl driver status
```

若 USB 已出现而 PC/SC reader 仍不存在，使用受管的后插设备修复入口：

```bash
sudo mddctl driver install
```

该入口先验证正式 checkout、active-commit、激活链接、build manifest 和 Engine 身份；任一
证据异常都会在驱动变化前停止。验证通过后才复用安装器的驱动事务，且只应用
`patches/ccid/03_scr_prime_reader.patch`。检查元数据：

```bash
sudo jq . /etc/mdd-sim-gateway/scr-prime-driver.json
apt-mark showhold | grep '^libccid$'
```

不要对 SCR Prime 使用 HSIC 的 `01_hsic_slot_status.patch`、
`02_hsic_malformed_atr.patch` 或旧 `patchall` 逻辑。

若要回到发行版驱动：

```bash
sudo mddctl driver restore
```

恢复命令拒绝以下情况：没有 MDD 元数据、备份路径越界、当前 bundle 不存在，或当前哈希与
MDD 安装后哈希不一致。遇到拒绝先保留现场，不要手工覆盖后再伪造元数据。

## 6. SCR Prime reader 可见但没有 ATR

- 确认 SIM 插入方向和接触；
- `pcsc_scan` 应列出 reader，插卡后才出现 ATR；
- 观察 pcscd 日志中 power-on/communication 错误；
- 将 SCR Prime 从 VM 断开再重新连接，确认无需重启客户机即可恢复。

`mddctl driver install` 在没有 ATR 时只警告，因为驱动安装不应依赖卡片在场；reader 不可见仍
会失败。首次安装显式使用 `--require-scr-prime` 时会继续强制 ATR 和真实拔插，`--yes` 不能
跳过这项。

在 WebUI 连续保存同一条原生 reader 线路时，Control 会重建该线路的 Engine。正常重建必须先
有序停止旧容器、等待其 PC/SC 连接全部关闭，并经过短暂的 reader 静默窗口后再启动新容器；不得
直接强制删除正在执行 PIN、IKE 或 IMS-AKA APDU 的旧容器。若旧版本在保存后出现
`Card absent or mute`，先在 VMware 中重新连接该 reader 恢复现场，再更新到包含有序停止保护的
版本；不要反复保存或重启 pcscd。

新卡第一次完成 IMS 注册后，运营商可能才在 `P-Associated-URI` 中下发可拨号码。Control 需要
有序重建一次 Engine，使最终注册、主叫身份与拨号计划使用该权威身份。这不是掉卡或自动恢复；
WebUI 在整个收敛窗口内应显示“正在确认 IMS 身份”，只在重注册稳定后显示“已开启”。同一张卡若
连续发生两次以上身份重建，才按异常重连检查 Control 日志。

若主机 `pcsc_scan` 正常，而 Engine 的 `pin_status.json` 只报告
`Failed to establish context` / `Service was stopped`，检查容器是否同时只读挂载宿主
`libpcsclite.so.1`。这通常是容器 client 与宿主 pcscd 私有 IPC 版本不兼容，不是 SIM 或 CCID
补丁失败；不要把主机 socket 暴露给任意版本的容器客户端，也不要手工复制未知库。正常修复走
源码更新，由 Control 从受支持发行版的 `libpcsclite1` 包清单验证并挂载匹配库。

## 7. Quectel 在 Windows 中有 COM 口，客户机没有 modem

只传 COM 口不等于传完整复合 USB。客户机验收：

```bash
lsusb
lsusb -t
ls -l /dev/ttyUSB* /dev/cdc-wdm* /dev/wwan* 2>/dev/null
sudo systemctl status ModemManager --no-pager
mmcli -L
sudo journalctl -u ModemManager -n 150 --no-pager
```

应看到多个 tty 和可能的 QMI/MBIM/WWAN 接口，再看到 `/Modem/<n>`。若 Windows 仍占用
某一接口，在 Workstation 中断开并重新连接**整个设备**。

ModemManager unit 应包含 MDD drop-in：

```bash
systemctl cat ModemManager.service
```

它以 `--debug` 开启 command interface，随即 `SetLogging INFO`；持续 DEBUG 日志说明
ExecStartPost 失败，检查 `busctl` 与 D-Bus 服务名。

## 8. ModemManager 有对象，但 4G 没有 bearer/IP

先核对设备详情里的注册状态、拒绝原因、APN 和数据承载。没有开通数据的 SIM 也能注册到
蜂窝网络。数据承载未建立时可显示降级，后台没有操作时可关闭蜂窝数据。遇到拒绝原因码 7
时应核对运营商数据服务，避免反复重启模块。

ModemManager 重启后，对象编号可能变化。编排器确认同一 USB 代次的对象路径已变更后，
只退役受影响的旧桥。查询为空或超时时仍保留原串口归属。退出码 76 表示通道清理未确认，
应先检查该模块的桥接和恢复记录，切勿强关其他进程的逻辑通道或对所有模块发复位命令。

界面中的“蜂窝数据（4G）”只控制 NetworkManager 数据 bearer，不控制基站注册。若只需模块保持
注册到蜂窝网络而不使用移动数据，应关闭飞行模式并关闭蜂窝数据；模块射频保持开启，但受管
数据 profile 会持久设为 `autoconnect=no`，重启或重新插拔模块后也不得抢先自动建立数据连接。

蜂窝网络扫描若显示 `couldn't scan networks ... 'unknown error'`，不一定是模块缺失。
`mmcli` 会把成功但空的扫描列表也显示成这个错误。`1.9.4-vmware.14` 起，对实时识别为
Quectel、同时具备 QMI 与 AT 端口的模块，经同一 ModemManager 对象执行 `AT+COPS=?`，
不直接占用串口。确认能准确恢复当前自动/数字手动选网方式后，临时退网以释放无线资源；
成功、失败或超时都执行原选网方式恢复，恢复失败会明确提示重新应用选网。无法准确恢复的
模式只执行扫描，不猜测运营商。扫描步骤最长约 5 分钟，退网与恢复另有有界等待；只有实际
返回的 PLMN 才进入列表，禁止网络仍不可选。
其他模块保留标准扫描，仅在上述精确的空列表错误后尝试一次 AT 扫描；超时、SIM、权限和
忙状态错误不会触发重叠扫描。仍需先关闭飞行模式和数据连接、插入可读 SIM。
模块真实返回 `Operation not allowed` 时会明确提示等待蜂窝活动结束后重试，不把它伪装成
空列表或扫描成功。Quectel 的扫描需要无线资源空闲，参见
[厂商说明](https://forums.quectel.com/t/at-cops-return-cme-error-operation-not-allowed/26353/2)。

`1.9.4-vmware.16` 起，选网与扫描的进度、最后结果和扫描到的网络由 Control 后台任务保存。
切换标签页、导航或刷新页面只重新读取任务，不会重复执行扫描。Control 重启会结束这代任务
记录，界面会重新核对状态；换 SIM 时不沿用旧卡的扫描结果。扫描已成功而驻网恢复仍在搜网
或失败时，保留网络列表并单独提示恢复结果，不把扫描结果一并丢弃。

图中的“恢复失败”指扫描结束后未能恢复蜂窝驻网，不是扫描没找到网络，也不是备份恢复。
`1.9.4-vmware.17` 起，这条历史告警会结合更新的驻网状态呈现：原目标已恢复时改为恢复提示，
断开或切换到其他网络时保留相应说明。操作成功记录不代替当前连接状态。

若出现 `CHN-UNICOM (46000)`，说明模块上报的名称与 PLMN 不一致。访问网络列表表示运营商
网络，并非单个物理基站。显示名称统一按已核对的精确 PLMN 识别：46000 中国移动、46001
中国联通、46011 中国电信，英文作小字备注；原始模块名称仍保留作诊断。映射与仓库 AOSP
数据核对，未知编号不按名称或 MCC 前缀猜测，不改变 SIM 品牌/MVNO 识别或实际选网。

扫描到 PLMN 不代表该 SIM 获准接入它。选网出现 `Network timeout` 时，ModemManager
的内部注册检查可能已到 60 秒，而模块仍在搜网；单纯加大 `mmcli --timeout` 不会修改该检查。
`1.9.4-vmware.15` 保留同一次注册请求，再有界等待最多约 2 分钟，确认已注册且手动模式的
实际 PLMN 匹配目标才保存。未确认则恢复之前已保存的选网方式，分别报告恢复后已驻网、
仍在搜网和恢复失败。Quectel QMI 模块先通过 ModemManager 的注册入口同步选网意图，
再由它的受管 AT 接口退网、设置目标自动/手动选网，避免晚到的 QMI 状态覆盖 AT 选择；
同时核对实际选网模式和 PLMN。
不重启其他设备，不改频段或 APN。真实网络拒绝或无服务仍按失败显示，不能承诺能接入
所有扫描到的运营商。

```bash
mmcli -m <n>
mmcli -m <n> --simple-status
nmcli device status
nmcli connection show
ip -br address
ip route
```

检查 SIM 锁定、注册、APN、信号、QMI/MBIM 端口和 NetworkManager GSM profile。不要通过
修改桥接默认路由“修复”蜂窝 bearer；管理流量仍应走桥接网卡，蜂窝数据是对应设备能力。

## 9. WebUI 8443 无法访问

网页能打开但忘记管理员密码时，在客户机终端运行 `sudo mddctl reset-admin`，按隐藏提示
输入两次新密码。`--dry-run` 可先核验受管安装及认证文件，不改变密码或服务。
此操作保留业务数据并撤销旧会话，不需要删除数据库或重装。若命令不存在，先将 VMware
版本更新至 `1.9.1-vmware.3` 或更新版本。

```bash
sudo systemctl status mdd-sim-gateway-control --no-pager
sudo journalctl -u mdd-sim-gateway-control -n 150 --no-pager
curl -k -v https://127.0.0.1:8443/api/auth/status
ss -ltnp | grep ':8443'
```

VM 内可访问、局域网不可访问时检查桥接地址与精确防火墙端口。默认前两条线路：

```text
8443/tcp
8089/tcp, 8099/tcp
10000-10011/udp
12000-12011/udp
```

使用手工端口或自动分配器因冲突跳号时，以实际线路配置为准。

## 10. 本地 Engine 构建失败

首次无缓存构建会下载 Fedora base、Asterisk/pjproject 固定提交和其他依赖。检查：

```bash
docker info
docker pull fedora:44@sha256:6c75d5bf57cb0fa5aa4b92c6a83c86c791644496d9ac230de7711f5b8ec3b898
df -h /
free -h
```

安装器不会自动改 `/etc/docker/daemon.json`。如所在网络需要企业镜像或代理，由管理员按组织
策略配置 Docker 后重试；不要关闭 TLS 校验或把固定源码提交改成未知镜像。

强制完整重建：

```bash
sudo mddctl update --no-cache
```

## 11. update 拒绝 dirty、分叉或 remote

```bash
sudo git -C /opt/mdd-sim-gateway status --short --branch
sudo git -C /opt/mdd-sim-gateway remote -v
sudo git -C /opt/mdd-sim-gateway rev-parse --path-format=absolute --git-path MERGE_HEAD
```

受管工作树不允许 staged、unstaged 或未忽略 untracked。不要用 `mddctl update` 覆盖手工
改动。remote 必须精确为 `https://github.com/suyi-92/mdd-sim-gateway.git`，分支必须为
`vmware`。分叉时工具不会 merge/rebase/reset/force；先在开发仓库处理并推送可快进历史。

早期安装可能仅显示以下两项未跟踪路径，因为当时 `.gitignore` 的尾随 `/` 只匹配目录，不能
匹配正式激活 symlink：

```text
?? .venv
?? webui/dist
```

这类旧安装不能先用旧版 `mddctl update` 取得修复，也不要删除、改写两个链接，不要修改
`/opt/mdd-sim-gateway` 权限或写 `.git/info/exclude`。运行最新流式 bootstrap 的事务更新：

```bash
bash <(wget -qO- https://raw.githubusercontent.com/suyi-92/mdd-sim-gateway/vmware/bootstrap.sh) update
```

bootstrap 会以普通用户下载完整最新源码，再运行下载源码中的新版 `scripts/mddctl update`，而
不是旧 `/usr/local/sbin/mddctl`。新版预检只兼容这两个精确未跟踪 symlink，并核验其绝对 raw
target 与规范化目标都属于当前 HEAD/`active-commit` 的提交专属 build、READY 和完整产物身份。
任一额外文件、tracked/staged/conflict、链接越界或身份不一致都会在 fetch 前停止。成功后新
忽略规则使工作树自然干净；激活或健康失败则由同一事务恢复旧源码、链接、Engine、数据和原
运行状态。不要使用 bootstrap `install` 代替该更新事务。

## 12. update 构建通过但启动失败

工具应自动回滚并输出失败。检查：

```bash
sudo cat /etc/mdd-sim-gateway/active-commit
sudo cat /etc/mdd-sim-gateway/previous-commit 2>/dev/null
sudo mddctl status
sudo mddctl doctor
sudo journalctl -u mdd-sim-gateway-control -u mdd-sim-gateway-orchestrator -n 200 --no-pager
ls -l /var/backups/mdd-sim-gateway/pre-update-*
```

不要在自动回滚中途手工把源码切到新提交，否则会产生“新源码 + 旧服务”的混合状态。

## 13. backup 或 restore 被拒绝

迁移包导入/导出在“系统设置 → 备份与更新”操作。导入失败时核对文件是否为完整
`.mddbackup`、是否超过 1 GiB，以及目标主机剩余空间；解包上限为 4 GiB / 100,000 项。
失败信息不会回显归档成员名称或内容。CLI 提示权限不安全时，只把传入的迁移包设置为
owner-only（例如 `chmod 600` 自己的文件），不要放宽受管目录权限。导入成功只增加备份记录，
必须另行确认恢复才会替换当前数据。

- backup 输出不能在运行数据目录内部；
- backup 不覆盖已有归档或摘要；请换新路径。每条线路精确的 `instances/<实例>/run/` 是不恢复的
  进程临时树，其中的 SWu 控制 FIFO 会被排除；其他位置的 symlink、FIFO、socket 或设备节点
  仍会拒绝；
- 必须有归档和同名 `.sha256`；
- manifest 必须为 `format=1`、`kind=mdd-sim-gateway-data`；
- 归档不能含绝对路径、`..`、symlink、hardlink 或设备节点；
- 所有 SQLite 必须通过 integrity check。

检查摘要：

```bash
sha256sum -c /path/to/backup.tar.gz.sha256
```

恢复失败后，旧数据应仍在 `.pre-restore-<时间>`；不要删除它，先运行 doctor 和查看 unit
日志。备份含明文凭据，只能放到受控加密介质。

若旧版本更新在切换前报 `unsupported data path type: instances/<实例>/run/swu.ctl`，说明旧归档
helper 把运行时 FIFO 当成持久数据。不要手工删除 FIFO 或重复运行旧 `mddctl update`；使用最新
流式 bootstrap `update`，让下载源码中的新版 manager 与新版归档 helper 一起完成事务更新。

设置页的备份/恢复任务会短暂断开 WebUI，因为 `mddctl` 必须停止 Control、orchestrator 和
Engine。页面恢复后需重新登录。若任务没有被接取或失败，检查有界的
`mdd-sim-gateway-data-<操作 ID>.service` journal；不要绕过页面去改 `/var/lib` 或伪造摘要。

## 14. VoWiFi、通话和短信

- 线路报 `shutdown_pending` 时，先查看 Control 日志和该线路的 Engine 状态。核对旧代次的
  Asterisk 及其监督进程、SWu、ESP、XFRM 和 TUN 是否已退出或清理。保留旧容器和数据，
  确认归属并排除停机故障后再重试原操作，避免强制删除或另起同名容器。
- 报 `epdg_placeholder` 时核对归属网和逐线 ePDG，确认所选国家出口的解析结果。
  宿主 DNS 的占位回答不能推翻已验证的代理路由。检查[实际出口和 UDP 诊断](PROXY_HEALTH.md)，
  再核对运营商是否开通 Wi-Fi Calling。
- 隧道已建立但 IMS 无响应或已注册却不能呼入时，先[记录来电测试](VOWIFI_RECORDING.md)。
  若怀疑大包丢失，在“系统设置 → 通话与 VoWiFi”调整隧道 MTU。页面保存的整数值优先，
  未保存时沿用有效的 `SWU_TUN_MTU`，否则取 1280。范围为 1280–1500。保存不打断通话，
  在方便中断时停止再启动目标线路，以应用新值。

`1.9.1-vmware.14` 修复 PC/SC 共享连接释放时的断电请求。pyscard 的默认断开策略是
`SCARD_UNPOWER_CARD`，会影响同一张卡上的其他连接，不能用来结束普通身份读取或 AKA
请求。Control、PIN、IKE、IMS 和 eSIM 识别现在明确使用 `SCARD_LEAVE_CARD`，保留正在
使用卡片的其他客户端及已完成的 PIN 验证。真实拔卡与有意的读卡恢复继续走原有路径。
排障时应同时检查 `pcscd` 的 `Card absent or mute` 与线路事件，不能把共享访问中途的卡片
断电误认为用户又拔了一次卡。

`1.9.1-vmware.13` 补齐整机拔插换卡和 eSIM 读取后的恢复。SCR Prime 在重新枚举后的首次
读卡可能报传输错误并被 pcscd 标成空槽；Control 仅在该次插卡探测失败、没有运行线路占用，
且同一 PC/SC 句柄的 USB 端口与 `04d9:c001` 均匹配时，尝试一次重连并重新读取卡身份。
正常插卡、其他读卡器和 PIN/应用拒绝不触发复位。

modem 的逻辑通道留在 ISD-R 时，普通 SELECT MF 可能持续返回 `6E00`。桥接现在在 LPA
关闭会话及 PC/SC 复位时真正关闭、重新分配同一个逻辑通道；不会借用另一个通道或只回假
成功。关闭失败或分配到意外通道时退出当前桥接代，由 orchestrator 重建。此路径同时覆盖
读取 eSIM、改名和通知等操作。热插卡启动遇到国家出口尚未应用时，最多尝试六次，每次仍
重新检查卡片在场和线路/设备开关；取走卡或关闭线路后停止重试。

`1.9.4-vmware.18` 修复切换到 `454-00` 后已检测新卡但线路无法启动的问题：MNC `00`/`000`
是合法编号，不能作为空值丢弃，否则国家出口会对空 ePDG 地址做 DNS 查询。另一个独立问题是
eUICC 已切换，而 ModemManager 仍持有旧 SIM 对象；切换恢复现在只对身份不一致的目标模块
刷新 SIM；`1.9.4-vmware.19` 移除通用 Modem.Reset，避免 DJI 兼容固件停在 offline。
改为对 ModemManager 确认的 QMI 端口和当前物理 SIM 槽执行 UIM 断电/上电，失败也尝试恢复
供电；通过 UIM 拔卡/插卡通知让 ModemManager 重新创建 SIM 对象。
等待 USB、三路桥接
和蜂窝 SIM 身份确认，不重启其他
读卡器或共享服务。模块暂时消失属于有界恢复窗口，失败明确报告，不能当作成功。
设备页以仍在运行的桥接进程最新实卡证据确认当前线路；旧号码和驻网不能混入新卡。通话/短信
选择器随同一物理设备的新卡更新。VoWiFi 开关关闭时，只启用配置文件并明确说明线路未启动。

`1.9.1-vmware.12` 修复 modem eSIM 改名后的 `ADF.USIM select failed`。lpac 写完昵称后，
逻辑通道可能仍留在 ISD-R 应用，单独重启 Engine 不能恢复 PIN 读卡。改名接口现在先读取当前
启用卡的身份，在写入成功或失败后重建同一 modem 的桥接，并核对每个真实通道仍是原卡；
重命名未启用 profile 时不会启用它或改动其他线路。通道恢复失败时保留已写入昵称并明确报错，
前端不启动尚未恢复的线路。启动返回后还会等待最多 90 秒确认线路为 OK，持续无卡/未注册会
显示明确失败。旧版已卡住时可使用受管 `sudo mddctl restart` 恢复；该命令会短暂中断全部线路。

`1.9.1-vmware.11` 允许从缓存的 eSIM 配置文件列表打开“重命名”。昵称实际写入 eUICC，
需要独占读卡器；如果对应 VoWiFi 线路正在运行，窗口会说明短暂停线及通话中断，并显示
“停止线路并重命名”。确认后先停止该线路，写入成功或失败后均尝试恢复它；原本停止的
线路保持停止。请等待窗口操作完成，失败信息会保留在对应配置文件记录中。改名成功后
直接采用已写入的昵称和后台缓存，不再为了刷新名称重复读取正在运行的卡。

`1.9.1-vmware.10` 防止国家 TUN 接管宿主机默认 DNS。部分 sing-tun 版本即使在
`auto_route=false` 时仍会为每个接口注册 `~.` 和虚拟 DNS 地址；国家出口没有提供该
DNS 服务时，普通域名解析会超时，而 HTTP 代理仍可能正常。orchestrator 在启动后及
后续协调中，仅为当前已应用配置中的专用国家 TUN 移除 `~.`、关闭 DNS 默认路由，
保留其他域名和 ePDG 路由，不修改其他 VPN。通过 `sudo mddctl update` 更新后，用
`resolvectl domain`、`resolvectl default-route` 和普通 `getent ahostsv4 github.com` 复验。
这项恢复不要求修改生成配置，也不会为清理 DNS 重建线路或更换出口。

如果切换大疆/Quectel eSIM 后，另一台 SCR Prime 的线路也停止，但 USB、PC/SC 与卡仍可见，
先检查是否残留旧的三路 VPCD 读卡器绑定。旧版本从 modem 转到 native reader 时只更新了 USB
端口和索引，没有清除 `pin_reader`、`swu_reader`、`ami_reader`；eSIM 停线范围因此可能误含
已迁移到 SCR 的线路。新启用的 profile 若仍引用旧 USB 路径，还可能在自动重新绑定前被旧桥接
元数据误判为 `card_mismatch`。

`1.9.1-vmware.4` 在启动与身份/PIN 校验前按当前 SIM 证据刷新绑定，转到 native reader 时
原子清除遗留的 modem 三路覆盖；eSIM 停线以当前实际读卡器归属为准。旧 metadata 文件可保留
用于历史设备记录，但不存在的读卡器不能提供当前卡冲突证据。多个设备同时报告相同 SIM 身份
时停止操作，不自动猜选。通过 `sudo mddctl update` 更新后由正常发现、启动流程修正已有记录，
不要手工编辑运行配置或删除 SIM/线路数据。

如果国家出口测试的 DNS 与 STUN 目标全部超时，但同一节点的 TCP 连接正常，先区分临时节点
测试和常驻的 sing-box → Xray bridge。Xray-backed REALITY/XHTTP 出口应在 TUN 启动前经
宿主直连 TCP DNS 固定节点拨号 IPv4，并继续保留原始 REALITY/TLS server name；旧实现让
Xray 在 TUN 启动后再发 UDP DNS，查询会被送回同一 bridge，表现为节点可连但所有 UDP 探针
沉默超时。不要手工编辑 `sing-box.json`/`xray.json`、删除测试或改成直连绕过；更新到包含该
保护的版本后重新运行国家出口 UDP 测试。取证时只比较 listener、relay、传输类型和通过/失败，
不得输出节点地址、server name、链接或凭据。

在代理库替换同一节点的链接后，国家出口继续按 `profile_id` 使用该记录，无需删除后重建。
`1.9.1-vmware.6` 会在链接的连接参数改变时重新解析 VPS 域名，避免新链接继续使用旧 DNS
地址。只改显示名称不会触发 DNS 刷新；配置未变时仍保留 DNS 暂时不可用的缓存回退。
解析或转换失败不会留下可被另一国家
复用的不完整桥接，全部出口无效时会停止旧 listener。

`proxy node DNS lookup failed before country TUN activation` 表示节点域名的宿主 TCP DNS
解析失败，本身不能证明保存了旧链接。应脱敏比较已保存代理、`desired.json` 与实际 Xray
连接参数，并分别核对服务重启时间和 UDP 测试结果；不得整文件打印凭据或把检查期间发生的
恢复归因于尚未实施的修复。此更新保留 TCP DNS、真实地址固定和 UDP 门禁，不回退到可能
递归进入国家 TUN 的宿主 UDP DNS。

`1.9.1-vmware.7` 将同一 TCP DNS 固定地址策略用于代理库的临时测试进程，保留原始
TLS/REALITY server name。此前可能出现国家出口实际 UDP 可通，但代理库测试的 DNS/STUN
全部超时。国家出口测试还曾强制等待更新的全局状态时间戳；其他线路的 ePDG 解析较慢时，
会误报 `the host orchestrator last published exit status ... ago`，没有执行真正的 UDP 探测。
现在测试按该国家已应用的配置摘要核对保存分配，再测试实际 UDP；时间戳陈旧不会单独判失败。
旧链接或缺少摘要的旧状态仍需等待应用，测试期间配置改变返回冲突，真实 UDP 超时仍然失败。

`1.9.1-vmware.8` 补齐链接变更后的线路切换：只为受影响国家仍启用的线路排队重新建线，
清除旧节点的失败记录，并通过现有 SIM/PIN/身份/路由检查与有序停机流程切换。改显示名称
不触发重建，正在通话或无法确认通话状态的已连接隧道会等待；错误 PIN、停用线路和不在场
SIM 不会因代理编辑被自动尝试。建线必须匹配当前已应用的出口配置，不能使用旧的 ready 地址。

具体节点与订阅出口均支持按国家清理死 UDP 会话，管理 API 只监听 loopback。旧配置的清理
请求被拒绝，执行时重新保护已连接线路；管理 API 临时不可达时保留请求重试。ePDG 的出口
DNS 缓存会先于宿主 DNS 查询使用，换链接时只失效对应国家缓存，避免每轮重复阻塞于宿主
解析。已有已验证真实 ePDG 路由时，线路状态采用实际 IKE 证据，不再被宿主 DNS 失败覆盖。

节点名称中的国家不是实际出口地域的证据。更换 VPS 链接或服务器出口后，需要分别核对实际
TCP/UDP 出网、运营商 IKE 握手和 IMS 注册。DNS/STUN 测试通过不能替代两张 SIM 的 VoWiFi
验收；地理定位数据库也可能滞后，不能仅凭一个定位结果自动切换线路或改成直连。

单次失败后立即重试成功通常是冷启动 UDP generation 的首代丢包，不能只因一次 503 就判定节点
不支持 UDP。新版测试会完整尝试每个配置的 DNS/STUN 目标，整轮静默后再做一次有界确认；
两轮全部超时才报失败，并保留每个目标的最终错误。

VoWiFi 链路：

```text
SIM/PCSC → UICC 选择与 AKA → 国家出口 UDP → ePDG/IKE → IMS/SIP → Asterisk/WebRTC
```

### 反复掉线的时间线与分层恢复（vmware.9 起）

首先运行 `sudo mddctl stability --hours 24`；需要按秒关联时使用
`sudo mddctl stability --hours 24 --json`。报告包含每条线路最近 80 个关键事件、日志覆盖
时间及已检测到的丢日志计数。按 `engine_session`、`asterisk_session`、`container_ref`、
`request_id` 和 `exit_revision` 区分容器重建、Asterisk 单独重启、隧道新会话及换节点。
这些是随机代次或摘要，不含节点链接、SIM 身份、SIP 正文或 AKA 密钥。

- `ims_register_response` 同时记录 SIP 状态码、是否确实收到报文、响应 CSeq、有效期及
  Asterisk PID；本地产生的 408 与运营商返回的 408 不再混为一谈。TCP/TLS 与 WebSocket
  的 transport 事件必须按 protocol 区分，不能把浏览器关闭当成 IMS 掉线。
- IMS 无响应时自动保存当时的隧道、SIM 认证、主机与出口快照，并对当前国家 SOCKS 出口
  做一次有界的独立 UDP 探测。`config_matches=false` 表示探测期间配置发生变化，
  该结果不能用于判定新节点。UDP 探测成功也只证明测试目标可达，不能证明运营商 IMS 回应。
- IMS 恢复先发一次 REGISTER，等待完整事务窗口 160 秒；未恢复再请求单独重启 Asterisk，
  等待 200 秒，仍失败才交给 Engine 恢复策略。每次恢复和结果分别记录；只有确认没有通话
  才执行，通话状态未知时也等待。SIM/PIN 错误、停用线路和容器代次变化不沿用旧恢复请求。
- P-CSCF 或 SWu 会话变化只发布重启请求，由 supervisor 渲染配置并使空闲 Asterisk 优雅
  退出，避免运行中 reload `res_pjsip` 销毁 IMS/IPsec 对象。同地址的新 SWu 会话也会更新
  IMS；并发到达的新请求不会被旧进程误确认。PIN keeper 和 SWu 继续运行。
- 收到经过认证的 `NO_ADDITIONAL_SAS(35)` 后，按 RFC 7296 第 4 节通过完整 IKE_AUTH
  续期，不再每五分钟重复发送已经被拒绝的 CREATE_CHILD_SA。允许通话最多延后五分钟，
  之后仍必须续期，不能无限延长旧 SA。它会造成一次有记录的短暂重新注册。静默丢包继续
  原样重传，不触发算法降级；NO_PROPOSAL_CHOSEN 的单次兼容路径保持原有约束。
- `native_crash` 保存信号、是否取得调用栈及完整性。每条线路 `logs/crash/` 最多保留 20
  份、七天的私有栈记录，仅含模块、函数名和相对偏移；不启用 core 或内存/参数转储。
  unwinder 最多运行两秒，损坏栈或 loader 死锁可能只有部分证据，不能把缺失帧当成健康。
  精确构建的 Asterisk/PJSIP 调试信息随镜像保存在 `/usr/local/share/mdd-debug/`，可用模块
  对应的 `.debug` 文件解析偏移。系统库帧需同时核对镜像中的 ELF build ID 与 RPM 版本。

结构化稳定性日志按组件限制为每段 2 MiB、最多六份归档、七天；新增 Asterisk 控制台日志
每段 2 MiB、归档总计 20 MiB、七天，当前文件也位于持久化 `logs/`。IKE 原有归档限制保持
100 MiB。高频事件可能使体积上限先于七天达到；报告的覆盖时间和丢记录提示必须一起检查。
原始控制台、IKE 日志及故障快照仍可能含私有运行信息，不能原样贴到聊天或公开 Issue。

判断原因必须写明证据层级：进程崩溃可由信号与调用栈确认；peer 35 是明确协议拒绝；只有
IMS 超时而出口探测正常时，只能定位到 IMS 路径/对端无响应，无法仅凭本机证明是哪台 VPS
或哪一跳丢包。此时应保留相同代次、发生时间和探测结果，再对照 VPS/运营商侧证据。

按层检查，不要只凭最后一条错误猜原因：

- SIM 的 MCC/MNC、SPN/GID 和运营商品牌；
- SWu/IKE 状态与重传；
- IMS Registration；
- Asterisk/AMI；
- `call_result` 中的 `DIALSTATUS` 与 Q.850。

Q.850 127 是未明确映射的互通失败，不能据此声称“本地未发送”或“运营商确定不支持”。
失败后的 `Return without Gosub` 通常是挂断处理噪声，不是 INVITE 未发出的证据。

CMLink UK 的 `10086` 是其官方语音短号，保持原样拨打；不要改写成 `+4410086`。它属于
home-local number：只有 SIM 的 CMLink SPN 与共享 PLMN 同时匹配时，Engine 才在 IMS
Request-URI 中保留原短号并附加归属域 `phone-context`。该域从成功 REGISTER 返回的
`P-Associated-URI` 中与当前电话身份对应的 SIP URI 学习，严格校验后内部保存并重建该线路。
MVNO 可以同时使用标准 3GPP 认证 realm 和另一个电话身份域；若仍用前者作 `phone-context`，
上游可在 INVITE 后立即拒绝。SIP 形式的 home-local Request-URI 将该受验证域同时用于
`phone-context` 和 host 部分；该 host 还要由 Engine 的受管 resolve 条目固定到本次注册使用的
P-CSCF。缺少这条映射会让显式 URI 绕过认证域已有的 P-CSCF 映射，并可能在真正送达 IMS 前立即以
`CHANUNAVAIL` 结束。不要手工填写或打印学到的域名。该短号接通的是带音频的客服通话，不是 USSD；
不要隐藏麦克风/扬声器/DTMF，也不要把相同规则套到普通 EE 或其他 MVNO。

CTExcel 同样使用 EE 的 `234-33`，但普通英国 E.164 去话走另一条号码分析路径。只有同时匹配
该 PLMN 与 CTExcel SPN 时，Control 才为号码型 SIP Request-URI 启用 `user=phone`；缺少该参数
时可表现为 IMS 先返回 `100 Trying`，随后立即以无详细原因的 `487 Request Terminated` 结束。
部分 IMS 注册还会把 IMSI 派生的 IMPU 放在 `P-Associated-URI` 第一项，把号码对应的 `tel:` 与
`sip:` 公共身份放在后面。Engine 外呼必须从本次注册返回的身份中选择第一个带 E.164 号码的
公共身份，并在同一号码同时有 SIP 形式时优先保留其归属域；不能照搬第一项或从本地配置猜造
身份，否则 P-CSCF 虽已接受 INVITE，后续 TAS 仍可能立即终止呼叫。
英国号码应写成 `+44` 加去掉首个国内长途 `0` 后的号码，例如手机使用 `+447…`，不能写成
`+4407…`。CTExcel 的普通号码路由不得获得 CMLink 专属的 `10086`/`phone-context` 规则。

若浏览器显示“通话已拒接”，先对照通话记录的最终状态。出站 VoWiFi 未接通时，Asterisk 会在
本地 WebRTC leg 合成 `603 Decline` 来阻止 JsSIP 自动重拨；它不等于运营商真的返回拒接。
Control 的 `call_result` 才是界面最终结论。需要区分上游响应时，只短暂开启 PJSIP logger，
复现一次后立即关闭，并且只保留脱敏的消息方向、状态码和 URI 形状。

普通 PC/SC reader 没有 IMEI 时允许注册，Engine 会省略 DEVICE_IDENTITY；若运营商强制
要求，WebUI 会提示风险。读不到 SMSC 时 VoWiFi 通话仍可启动，只禁用主动 VoWiFi 短信。

## 15. Fake-IP 或浏览器只有单向音频

国家出口启用时，host orchestrator 会在出口内部解析 ePDG 并把真实公网地址固定到对应
Engine；如果日志仍显示 Fake-IP，检查 sing-box/Xray 出口状态和 DNS 解析证据。

浏览器 SDP 会过滤 Fake-IP ICE candidate。双向音频仍失败时检查：

- 浏览器麦克风授权；
- WSS 8089/8099；
- 对应 RTP UDP 小范围；
- VM 桥接地址是否与 Control 的 advertise address 一致；
- 是否有 VPN/安全软件改写浏览器路由。

“浏览器听得到对端，但对端听不到浏览器”只证明 IMS 下行、Asterisk 转码和浏览器播放链路
可用，不能证明麦克风上行已经到达运营商。先确认浏览器为当前站点选择了正确且未静音的输入
设备；Engine 的 IMS endpoint 同时必须保持 `direct_media=no` 与 `rtp_symmetric=yes`。前者让
Asterisk 留在 WebRTC/AMR 两条媒体腿之间，后者从已收到的下行 RTP 学习运营商媒体中继实际使用的
地址与端口，并将浏览器麦克风的上行媒体送回同一位置。运营商 SDP 声明值与实际发包位置不一致时，
缺少对称 RTP 会形成“本端能听、对端静音”的已接通通话。

## 16. 重启恢复

分别测试：

1. `sudo reboot` 客户机；
2. 正常关闭客户机后重启 Windows 宿主机；
3. 打开 VM，观察两台 USB 是否按设备规则重新连接；
4. 运行 `mddctl doctor`；
5. 确认两条线路自动恢复。

USB 未自动连接属于 VMware 配置，不要通过放宽成“所有新 USB 自动连接”规避；只修复两个
确定设备的连接规则。

## 已有 Docker 异常时停止安装

先查看已有安装，而不是默认卸载重装：

```bash
sudo systemctl status docker.service --no-pager
sudo journalctl -u docker.service -n 60 --no-pager
dpkg-query -W docker-ce docker-ce-cli docker.io containerd.io containerd
sudo env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker --host unix:///var/run/docker.sock info
```

若 ExecStart 使用 `-H fd://`，还需检查 `docker.socket`；健康的其他监听布局不强制采用相同 socket unit。masked/failed 必须先查明原因；CLI-only、rootless-only、远程、Desktop、Podman 或遗留数据不能当成空白系统。安装器不会自动卸载、迁移、unmask、reset-failed 或重启健康 daemon。无需更改用户默认 context，HTTP 代理仍可保留。

本次兼容修复仅经隔离命令 mock、静态检查与仓库回归验证。真实双 VMware 安装顺序、已有容器持续运行、CE/docker.io 停启与重启恢复，以及 Engine 镜像构建/TUN/NET_ADMIN 验收须在专用 VM 执行；不得把单测当作实机证据。

## 已拔出的设备仍显示

默认设备列表只显示 `present` 未被明确标记为 false 的设备。后端保留历史记录用于重连恢复，不表示物理设备仍在线；勾选“显示已断开的设备”后才显示这些记录。取消勾选后应隐藏离线记录，全部拔出时应显示空状态。若更新后仍显示旧界面，刷新页面，必要时重新登录。

`1.7.0-vmware.7` 修复了此前仅在概览和侧栏过滤离线设备、设备页仍显示旧卡片的问题。回归包含当前设备拔出后的选择切换、全部拔出、重新接入、显式查看历史记录，以及 1440/900/390px 浏览器检查。浏览器测试使用虚构 API 数据，不替代真实 USB 拔插验收。
