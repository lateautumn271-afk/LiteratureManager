"""页签 6：帮助（v2.0 零基础中文说明，自带全部内容，不依赖任何外部文件）。"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static

HELP_TEXT = """\
LiteratureManager v2.4 使用说明（DOFE 引文检索 + 文献库全流程一体）
════════════════════════════════════════════════════════════════

【一、这是什么】
一句话：把「一份 PDF / 一串引文 / 一列 DOI」变成「按作者分类、命名规范、
校验过的 PDF 库」。

它由两半组成，现在装在同一个界面里：
  · DOFE（引文与 DOI）：解析引文、查注册机构、判断每一条到底对应哪个 DOI；
  · LM（文献库管理）：全库短路 → 下载 → 双重校验 → 按「作者-年份-标题」命名
    并按第一作者姓氏自动归类归档。
便携免安装：所有数据都在你指定的便携目录里，不写系统 AppData。


【二、3 步快速上手】
第 1 步：给它一份输入
    按「1」进入「引文与 DOI」：
      · 有 PDF：在「PDF 路径」里填 D:\\Downloads\\paper.pdf；
      · 只有引文/DOI 清单：把文本直接粘进下面的输入框（一行一条也行）。
    先点「离线解析/预览」——这一步不联网、不写库，只让你看清条目和 A/B/C 分级。

第 2 步：确认 DOI，再推送
    表格里「待核实」的条目需要你点头：
      · 选中那一行 → 在「补填 DOI」里填真实 DOI → 点「确认选中条目」
        （确认后 decided_by=human，分级记作 B）。
      · 满意的条目点「推送已确认条目到下载队列」，界面自动跳到「2 下载与校验」。
    这就是 DOFE 阶段到 LM 阶段的交接点：只有「已确认」且带 DOI 的条目才会往下走。

第 3 步：执行队列，看结果
    按「2」进入「下载与校验」：
      · 选目标学科库 → 点「执行队列（短路+下载校验归档）」。
      · 先查本库：已有完好文件 → SUCCESS_EXISTING（零网络请求）；
      · 再查别的库：有已验证文件 → SUCCESS_COPIED 跨库复制（源文件只读，零网络）；
      · 都没有才下载 → 逐页渲染 + 文献身份双重校验 → 通过才归档为 SUCCESS。
    没搞定的（待核实 / 失败 / 需审批）按「4」在「待核实与报告」里统一处理，
    报告按「4」的导出按钮写入 <便携根>/reports/。


【三、两种工作流模式（到「5 设置」切换）】
1) 两段式（默认）
   发现 → 停下来等你确认 → 再执行。适合第一次用、批量导入、以及不想让程序
   自作主张的时候。页签 1 的「一键无人值守运行」在这个模式下会提示你先确认。

2) 一键无人值守
   页签 1 的「一键无人值守运行」是**真·端到端**，两种情形都只点一次：
     · 刚做完检索/人工确认 → 直接复用已确认条目，跳过重复查 DOI；
     · 只填了 PDF/文本路径就点 → 从输入开始跑完「发现 → 查 DOI → 多源下载 /
       短路 / 双重校验 / 归档」，跑完把发现结果同步回页签 1 的表格。
   运行期间状态栏逐条刷新 [12/44] 进度，页签 1 的四个动作按钮与页签 2 的
   「执行队列」会同时置灰——**同一时刻只允许一个批次作业**，避免两个一模一样
   的作业并发抢临时槽。（v2.1 之前这里会静默五分钟、也会被并发点两遍。）

为什么覆盖 / 删除永远要人工审批（无论哪种模式）：
   目标库已有这个 DOI 的登记文件、但磁盘上的文件损坏或哈希漂移时，程序**不会**
   自动替换。它只生成一份一次性审批计划（含 plan_sha256），把条目置为
   NEED_APPROVAL，并在「4 待核实与报告」里显示审批命令：
       litman approve --portable-root <便携根> --plan plan-xxx.json
       litman apply   --portable-root <便携根> --plan plan-xxx.json --approval <id>
   审批令牌一次性、绑定计划与库、30 分钟过期；界面里没有"直接覆盖"按钮。
   这就是审批门禁：破坏性动作必须由人签字。


