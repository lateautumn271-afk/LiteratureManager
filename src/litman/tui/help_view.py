"""Help tab: self-contained Chinese quick-start, no external files needed."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static

HELP_TEXT = """\
LiteratureManager v1.0 使用说明
════════════════════════════════════════════

【一、这是什么】
把一份 DOI 清单变成整理好的 PDF 库：自动查找公开开放获取（OA）版本、逐页校验、
按「作者 - 年份 - 标题」命名、按第一作者姓氏分类归档。

便携免安装：所有数据都在你指定的便携目录里，不写系统 AppData。
    config/   设置（settings.json）
    data/     数据库（litman.sqlite3）
    cache/    缓存
    logs/     日志
    reports/  导出的报告
    backups/  数据库备份（不含 PDF）
    temp/     下载暂存区（默认 100 MB / 7 天）

双击 EXE 启动时，便携目录默认就是 EXE 所在文件夹，也可以在「4 设置」里改成别处。


【二、零基础 5 步上手】
第 1 步：确认便携目录
    双击打开后按「4」进入设置，顶部输入框就是当前便携目录。
    想换地方：填入新路径（例如 D:\\LM-Portable）→ 点「切换并初始化便携根目录」。

第 2 步：登记第一个学科库（库 = 你放 PDF 的文件夹）
    在「4 设置」的学科库区域填写：
        库 ID：main
        名称：主库
        路径：D:\\Books
    点「登记学科库」。程序只记录路径，不会改动该文件夹里的任何文件。

第 3 步：导入 DOI 并执行获取 / 校验
    在命令行执行（EXE 与源码版命令一致）：
        LiteratureManager.exe intake  --input dois.txt --library main --json
        LiteratureManager.exe validate --file paper.pdf --doi 10.1234/xxx --json
    说明：获取到的 PDF 先落在 temp/，状态是 DOWNLOADED；通过校验才是 VERIFIED；
    真正写入库并登记成功，才是 SUCCESS。

第 4 步：下载不到 / 文件损坏时，人工补救导入
        LiteratureManager.exe manual-import --portable-root D:\\LM-Portable ^
            --library main --file D:\\Downloads\\paper.pdf ^
            --doi 10.1234/xxx --title "标题" --author "Zhang" --year 2020 --json

第 5 步：导出成功 / 失败清单与报告
        LiteratureManager.exe export --portable-root D:\\LM-Portable ^
            --job 1 --format txt  --output reports
        LiteratureManager.exe export --portable-root D:\\LM-Portable ^
            --job 1 --format csv  --output report.csv
    只有真正归档为 SUCCESS 的条目才会出现在 success_dois.txt 里。


【三、批量整理与去重：必须走安全三步】
任何覆盖 / 删除 / 移动 / 递归整理都不能一键执行，必须：
    1) plan     只读预检，生成计划与 plan_sha256，不改任何文件
    2) approve  你人工确认后签发一次性令牌（绑定计划与库，30 分钟过期）
    3) apply    用该令牌执行；没令牌、令牌过期、计划被改、跨库使用都会被拒绝

        LiteratureManager.exe plan    --portable-root D:\\LM-Portable --library main ^
            --kind dedup --output plan.json
        LiteratureManager.exe approve --portable-root D:\\LM-Portable --plan plan.json
        LiteratureManager.exe apply   --portable-root D:\\LM-Portable ^
            --plan plan.json --approval <上一步返回的 approval_id>

没有 --yes 这种绕过方式，这是故意的。


【四、界面操作与快捷键】
鼠标：点页签切换；表单里点输入框直接打字；说明区可用滚轮上下滚动。
键盘：
    1  工作台      看便携目录、数据库状态、已登记学科库
    2  浏览器      只读浏览某个学科库的文件列表
    3  获取        查看作业与条目状态（离线，不发网络请求）
    4  设置        便携目录、学科库、预算参数、凭证状态
    5  帮助        就是本页
    q  退出

表单里用 Tab 在输入框之间移动，Enter 或点击按钮提交。


【五、四条重要安全规则】
1. 下载成功 ≠ 入库成功
   必须通过「逐页渲染 + 文献身份」双重校验才算 VERIFIED，归档成功才是 SUCCESS。
   扫描版（纯图片）PDF 不会被判为损坏，但会因为无法核实身份进入「待核实」。

2. 两套临时文件规则，互不干扰
   temp/（程序暂存区）：默认上限 100 MB，最长保留 7 天；只清理闲置文件，
   正在使用的下载不会被删。
   学科库里的旧 .part：只清理已登记库中超过 24 小时的半成品，绝不碰 .pdf。

3. 覆盖损坏 PDF 不留旧备份
   替换前会重新核对旧文件哈希，不一致就拒绝（E_TARGET_DRIFT）。
   成功覆盖后不保留旧副本——这是明确的设计，不是遗漏。

4. 密钥只走环境变量
   配置文件里拒绝任何 api_key / token / secret / password 字段。
   设置页只显示「已配置 / 未配置」，永远不显示明文。


【六、常见问题 FAQ】
Q1：提示目录不可写 / 权限不足？
   换一个你有写权限的目录（例如 D:\\LM-Portable），在「4 设置」里切换。

Q2：提示 E_DB_LOCKED？
   同一便携目录同时只能被一个实例打开。关掉另一个窗口/进程再试。

Q3：扫描书为什么进「待核实」？
   纯图片 PDF 没有文本层，无法核实文献身份。这不算损坏，需要人工确认或补元数据。

Q4：换了电脑 / 移动了库文件夹怎么办？
   把整个便携目录拷过去；如果库路径变了，在数据库里用
   library 重绑定（或重新 library add 一个新库指向新路径），
   已登记记录按相对路径保存，不会因为换盘符全部失效。

Q5：删除的文件能恢复吗？
   数据库有自动备份，但 PDF 不备份。删除前必须经你审批，这是硬约束。

Q6：双击 EXE 后想去别的盘？
   「4 设置」→ 输入新路径 → 切换并初始化便携根目录。
"""


class HelpView(VerticalScroll):
    def compose(self) -> ComposeResult:
        yield Static(HELP_TEXT, id="help-text", classes="help-body")