【四、合法开放获取（OA）多源与可选外挂】
v2.3.1 的下载链会**同时**询问以下合法开放源，合并去重后按"先易后难"排序：
    OpenAlex 官方全文托管（需 OPENALEX_API_KEY，绕开出版商反爬）→
    Europe PMC（PMC 全文 + 备用直链）→ arXiv / 开放机构库 / 高校 eprints →
    OpenAIRE（免 Key）→ OpenAlex → Semantic Scholar →
    Unpaywall（需 UNPAYWALL_EMAIL）→ CORE（需 CORE_API_KEY，优先机构库直链）→
    BHL（需 BHL_API_KEY）→ Internet Archive 公开档案 → 最后才是聚合站与高风控出版商直链。
· 没配 Key 的来源会自动跳过并记 SKIPPED_NO_KEY，**不会**拖慢或阻断其它来源。
· OPENALEX_API_KEY 只以 Authorization: Bearer 头发给 content.openalex.org 与
  api.openalex.org，**绝不**发给任何第三方站点，也不进 URL / 日志 / 数据库。
· 落地页自动换成直链：PMC 文章页、HAL 条目、arXiv /abs/、BMC 的 /counter/pdf/
  与 /track/pdf/ 都会先归一化成 PDF 直链；纯 HTML 落地页直接跳过
  （不会再把网页当 PDF 下载后报"文件损坏"）。
· v2.4 三档提速（同样的合法来源，只是问得更省）：
  1) 批量预取：OpenAlex Works API 支持一次查 50 条 DOI，整批只发 1 次请求；
  2) 快车道：某条命中 OpenAlex 官方托管 PDF 时立刻下载归档，其余 8 个源一次不问；
  3) 并行扇出 + 滑窗预取：需要多源查的条目并发问源（默认 4 条前瞻，可在
     「5 设置」的「查源并发度」调 1–8），落空才依次试镜像。
  因此 44 篇的查源时间从 ~33 秒/篇降到秒级；下载、双重校验、归档仍是单线程，
  暂停仍然精确停在条目之间。
· 公开 OA 落地页还支持一次"轻提取"：若页面里写着
  <meta name="citation_pdf_url">（或 link/正文里的 PDF 链接），会自动取一次并
  排到队尾重试——**只展开一跳**，出版商站点的 HTML 不展开。
· 任一源超时/限流只跳过该源，不影响其它源；一条文献最多依次试 10 个镜像。
· 某个镜像已经下到 PDF 但身份存疑时，结论会停在"待核实"，不会被后续镜像的
  403 覆盖成"失败"——已下载的候选路径会一并记在说明里。
· 全部失败时保留**最能说明问题**的那个原因（例如 FORBIDDEN / HTML_NOT_PDF），
  不会因为最后一条 404 就把真正的原因盖掉。
· 本工具不绕过付费墙、不代登录、不碰 CAPTCHA；scihub 默认关闭且不可从界面开启。

· 网络：国内环境常用 Mihomo / Clash 的 TUN 模式，此时什么都不用填。
  想走 HTTP 代理：到「5 设置」的「共享网络代理地址」填 http://127.0.0.1:7890。
  规则：只影响本进程的请求，不改系统代理、不关 TLS 校验；带用户名密码的
  URL 一律拒绝（凭证只从环境变量读）。留空 = 跟随系统代理。
· GROBID（可选，页签 1 默认勾选）：本机 127.0.0.1:8070 的参考文献解析服务。
  v2.1 起**离线预览与联网检索都会用它**（之前离线预览被硬编码关掉）。
  本地没启动时秒级优雅降级为内置解析器，流程照跑、状态栏会写明"未用 GROBID"。
  启动程序本身**绝不**探测它；只有你点解析/检索/无人值守时才会握手。
  回环地址强制直连，不受系统代理或 Mihomo 影响。
· LLM 裁决（可选）：在启动程序之前设置环境变量
      set DOFE_LLM_CMD=ollama run qwen2.5:7b
  未配置时 LLM 裁决整条链路静默跳过，规则链照常工作。
· 免费 API 密钥（可选，全部只从环境变量读，界面只显示"已配置/未配置"）：
      set DOFE_S2_KEY=...             Semantic Scholar
      set OPENALEX_API_KEY=...        OpenAlex
      set UNPAYWALL_EMAIL=you@x.com   Unpaywall（只填邮箱即可；未填时该源自动跳过）
      set CORE_API_KEY=...            CORE
      set BHL_API_KEY=...             Biodiversity Heritage Library
  配置文件里拒绝任何 api_key / token / secret / password 字段，界面也不显示明文；
  邮箱同样被视为敏感参数，不会进入 URL、数据库或日志。


【四之二、下载来源模块：拆装内置源 / 导入自定义源（v2.3）】
七个内置源已经拆成独立模块，可以单独停用再恢复，互不影响：
  · 界面：按「5」→「下载来源模块」卡片 → 选中一行 →「停用选中来源」/「启用选中来源」；
  · 命令行：
        litman sources list   --portable-root <便携根> --json
        litman sources disable --portable-root <便携根> --name europepmc
        litman sources enable  --portable-root <便携根> --name europepmc
  · scihub 是永久禁用的策略占位：既不能启用，也不能用同名模块覆盖。

自定义来源模块（单个 .py 文件）走同一条管理通道：
  1) 先只读校验（不写盘、不联网、不调用 fetch）：
        litman sources validate --file D://my_repo_source.py --json
     或在页签 5 填路径后点「校验模块（只读）」；
  2) 导入（落到 <便携根>/config/source_plugins/，**默认停用**）：
        litman sources import --portable-root <便携根> --file D://my_repo_source.py
     或点「导入自定义模块（默认停用）」；
  3) 在表格里选中它 →「启用选中来源」才会参与下载链；
  4) 不要了就「移除自定义来源」（等价于 litman sources remove --name <id>）。
安全提示：
  · 未启用的模块**连顶层代码都不会执行**——列表里的元数据是静态读出来的；
  · 插件只能拿到一个受限上下文：产出候选 URL、读自己声明过的环境变量，
    拿不到数据库、文献库路径，也不能写归档；
  · 产出的链接强制 http(s) + 脱敏，随后仍要过双重校验与审批闸门；
  · 只导入你信任的代码。开发规范见 docs/SOURCE_PLUGIN_SPEC.md，
    可直接导入的示例见 docs/examples/custom_source_example.py。


【五、便携目录结构与更新】
默认便携根 = EXE 所在文件夹（源码运行时是仓库根目录），7 个子目录：
    config/   设置：settings.json、dofe_settings.json
    data/     数据库：litman.sqlite3（含 .litman.lock）
    cache/    缓存：dofe_metadata.json 等
    logs/     日志：dofe_technical.log 等
    reports/  导出的报告与待审批计划
    backups/  数据库备份（不含 PDF）
    temp/     下载暂存区（默认 100 MB / 7 天）
DOFE 的配置、缓存、日志已统一收编进这三个子目录，不再有 .doi_finder_data/，
也不会往 AppData 写任何东西。

logs/litman.log 记什么（v2.1）：
    每批作业结束时追加一行 pipeline_finished，例如
        job=3 library=Ecology archived=6 existing=0 failed=14
        breakdown=NO_OA_CANDIDATE:10,FORBIDDEN:4
    "为什么成了 6 篇、败了 14 篇"在这里能一眼看出来；页签 4 的「说明」列
    则逐条给出中文原因 + 原始错误码。

改完源码想更新便携目录：双击「同步到便携目录.bat」（内部是
tools\\sync_portable_dist.ps1 的 robocopy /MIR 增量同步，1 秒级）。
它只覆盖程序文件，config/ data/ cache/ logs/ reports/ backups/ temp/ 一律不碰；
想先看会动哪些文件，用 -DryRun 跑一次。


【六、快捷键速查】
    1  引文与 DOI      输入、离线预览、联网检索、确认、推送到下载队列
    2  下载与校验      目标库、待执行队列、执行、人工救援导入
    3  文献库          只读浏览某个学科库（不改动任何文件）
    4  待核实与报告    待核实/失败/待审批汇总 + 导出 TXT / CSV / JSON
    5  设置            便携根、学科库、工作流模式、代理、DOFE 数据源、下载来源模块、外挂状态
    6  帮助            就是本页
    q  退出
说明：数字键在「焦点不在输入框」时切页签；点进输入框后数字就是正常打字，
Tab 在输入框之间移动，Esc 或点表格可以退出输入框。


【七、四条重要安全规则】
1. 下载成功 ≠ 入库成功
   必须过「逐页渲染 + 文献身份」双重校验才算 VERIFIED，归档成功才是 SUCCESS。
   扫描版（纯图片）PDF 不算损坏，但会因无法核实身份进入「待核实」。
2. 两套临时文件规则，互不干扰
   temp/（程序暂存区）：默认 100 MB / 7 天，只清理闲置文件，正在下载的不动。
   学科库里旧 .part：只清理已登记库中超过 24 小时的半成品，绝不碰 .pdf。
3. 覆盖损坏 PDF 不留旧备份
   替换前重新核对旧文件哈希，不一致就拒绝（E_TARGET_DRIFT）。成功覆盖后不保留
   旧副本——这是明确设计，不是遗漏；所以每次覆盖都必须先经你审批。
4. 密钥只走环境变量
   见第四节。界面永远只显示「已配置 / 未配置」。


【八、常见问题 FAQ】
Q1：提示目录不可写 / 权限不足？
   换一个你有写权限的目录（例如 D:\\LM-Portable），在「5 设置」里切换。

Q2：提示 E_DB_LOCKED？
   同一便携目录同时只能被一个实例打开。关掉另一个窗口/进程再试。

Q3：扫描书为什么进「待核实」？
   纯图片 PDF 没有文本层，无法核实文献身份。这不算损坏，需要人工确认元数据，
   或者用「2 下载与校验」的「人工救援导入」补上 DOI 后重试。

Q4：某条引文一直「待核实」？
   说明没有可信 DOI。在「1 引文与 DOI」里选中它，手动补填 DOI 再点「确认选中
   条目」；或在「4 待核实与报告」里看它的来源与说明。

Q5：换了电脑 / 移动了库文件夹怎么办？
   把整个便携目录拷过去；库路径变了就重新登记一个库指向新路径，已登记记录按
   相对路径保存，不会因为换盘符全部失效。

Q6：删除的文件能恢复吗？
   数据库有自动备份，但 PDF 不备份。删除前必须经你审批，这是硬约束。

Q6-2：为什么这次跑得快多了？会不会漏源？
   v2.4 只是把"问源"这一步做省了：能一次问 50 条的就批量问，命中官方托管全文
   就直接下载，需要多源时并发问而不是挨个排队。**没有跳过任何来源**——批量覆盖
   不到的条目仍会逐源并行查；下载、双重校验与归档判定完全没变。

Q7：为什么页签 1 的「一键无人值守运行」点不动？
   三种可能：① 当前是两段式模式（去「5 设置」切换，或改用「推送已确认条目」）；
   ② 还没登记学科库；③ 另一个页签的批次作业正在跑（按钮会置灰，等它结束）。

Q8：某条一直失败，怎么看原因？
   按「4」看「说明」列：例如「出版商反爬拦截（FORBIDDEN）」、
   「链接返回网页而非 PDF（HTML_NOT_PDF）」。整批的按码统计在
   <便携根>/logs/litman.log 的 pipeline_finished 行里。

Q9：PMC / arXiv 明明有免费全文，为什么以前下载失败？
   v2.1 已修：PMC 文章页与 arXiv /abs/ 会先归一化成 PDF 直链再下载，
   返回 HTML 的候选会立刻跳过并自动换下一个镜像，不再白等重试。
"""


class HelpView(VerticalScroll):
    def compose(self) -> ComposeResult:
        yield Static(HELP_TEXT, id="help-text", classes="help-body")
